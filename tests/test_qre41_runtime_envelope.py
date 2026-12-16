"""Strict native OCI launch-envelope controls; actual Docker opt-in separately."""
from copy import deepcopy
import hashlib
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from devtool import qualification_effective_inputs as e
from devtool import qualification_runtime_envelope as env


def review():
    return {'schema':env.SCHEMA,'image':'fixture/image@sha256:'+'a'*64,'image_id':'sha256:'+'b'*64,
            'paths':['inputs'],'external':{},'environment':{'PATH':'/bin:/usr/bin','LANG':'C'},
            'argv':['/bin/sh','-c','true'],'runtime':'fresh-only'}


def inspect_fixture(tmp_path):
    r=review(); mounts=env.expected_mounts(tmp_path)
    row={'Image':r['image_id'],'Name':'/'+env.RESERVATION,
         'Config':{'Entrypoint':['/bin/sh'],'Cmd':['/devtool-control/check.sh',*r['argv']],
                   'User':'65534:65534','WorkingDir':'/src','Hostname':'devtool-capsule',
                   'Env':[k+'='+v for k,v in r['environment'].items()], 'Tty':False,'OpenStdin':False,'Volumes':None},
         'HostConfig':{'NetworkMode':'none','ReadonlyRootfs':True,'Privileged':False,'CapDrop':['ALL'],
                       'SecurityOpt':['no-new-privileges'],'IpcMode':'private','PidMode':'','UTSMode':'',
                       'CgroupnsMode':'private','UsernsMode':'','Runtime':'runc','Memory':env.MEMORY,
                       'MemorySwap':env.MEMORY,'NanoCpus':10**9,'PidsLimit':256,'Tmpfs':{'/tmp':env.TMPFS},
                       'ShmSize':64*1024**2,'RestartPolicy':{'Name':'no'}},
         'Mounts':[{'Destination':dest,'Source':path,'Type':'bind','RW':False,'Propagation':'rprivate'} for dest,path in mounts.items()],
         'NetworkSettings':{'Networks':{'none':{}}},'State':{'Running':False,'Status':'created'}}
    return r,mounts,row


def test_verified_inspection_is_not_reuse_authority(tmp_path):
    r,mounts,row=inspect_fixture(tmp_path)
    assert env.verify_inspect(row,r,mounts)['reuse_authorized'] is False
    assert env.review_model(r,e.digest(r))==r


@pytest.mark.parametrize('section,key,value',[
    ('Config','Env',['PATH=/bin:/usr/bin','LANG=C','INJECTED=yes']),
    ('Config','Entrypoint',['/bin/other']),('Config','User','0:0'),('Config','Volumes',{'/tmp/extra':{}}),
    ('HostConfig','NetworkMode','host'),('HostConfig','ReadonlyRootfs',False),('HostConfig','Privileged',True),
    ('HostConfig','CapDrop',[]),('HostConfig','CapAdd',['SYS_ADMIN']),('HostConfig','SecurityOpt',[]),
    ('HostConfig','IpcMode','host'),('HostConfig','PidMode','host'),('HostConfig','UTSMode','host'),
    ('HostConfig','CgroupnsMode','host'),('HostConfig','UsernsMode','host'),('HostConfig','Runtime','unreviewed'),
    ('HostConfig','Memory',0),('HostConfig','MemorySwap',0),('HostConfig','NanoCpus',0),('HostConfig','PidsLimit',-1),
    ('HostConfig','Tmpfs',{'/tmp':'rw'}),('HostConfig','Devices',[{}]),('HostConfig','DeviceRequests',[{}]),
    ('HostConfig','VolumesFrom',['foreign']),('HostConfig','GroupAdd',['0']),('HostConfig','ExtraHosts',['x:1.2.3.4']),
    ('HostConfig','AutoRemove',True),('State','Running',True),('NetworkSettings','Networks',{'bridge':{}}),
])
def test_refuses_effective_drift(tmp_path,section,key,value):
    r,mounts,row=inspect_fixture(tmp_path); row[section][key]=value
    with pytest.raises(e.InputRefusal): env.verify_inspect(row,r,mounts)


