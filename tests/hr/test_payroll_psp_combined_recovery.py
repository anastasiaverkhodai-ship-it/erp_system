"""Boundary checks for reuse of past PSP settlements. No database or policy defaults."""
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.payroll_psp_recovery_plan import RecoveryError
from app.services.payroll_psp_recovery_service import require_separate_deduction_payment
from app.services.payroll_tax_policy_correction_source import source_hash

pytestmark = pytest.mark.asyncio

ORIGINAL = date(2026, 9, 30)
AS_OF = date(2026, 11, 30)
LATER = date(2026, 12, 1)


def _event(**values):
    snapshot = {'purpose': 'synthetic'}
    row = dict(id=1, kind='withholding', occurred_on=ORIGINAL, reverses_id=None,
               disbursement_id=12, journal_entry_id=23, source_snapshot=snapshot,
               source_sha256=source_hash(snapshot))
    return SimpleNamespace(**{**row, **values})


def _journal(status='posted', entry_date=ORIGINAL, journal_id=23):
    return SimpleNamespace(status=status, entry_date=entry_date, id=journal_id)


def _payment(reversed_on=None):
    return SimpleNamespace(confirmed_at=datetime(2026, 9, 30, 11), reversed_on=reversed_on)


def _db(rows, *lookups):
    results = [SimpleNamespace(all=lambda: rows)]
    results.extend(SimpleNamespace(one_or_none=lambda row=item: row) for item in lookups)
    return SimpleNamespace(execute=AsyncMock(side_effect=results))


async def _check(db, *, payment=91):
    await require_separate_deduction_payment(
        db, company_id=21, employee_id=37, payment_date=AS_OF, disbursement_id=payment)


async def test_payment_already_used_by_psp_is_never_an_independent_source():
    db = _db([_event()])
    with pytest.raises(RecoveryError, match='same payment'):
        await _check(db, payment=12)
    assert db.execute.await_count == 1


@pytest.mark.parametrize('row, lookups, error', [
    (_event(source_snapshot={'purpose': 'changed'}), (), 'source hash'),
    (_event(disbursement_id=None), (None,), 'financial journal'),
    (_event(), (_journal('draft'),), 'financial journal'),
    (_event(), (_journal(entry_date=AS_OF),), 'financial journal'),
    (_event(), (_journal(), None), 'confirmed payroll'),
    (_event(), (_journal(), SimpleNamespace(confirmed_at=None)), 'confirmed payroll'),
    (_event(), (_journal(), _payment(AS_OF)), 'Payment reversal'),
    (_event(), (_journal('reversed'), _journal(entry_date=AS_OF, journal_id=24)), 'Financial reversal'),
    (_event(kind='annual_transfer'), (), 'Annual disclosure'),
])
async def test_missing_or_unpaired_financial_leg_blocks_independent_payment(row, lookups, error):
    with pytest.raises(RecoveryError, match=error):
        await _check(_db([row], *lookups))


async def test_future_reversal_does_not_change_earlier_cutoff():
    db = _db([_event()], _journal('reversed'), _journal(entry_date=LATER, journal_id=24),
             _payment(LATER))
    await _check(db)
    assert db.execute.await_count == 4


async def test_paired_reversal_preserves_history_but_never_reuses_original_payment():
    rows = [_event(), _event(kind='reversal', id=2, reverses_id=1, occurred_on=AS_OF,
                             journal_entry_id=24, disbursement_id=None)]
    db = _db(rows, _journal('reversed'), _payment(AS_OF), _journal(entry_date=AS_OF, journal_id=24))
    # Outstanding debt is separately checked by require_recovery_settlement.
    await _check(db)
    with pytest.raises(RecoveryError, match='same payment'):
        await _check(_db(rows), payment=12)


async def test_disclosure_has_no_cash_and_advance_id_does_not_collide_with_null_payment():
    rows = [_event(kind='annual_transfer', disbursement_id=None, journal_entry_id=None),
            _event(kind='reversal', id=2, reverses_id=1, occurred_on=AS_OF,
                   disbursement_id=None, journal_entry_id=None)]
    db = _db(rows)
    await _check(db, payment=None)
    assert db.execute.await_count == 1
