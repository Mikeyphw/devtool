"""Read-only migration of reviewed v3 native zipapps to shared Launcher data.

Never run an old executable or modify a native receipt. Migration is a new
representation of an exact source/plan; historical bytes remain retained.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import tempfile
import sys
import subprocess

from . import launcher_v4_package as p, launcher_contract_v3 as v3
from .launcher_v4_native import prove_post_tree, verify_profile_source
from .native_runtime_preflight import _git
from .native_repository import identity
from .native_source_identity import separate


def convert(repo: Path, original: Path, digest: str, post: str, recipe: str,
            *, project: str, roadmap: dict, entry: str, milestone: str) -> bytes:
    raw=p.pinned_read(original,digest)
    # Use the native verifier for the old format, including bootstrap and
    # payload pins. Read the verified snapshot, not a potentially replaced input.
    with tempfile.TemporaryDirectory(prefix='devtool-v4-migrate-') as temp:
        snap=Path(temp)/'original.pyz';snap.write_bytes(raw)
        manifest,files=v3.read_embedded_package(snap)
    source=manifest['source']; repository=source['repository']
    actual=identity(repo,clean=True)
    p.require(actual['repository'].casefold()==repository.casefold(), 'source repository differs')
    p.token(post,p.GIT,'reviewed post commit')
    p.require(_git(repo,'rev-list','--parents','-n','1',post)==post+' '+source['source_sha'],
              'migration requires exact direct-child reviewed postimage')
    p.require(_git(repo,'rev-parse',source['source_sha']+'^{tree}')==source['source_tree'], 'source tree differs')
    tree=_git(repo,'rev-parse',post+'^{tree}')
    payload={name.removeprefix('payload/'):value for name,value in files.items()}
    profile={'schema':p.RECIPE_SCHEMA,'recipe':recipe,'dependencies':[],
             'local_pytest':[],'hosted_pytest':[],'hosted_provider':'none'}
    p.native_manifest(manifest,payload,repository)
    p.require(manifest['artifact_metadata']==[] and manifest['plan']==p.validation_profile(profile,repository,manifest['plan']['changes']),
              'original native plan differs from reviewed recipe')
    prove_post_tree(repo,manifest,payload,tree)
    verify_profile_source(repo,manifest,payload,profile,dependencies=True)
    p.token(entry,p.ID,'entry')
    prefix='payloads/'+entry+'/'
    members={'launcher.json':p.canonical({'project':project,'repository':repository}),
             'roadmap.json':p.canonical(roadmap),
             'registry.json':p.canonical({'current':entry,'entries':[{'id':entry,'predecessor':None,'milestone':milestone,'post_tree':tree}]}),
             prefix+'manifest.json':p.canonical(manifest),prefix+'profile.json':p.canonical(profile)}
    members.update({prefix+'files/'+k:v for k,v in payload.items()})
    result=p.build_data(members,protocol=p.PROJECT_SCHEMA)
    package=p.load_bytes(result,p.sha(result))
    p.require(package.native()==(manifest,payload), 'migration changed native contract')
    return result


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo',type=Path,required=True);parser.add_argument('--original',type=Path,required=True)
    parser.add_argument('--sha256',required=True);parser.add_argument('--post',required=True)
    parser.add_argument('--config',type=Path,required=True);parser.add_argument('--config-sha256',required=True)
    parser.add_argument('--output',type=Path,required=True)
    a=parser.parse_args(argv)
    try:
        conf=p.obj(p.strict_json(p.pinned_read(a.config,a.config_sha256,limit=p.MAX_JSON)),
                   {'recipe','project','roadmap','entry','milestone'},'migration config')
        p.require(separate(a.output.resolve(),a.repo.resolve()),'output overlaps source')
        raw=convert(a.repo,a.original,a.sha256,a.post,**conf)
        v3.exclusive_write(a.output,raw)
        p.load(a.output,p.sha(raw))
        print(json.dumps({'schema':'devtool.launcher-migration-result.v1','original_sha256':a.sha256,
                          'sha256':p.sha(raw),'bytes':len(raw),'qualified':False,'published':False},sort_keys=True))
        return 0
    except (OSError,ValueError,RuntimeError,KeyError,TypeError,subprocess.SubprocessError) as exc:
        print('Migration refused: '+str(exc),file=sys.stderr)
        return 2


if __name__=='__main__':raise SystemExit(main())
