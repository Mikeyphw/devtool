"""Additive reader authority; exact published assets are separately opt-in.

Synthetic receipts exercise rejection logic only; they do not qualify a reader.
"""
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
import zipfile

import pytest

from devtool import launcher_v4_carrier_author as a, launcher_v4_package as p
from devtool import launcher_v4_author as author
from devtool.launcher_v4_install import build
from tests.test_reviewed_carrier_successor import successor, pin, write  # noqa: F401
from tests.test_launcher_v4_declarative import reference, runtime, git  # noqa: F401
from tests.test_native_merge_delivery import merge  # noqa: F401
from tests.test_nls02_native_deletion import candidate


@pytest.fixture
def lineage(successor, monkeypatch):
    root, _, doc, path, _, _ = successor
    monkeypatch.setattr(a, 'verify_build', lambda _: {'version': '4.5.0'})
    monkeypatch.setattr(p, 'zip_members', lambda _: dict.fromkeys((
        'devtool/execution_identity.py', 'devtool/native_refusal.py',
        'devtool/notification_broker.py', 'devtool/android_live_hud.py')))

    def reader(doc, name):
        shared = root / (name + '.pyz'); shared.write_bytes(name.encode())
        profile = dict(schema='agent.ordenator.eor-carrier.v1', shared_file=pin(shared),
                       runtime_commit='a'*40, runtime_tree='b'*40)
        review = dict(schema='agent.ordenator.eor-carrier-qualification.v1', status='PASS',
                      previous_baseline=doc['successor_compatibility']['previous_baseline'],
                      assets={k: {n: doc[k][n] for n in ('sha256', 'size')} for k in ('builder', 'foundation', 'runner')},
                      shared=a._pin(shared.read_bytes()), runtime_commit=profile['runtime_commit'],
                      runtime_tree=profile['runtime_tree'], qualification_archive=doc['runner_qualification'],
                      historical_profiles_unchanged=True, outer_protocol_unchanged=True,
                      routes=['standard', 'deletion', 'reviewed-merge'])
        profile['qualification'] = write(root / (name + '.json'), review)
        return profile

    def advance(doc, path, version):
        new = dict(doc); prev = write(path, doc)
        new['runner_version'] = version
        review = json.loads((root / doc['qualification']['file']).read_bytes())
        review.update(previous_baseline=prev, runner_version=version)
        new['qualification'] = write(root / (version + '-review.json'), review)
        new['successor_compatibility'] = dict(doc['successor_compatibility'], previous_baseline=prev,
                                              qualification=new['qualification'])
        return new

    doc['eor_compatibility'] = reader(doc, 'reader1')
    second = advance(doc, path, '4.1.7')
    second['eor_reader_successors'] = [reader(second, 'reader2')]
    third = advance(second, root / 'second.json', '4.1.8')
    third['eor_reader_successors'] = second['eor_reader_successors'] + [reader(third, 'reader3')]
    return root, third, root / 'third.json', reader


def test_recursive_append_only_reader_roster(lineage):
    root, doc, path, _ = lineage
    auth = a.authority(path, write(path, doc)['sha256'], root)
    assert auth.eor_readers() == tuple((p.sha(n.encode()), len(n)) for n in ('reader1', 'reader2', 'reader3'))
    assert all(auth.admits_eor(n.encode()) for n in ('reader1', 'reader2', 'reader3'))
    assert not auth.admits_eor(b'unreviewed')
    with pytest.raises(ValueError, match='size differs'):
        replace(auth, eor_reader_successors=((p.sha(b'reader2'), 1),)).admits_eor(b'reader2')


@pytest.mark.parametrize('fault', ['drop', 'remove', 'reorder', 'replace', 'malformed', 'duplicate',
                                   'original-duplicate', 'receipt', 'runtime', 'archive', 'historical', 'size'])
def test_successor_refusals(lineage, fault):
    root, doc, path, _ = lineage
    rows = doc['eor_reader_successors']
    if fault == 'drop': doc.pop('eor_reader_successors')
    elif fault == 'remove': doc['eor_reader_successors'] = []
    elif fault == 'reorder': doc['eor_reader_successors'] = rows[::-1]
    elif fault == 'replace': rows[0] = dict(rows[0], runtime_tree='c'*40)
    elif fault == 'malformed': doc['eor_reader_successors'] = 'not a list'
    elif fault == 'duplicate': rows[1] = rows[0]
    elif fault == 'original-duplicate': rows[1] = doc['eor_compatibility']
    elif fault == 'receipt': (root / rows[1]['qualification']['file']).write_bytes(b'changed')
    elif fault == 'runtime': rows[1]['runtime_commit'] = 'c'*40
    elif fault == 'archive': (root / doc['runner_qualification']['file']).write_bytes(b'changed')
    elif fault == 'historical': doc['eor_compatibility'] = dict(doc['eor_compatibility'], runtime_tree='c'*40)
    elif fault == 'size': rows[1]['shared_file']['size'] += 1
    with pytest.raises(ValueError):
        a.authority(path, write(path, doc)['sha256'], root)


