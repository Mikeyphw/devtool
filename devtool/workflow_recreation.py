"""Source-bound, add-only workflow recovery planning.

A historical registry row is not source authority. An independently pinned
review selects exact source blobs. Native authoring and lifecycle own all
package construction and transaction effects; this module only reads Git.
"""
from pathlib import Path
import re

from . import launcher_v4_package as p
from .native_repository import identity
from .native_runtime_preflight import _git

SCHEMA = 'devtool.workflow-recovery-review.v1'
PATH = re.compile(r'\.github/workflows/[A-Za-z0-9][A-Za-z0-9_.-]*\.ya?ml\Z')
MAX_WORKFLOWS = 25
MAX_WORKFLOW_BYTES = 512 * 1024


def plan(repo: Path, config: dict, review: dict) -> tuple[list[dict], dict[str, bytes], dict]:
    from .launcher_v4_author import _tree_entry, _git_bytes
    p.obj(review, {'schema','repository','source_commit','source_tree','workflows'}, 'workflow recovery review')
    p.require(review['schema']==SCHEMA, 'unsupported workflow recovery review')
    slug=p.token(review['repository'],p.REPO,'workflow recovery repository')
    current=identity(repo,clean=True)
    p.require(slug.casefold()==config['repository'].casefold()==current['repository'].casefold(),
              'workflow recovery repository mismatch')
    p.require(current['branch']==config['branch'] and current['branch']!=config['base_branch'] and
              current['source_sha']==config['base_commit'] and current['source_tree']==config['base_tree'],
              'workflow recovery base or feature branch differs')
    source=p.token(review['source_commit'],p.GIT,'workflow recovery commit')
    tree=p.token(review['source_tree'],p.GIT,'workflow recovery tree')
    p.require(_git(repo,'rev-parse',source+'^{tree}')==tree,'workflow recovery source tree differs')
    rows=review['workflows']
    p.require(isinstance(rows,list) and 1<=len(rows)<=MAX_WORKFLOWS,'invalid reviewed workflow roster')
    inventory=[]; payload={}; observed=[]; seen=set(); total=0
    for row in rows:
        p.obj(row,{'path','blob','sha256'},'reviewed workflow')
        name=p.token(row['path'],PATH,'workflow path')
        p.require(name not in seen,'duplicate reviewed workflow path');seen.add(name)
        blob=p.token(row['blob'],p.GIT,'workflow source blob')
        digest=p.token(row['sha256'],p.SHA,'workflow source digest')
        p.require(_tree_entry(repo,source,name)==('100644',blob),'workflow source missing, changed or unsafe')
        size=_git(repo,'cat-file','-s',blob)
        p.require(size.isdigit() and 0<int(size)<=MAX_WORKFLOW_BYTES,'workflow source exceeds byte budget')
        raw=_git_bytes(repo,'cat-file','blob',blob,limit=MAX_WORKFLOW_BYTES)
        p.require(len(raw)==int(size) and p.sha(raw)==digest,'workflow source digest differs')
        # Validate the basic workflow shape without executing expressions or
        # loading arbitrary YAML tags. Exact reviewed bytes remain the authority.
        import yaml
        try:
            # Inspect the syntax tree, not constructed aliases or arbitrary
            # Python objects. A workflow with duplicate top-level keys is
            # ambiguous, even when a permissive parser picks the last value.
            doc=yaml.compose(raw.decode('utf-8'),Loader=yaml.BaseLoader)
            p.require(isinstance(doc,yaml.MappingNode),'reviewed source is not a workflow definition')
            keys=[k.value for k,_ in doc.value if isinstance(k,yaml.ScalarNode)]
            p.require(len(keys)==len(doc.value)==len(set(keys)) and 'on' in keys and 'jobs' in keys,
                      'reviewed source is not a workflow definition')
            jobs=next(v for k,v in doc.value if k.value=='jobs')
            p.require(isinstance(jobs,yaml.MappingNode) and bool(jobs.value), 'reviewed workflow jobs are missing')
        except (ValueError,UnicodeError,yaml.YAMLError,RecursionError) as exc:
            raise p.PackageError('reviewed workflow YAML is invalid') from exc
        # Any different existing file is a conflict, never a modify action.
        # Exact matching committed bytes are a successful concurrent recovery.
        before=_tree_entry(repo,current['source_sha'],name)
        for component in (Path(repo)/name, (Path(repo)/name).parent, Path(repo)/'.github'):
            p.require(not component.is_symlink(),'workflow recovery target alias')
        if before is not None:
            p.require(before==('100644',blob),'existing workflow differs; no overwrite authorized')
            status='ALREADY_PRESENT'
        else:
            p.require(not (Path(repo)/name).exists(),'untracked workflow exists; no overwrite authorized')
            status='ADD_REQUIRED';total+=len(raw)
            p.require(total<=6*1024*1024,'workflow recovery total byte budget')
            inventory.append({'path':name,'action':'add','source_blob_sha':'','payload_sha256':digest})
            payload[name]=raw
        observed.append({'path':name,'source_blob':blob,'sha256':digest,'status':status})
    p.require(identity(repo,clean=True)==current,'workflow recovery source changed during planning')
    return sorted(inventory,key=lambda x:x['path']),payload,{
        'schema':'devtool.workflow-recovery-plan.v1','repository':slug,
        'base_commit':current['source_sha'],'base_tree':current['source_tree'],
        'reviewed_source_commit':source,'reviewed_source_tree':tree,
        'workflows':sorted(observed,key=lambda x:x['path']),
        'mutation_performed':False,'ci_qualified':False,'release_qualified':False}
