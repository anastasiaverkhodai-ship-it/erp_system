"""Synthetic annual disclosure boundaries independent of database state."""
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as Record

import pytest

from app.services.payroll_psp_recovery_external import require_annual_remainder
from app.services.payroll_psp_recovery_plan import RecoveryError

YEAR_END = date(2026, 12, 31)
JAN = date(2027, 1, 21)


def base(ordinary=True):
    amount = D('192.50')
    penalty = D(0) if ordinary else D('290')
    return (
        Record(assessed_on=YEAR_END, kind='pcu_169_4_4' if ordinary else 'pcu_169_2_4'),
        Record(termination_contract_id=5 if ordinary else None, tax_year=2026, statement_received_on=JAN,
               principal=amount, penalty=penalty),
        Record(issued_on=JAN, received_on=JAN),
        Record(principal_outstanding=amount, penalty_outstanding=penalty, annual_transfer_principal=D(0),
               annual_transfer_penalty=D(0), fully_repaid_on=None),
    )


@pytest.mark.parametrize('ordinary', [True, False])
def test_actual_unpaid_total_has_no_payment_effect(ordinary):
    values = base(ordinary)
    prior = dict(vars(values[-1]))
    require_annual_remainder(*values)
    assert vars(values[-1]) == prior


@pytest.mark.parametrize('ordinary,index,field,bad', [
    (True, 1, 'termination_contract_id', None),
    (False, 1, 'termination_contract_id', 1),
    (True, 1, 'principal', D('192.49')),
    (True, 1, 'principal', D('192.51')),
    (False, 1, 'penalty', D('289.99')),
    (False, 3, 'annual_transfer_penalty', D('0.01')),
    (True, 3, 'annual_transfer_principal', D('0.01')),
    (True, 1, 'statement_received_on', YEAR_END),
    (False, 2, 'issued_on', YEAR_END),
    (True, 2, 'received_on', date(2027, 1, 20)),
    (False, 0, 'assessed_on', date(2025, 12, 31)),
    (True, 0, 'assessed_on', date(2027, 1, 22)),
])
def test_annual_rejects_mismatched_year_branch_amount_and_chronology(ordinary, index, field, bad):
    values = base(ordinary)
    setattr(values[index], field, bad)
    with pytest.raises(RecoveryError):
        require_annual_remainder(*values)
