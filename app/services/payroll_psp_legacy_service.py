"""Conservative replay of an actual pre-cutover PSP witness, never approval."""
from decimal import Decimal as D
from sqlalchemy import select
from app.models.payroll import PayrollCalculation
from app.models.payroll_correction import PayrollCorrection
from app.models.payroll_statutory import PayrollStatutoryResult as Result, PayrollStatutoryResultLine as Line
from app.models.payroll_tax import PayrollEmployeeTaxProfile as Profile, PayrollStatutoryBaseRule as Rule
from app.models.payroll_employee_tax_evidence import PayrollEmployeeTaxEvidence as Evidence
from app.services.payroll_tax_policy_correction_source import canonical, snapshot_row, source_hash
from app.services.payroll_psp_resolver import PSPBlocked


async def prove_legacy_psp(db, *, company_id, calculations, plans, entitlement):
    witnesses, old_month, new_month, parameters = [], D(0), D(0), set()
    for calculation in sorted(calculations, key=lambda row: row.id):
        cursor, lineage, result = calculation, [], None
        while cursor.id not in lineage:
            lineage.append(cursor.id)
            result = await db.scalar(select(Result).where(Result.company_id == company_id,
                Result.payroll_calculation_id == cursor.id, Result.psp_legacy_accepted.is_(True)))
            if result:
                break
            edge = await db.scalar(select(PayrollCorrection).where(PayrollCorrection.company_id == company_id,
                PayrollCorrection.replacement_payroll_calculation_id == cursor.id))
            parent = await db.get(PayrollCalculation, edge.original_payroll_calculation_id) if edge else None
            if (parent is None or parent.company_id != company_id
                    or parent.employment_contract_id != cursor.employment_contract_id
                    or parent.payroll_period_id != cursor.payroll_period_id or parent.revision + 1 != cursor.revision):
                raise PSPBlocked('NATIVE_PSP_CLAIM_REQUIRED_FOR_NEW_ENTITLEMENT')
            cursor = parent
        if result is None:
            raise PSPBlocked('PRE_CUTOVER_PSP_WITNESS_REQUIRED')
        lines = list((await db.scalars(select(Line).where(Line.company_id == company_id,
            Line.payroll_statutory_result_id == result.id, Line.component == 'personal_income_tax')
            .order_by(Line.id))).all())
        if any(line.source_psp_decision_id is not None for line in lines):
            raise PSPBlocked('INVALID_LEGACY_PSP_WITNESS')
        profiles, rules, evidence = {}, {}, {}
        for line in lines:
            profile = await db.get(Profile, line.source_tax_profile_id) if line.source_tax_profile_id else None
            rule = await db.get(Rule, line.source_base_rule_id) if line.source_base_rule_id else None
            if profile and profile.category == 'benefit_eligible':
                profiles[profile.id] = snapshot_row(profile)
                if profile.tax_evidence_id:
                    native = await db.get(Evidence, profile.tax_evidence_id)
                    if native is None or native.company_id != company_id or native.employee_id != profile.employee_id:
                        raise PSPBlocked('LEGACY_EVIDENCE_OWNERSHIP_MISMATCH')
                    evidence[native.id] = snapshot_row(native)
            if rule and rule.base_mode == 'gross_after_benefit':
                rules[rule.id] = snapshot_row(rule)
            if profile and rule and profile.category == 'benefit_eligible' and rule.base_mode == 'gross_after_benefit':
                nominal = profile.benefit_amount_override if profile.benefit_amount_override is not None else rule.benefit_amount
                limit = profile.benefit_income_limit_override if profile.benefit_income_limit_override is not None else rule.benefit_income_limit
                if nominal is None or limit is None:
                    raise PSPBlocked('INCOMPLETE_LEGACY_PSP_PARAMETERS')
                parameters.add((D(nominal), D(limit)))
        native = dict(profiles=[profiles[k] for k in sorted(profiles)], rules=[rules[k] for k in sorted(rules)],
                      evidence=[evidence[k] for k in sorted(evidence)])
        new_profiles, new_rules, new_evidence = {}, {}, {}
        for group in plans[calculation.id]:
            if group['component'].value != 'personal_income_tax':
                continue
            new_month += group['benefit']
            profile, rule = group.get('benefit_profile', group['profile']), group.get('benefit_rule', group['rule'])
            if profile and profile.category == 'benefit_eligible':
                new_profiles[profile.id] = snapshot_row(profile)
                if profile.tax_evidence_id:
                    document = await db.get(Evidence, profile.tax_evidence_id)
                    new_evidence[document.id] = snapshot_row(document)
            if rule and rule.base_mode == 'gross_after_benefit':
                new_rules[rule.id] = snapshot_row(rule)
        current = dict(profiles=[new_profiles[k] for k in sorted(new_profiles)],
            rules=[new_rules[k] for k in sorted(new_rules)], evidence=[new_evidence[k] for k in sorted(new_evidence)])
        if current != native:
            raise PSPBlocked('CHANGED_PSP_PARAMETERS_REQUIRE_NATIVE_CLAIM')
        old_applied = sum((line.benefit_amount_applied or D(0) for line in lines), D(0))
        old_month += old_applied
        witnesses.append(dict(calculation_id=calculation.id, anchor_calculation_id=cursor.id,
            statutory_result_id=result.id, original_applied=old_applied, lineage_ids=lineage,
            native_parameters=native, native_parameters_sha256=source_hash(native)))
    if len(parameters) != 1 or old_month <= 0 or new_month > old_month:
        raise PSPBlocked('NEW_OR_INCREASED_PSP_REQUIRES_NATIVE_CLAIM')
    nominal, limit = next(iter(parameters))
    result = dict(entitlement, status='LEGACY_FROZEN_REPLAY', reason='UNCHANGED_PRE_CUTOVER_ENTITLEMENT',
        lawful_entitlement=None, frozen_entitlement_amount=nominal, income_limit=limit, applied=new_month,
        selected_key=None, candidates=[], normative_status='LEGACY_NOT_NORMATIVELY_APPROVED')
    return canonical(dict(calculations=witnesses, original_month_applied=old_month)), canonical(result)