@pytest.fixture(scope='module')
def exact():
    directory = os.environ.get('DEVTOOL_QRE_HF02_AUTHORITY')
    if directory is None:
        pytest.skip('explicit committed v1.138 authority and producer worktrees required')
    root = Path(directory)
    auth = a.authority(root / 'showcase-v4-baseline_cg.json',
                       '3cd2f44936518d2432f7fabcc5bace2e1221461e30ddca241ca3f258352880d3', root)
    old = a.authority(root / 'V1137_showcase-v4-baseline_cg.json',
                      'c4baf9716c12dc1b9424cdeac5e197ae830b03f17fbff61bb1b1be74f1151456', root)
    assert auth.eor_readers()[:1] == old.eor_readers()
    assert len(auth.eor_readers()) == 2
    return root, auth, old


@pytest.mark.parametrize('reader', ['historical', 'successor'])
@pytest.mark.parametrize('route', ['standard', 'deletion', 'reviewed-merge'])
def test_exact_committed_carrier_routes(exact, reader, route, reference, merge, tmp_path):
    root, auth, old = exact
    rt = Path(os.environ['DEVTOOL_QRE_HF02_' + reader.upper() + '_RUNTIME'])
    selected = build(rt)
    name = 'showcase-v410-eor-' + ('reader2-' if reader == 'successor' else '') + 'shared.pyz'
    assert selected == (root / name).read_bytes()
    if route == 'standard':
        repo, config = reference
        config.update(runtime_commit=git(rt,'rev-parse','HEAD'), runtime_tree=git(rt,'rev-parse','HEAD^{tree}'))
        data = author.author(repo, rt, config)
    elif route == 'deletion':
        case = tmp_path/'deletion'; case.mkdir()
        repo, config, _, _ = candidate(case, rt)
        data = author.author(repo, rt, config)
    else:
        repo, binding = merge
        bundle = tmp_path/'source.bundle'
        git(repo,'bundle','create',str(bundle),'refs/heads/'+binding['branch'],'^'+binding['base_commit'])
        config = dict(schema='devtool.launcher-merge-author.v1', project='Private review', entry='one', milestone='M1',
                      roadmap=dict(id='fixture',revision='1',milestones=[dict(id='M1',title='Fixture')]),
                      runtime_commit=git(rt,'rev-parse','HEAD'),runtime_tree=git(rt,'rev-parse','HEAD^{tree}'),
                      pr_title='Fixture',pr_body='Fixture')
        data = author.author_reviewed_merge(repo,rt,config,binding,bundle,p.sha(bundle.read_bytes()))
    scratch = tmp_path/'scratch'; scratch.mkdir(mode=0o700)
    inner = a.build_inner(data, selected, auth, rt, scratch)
    outer = a.build_outer(inner, p.sha(inner), auth, rt, scratch)
    artifact = tmp_path/'delivery.pyz'; artifact.write_bytes(outer)
    report = a.review_consumer(outer,p.sha(outer),auth,rt,repo,git(repo,'rev-parse','HEAD'),scratch)
    assert report['structural_only'] and not report['qualified'] and not report['mutation_performed']
    command = a.guarded_invocation(artifact,p.sha(outer),auth,action='run',approve_remote=True,ci24=True,
                                   merge_after_ci=True,approve_merge=True,expected_plan='a'*64,acknowledge_base_race=True)
    assert '--no-approve-apply' in command and '--approve-merge' in command
    # Execute only the read-only inspect path of the actual carrier.
    result = subprocess.run([sys.executable,'-I','-B',str(artifact),'inspect','--artifact-sha256',p.sha(outer),'--json'],
                            capture_output=True,text=True,timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['manifest']['binding']['eor_profile']=='eor-v1'
    with zipfile.ZipFile(artifact) as z:
        members = a._member_bytes(z.read('payload/native.pyz'),a.INNER_ROSTER)
    pkg, manifest = a._package(data,selected,auth,rt)
    members['__main__.py'] += b'\n# tampered'
    binding = p.strict_json(members['binding.json']); binding['members']['__main__.py']=a._pin(members['__main__.py'])
    members['binding.json']=p.canonical(binding)
    with pytest.raises(ValueError,match='bootstrap differs'):
        a._inner(p.archive_bytes(members),data,selected,auth,pkg,manifest)
    if reader == 'successor':
        with pytest.raises(ValueError): a._package(data,selected,old,rt)
        wrong_runtime = Path(os.environ['DEVTOOL_QRE_HF02_HISTORICAL_RUNTIME'])
        with pytest.raises(ValueError): a._package(data,selected,auth,wrong_runtime)
