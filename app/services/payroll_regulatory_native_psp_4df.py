"""Read immutable native PSP facts for an internal 4DF candidate projection.

This never reruns today's entitlement resolver against a historical report.
Code meanings remain candidate mappings until the current Appendix 2 and
independent approval have been retained. No claim documents/bytes are returned.
"""
from collections import defaultdict
from datetime import date
from decimal import Decimal as D
from sqlalchemy import select
from app.models.employment_contract import EmploymentContract
from app.models.payroll import PayrollCalculation
from app.models.payroll_psp import PayrollPSPMonthlyDecision as Decision, PayrollCalculationPSPBinding as Binding
from app.models.payroll_statutory import PayrollStatutoryResult as Result, PayrollStatutoryResultLine as Line, PayrollDatedStatutorySeal as Seal
from app.services.payroll_regulatory_form_fields import FormFieldError
from app.services.payroll_tax_policy_correction_source import canonical, source_hash

CANDIDATE_CODES = {
    'base': '01', 'children_two_plus': '04',
    'single_parent_child': '02', 'disabled_child': '02', 'chornobyl_1_2': '02',
    'student_no_budget_stipend': '02', 'disability_i_ii': '02',
    'lifelong_human_rights_scholar': '02', 'combat_abroad': '02',
    'highest_awards': '03', 'wwii_or_disabled_combat_abroad': '03',
    'nazi_persecution_or_rehabilitated': '03', 'forced_removal': '03', 'leningrad_blockade': '03',
}


def _money(value):
    if isinstance(value, (bool, float)) or not isinstance(value, (str, int, D)):
        raise FormFieldError('Invalid native PSP monetary proof')
    try:
        out = D(value)
        if not out.is_finite() or out < 0 or out != out.quantize(D('.01')):
            raise ValueError
    except (ValueError, ArithmeticError):
        raise FormFieldError('Invalid native PSP monetary proof') from None
    return out


def candidate_relief_codes(decision):
    """Use the selected native category, never guess from a benefit amount."""
    entitlement = decision['entitlement']
    applied = _money(entitlement['applied'])
    if not applied:
        if entitlement['status'] != 'NOT_APPLIED':
            raise FormFieldError('Inconsistent native zero PSP decision')
        return []
    if decision['mode'] != 'AUTHORITATIVE_CLAIM' or entitlement['status'] != 'APPLIED':
        # A migration-witnessed historical monetary benefit is not a classified claim.
        raise FormFieldError('Native classified PSP claim required for 4DF code')
    selected = [item for item in entitlement['candidates'] if item['key'] == entitlement['selected_key']]
    if len(selected) != 1 or selected[0].get('applicable') is not True:
        raise FormFieldError('Native PSP selected category is not unique and applicable')
    categories = selected[0]['categories']
    if not categories or len(set(categories)) != len(categories) or any(c not in CANDIDATE_CODES for c in categories):
        raise FormFieldError('Unmapped native PSP category')
    if len(categories) > 1 and (entitlement['selected_key'] != 'children_combined'
            or set(categories) != {'children_two_plus', 'disabled_child'}):
        raise FormFieldError('Unsupported combined PSP categories')
    if applied > _money(selected[0]['entitlement']):
        raise FormFieldError('Applied PSP exceeds selected entitlement')
    return sorted({CANDIDATE_CODES[c] for c in categories})


def _allocation_totals(rows, *, persisted):
    result = defaultdict(lambda: [D(0), D(0), D(0)])
    for row in rows:
        key = (row['calculation_id'], row['source_rate_id'], row['source_tax_profile_id'], row['source_base_rule_id'])
        vals = ('gross_base_amount', 'base_amount' if persisted else 'taxable_base_after_psp', 'benefit_amount_applied')
        for index, field in enumerate(vals):
            result[key][index] += _money(row[field])
    return dict(result)


