"""Join existing Android execution receipts to authenticated hosted APKs.

This is read-only review of recorded execution, not a fresh device run. The
independently pinned review chooses the gate and exact public runner command.
No arbitrary TestSpec is inferred from a result or a test count.
"""
from pathlib import Path

from . import local_source_qualification as q
from . import qualification_effective_inputs as e
from .android import instrumentation as inst
from .android.execution_snapshot import _stable
from . import actions_android, actions_artifacts

GATE = 'android-instrumentation-recorded'


def inputs(root, review):
    cfg = review['android_instrumentation']
    fields = {'scope', 'report', 'report_sha256', 'receipt', 'receipt_sha256',
              'snapshot', 'snapshot_sha256', 'run_id', 'attempt', 'workflow',
              'app', 'test', 'argv', 'expected_count', 'reader_sha256'}
    e.need(type(cfg) is dict and set(cfg) == fields and cfg['reader_sha256'] == q.file_hash(Path(__file__))[0] and cfg['scope'] in ('device', 'emulator') and
           all(type(cfg[k]) is int and cfg[k] > 0 for k in ('run_id', 'attempt', 'expected_count')) and
           type(cfg['workflow']) is str and actions_android._WORKFLOW_NAME.fullmatch(cfg['workflow']) and
           type(cfg['argv']) is list and len(cfg['argv']) >= 5 and
           all(type(v) is str and v for v in cfg['argv']) and cfg['argv'][:4] == ['am','instrument','-w','-r'],
           'COMPOSITE_ANDROID_RECEIPT_BINDING')
    for role in ('app', 'test'):
        row = cfg[role]
        e.need(type(row) is dict and set(row) == {'artifact_id', 'member', 'package', 'signer_sha256'} and
               type(row['artifact_id']) is int and row['artifact_id'] > 0 and
               type(row['member']) is str and row['member'].endswith('.apk') and
               type(row['package']) is str and actions_android._PACKAGE.fullmatch(row['package']) and
               type(row['signer_sha256']) is str and q.HEX.fullmatch(row['signer_sha256']),
               'COMPOSITE_ANDROID_RECEIPT_ARTIFACT_BINDING')
    e.need(cfg['app']['package'] != cfg['test']['package'] and
           (cfg['app']['artifact_id'],cfg['app']['member']) != (cfg['test']['artifact_id'],cfg['test']['member']),
           'COMPOSITE_ANDROID_RECEIPT_ARTIFACT_BINDING')
    values = []
    for name in ('report','receipt','snapshot'):
        e.need(type(cfg[name]) is str and Path(cfg[name]).is_absolute() and
               not Path(cfg[name]).resolve().is_relative_to(root) and
               type(cfg[name+'_sha256']) is str and q.HEX.fullmatch(cfg[name+'_sha256']),
               'COMPOSITE_ANDROID_RECEIPT_BINDING')
        value = q.load(Path(cfg[name]), cfg[name+'_sha256'])
        e.need(type(value) is dict, 'COMPOSITE_ANDROID_RECEIPT_BINDING')
        values.append(value)
    return cfg, *values


def _matches(row, expected, reason):
    e.need(type(row) is dict and all(type(row.get(k)) is type(v) and row[k] == v for k,v in expected.items()), reason)


def _id(value):
    e.need(type(value) is str and q.HEX.fullmatch(value), 'COMPOSITE_ANDROID_RECEIPT_IDENTITY')
    return value


def verify(root, review, client):
    try:
        return _verify(root, review, client)
    except (KeyError, TypeError, AttributeError, IndexError) as exc:
        raise e.InputRefusal('COMPOSITE_ANDROID_RECEIPT_IDENTITY') from exc


