"""Explicit synthetic input-to-cell checks for the two historical levy rows."""
from copy import deepcopy

import pytest

from app.services.payroll_regulatory_4df_activities import project_activities, verify_activity_projection
from app.services.payroll_regulatory_form_fields import FormFieldError
from app.services.payroll_tax_policy_correction_source import source_hash
from test_payroll_regulatory_4df_activities import REF, OLD, RECEIPT, facts, evidence, digest


def reseal(projection):
    projection["projection_sha256"] = source_hash(
        {k: v for k, v in projection.items() if k != "projection_sha256"})


def test_historical_quarter_cannot_borrow_a_modern_ledger_or_relabel_cells():
    args = dict(current=evidence(facts(legacy=True)), employer="98765432", period="2020-06",
                reference=REF, quarter=2, previous=evidence(facts(legacy=True, reference=OLD, amount="39.00")),
                report_type="correction", previous_reference=OLD, receipt=RECEIPT,
                receipt_sha256=digest(RECEIPT))
    projection = project_activities(**args)
    expected = {}
    for pair, gross in (("R0207", "40.00"), ("R0208", "39.00")):
        expected.update({pair + "G03A": gross, pair + "G03": gross, pair + "G04A": "7.20",
                         pair + "G04": "7.20", pair + "G5A": "2.00", pair + "G5": "2.00"})
    assert len(expected) == 12 and projection["section_ii"] == expected
    assert verify_activity_projection(projection, **args)
    for tag in expected:
        forged = deepcopy(projection)
        forged["section_ii"][tag] = "0.01"
        reseal(forged)
        with pytest.raises(FormFieldError, match="documented sources"):
            verify_activity_projection(forged, **args)
    with pytest.raises(FormFieldError):
        verify_activity_projection(projection, **dict(args, current=evidence(facts())))
