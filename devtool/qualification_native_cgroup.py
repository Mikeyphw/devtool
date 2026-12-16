"""Dedicated cgroup-v2 containment for reviewed native builds.

The caller provisions an exclusive delegated parent, with cpu/memory/pids
controllers already enabled. No host controller configuration is modified.
A durable reservation precedes mkdir; only an inode-pinned owned group may
be killed. The native journal lease excludes live workers during recovery.
"""
import ctypes
import os
from pathlib import Path
import re
import time
import uuid

from . import local_source_qualification as q
from . import qualification_effective_inputs as e

SCHEMA = 'devtool.native-cgroup-v2.v1'
CONTROLLERS = {'cpu', 'memory', 'pids'}


def policy(value):
    e.need(type(value) is dict and set(value) == {'parent', 'cpu_quota_us', 'memory_bytes', 'pids'} and
           type(value['parent']) is str and Path(value['parent']).is_absolute() and
           type(value['cpu_quota_us']) is int and 1000 <= value['cpu_quota_us'] <= 800000 and
           type(value['memory_bytes']) is int and 64*1024**2 <= value['memory_bytes'] <= 8*1024**3 and
           type(value['pids']) is int and 8 <= value['pids'] <= 512, 'NATIVE_BUILD_CGROUP_POLICY')
    return value


def identity(path):
    s = path.stat(follow_symlinks=False)
    return [s.st_dev, s.st_ino]


def read(path):
    return path.read_text(encoding='ascii').strip()


def write(path, value):
    with path.open('w', encoding='ascii') as stream:
        stream.write(str(value)+'\n')


def parent(value):
    p = Path(policy(value)['parent'])
    try:
        e.need(p.resolve(strict=True) == p and p.is_dir(), 'NATIVE_BUILD_CGROUP_PARENT_IDENTITY')
        # statfs magic: reject ordinary-directory simulations in production.
        buf = (ctypes.c_long * 32)()
        libc = ctypes.CDLL(None, use_errno=True)
        e.need(libc.statfs(os.fsencode(p), ctypes.byref(buf)) == 0 and buf[0] == 0x63677270,
               'NATIVE_BUILD_CGROUP_V2_REQUIRED')
        e.need(not os.statvfs(p).f_flag & os.ST_RDONLY and os.access(p, os.W_OK | os.X_OK),
               'NATIVE_BUILD_CGROUP_DELEGATION_UNAVAILABLE')
        e.need(read(p/'cgroup.type') == 'domain' and not read(p/'cgroup.procs') and
               CONTROLLERS <= set(read(p/'cgroup.subtree_control').split()),
               'NATIVE_BUILD_CGROUP_CONTROLLERS_UNAVAILABLE')
    except OSError as exc:
        raise e.InputRefusal('NATIVE_BUILD_CGROUP_DELEGATION_UNAVAILABLE') from exc
    return p


def limits(value):
    return {'cpu.max':f"{value['cpu_quota_us']} 100000", 'memory.max':str(value['memory_bytes']),
            'memory.swap.max':'0', 'memory.oom.group':'1', 'pids.max':str(value['pids'])}


def reserve(directory, value):
    p = parent(value)
    intent = {'schema':SCHEMA, 'parent':str(p), 'parent_identity':identity(p),
              'name':'devtool-build-'+uuid.uuid4().hex, 'limits':limits(value)}
    q.publish(directory/'resource-intent.json', intent)
    group = p / intent['name']
    group.mkdir(mode=0o700)
    # No workload is allowed to attach until identity and every limit are
    # published. If killed here, recovery may remove only an empty group.
    for name, val in intent['limits'].items():
        write(group/name, val)
    e.need(all(read(group/name) == val for name,val in intent['limits'].items()) and
           (group/'cgroup.kill').exists() and read(group/'cgroup.procs') == '',
           'NATIVE_BUILD_CGROUP_LIMIT_UNVERIFIED')
    created = {'intent_sha256':e.digest(intent), 'identity':identity(group)}
    q.publish(directory/'resource-created.json', created)
    return {**intent, 'identity':created['identity']}


def counters(group, filename):
    rows = [line.split() for line in read(group/filename).splitlines()]
    e.need(all(len(row)==2 and row[1].isdigit() for row in rows), 'NATIVE_BUILD_CGROUP_COUNTERS')
    return {name:int(val) for name,val in rows}


def journal_present(directory):
    return any((directory/name).exists() or (directory/name).is_symlink() for name in
               ('resource-intent.json','resource-created.json','resource-cleanup.json'))


