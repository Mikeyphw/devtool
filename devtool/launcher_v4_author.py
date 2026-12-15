"""Trusted, deterministic authoring of data-only Launcher project packages.

The input describes an exact committed delta. No package-supplied code is run,
no target worktree is edited, and no delivery or installation is authorized.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys

from . import launcher_v4_package as p
from . import launcher_contract_v3 as v3
from .launcher_validation_contract import validate_deletion_path, validate_deletion_roster
from .launcher_v4_native import derive_post_tree, prove_post_tree, verify_profile_source
from .native_repository import identity
from .native_runtime_preflight import attest_runtime, _git, _git_env, _trusted_git_binary
from .native_source_identity import separate

AUTHOR_SCHEMA = 'devtool.launcher-author.v1'


def _git_bytes(repo: Path, *args: str, limit: int) -> bytes:
    """Read a bounded Git object/list using the native trusted Git identity."""
    proc = subprocess.run([_trusted_git_binary(), '-C', str(repo), '--literal-pathspecs', *args],
                          env=_git_env(), capture_output=True, timeout=40, check=True)
    p.require(len(proc.stdout) <= limit, 'authoring Git output exceeds bound')
    return proc.stdout


def _tree_entry(repo: Path, commit: str, path: str) -> tuple[str, str] | None:
    raw = _git_bytes(repo, 'ls-tree', '-z', commit, '--', path, limit=2048)
    if not raw:
        return None
    p.require(raw.count(b'\0') == 1, 'ambiguous authoring tree entry')
    metadata, name = raw.rstrip(b'\0').split(b'\t', 1)
    mode, kind, blob = metadata.decode('ascii').split()
    p.require(name.decode('ascii') == path and kind == 'blob' and mode in ('100644','100755'),
              'unsupported authoring path or object mode')
    return mode, p.token(blob,p.GIT,'Git blob')


def committed_delta(repo: Path, base: str, post: str) -> tuple[list[dict], dict[str,bytes]]:
    p.token(base,p.GIT,'base commit'); p.token(post,p.GIT,'post commit')
    p.require(_git(repo,'rev-list','--parents','-n','1',post)==post+' '+base,
              'authoring requires one exact direct-child source commit')
    names = _git_bytes(repo,'diff-tree','--no-commit-id','--no-renames','--name-only','-r','-z',base,post,limit=p.MAX_NATIVE_FILES*221)
    paths = sorted(p.safe_name(x.decode('ascii')) for x in names.split(b'\0') if x)
    p.require(all(len(path)<=220 for path in paths),'invalid native change path length')
    p.require(0<len(paths)<=p.MAX_NATIVE_FILES and len(set(paths))==len(paths),'invalid native change count')
    inventory=[]; payload={}; total=0
    for path in paths:
        before=_tree_entry(repo,base,path); after=_tree_entry(repo,post,path)
        if after is None:
            p.require(before is not None, 'deletion source missing')
            validate_deletion_path(path)
            size=_git(repo,'cat-file','-s',before[1])
            p.require(size.isdigit() and int(size)<=p.MAX_NATIVE_FILE_BYTES,'deletion preimage size limit')
            raw=_git_bytes(repo,'cat-file','blob',before[1],limit=p.MAX_NATIVE_FILE_BYTES)
            p.require(len(raw)==int(size),'deletion Git object size mismatch')
            inventory.append({'path':path,'action':'delete','source_blob_sha':before[1],
                              'source_mode':before[0],'source_sha256':p.sha(raw),'payload_sha256':''})
            continue
        p.require(after[0]=='100644' if before is None else before[0]==after[0],
                  'native authoring cannot represent mode transition')
        size=_git(repo,'cat-file','-s',after[1]); p.require(size.isdigit() and int(size)<=p.MAX_NATIVE_FILE_BYTES,'payload size limit')
        raw=_git_bytes(repo,'cat-file','blob',after[1],limit=p.MAX_NATIVE_FILE_BYTES)
        p.require(len(raw)==int(size),'Git object size mismatch');total+=len(raw)
        p.require(total<=p.MAX_NATIVE_PAYLOAD_BYTES,'native payload limit')
        inventory.append({'path':path,'action':'modify' if before else 'add',
                          'source_blob_sha':before[1] if before else '', 'payload_sha256':p.sha(raw)})
        payload[path]=raw
    validate_deletion_roster(inventory)
    return inventory,payload


def _validate_config(config: dict) -> None:
    p.obj(config, {'schema','project','repository','branch','base_branch','base_commit','base_tree',
                   'post_commit','post_tree','runtime_commit','runtime_tree','entry','milestone','roadmap',
                   'name','commit_message','pr_title','pr_body','validation'},'authoring config')
    p.require(config['schema']==AUTHOR_SCHEMA,'unsupported authoring schema')


def _author_inventory(repo: Path, runtime: Path, config: dict, inventory: list[dict],
                      payload: dict[str,bytes], *, predecessor: p.Package | None = None,
                      derive=False) -> bytes:
    """One package authoring authority for committed changes and reviewed restorations."""
    p.require(separate(repo,runtime),'authoring runtime overlaps project')
    repository=p.token(config['repository'],p.REPO,'repository')
    base=p.token(config['base_commit'],p.GIT,'base commit')
    p.require(_git(repo,'rev-parse',base+'^{tree}')==config['base_tree'],'reviewed base tree differs')
    rt=attest_runtime(runtime,{'major':3,'minimum':'3.2.1'})
    p.require(rt.commit==config['runtime_commit'] and rt.tree==config['runtime_tree'],'reviewed runtime differs')
    payload_bytes = sum(map(len,payload.values()))
    if any(item['action']=='delete' for item in inventory):
        p.require_deletion_runtime(_git(runtime,'show',rt.commit+':devtool/launcher_v4_package.py'))
    if len(inventory) > 48 or payload_bytes > 6 * 1024 * 1024:
        p.require_inventory_runtime(_git(runtime, 'show', rt.commit+':devtool/launcher_v4_package.py'), len(inventory), payload_bytes)
    if config['validation'].get('schema')==p.FORWARD_SCHEMA:
        p.require_forward_runtime(_git(runtime,'show',rt.commit+':devtool/launcher_v4_package.py'))
    if config['validation']['hosted_provider']==p.DOTCLI_CI24_PROVIDER:
        p.require_dotcli_placement_runtime(_git(runtime,'show',rt.commit+':devtool/launcher_v4_package.py'))
    source={'repository':repository,'branch':config['branch'],'source_sha':base,'source_tree':config['base_tree']}
    runtime_pin={'repository':'Mikeyphw/devtool','source_sha':rt.commit,'source_tree':rt.tree,
                 'module_blob':_git(runtime,'rev-parse',rt.commit+':devtool/launcher_contract_v3.py'),
                 'launcher_version':rt.version}
    manifest=v3.make_manifest(config['name'],source,runtime_pin,inventory,config['commit_message'],
                              config['pr_title'],config['pr_body'],config['base_branch'],
                              _git(runtime,'rev-parse',rt.commit+':devtool/core_cli_schema.json'))
    manifest['plan']=p.validation_profile(config['validation'],repository,manifest['plan']['changes'])
    manifest['artifact_metadata']=[]
    p.native_manifest(manifest,payload,repository);v3.verify_manifest(manifest)
    verify_profile_source(repo,manifest,payload,config['validation'],dependencies=False)
    post_tree=derive_post_tree(repo,manifest,payload) if derive else config['post_tree']
    if not derive: prove_post_tree(repo,manifest,payload,post_tree)
    entry=p.token(config['entry'],p.ID,'entry'); project=p.label(config['project'],80)
    previous=None; entries=[]; members={}
    if predecessor is not None:
        p.require(predecessor.protocol==p.PROJECT_SCHEMA and predecessor.repository==repository and predecessor.project==project,
                  'predecessor incompatible; legacy migration is a separate operation')
        entries=list(predecessor.entries); previous=predecessor.digest
        members={k:v for k,v in predecessor.members.items() if k.startswith('payloads/')}
    entries.append({'id':entry,'predecessor':entries[-1]['id'] if entries else None,
                    'milestone':config['milestone'],'post_tree':post_tree})
    prefix='payloads/'+entry+'/'
    p.require(prefix+'manifest.json' not in members,'historical entry cannot be overwritten')
    members.update({'launcher.json':p.canonical({'project':project,'repository':repository}),
                    'roadmap.json':p.canonical(config['roadmap']),
                    'registry.json':p.canonical({'current':entry,'entries':entries}),
                    prefix+'manifest.json':p.canonical(manifest),prefix+'profile.json':p.canonical(config['validation'])})
    members.update({prefix+'files/'+k:v for k,v in payload.items()})
    raw=p.build_data(members,predecessor=previous,protocol=p.PROJECT_SCHEMA)
    built=p.load_bytes(raw,p.sha(raw))
    if predecessor is not None:
        p.verify_transition(predecessor,built)
        from .launcher_v4_native import prove_history
        prove_history(repo,built)
    return raw


def author(repo: Path, runtime: Path, config: dict, *, predecessor: p.Package | None = None,
           owner_adoption: dict | None = None) -> bytes:
    _validate_config(config)
    target=identity(repo,clean=True); repository=p.token(config['repository'],p.REPO,'repository')
    p.require(target['repository'].casefold()==repository.casefold() and target['branch']==config['branch']
              and target['source_sha']==p.token(config['post_commit'],p.GIT,'post commit')
              and target['source_tree']==p.token(config['post_tree'],p.GIT,'post tree'), 'reviewed authoring checkout differs')
    if owner_adoption is not None:
        p.require(predecessor is not None, 'owner adoption requires the original predecessor package')
        from .launcher_v4_owner_adoption import verify_adoption
        verify_adoption(repo, predecessor, config, **owner_adoption)
    inventory,payload=committed_delta(repo,config['base_commit'],target['source_sha'])
    result=_author_inventory(repo,runtime,config,inventory,payload,predecessor=predecessor)
    p.require(identity(repo,clean=True)==target,'authoring source changed during package construction')
    return result



def author_reviewed_merge(repo: Path, runtime: Path, config: dict, binding: dict, bundle: Path, digest: str) -> bytes:
    """Author a standalone, ancestry-preserving merge carrier, never an overlay."""
    from .native_merge_delivery import verify_checkout, reviewed_bundle_objects
    p.obj(config, {'schema','project','entry','milestone','roadmap','runtime_commit','runtime_tree','pr_title','pr_body'}, 'merge authoring config')
    p.require(config['schema']=='devtool.launcher-merge-author.v1','unsupported merge authoring schema')
    binding=p.merge_binding(binding)
    target=verify_checkout(repo,binding)
    p.require(separate(repo,runtime),'authoring runtime overlaps project')
    rt=attest_runtime(runtime,{'major':3,'minimum':'3.2.1'})
    p.require(rt.commit==config['runtime_commit'] and rt.tree==config['runtime_tree'],'reviewed runtime differs')
    p.require(_git(runtime,'show',rt.commit+':devtool/launcher_v4_package.py').find("MERGE_SCHEMA = 'devtool.launcher-reviewed-merge.v1'")>=0,
              'runtime lacks reviewed merge carrier support')
    if binding['schema']==p.MERGE_SUCCESSOR_SCHEMA:
        p.require('MERGE_SUCCESSOR_SCHEMA = ' + repr(p.MERGE_SUCCESSOR_SCHEMA) in
                  _git(runtime,'show',rt.commit+':devtool/launcher_v4_package.py'),
                  'runtime lacks explicit reviewed successor support')
    raw=p.pinned_read(bundle,digest,limit=p.MAX_MEMBER)
    # Independently prove the complete Git graph and the advertised branch.
    with reviewed_bundle_objects(repo,binding,bundle,digest) as isolated:
        from .partition_publication import require_runtime_reader
        require_runtime_reader(isolated,binding,runtime,rt.commit)
    p.require(p.pinned_read(bundle,digest,limit=p.MAX_MEMBER)==raw,'bundle changed during authoring')
    descriptor={'binding':binding,'bundle_sha256':digest,'devtool':{'repository':'Mikeyphw/devtool',
                'source_sha':rt.commit,'source_tree':rt.tree,
                'module_blob':_git(runtime,'rev-parse',rt.commit+':devtool/launcher_contract_v3.py'),
                'schema_blob':_git(runtime,'rev-parse',rt.commit+':devtool/core_cli_schema.json'),
                'runtime_compatibility':{'major':3,'minimum':'3.2.1'}},
                'delivery':{'base':binding['base_branch'],'pr_title':config['pr_title'],'pr_body':config['pr_body']}}
    entry=p.token(config['entry'],p.ID,'entry'); prefix='payloads/'+entry+'/'
    members={'launcher.json':p.canonical({'project':config['project'],'repository':binding['repository']}),
             'registry.json':p.canonical({'current':entry,'entries':[{'id':entry,'predecessor':None,
                      'milestone':config['milestone'],'post_tree':binding['merge_tree']}]}),
             'roadmap.json':p.canonical(config['roadmap']),prefix+'reviewed-merge.json':p.canonical(descriptor),
             prefix+'source.bundle':raw}
    result=p.build_data(members,protocol=p.MERGE_SCHEMA)
    p.require(verify_checkout(repo,binding)==target,'reviewed merge changed during authoring')
    return result

def author_workflow_recovery(repo: Path, runtime: Path, config: dict, review: dict) -> tuple[bytes | None, dict]:
    """Author an add-only native overlay for exact reviewed missing workflow bytes.

    No checkout/index edits, GitHub writes, arbitrary template selection or
    replacement of existing files. Native lifecycle remains the sole executor.
    """
    from .workflow_recreation import plan
    _validate_config(config)
    p.require(config['post_commit'] is None and config['post_tree'] is None,
              'workflow recovery postimage must be derived, not predeclared')
    inventory,payload,report=plan(repo,config,review)
    if not inventory: return None,report
    raw=_author_inventory(repo,runtime,config,inventory,payload,derive=True)
    again=plan(repo,config,review)
    p.require((inventory,payload,report)==again,'workflow recovery source changed during authoring')
    return raw,report


def authoring_metrics(raw: bytes) -> dict:
    """Measure current entry vs its equivalent legacy self-executing package.

    This is archive/bootstrap size evidence, not a latency or release claim.
    Cumulative archives are intentionally not compared to a single overlay.
    """
    package=p.load_bytes(raw,p.sha(raw))
    if package.protocol==p.MERGE_SCHEMA:
        reviewed,bundle=package.merge()
        return {'protocol':package.protocol,'kind':package.kind,'entries':1,'bundle_bytes':len(bundle),
                'bundle_sha256':reviewed['bundle_sha256'],'data_archive_bytes':len(raw),'embedded_launcher_bytes':0,
                'comparable_single_entry':False}
    p.require(package.protocol==p.PROJECT_SCHEMA,'new delivery must use declarative data schema')
    manifest,payload=package.native()
    bootstrap=v3.bootstrap_content(manifest['devtool']).encode('utf-8')
    legacy=v3.zip_bytes({'__main__.py':bootstrap,
                         'manifest.json':p.canonical(manifest),
                         **{'payload/'+k:v for k,v in payload.items()}})
    return {'protocol':package.protocol,'kind':package.kind,'entries':len(package.entries),
            'current_payload_bytes':sum(map(len,payload.values())),
            'embedded_launcher_bytes':0,'legacy_current_entry_bootstrap_bytes':len(bootstrap),
            'legacy_current_entry_archive_bytes':len(legacy),'data_archive_bytes':len(raw),
            'comparable_single_entry':package.kind=='standalone',
            'archive_saving_bytes':len(legacy)-len(raw) if package.kind=='standalone' else None}


def main(argv=None) -> int:
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo',type=Path,required=True);parser.add_argument('--runtime',type=Path,required=True)
    parser.add_argument('--config',type=Path,required=True);parser.add_argument('--config-sha256',required=True)
    parser.add_argument('--predecessor',type=Path);parser.add_argument('--predecessor-sha256')
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--workflow-recovery',type=Path,help='Reviewed add-only workflow recovery source pins')
    parser.add_argument('--workflow-recovery-sha256')
    parser.add_argument('--reviewed-merge',type=Path)
    parser.add_argument('--reviewed-merge-sha256')
    parser.add_argument('--merge-bundle',type=Path)
    parser.add_argument('--merge-bundle-sha256')
    parser.add_argument('--owner-observation', type=Path)
    parser.add_argument('--owner-observation-sha256')
    parser.add_argument('--owner-review', type=Path)
    parser.add_argument('--owner-review-sha256')
    parser.add_argument('--owner-qualification', type=Path)
    parser.add_argument('--owner-artifact', type=Path)
    a=parser.parse_args(argv)
    try:
        p.require(bool(a.predecessor)==bool(a.predecessor_sha256),'independent predecessor digest required')
        config=p.strict_json(p.pinned_read(a.config,a.config_sha256,limit=p.MAX_JSON))
        old=p.load(a.predecessor,a.predecessor_sha256) if a.predecessor else None
        p.require(bool(a.workflow_recovery)==bool(a.workflow_recovery_sha256),'independent workflow recovery digest required')
        report=None
        adoption_inputs=(a.owner_observation, a.owner_observation_sha256, a.owner_review,
                         a.owner_review_sha256, a.owner_qualification, a.owner_artifact)
        p.require(not any(adoption_inputs) or (all(adoption_inputs) and old is not None and
                  a.reviewed_merge is None and a.workflow_recovery is None),
                  'owner adoption requires exact predecessor and all independent evidence pins')
        adoption = dict(zip(('observation_path', 'observation_sha256', 'review_path', 'review_sha256',
                            'qualification_path', 'artifact_path'), adoption_inputs)) if all(adoption_inputs) else None
        merge_inputs=(a.reviewed_merge,a.reviewed_merge_sha256,a.merge_bundle,a.merge_bundle_sha256)
        p.require(not any(merge_inputs) or all(merge_inputs),'reviewed merge requires independent manifest and bundle pins')
        if a.reviewed_merge:
            p.require(old is None and a.workflow_recovery is None,'reviewed merge cannot combine with overlay authoring')
            binding=p.strict_json(p.pinned_read(a.reviewed_merge,a.reviewed_merge_sha256,limit=p.MAX_JSON))
            raw=author_reviewed_merge(a.repo,a.runtime,config,binding,a.merge_bundle,a.merge_bundle_sha256)
        elif a.workflow_recovery:
            p.require(old is None,'workflow recovery cannot rewrite a historical package')
            review=p.strict_json(p.pinned_read(a.workflow_recovery,a.workflow_recovery_sha256,limit=p.MAX_JSON))
            raw,report=author_workflow_recovery(a.repo,a.runtime,config,review)
            if raw is None:
                print(json.dumps({'schema':'devtool.launcher-workflow-recovery.v1','status':'ALREADY_PRESENT','report':report,'qualified':False,'published':False},sort_keys=True))
                return 0
        else:
            raw=author(a.repo,a.runtime,config,predecessor=old,owner_adoption=adoption)
        p.require(separate(a.output.resolve(),a.repo.resolve()) and separate(a.output.resolve(),a.runtime.resolve()),'output overlaps source')
        v3.exclusive_write(a.output,raw)
        p.load(a.output,p.sha(raw))
        print(json.dumps({'schema':'devtool.launcher-author-result.v1','sha256':p.sha(raw),'bytes':len(raw),
                          'qualified':False,'published':False,'authoring':authoring_metrics(raw),
                          **({'workflow_recovery':report} if report is not None else {})},sort_keys=True))
        return 0
    except (ValueError,RuntimeError,OSError,KeyError,TypeError,subprocess.SubprocessError) as exc:
        print('Authoring refused: '+type(exc).__name__,file=sys.stderr);return 2


if __name__=='__main__':
    raise SystemExit(main())
