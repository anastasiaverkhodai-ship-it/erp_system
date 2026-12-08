"""Pure contract checks; importing models does not open a database connection."""
from datetime import date
from types import SimpleNamespace as Row
import unittest
from pydantic import ValidationError

from app.services.payroll_tax_policy_correction_source import source_hash, TaxPolicyCorrectionError
from app.schemas.payroll_tax_policy_correction import TaxPolicyCorrectionCreate
from app.schemas.payroll_psp_recalculation import PSPRecalculationCreate, PSPRecalculationBasis
from app.services.payroll_psp_recalculation_service import (
    expected_income_months, require_calendar_membership, allows_final_month_before_end,
    validate_member_payload,
)


def command(kind='claim_revision', ids=(10,), through='2026-09-01', **extra):
    trigger = dict(kind=kind, tax_year=2026, through_month=through, payroll_period_ids=list(ids))
    if kind in {'claim_revision', 'employer_change'}:
        trigger['claim_id'] = 7
    if kind == 'termination':
        trigger['employment_contract_id'] = 2
    trigger.update(extra)
    return PSPRecalculationCreate(employee_id=3, request_key='SYNTHETIC-BATCH',
        reason='SYNTHETIC reviewed recalculation', correction_date='2026-09-30', trigger=trigger)


def ordinary_body():
    return dict(calculation_id=20, request_key='SYNTHETIC-OLD',
        reason='SYNTHETIC existing historical correction', correction_date='2026-09-30',
        evidence_reference='SYNTHETIC existing reference', evidence_date='2026-09-05',
        changes=dict(profiles=[dict(employment_contract_id=2, category='standard',
            effective_from='2026-09-01', effective_to='2026-09-30')], rules=[]))


def recalculation_body():
    cmd = command()
    source = dict(employee_id=3, payroll_period_id=10, calculation_ids=[20, 21],
                  psp_claim_context=dict(anchor_id=7))
    basis = PSPRecalculationBasis(command=cmd, trigger_date='2026-09-05', members=[
        dict(payroll_period_id=10, calculation_ids=[20, 21], source_sha256=source_hash(source))])
    body = dict(calculation_id=20, request_key='SYNTHETIC-BATCH:psp:10', reason=cmd.reason,
        correction_date=cmd.correction_date, evidence_reference='PCU169:claim_revision:SYNTHETIC-BATCH',
        evidence_date=basis.trigger_date, changes=dict(profiles=[], rules=[]), recalculation_basis=basis)
    return body, source


# Frozen from the pre-recalculation native model; do not regenerate after port.
LEGACY_PAYLOAD_JSON = '{"calculation_id":20,"request_key":"SYNTHETIC-OLD","reason":"SYNTHETIC existing historical correction","correction_date":"2026-09-30","evidence_reference":"SYNTHETIC existing reference","evidence_date":"2026-09-05","changes":{"profiles":[{"effective_from":"2026-09-01","effective_to":"2026-09-30","tax_evidence_id":null,"employment_contract_id":2,"category":"standard","benefit_code":null,"exemption_code":null,"benefit_amount_override":null,"benefit_income_limit_override":null,"supersedes_id":null}],"rules":[]}}'
LEGACY_PAYLOAD_SHA256 = 'e21ecc374b87c2d1516c3541c3f871920c574734035d4e2923ab6adac845f119'