def cleanup(directory, value, *, completed=False):
    """Called only under the original native journal lease, after guard exit."""
    for name in ('resource-intent.json','resource-created.json','resource-cleanup.json'):
        q.discard_unpublished(directory, (name,))
    path = directory/'resource-intent.json'
    if not path.exists() and not path.is_symlink():
        e.need(not completed and not journal_present(directory), 'NATIVE_BUILD_CGROUP_INTENT_MISSING')
        return None
    intent = q.load(path)
    p = parent(value)
    e.need(intent.get('schema') == SCHEMA and intent.get('parent') == str(p) and
           intent.get('parent_identity') == identity(p) and intent.get('limits') == limits(value) and
           re.fullmatch(r'devtool-build-[0-9a-f]{32}', intent.get('name','')),
           'NATIVE_BUILD_CGROUP_OWNERSHIP_CHANGED')
    group = p/intent['name']
    done = directory/'resource-cleanup.json'
    created_path = directory/'resource-created.json'
    created = q.load(created_path) if created_path.exists() or created_path.is_symlink() else None
    if created is not None:
        e.need(created.get('intent_sha256') == e.digest(intent), 'NATIVE_BUILD_CGROUP_OWNERSHIP_CHANGED')
    if done.exists() or done.is_symlink():
        e.need(not group.exists() and not group.is_symlink(), 'NATIVE_BUILD_CGROUP_REAPPEARED')
        result = q.load(done)
        e.need(result.get('intent_sha256') == e.digest(intent) and
               result.get('created_sha256') == (e.digest(created) if created else None),
               'NATIVE_BUILD_CGROUP_CLEANUP_CHANGED')
        return result
    stats = None
    if group.exists() or group.is_symlink():
        e.need(not group.is_symlink() and group.is_dir() and not any(x.is_dir() for x in group.iterdir()),
               'NATIVE_BUILD_CGROUP_OWNERSHIP_CHANGED')
        if created is None:
            # Never signal an unpinned group. A crash before admission can
            # leave an empty reservation; rmdir itself refuses live members.
            e.need(counters(group,'cgroup.events').get('populated') == 0,
                   'NATIVE_BUILD_CGROUP_UNPINNED_POPULATED')
        else:
            e.need(identity(group) == created['identity'], 'NATIVE_BUILD_CGROUP_OWNERSHIP_CHANGED')
            unchanged = all(read(group/name) == val for name,val in intent['limits'].items())
            write(group/'cgroup.kill', 1)
            deadline = time.monotonic()+10
            while counters(group,'cgroup.events').get('populated') != 0:
                e.need(time.monotonic()<deadline, 'NATIVE_BUILD_CGROUP_NOT_EMPTY')
                time.sleep(.02)
            stats = {'limits_unchanged':unchanged, 'memory':counters(group,'memory.events'),
                     'pids':counters(group,'pids.events'), 'cpu':counters(group,'cpu.stat')}
        group.rmdir()
    result = {'intent_sha256':e.digest(intent), 'created_sha256':e.digest(created) if created else None,
              'stats':stats, 'removed':True}
    q.publish(done,result)
    if completed:
        e.need(stats is not None and stats['limits_unchanged'] and
               stats['memory'].get('oom',-1)==0 and stats['memory'].get('oom_kill',-1)==0 and
               stats['pids'].get('max',-1)==0 and stats['cpu'].get('usage_usec',0)>0,
               'NATIVE_BUILD_CGROUP_LIMIT_HIT_OR_UNVERIFIED')
    return result


def verify(directory, value, digest):
    intent = q.load(directory/'resource-intent.json')
    created = q.load(directory/'resource-created.json')
    result = q.load(directory/'resource-cleanup.json')
    stats = result.get('stats')
    p = parent(value)
    e.need(intent.get('schema') == SCHEMA and intent.get('parent_identity') == identity(p) and
           re.fullmatch(r'devtool-build-[0-9a-f]{32}', intent.get('name','')) and
           not (p/intent['name']).exists() and not (p/intent['name']).is_symlink(),
           'NATIVE_BUILD_CGROUP_EVIDENCE_CHANGED')
    e.need(intent.get('limits')==limits(value) and intent.get('parent')==value['parent'] and
           created.get('intent_sha256')==e.digest(intent) and result.get('intent_sha256')==e.digest(intent) and
           result.get('created_sha256')==e.digest(created) and result.get('removed') is True and
           stats is not None and stats.get('limits_unchanged') is True and
           stats['memory'].get('oom',-1)==0 and stats['memory'].get('oom_kill',-1)==0 and
           stats['pids'].get('max',-1)==0 and stats['cpu'].get('usage_usec',0)>0 and e.digest(result)==digest, 'NATIVE_BUILD_CGROUP_EVIDENCE_CHANGED')
