"""Unchanged amounts belong to both totals only with explicit membership."""
from copy import deepcopy
import pytest
from test_payroll_regulatory_correction_delta import evidence, run
from app.services.payroll_regulatory_financial_reconciliation import FinancialReconciliationError


def mixed():
    chain,lines,sources=evidence()
    chain.update(calculation_count=3,active_calculation_ids=[12,21],unchanged_calculation_ids=[21],
        immediate_predecessors=[dict(original_calculation_id=11,replacement_calculation_id=12)])
    lines.append(dict(lines[0],id=103,payroll_calculation_id=21,base_amount='500.00',amount='90.00'))
    sources.append(dict(sources[0],id=203,statutory_line_id=103,payroll_calculation_line_id=303,
        payroll_calculation_id=21,source_amount='500.00'))
    return chain,lines,sources


def test_unchanged_amounts_cancel_without_fake_predecessor():
    result=run(mixed())
    assert result['status']=='CORRECTION_COMPONENT_DELTA_RECONCILED'
    row=result['components'][0]
    assert [row[k] for k in ('original_base','replacement_base','base_delta')]==['1500.00','1700.00','200.00']
    assert [row[k] for k in ('original_tax','replacement_tax','tax_delta')]==['270.00','306.00','36.00']
    assert row['original_sources']=='1500.00' and row['replacement_sources']=='1700.00'
    assert result['baseline_calculation_ids']==[11,21]


@pytest.mark.parametrize('membership',[[],[12,21],[21,21],[99],[True]])
def test_unverified_unchanged_membership_rejected(membership):
    data=mixed();data[0]['unchanged_calculation_ids']=membership
    with pytest.raises(FinancialReconciliationError):run(data)


def test_unchanged_missing_source_blocks():
    data=mixed();data[2].pop()
    result=run(data)
    assert result['status']=='NOT_VERIFIED' and result['missing_source_line_ids']==[103]