class RecalculationTests(unittest.TestCase):
    def test_old_payload_remains_byte_exact_including_existing_defaults(self):
        new = TaxPolicyCorrectionCreate.model_validate(ordinary_body())
        self.assertEqual(new.model_dump_json(), LEGACY_PAYLOAD_JSON)
        self.assertEqual(source_hash(new.model_dump(mode='json')), LEGACY_PAYLOAD_SHA256)
        self.assertNotIn('recalculation_basis', new.model_dump(mode='json'))

    def test_empty_policy_change_without_native_basis_still_fails(self):
        body = ordinary_body()
        body['changes'] = dict(profiles=[], rules=[])
        with self.assertRaises(ValidationError):
            TaxPolicyCorrectionCreate.model_validate(body)

    def test_empty_changes_with_exact_native_batch_is_supported(self):
        body, source = recalculation_body()
        data = TaxPolicyCorrectionCreate.model_validate(body)
        validate_member_payload(data, source)
        self.assertEqual(data.changes.profiles, [])
        self.assertIn('recalculation_basis', data.model_dump(mode='json'))

    def test_recalculation_cannot_hide_a_policy_change(self):
        body, _ = recalculation_body()
        body['changes'] = ordinary_body()['changes']
        with self.assertRaises(ValidationError):
            TaxPolicyCorrectionCreate.model_validate(body)

    def test_member_cannot_omit_a_current_peer(self):
        body, source = recalculation_body()
        data = TaxPolicyCorrectionCreate.model_validate(body)
        source['calculation_ids'] = [20]
        with self.assertRaises(TaxPolicyCorrectionError):
            validate_member_payload(data, source)

    def test_member_cannot_borrow_other_employee_or_payload_key(self):
        for field, value in [('employee_id', 4), ('payroll_period_id', 11)]:
            body, source = recalculation_body()
            source[field] = value
            with self.assertRaises(TaxPolicyCorrectionError):
                validate_member_payload(TaxPolicyCorrectionCreate.model_validate(body), source)
        body, source = recalculation_body()
        body['request_key'] = 'SYNTHETIC-BATCH:psp:11'
        with self.assertRaises(TaxPolicyCorrectionError):
            validate_member_payload(TaxPolicyCorrectionCreate.model_validate(body), source)

    def test_months_follow_actual_employment_not_assumed_full_year(self):
        contracts = [Row(id=2, status='ended', start_date=date(2026, 3, 5), end_date=date(2026, 4, 20)),
                     Row(id=3, status='active', start_date=date(2026, 7, 1), end_date=None)]
        self.assertEqual(expected_income_months(contracts, tax_year=2026, through_month=date(2026, 9, 1)),
                         [date(2026, m, 1) for m in (3, 4, 7, 8, 9)])

    def test_calendar_membership_includes_zero_income_employed_months(self):
        contracts = [Row(id=2, status='active', start_date=date(2026, 8, 15), end_date=None)]
        periods = [Row(id=10, start_date=date(2026, 9, 1), end_date=date(2026, 9, 30))]
        with self.assertRaises(TaxPolicyCorrectionError):
            require_calendar_membership(contracts, periods, command())
        periods.append(Row(id=9, start_date=date(2026, 8, 1), end_date=date(2026, 8, 31)))
        require_calendar_membership(contracts, periods, command(ids=(9, 10)))

    def test_partial_or_duplicate_calendar_period_is_rejected(self):
        contracts = [Row(id=2, status='active', start_date=date(2026, 9, 1), end_date=None)]
        with self.assertRaises(TaxPolicyCorrectionError):
            require_calendar_membership(contracts,
                [Row(id=10, start_date=date(2026, 9, 1), end_date=date(2026, 9, 29))], command())
        with self.assertRaises(TaxPolicyCorrectionError):
            require_calendar_membership(contracts,
                [Row(id=i, start_date=date(2026, 9, 1), end_date=date(2026, 9, 30)) for i in (9,10)], command(ids=(9,10)))

    def test_annual_requires_december_and_triggers_require_exact_native_refs(self):
        with self.assertRaises(ValidationError):
            command(kind='annual')
        with self.assertRaises(ValidationError):
            command(claim_id=None)
        with self.assertRaises(ValidationError):
            command(kind='termination', employment_contract_id=None)

    def test_only_documented_complete_termination_can_use_actual_midmonth_date(self):
        cmd = command(kind='termination')
        basis = Row(command=cmd, trigger_date=date(2026, 9, 15))
        data = Row(recalculation_basis=basis, correction_date=date(2026, 9, 15))
        period = Row(start_date=date(2026, 9, 1), end_date=date(2026, 9, 30))
        contracts = [Row(id=2, status='ended', start_date=date(2026, 9, 1), end_date=date(2026, 9, 15))]
        self.assertTrue(allows_final_month_before_end(data, period, contracts))
        self.assertFalse(allows_final_month_before_end(Row(recalculation_basis=None), period, contracts))
        data.correction_date = date(2026, 9, 14)
        self.assertFalse(allows_final_month_before_end(data, period, contracts))

    def test_continuing_internal_contract_is_explicitly_outside_bounded_final_settlement(self):
        data = Row(recalculation_basis=Row(command=command(kind='termination'), trigger_date=date(2026, 9, 15)),
                   correction_date=date(2026, 9, 15))
        contracts = [Row(id=2, status='ended', start_date=date(2026, 9, 1), end_date=date(2026, 9, 15)),
                     Row(id=3, status='active', start_date=date(2026, 9, 1), end_date=None)]
        self.assertFalse(allows_final_month_before_end(data,
            Row(start_date=date(2026, 9, 1), end_date=date(2026, 9, 30)), contracts))


if __name__ == '__main__':
    unittest.main()