def _verify(root, review, client):
    cfg, report, receipt, snapshot = inputs(root, review)
    reason = 'COMPOSITE_ANDROID_RECEIPT_IDENTITY'
    pair = snapshot.get('artifact_pair'); lease = snapshot.get('device_lease')
    e.need(type(pair) is dict and type(lease) is dict, reason)
    pair_id = _id(pair.get('pair_id')); lease_id = _id(lease.get('lease_id'))
    plan_id = _id(receipt.get('plan_id')); intent_id = _id(receipt.get('intent_id'))
    receipt_id = _id(receipt.get('receipt_id')); snapshot_id = _id(snapshot.get('snapshot_id'))
    e.need(receipt_id == inst._stable({k:v for k,v in receipt.items() if k not in ('receipt_id','schema_version')}), reason)
    _matches(receipt, {'schema_version':1,'status':'passed','failure_kind':'','artifact_pair_id':pair_id,
                       'device_lease_id':lease_id,'snapshot_id':snapshot_id}, reason)
    _matches(snapshot, {'schema_version':1,'action':'instrumentation','config_identity':plan_id,
                        'destination_id':receipt['destination_id']}, reason)
    _matches(pair, {'schema_version':1,'environment_id':snapshot['environment_id']}, reason)
    # Older snapshots deliberately leave source_identity blank. Authenticate
    # their APK hashes against the exact hosted source below instead of
    # retroactively stamping HEAD into a historical producer receipt.
    e.need(all(row.get('source_identity') in ('',review['source']) for row in (pair,snapshot)),
           'COMPOSITE_ANDROID_RECEIPT_SOURCE_CHANGED')
    serial = lease.get('serial')
    e.need(type(serial) is str and bool(serial), reason)
    _matches(lease['device'], {'serial':serial,'state':'device','emulator':cfg['scope']=='emulator',
                              'physical':cfg['scope']=='device'}, 'COMPOSITE_ANDROID_RECEIPT_SCOPE_CHANGED')
    attachment = receipt.get('snapshot_attachment_id')
    e.need(type(attachment) is str and bool(attachment), reason)
    _matches(report, {'execution_snapshot_attachment_id':attachment,'framework':'android-instrumentation','status':'passed','failure_kind':'','returncode':0,
                      'receipt_id':receipt_id,'execution_snapshot_id':snapshot_id,'artifact_pair_id':pair_id,
                      'device_lease_id':lease_id,'plan_id':plan_id,'intent_id':intent_id,'device_serial':serial,
                      'target_package':cfg['app']['package'],'test_package':cfg['test']['package'],
                      'runner':cfg['argv'][-1]}, reason)
    execution = receipt.get('execution_result')
    _matches(execution, {'operation':'shell','status':'passed','returncode':0,'serial':serial,'ok':True}, reason)
    _matches(execution['metadata'], {'argv':cfg['argv']}, 'COMPOSITE_ANDROID_RECEIPT_COMMAND_CHANGED')
    # Private extras cannot be equated with the public command's reviewed scope.
    e.need(not execution['metadata'].get('private_bindings'), 'COMPOSITE_ANDROID_RECEIPT_PRIVATE_SELECTION')
    expected_runner = cfg['argv'][-1]
    e.need(expected_runner.startswith(cfg['test']['package']+'/'), reason)
    computed_plan = inst._stable({'intent_id':intent_id,'environment_id':snapshot['environment_id'],
        'artifact_pair_id':pair_id,'device_lease_id':lease_id,'destination_id':receipt['destination_id'],
        'runner':expected_runner,'target_package':cfg['app']['package'],'test_package':cfg['test']['package'],
        'command':cfg['argv']})
    e.need(computed_plan == plan_id, reason)
    counts, failures, kind, _ = inst._execution_classification(execution['stdout']+'\n'+execution['stderr'], execution['returncode'])
    e.need(not failures and not kind and counts['executed'] == counts['passed'] == counts['total'] == cfg['expected_count'] and
           counts['failed'] == counts['skipped'] == 0, 'COMPOSITE_ANDROID_RECEIPT_INCOMPLETE')
    _matches(report, counts, 'COMPOSITE_ANDROID_RECEIPT_INCOMPLETE')
    installs = receipt.get('install_results')
    e.need(type(installs) is list and len(installs) == 2, reason)
    members = {}
    for i, role in enumerate(('app','test')):
        member = pair.get(role)
        e.need(type(member) is dict and type(member.get('size')) is int and member['size'] > 0 and
               type(member.get('path')) is str and Path(member['path']).is_absolute(), reason)
        _matches(member, {'role':role,'artifact_type':'apk'}, reason)
        _matches(report, {role+'_apk':member['path']}, reason)
        _matches(installs[i], {'operation':'install','status':'passed','returncode':0,'serial':serial,'ok':True}, reason)
        _matches(installs[i]['metadata'], {'apk':member['path']}, reason)
        e.need(q.file_hash(Path(member['path']))[:2] == (member['sha256'],member['size']),
               'COMPOSITE_ANDROID_RECEIPT_APK_CHANGED')
        semantic = _stable({k:member[k] for k in ('role','artifact_type','sha256','size','producer_task')})
        e.need(member['semantic_identity'] == semantic, reason)
        members[role] = semantic
    e.need(pair_id == _stable({**{k:pair[k] for k in ('module','variant_identity','environment_id','source_identity','config_identity','gradle_plan_digest','signing_ref')}, **members}), reason)
    semantic_snapshot = {'target':snapshot['target'],'action':snapshot['action'],'environment_id':snapshot['environment_id'],
        'components':snapshot['environment_components'],'gradle_receipts':snapshot['gradle_receipt_ids'],
        'gradle_plans':snapshot['gradle_plan_digests'],'artifact_pair':pair_id,'device_lease':lease_id,
        **{k:snapshot[k] for k in ('destination_id','source_identity','config_identity','signing_ref')}}
    e.need(snapshot_id == _stable(semantic_snapshot), reason)
    freshness = _stable({'attempt':lease['attempt_id'],'serial':serial,'transport_id':lease['transport_serial'],
                         'boot_completed':lease['boot_completed'],'api':lease['api_level'],'abi':lease['abi'],
                         'connection_type':lease['connection_type']})
    e.need(lease['freshness_id'] == freshness and lease_id == _stable({'attempt':lease['attempt_id'],
        'requirements_id':lease['requirements_id'],'transport_id':lease['transport_id'],'serial':serial,
        'transport_serial':lease['transport_serial'],'freshness':freshness}), reason)
    artifacts = {}
    for role in ('app','test'):
        row = cfg[role]
        result = actions_android.android_collect(client, review['repository'], root,
            run_id=cfg['run_id'], artifact_id=row['artifact_id'], fmt='apk', variant='debug',
            expected_package=row['package'], expected_cert=row['signer_sha256'], member=row['member'],
            download=False, materialize=False, workflow=cfg['workflow'], expected_source_sha=review['source'],
            expected_run_attempt=cfg['attempt'], apk_role='application' if role=='app' else 'instrumentation',
            expected_target_package=cfg['app']['package'] if role=='test' else '')
        _matches(result, {'repository':review['repository'],'run_id':cfg['run_id'],'artifact_id':row['artifact_id'],
                          'remote_head_sha':review['source'],'remote_attempt':cfg['attempt'],'workflow':cfg['workflow'],
                          'archive_verified':True}, 'COMPOSITE_ANDROID_RECEIPT_SOURCE_CHANGED')
        # A rerun cannot silently inherit an earlier attempt's APK if the
        # provider omits the artifact attempt field. Existing embedded build
        # receipts are the only fallback supported here.
        metadata = client.get_artifact(review['repository'], row['artifact_id'])
        parent = metadata.get('workflow_run', {})
        e.need(type(parent) is dict and parent.get('id') == cfg['run_id'] and
               parent.get('head_sha') == review['source'] and metadata.get('id') == row['artifact_id'] and metadata.get('expired') is False and
               (parent.get('run_attempt') is None or (type(parent['run_attempt']) is int and parent['run_attempt'] == cfg['attempt'])),
               'COMPOSITE_ANDROID_RECEIPT_SOURCE_CHANGED')
        if parent.get('run_attempt') != cfg['attempt'] and cfg['attempt'] != 1:
            e.need(parent.get('run_attempt') is None, 'COMPOSITE_ANDROID_RECEIPT_SOURCE_CHANGED')
            archive = actions_artifacts.verify_download(client,review['repository'],cfg['run_id'],row['artifact_id'],root)
            embedded = archive.get('embedded_build_receipt',{})
            _matches(embedded, {'receipt_integrity_verified':True,'apk_member':row['member'],
                                'apk_sha256':pair[role]['sha256']}, 'COMPOSITE_ANDROID_RECEIPT_ATTEMPT_UNBOUND')
        details = result['android']
        _matches(details, {'member':row['member'],'sha256':pair[role]['sha256'],'size':pair[role]['size'],
                           'package':row['package'],'signer_sha256':row['signer_sha256'],
                           'signature_verified':True,'manifest_verified':True}, 'COMPOSITE_ANDROID_RECEIPT_APK_CHANGED')
        if role == 'test':
            _matches(details, {'instrumentation_target_package':cfg['app']['package'],
                               'instrumentation_runner':expected_runner.split('/',1)[1]}, reason)
        artifacts[role] = {'artifact_id':row['artifact_id'],'sha256':details['sha256']}
    # Reobserve the retained pair after provider and signature checks.
    for role in ('app','test'):
        e.need(q.file_hash(Path(pair[role]['path']))[:2] == (pair[role]['sha256'],pair[role]['size']),
               'COMPOSITE_ANDROID_RECEIPT_APK_CHANGED')
    e.need(inputs(root,review) == (cfg,report,receipt,snapshot), reason)
    return {'scope':cfg['scope'],'gate':GATE,'source_sha':review['source'],'source_tree':review['source_tree'],
            'run_id':cfg['run_id'],'attempt':cfg['attempt'],'artifacts':artifacts,'receipt_id':receipt_id,
            'snapshot_id':snapshot_id,'test_count':cfg['expected_count'],'recorded_execution_only':True,
            'fresh_device_execution':False,'release_qualified':False}