@pytest.mark.parametrize('fault',['extra','missing','write','source','propagation','volume'])
def test_refuses_mount_drift(tmp_path,fault):
    r,mounts,row=inspect_fixture(tmp_path)
    if fault=='extra': row['Mounts'].append({'Destination':'/host','Source':'/','Type':'bind','RW':False})
    if fault=='missing': row['Mounts'].pop()
    if fault=='write': row['Mounts'][0]['RW']=True
    if fault=='source': row['Mounts'][0]['Source']='/'
    if fault=='propagation': row['Mounts'][0]['Propagation']='shared'
    if fault=='volume': row['Mounts'][0]['Type']='volume'
    with pytest.raises(e.InputRefusal): env.verify_inspect(row,r,mounts)


def test_material_bytes_and_modes_are_observed(tmp_path):
    path=tmp_path/'source'; env._stage(path,{'a':b'value','nested/b':b'generated'},{'a':'100755'})
    initial=env.material_manifest(path)
    (path/'a').chmod(0o444)
    assert env.material_manifest(path)!=initial
    # Restore the original mode before observing content drift. The fixture
    # owner must temporarily enable writes; normal CI users cannot write 0555.
    (path/'a').chmod(0o555)
    assert env.material_manifest(path)==initial
    (path/'a').chmod(0o755)
    (path/'a').write_bytes(b'other')
    (path/'a').chmod(0o555)
    assert env.material_manifest(path)!=initial
    (path/'link').symlink_to('/etc/passwd')
    with pytest.raises(e.InputRefusal,match='OCI_UNSAFE_STAGED_INPUT'): env.material_manifest(path)


def test_only_fresh_native_profile_is_admitted():
    r={**review(),'runtime':'reviewed-deterministic'}
    with pytest.raises(e.InputRefusal,match='OCI_REVIEW_SCHEMA'): env.review_model(r,e.digest(r))


def test_real_docker_opt_in(tmp_path):
    """No network/pull: supply a separately reviewed, already installed image.

    An actual engine result is required; this test never substitutes a mock.
    """
    image=os.environ.get('DEVTOOL_QRE41_OCI_IMAGE'); image_id=os.environ.get('DEVTOOL_QRE41_OCI_IMAGE_ID')
    if not image or not image_id or not shutil.which('docker'):
        pytest.skip('real reviewed OCI image and local Docker engine not supplied')
    import json
    root=tmp_path/'repo';root.mkdir()
    def git(*args): return subprocess.check_output(['git','-C',str(root),*args],text=True).strip()
    git('init','-q');git('config','user.name','Fixture');git('config','user.email','fixture@example.invalid')
    (root/'inputs').mkdir();(root/'inputs/data').write_text('selected')
    git('add','.');git('commit','-qm','fixture')
    inspected=json.loads(subprocess.check_output(['docker','image','inspect',image_id]))[0]
    environment=dict(x.split('=',1) for x in inspected['Config']['Env'])
    r={**review(),'image':image,'image_id':image_id,'environment':environment,
       'argv':['/bin/sh','-c','[ "$(cat /src/inputs/data)" = selected ] && ! touch /src/new && echo ok >/tmp/result && test -s /tmp/result']}
    result=env.execute(root,git('rev-parse','HEAD'),r,e.digest(r),timeout=60)
    assert result['qualification_passed'] and result['kernel_probe_observed'] and not result['historical_reuse_authorized']


def test_material_manifest_root_is_observed_and_not_a_symlink(tmp_path):
    path = tmp_path/'source'
    env._stage(path, {'a':b'value'})
    initial=env.material_manifest(path)
    assert initial[0]['path']=='' and initial[0]['directory']
    path.chmod(0o700)
    assert env.material_manifest(path)!=initial
    path.rename(tmp_path/'replacement')
    path.symlink_to(tmp_path/'replacement', target_is_directory=True)
    with pytest.raises(e.InputRefusal,match='OCI_UNSAFE_STAGED_INPUT'):
        env.material_manifest(path)