async def load_native_4df_psp_proof(db, *, company_id, employee_id, payroll_period_id,
                                    income_month, calculation_ids):
    """Read-only exact historical peer set, including sealed PIT reconciliation.

    Callers select either a current source set or the actual previously retained
    report source set. Mixing revisions or a partial month is rejected. This
    function does not assert that a prior report was filed/accepted.
    """
    if (type(calculation_ids) not in {list, tuple} or not calculation_ids
            or any(type(i) is not int or i <= 0 for i in calculation_ids)
            or len(set(calculation_ids)) != len(calculation_ids)):
        raise FormFieldError('Exact unique native PSP calculation set required')
    try:
        month = date.fromisoformat(income_month + '-01')
    except (TypeError, ValueError):
        raise FormFieldError('Canonical native PSP month required') from None
    if month.isoformat()[:7] != income_month or month < date(2026, 7, 1):
        raise FormFieldError('Native 4DF version requires July 2026 or later')
    ids = sorted(calculation_ids)
    bindings = list((await db.scalars(select(Binding).where(Binding.company_id == company_id,
        Binding.calculation_id.in_(ids)))).all())
    if sorted(row.calculation_id for row in bindings) != ids or len({row.decision_id for row in bindings}) != 1:
        raise FormFieldError('Complete single-decision native PSP binding required')
    native = await db.scalar(select(Decision).where(Decision.company_id == company_id,
        Decision.id == bindings[0].decision_id))
    if (native is None or native.employee_id != employee_id or native.payroll_period_id != payroll_period_id
            or native.income_month != month or native.source_scope_sha256 != source_hash(native.source_snapshot)
            or native.decision_sha256 != source_hash(native.decision)
            or native.source_snapshot.get('calculation_ids') != ids
            or native.source_snapshot.get('company_id') != company_id
            or native.source_snapshot.get('employee_id') != employee_id
            or native.source_snapshot.get('payroll_period_id') != payroll_period_id
            or native.source_snapshot.get('income_month') != month.isoformat()
            or native.decision.get('normative_manifest_sha256') != native.normative_manifest_sha256):
        raise FormFieldError('Native PSP source identity or fingerprint mismatch')
    calculations = list((await db.execute(select(PayrollCalculation, EmploymentContract)
        .join(EmploymentContract, (EmploymentContract.id == PayrollCalculation.employment_contract_id)
              & (EmploymentContract.company_id == PayrollCalculation.company_id))
        .where(PayrollCalculation.company_id == company_id, PayrollCalculation.id.in_(ids)))).all())
    if len(calculations) != len(ids) or any(calc.payroll_period_id != payroll_period_id
            or contract.employee_id != employee_id for calc, contract in calculations):
        raise FormFieldError('Native PSP calculation ownership mismatch')
    results = list((await db.scalars(select(Result).where(Result.company_id == company_id,
        Result.payroll_calculation_id.in_(ids)))).all())
    if sorted(row.payroll_calculation_id for row in results) != ids:
        raise FormFieldError('Complete retained statutory results required')
    result_ids = [row.id for row in results]
    seals = list((await db.scalars(select(Seal.payroll_statutory_result_id).where(
        Seal.company_id == company_id, Seal.payroll_statutory_result_id.in_(result_ids)))).all())
    if sorted(seals) != sorted(result_ids):
        raise FormFieldError('Sealed native statutory evidence required')
    result_map = {row.id: row for row in results}
    lines = list((await db.scalars(select(Line).where(Line.company_id == company_id,
        Line.payroll_statutory_result_id.in_(result_ids), Line.component == 'personal_income_tax')
        .order_by(Line.id))).all())
    if any(line.source_psp_decision_id != native.id for line in lines):
        raise FormFieldError('PIT line is not bound to retained PSP decision')
    persisted = [dict(calculation_id=result_map[line.payroll_statutory_result_id].payroll_calculation_id,
        source_rate_id=line.source_rate_id, source_tax_profile_id=line.source_tax_profile_id,
        source_base_rule_id=line.source_base_rule_id, gross_base_amount=line.gross_base_amount,
        base_amount=line.base_amount, benefit_amount_applied=line.benefit_amount_applied) for line in lines]
    allocations = native.decision['allocations']
    if (any(row['calculation_id'] not in ids or row['component'] != 'personal_income_tax' for row in allocations)
            or _allocation_totals(allocations, persisted=False) != _allocation_totals(persisted, persisted=True)
            or sum((_money(row['benefit_amount_applied']) for row in allocations), D(0))
                != _money(native.decision['entitlement']['applied'])):
        raise FormFieldError('Native PSP allocation does not reconcile with retained PIT lines')
    codes = candidate_relief_codes(native.decision)
    body = canonical(dict(schema='4df-native-psp-proof-v1', company_id=company_id, employee_id=employee_id,
        payroll_period_id=payroll_period_id, income_month=income_month, calculation_ids=ids,
        decision_id=native.id, decision_sha256=native.decision_sha256,
        source_scope_sha256=native.source_scope_sha256, normative_version=native.normative_version,
        normative_manifest_sha256=native.normative_manifest_sha256,
        selected_key=native.decision['entitlement']['selected_key'],
        benefit_applied=native.decision['entitlement']['applied'], candidate_codes=codes,
        statutory_result_ids=sorted(result_ids), pit_line_ids=[line.id for line in lines],
        gross_accrued=sum((row.gross_amount for row in results), D(0)),
        pit_accrued=sum((line.amount for line in lines), D(0)),
        mapping_status='PENDING_APPROVAL', official_generation='BLOCKED',
        unresolved_dependencies=['CURRENT_APPENDIX2_PSP_CODE_VERIFICATION', 'INDEPENDENT_4DF_MAPPING_APPROVAL']
            + (['CURRENT_02_04_MULTIPLE_ROW_LAYOUT_VERIFICATION'] if len(codes) == 2 else [])))
    return dict(body, proof_sha256=source_hash(body))
