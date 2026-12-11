"""Explicit historical source retention for cumulative evolved regressions."""
import copy

import pytest

from devtool import milestone_ledger as m
from tests.test_eor14_milestone_ledger import repo, row, write  # noqa: F401


@pytest.mark.parametrize('fault',[None,'missing-archive','tampered-archive','missing-successor','wrong-successor','latest-drift','archive-not-committed'])
def test_cumulative_fixture_evolution_preserves_exact_history(repo,fault):
    first=row(repo)
    original=(repo/'tests/test_a.py').read_bytes()
    pin=m.digest(original)
    archive=m.HISTORICAL_REGRESSION_PREFIX+pin+'.source.txt'
    archived=repo/archive
    archived.parent.mkdir()
    archived.write_bytes(original)
    (repo/'tests/test_a.py').write_text('def test_a(): assert 2 == 2\n')
    second=row(repo,'EOR15',None)
    second['regression'].append({'path':archive,'sha256':pin,'scope':'Exact historical source, not a current qualification result'})
    if fault=='missing-archive':archived.unlink()
    elif fault=='tampered-archive':archived.write_bytes(b'wrong')
    elif fault=='missing-successor':second['regression'].pop(0)
    elif fault=='wrong-successor':second['regression'][0]['sha256']='0'*64
    elif fault=='latest-drift':(repo/'tests/test_a.py').write_bytes(b'changed again')
    write(repo,[first,second])
    paths=[m.LEDGER,'tests/test_a.py']+([] if fault=='archive-not-committed' else [archive])
    if fault is None:
        result=m.check(repo,commit_paths=paths)
        assert result['new_milestones']==['EOR14','EOR15'] and not result['acceptance_verified']
        # Even with exact history present, changing the immutable ledger row
        # does not satisfy its historical source pin.
        forged=copy.deepcopy(first);forged['regression'][0]['sha256']='0'*64
        write(repo,[forged,second])
        with pytest.raises(m.LedgerError):m.check(repo,commit_paths=paths)
    else:
        with pytest.raises((m.LedgerError,OSError)):m.check(repo,commit_paths=paths)
