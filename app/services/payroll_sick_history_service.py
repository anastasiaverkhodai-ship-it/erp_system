"""Ordinary incapacity from reviewed service evidence and attributed earnings."""
from datetime import date, timedelta
from decimal import Decimal as D
from sqlalchemy import select
from app.services.payroll_sick_revision_service import current_sick_calculation_filter
from app.models.employment_contract import EmploymentContract
from app.models.leave_request import LeaveRequest
from app.models.payroll_insurance_evidence import PayrollInsuranceEvidence
from app.models.payroll_sick_leave import PayrollSickLeaveCalculation
from app.services.payroll_mutation_guard import serialized_payroll_mutation
from app.services.payroll_insurance_evidence_service import get_insurance_evidence, PayrollInsuranceEvidenceError
from app.services.payroll_average_history_service import derive_leave_average_history
from app.services.payroll_sick_leave_service import (
    calculate_sick_leave_pay, get_sick_leave_calculation_for_leave,
    list_sick_leave_calculation_sources, PayrollSickLeaveDerivationError, PayrollSickLeaveConflictError,
)

RULE_CODE = 'UA_ORDINARY_INCAPACITY_EVIDENCE'
from app.services.payroll_sick_allocation import (
    ALLOCATION_VERSION, FIRST_DAY_VERSION, DATED_ALLOCATION_VERSIONS, allocate_sick_days, daily_benefit, maximum_contribution_base, sick_period_amount,
)

LEGACY_RULE_VERSION = '1-2026-1105-1266'
RULE_VERSION = ALLOCATION_VERSION


def service_percentage(months, days=0, entitlement='standard'):
    if entitlement in {'chornobyl_1_3','veteran','rehabilitated', 'maidan_victim',
                       'fallen_veteran_defender_family','nazi_persecution_victim','eligible_blood_donor'}:
        return D(100)
    if entitlement != 'standard' or months < 0 or not 0 <= days <= 29:
        raise PayrollSickLeaveDerivationError('Unsupported insurance service or entitlement')
    if months < 36:
        return D(50)
    if months < 60:
        return D(60)
    if months < 96 or (months == 96 and days == 0):
        return D(70)
    return D(100)



def _validate_joint_imported_sick_months(
    target_sources, other_histories, expected_contract_ids
):
    """Validate joint USC ceilings without merging separate job averages."""
    from calendar import monthrange

    if not expected_contract_ids:
        raise PayrollSickLeaveDerivationError(
            "Internal secondary requires a documented primary contract"
        )

    target = {}
    for item in target_sources:
        if item["source_type"] not in {"earnings_history", "short_insurance_earnings"}:
            raise PayrollSickLeaveDerivationError(
                "Internal secondary requires fully imported attributed earnings"
            )
        raw_start = item["source_period_start"]
        month = raw_start.replace(day=1)
        if item["source_type"] == "short_insurance_earnings" and (
                item.get("source_period_end") is None or item["source_period_end"] < raw_start
                or item["source_period_end"].replace(day=1) != month):
            raise PayrollSickLeaveDerivationError("Invalid documented short insurance month")
        if month in target or (item["source_type"] == "earnings_history" and raw_start.day != 1):
            raise PayrollSickLeaveDerivationError(
                "Duplicate or invalid target insurance month"
            )
        amount = D(item["earnings_amount"])
        days = D(item["eligible_days"])
        if not amount.is_finite() or amount < 0 or not days.is_finite():
            raise PayrollSickLeaveDerivationError(
                "Invalid attributed target insurance earnings"
            )
        if days < 0 or days > monthrange(month.year, month.month)[1]:
            raise PayrollSickLeaveDerivationError(
                "Invalid target insurance days"
            )
        target[month] = amount

    if not target:
        raise PayrollSickLeaveDerivationError(
            "Internal secondary insurance history is empty"
        )

    ids = set(expected_contract_ids)
    found = {}
    for record in other_histories:
        contract_id = record.employment_contract_id
        month = record.month
        if contract_id not in ids or month not in target:
            raise PayrollSickLeaveDerivationError(
                "Unattributed or out-of-window insurance history"
            )
        key = (contract_id, month)
        if key in found:
            raise PayrollSickLeaveDerivationError(
                "Duplicate combined insurance history"
            )
        amount = D(record.sick_earnings)
        days = D(record.sick_days)
        if (
            not amount.is_finite() or amount < 0
            or not days.is_finite() or days < 0
            or days > monthrange(month.year, month.month)[1]
            or (amount > 0 and days == 0)
            or not record.source_reference
            or not record.source_reference.strip()
            or record.cutover_date <= month.replace(
                day=monthrange(month.year, month.month)[1]
            )
        ):
            raise PayrollSickLeaveDerivationError(
                "Unverified combined insurance source"
            )
        found[key] = amount

    expected = {
        (contract_id, month)
        for contract_id in ids
        for month in target
    }
    if set(found) != expected:
        raise PayrollSickLeaveDerivationError(
            "Incomplete combined insurance history"
        )

    result = []
    for month, own in sorted(target.items()):
        month_end = month.replace(
            day=monthrange(month.year, month.month)[1]
        )
        combined = own + sum(
            (found[(contract_id, month)] for contract_id in ids),
            D(0),
        )
        maximum = maximum_contribution_base(month_end)
        if combined > maximum:
            raise PayrollSickLeaveDerivationError(
                "Combined attributed insurance earnings exceed USC maximum"
            )
        result.append({
            "month": month.isoformat(),
            "combined_earnings": str(combined),
            "maximum": str(maximum),
            "contract_count": len(ids) + 1,
        })
    return result


async def _verified_internal_secondary_basis(
    db, *, company_id, contract, basis
):
    """Accept only complete internal histories within this ERP company."""
    from app.models.payroll_opening import PayrollEarningsHistory

    if contract.employment_kind != "internal_secondary":
        raise PayrollSickLeaveDerivationError(
            "External secondary requires verified other-employer evidence"
        )

    start = basis["reference_period_start"]
    end = basis["reference_period_end"]

    if start is None or end is None:
        raise PayrollSickLeaveDerivationError(
            "Secondary first-day replacement requires a reviewed rule"
        )

    colleagues = list((await db.scalars(
        select(EmploymentContract).where(
            EmploymentContract.company_id == company_id,
            EmploymentContract.employee_id == contract.employee_id,
            EmploymentContract.id != contract.id,
            EmploymentContract.status != "cancelled",
            EmploymentContract.start_date <= start,
            (
                EmploymentContract.end_date.is_(None)
                | (EmploymentContract.end_date >= end)
            ),
        )
    )).all())

    if (
        not colleagues
        or not any(c.employment_kind == "primary" for c in colleagues)
        or any(c.employment_kind == "external_secondary" for c in colleagues)
    ):
        raise PayrollSickLeaveDerivationError(
            "Complete same-company primary employment evidence required"
        )

    ids = [c.id for c in colleagues]
    histories = list((await db.scalars(
        select(PayrollEarningsHistory).where(
            PayrollEarningsHistory.company_id == company_id,
            PayrollEarningsHistory.employment_contract_id.in_(ids),
            PayrollEarningsHistory.month >= start.replace(day=1),
            PayrollEarningsHistory.month <= end,
        )
    )).all())

    return _validate_joint_imported_sick_months(
        basis["sources"], histories, ids
    )


@serialized_payroll_mutation(PayrollSickLeaveConflictError)
async def calculate_sick_from_history(db, *, company_id, leave_request_id, insurance_evidence_id, calculated_by,
                                      _preview_replacement_of=None, _correction_excluded_ids=(), _calendar_change=None, _calendar_request_id=None, _correction_evidence_ids=None):
    if (_calendar_change is not None or _calendar_request_id is not None) and _preview_replacement_of is None:
        raise PayrollSickLeaveConflictError('Sick-calendar change requires an atomic payroll correction')
    if _correction_excluded_ids and _preview_replacement_of is None:
        raise PayrollSickLeaveConflictError('Excluding old sources requires an atomic correction preview')
    saved = await get_sick_leave_calculation_for_leave(db,company_id=company_id,leave_request_id=leave_request_id)
    if saved and _preview_replacement_of is None:
        if saved.insurance_evidence_id != insurance_evidence_id or saved.rule_code != RULE_CODE:
            raise PayrollSickLeaveConflictError('Existing sick calculation has different evidence; use a correction')
        return saved
    evidence = await get_insurance_evidence(db,company_id=company_id,evidence_id=insurance_evidence_id,lock=True)
    if evidence.status != 'verified':
        raise PayrollInsuranceEvidenceError('Verified insurance evidence is required')
    if _preview_replacement_of is not None:
        if saved is None or saved.id != _preview_replacement_of:
            raise PayrollSickLeaveConflictError('Correction must identify the current sick calculation')
        previous_evidence = await get_insurance_evidence(
            db, company_id=company_id, evidence_id=saved.insurance_evidence_id, lock=True)
        if (previous_evidence.employee_id != evidence.employee_id
                or (previous_evidence.case_start != evidence.case_start and _calendar_request_id is None)):
            raise PayrollSickLeaveConflictError('Correction evidence must identify the same employee and insurance case')

    leave = await db.scalar(select(LeaveRequest).where(LeaveRequest.company_id==company_id,LeaveRequest.id==leave_request_id))
    if leave is None or leave.status != 'approved' or leave.leave_type != 'sick':
        raise PayrollSickLeaveDerivationError('Approved sick leave is required')
    from app.services.payroll_sick_allocation import effective_sick_leave
    if saved is not None:leave=effective_sick_leave(saved,leave)
    if _calendar_request_id is not None:
        from app.models.payroll_attendance_correction import PayrollAttendanceCorrectionRequest
        request=await db.scalar(select(PayrollAttendanceCorrectionRequest).where(
            PayrollAttendanceCorrectionRequest.company_id==company_id,PayrollAttendanceCorrectionRequest.id==_calendar_request_id))
        calendar=request.payload.get('sick_calendar') if request else None
        evidence_map=calendar.get('insurance_evidence_by_contract') if calendar else None
        expected_evidence=(evidence_map.get(str(leave.employment_contract_id)) if evidence_map is not None
            else calendar.get('insurance_evidence_id') if calendar else None)
        if (not calendar or request.created_by==calculated_by or expected_evidence!=insurance_evidence_id):
            raise PayrollSickLeaveConflictError('Sick-calendar change requires matching independent review')
        if _calendar_change is not None:
            if calendar['original_sick_id']!=saved.id or _calendar_change!=calendar:
                raise PayrollSickLeaveConflictError('Sick-calendar source differs from reviewed request')
            from types import SimpleNamespace
            values={column.name:getattr(leave,column.name) for column in leave.__table__.columns} if hasattr(leave,'__table__') else vars(leave).copy()
            values.update(start_date=date.fromisoformat(calendar['start_date']),end_date=date.fromisoformat(calendar['end_date']))
            leave=SimpleNamespace(**values)
    contract = await db.scalar(select(EmploymentContract).where(EmploymentContract.company_id==company_id,
        EmploymentContract.id==leave.employment_contract_id))
    if contract is None or contract.employee_id != evidence.employee_id:
        raise PayrollInsuranceEvidenceError('Insurance evidence belongs to another employee')
    if contract.employment_kind not in ('primary','internal_secondary','external_secondary') or (
        contract.employment_kind=='external_secondary' and evidence.external_employment is None
    ):
        raise PayrollSickLeaveDerivationError(
            'External secondary employment requires verified other-employer insurance earnings'
        )
    if not date(2026,1,1) <= evidence.case_start <= leave.start_date <= leave.end_date <= date(2026,12,31):
        raise PayrollSickLeaveDerivationError('Insurance case requires a verified 2026 rule window')
    from app.services.payroll_sick_child_care_service import validate_child_care, CHILD_CARE_CASE_CODES
    care = await validate_child_care(db, company_id=company_id, evidence=evidence, leave=leave)
    benefit_case = CHILD_CARE_CASE_CODES[care.category] if care else 'ORDINARY_TEMPORARY_INCAPACITY'
    percent = service_percentage(evidence.total_service_months, evidence.service_days, evidence.entitlement)
    if care and care.chornobyl_child_document:
        percent = D(100)
    if _preview_replacement_of is not None:
        previous_care = previous_evidence.child_care
        if bool(previous_care) != bool(care) or (care and (
            previous_care['medical_case_reference'] != care.medical_case_reference
            or previous_care['child_identity_reference'] != care.child_identity_reference
        )):
            raise PayrollSickLeaveConflictError('Correction must preserve the documented child and medical case')
    prior = (await db.execute(select(PayrollSickLeaveCalculation,LeaveRequest)
        .join(LeaveRequest,(LeaveRequest.company_id==PayrollSickLeaveCalculation.company_id)&
                          (LeaveRequest.id==PayrollSickLeaveCalculation.leave_request_id))
        .join(PayrollInsuranceEvidence,(PayrollInsuranceEvidence.company_id==PayrollSickLeaveCalculation.company_id)&
                                     (PayrollInsuranceEvidence.id==PayrollSickLeaveCalculation.insurance_evidence_id))
        .where(PayrollSickLeaveCalculation.company_id==company_id,
               PayrollSickLeaveCalculation.employment_contract_id==contract.id,
               current_sick_calculation_filter(),
               PayrollSickLeaveCalculation.id.not_in(_correction_excluded_ids),
               PayrollSickLeaveCalculation.id != _preview_replacement_of if _preview_replacement_of is not None else True,
               PayrollInsuranceEvidence.case_start==evidence.case_start)
        .order_by(LeaveRequest.start_date))).all()
    prior=[(source,effective_sick_leave(source,certificate)) for source,certificate in prior]
    prior.sort(key=lambda item:item[1].start_date)
    cursor = evidence.case_start
    for old, certificate in prior:
        if (certificate.start_date != cursor or certificate.end_date >= leave.start_date
            or certificate.status != 'approved' or old.insurance_evidence_id != evidence.id
            or old.benefit_case_code != benefit_case
            or old.rule_code != RULE_CODE or old.rule_version not in {*DATED_ALLOCATION_VERSIONS, LEGACY_RULE_VERSION}
            or old.rule_version != prior[0][0].rule_version):
            raise PayrollSickLeaveConflictError('Continuation requires contiguous approved certificates with the same evidence')
        cursor = certificate.end_date + timedelta(days=1)
    if cursor != leave.start_date:
        raise PayrollSickLeaveConflictError('Continuation has a gap or lacks the initial calculated certificate')
    limited = evidence.recent_service_months < 6
    if prior:
        first = prior[0][0]
        source_rows = await list_sick_leave_calculation_sources(db,company_id=company_id,sick_leave_calculation_id=first.id)
        basis = dict(reference_period_start=first.reference_period_start,reference_period_end=first.reference_period_end,
            eligible_earnings=first.eligible_earnings,eligible_days=first.eligible_days,
            sources=[dict(source_type=s.source_type,source_id=s.source_id,source_period_start=s.source_period_start,
                source_period_end=s.source_period_end,earnings_amount=s.earnings_amount,
                eligible_days=s.eligible_days,source_reference=s.source_reference) for s in source_rows
                if s.source_type != 'insurance_service_evidence'])
        basis['basis_method'] = (first.insurance_assessment or {}).get('basis_method', 'actual_history')
        basis['limit_reference_end'] = first.reference_period_end or date.fromisoformat(first.insurance_assessment['limit_reference_end'])
    else:
        from app.services.payroll_sick_initial_basis import initial_sick_basis
        basis=await initial_sick_basis(db,company_id=company_id,contract=contract,leave=leave,
            evidence=evidence, _verified_percent=percent)
    # Private derivation context, never a request parameter. Rebuilt on continuations.
    basis['_verified_benefit'] = (percent, limited)
    secondary_joint_months = None
    secondary_salary_snapshot = None
    if contract.employment_kind == 'internal_secondary' and basis.get('basis_method') in {'first_day_monthly_salary','documented_no_earnings_monthly_salary','first_day_minimum_wage','documented_no_earnings_minimum_wage'}:
        from app.services.payroll_internal_sick_salary_service import internal_salary_basis, validate_internal_salary_snapshot
        if prior:
            secondary_salary_snapshot=validate_internal_salary_snapshot(
                (prior[0][0].insurance_assessment or {}).get('internal_salary_basis'),
                basis=basis,contract_id=contract.id,case_start=evidence.case_start)
        else:
            secondary_salary_snapshot=await internal_salary_basis(db,company_id=company_id,contract=contract,
                basis=basis,case_start=evidence.case_start,benefit_case=benefit_case,rule_code=RULE_CODE,
                correction_source_ids=_correction_excluded_ids,correction_evidence_ids=_correction_evidence_ids,
                own_evidence_id=evidence.id)
    elif contract.employment_kind == 'internal_secondary':
        if prior:
            initial = prior[0][0]
            assessment = initial.insurance_assessment or {}
            if (
                assessment.get('combined_basis_scope')
                != 'same_company_imported_internal_secondary'
            ):
                raise PayrollSickLeaveDerivationError(
                    'Continuation lacks verified original joint insurance basis'
                )
            frozen = assessment.get('combined_insurance_months')
            if not isinstance(frozen, list) or not frozen:
                raise PayrollSickLeaveDerivationError(
                    'Continuation lacks saved joint insurance months'
                )
            seen_months = set()
            for item in frozen:
                if not isinstance(item, dict):
                    raise PayrollSickLeaveDerivationError(
                        'Invalid saved joint insurance month'
                    )
                try:
                    month = date.fromisoformat(item['month'])
                    combined = D(item['combined_earnings'])
                    maximum = D(item['maximum'])
                    contracts = item['contract_count']
                except (KeyError, ValueError, TypeError, ArithmeticError):
                    raise PayrollSickLeaveDerivationError(
                        'Invalid saved joint insurance month'
                    )
                if (
                    month.day != 1
                    or month in seen_months
                    or not combined.is_finite()
                    or not maximum.is_finite()
                    or combined < 0
                    or maximum <= 0
                    or combined > maximum
                    or not isinstance(contracts, int)
                    or isinstance(contracts, bool)
                    or contracts < 2
                ):
                    raise PayrollSickLeaveDerivationError(
                        'Invalid saved joint insurance month'
                    )
                seen_months.add(month)
            secondary_joint_months = frozen
        else:
            secondary_joint_months = await _verified_internal_secondary_basis(
                db, company_id=company_id, contract=contract, basis=basis
            )

    external_assessment = None
    if contract.employment_kind == 'external_secondary':
        from app.services.payroll_external_insurance_service import validate_external_packet, external_monthly_basis
        packet=await validate_external_packet(db,company_id=company_id,employee_id=evidence.employee_id,
            case_start=evidence.case_start,packet=evidence.external_employment)
        if packet.employment_contract_id != contract.id:
            raise PayrollInsuranceEvidenceError('External wage evidence belongs to another contract')
        if prior:
            external_assessment=(prior[0][0].insurance_assessment or {}).get('external_employment')
            if not external_assessment or external_assessment.get('packet') != packet.model_dump(mode='json'):
                raise PayrollSickLeaveDerivationError('Continuation lacks the original reviewed external basis')
            # Recheck the retained source-only proof without recomputing a new
            # benefit or rewriting the pre-extension continuation format.
            months = external_assessment.get('monthly_basis')
            if not isinstance(months, list) or not months or not isinstance(months[0], dict):
                raise PayrollSickLeaveDerivationError('Missing external monthly source history')
            if 'monthly_source_proof' in months[0] or any(c.case_month for c in packet.certificates):
                from app.services.payroll_external_replacement_proof import external_replacement_proof
                from app.services.payroll_sick_replacement_limits import REPLACEMENT_METHODS
                if basis['basis_method'] in REPLACEMENT_METHODS and (
                        len(months) != 1 or months[0].get('monthly_source_proof') != external_replacement_proof(basis, packet)):
                    raise PayrollSickLeaveDerivationError('External replacement monthly proof differs from reviewed sources')
        else:
            external_assessment=dict(packet=packet.model_dump(mode='json'),
                monthly_basis=external_monthly_basis(basis,packet))

    version = prior[0][0].rule_version if prior else (FIRST_DAY_VERSION if basis.get('basis_method') in {'first_day_monthly_salary','documented_no_earnings_monthly_salary','first_day_minimum_wage','documented_no_earnings_minimum_wage'} else RULE_VERSION)
    if version == RULE_VERSION and not prior:
        from app.services.payroll_sick_initial_basis import cap_sick_reference_basis
        cap_sick_reference_basis(basis)
    limited = evidence.recent_service_months < 6
    days = (leave.end_date-leave.start_date).days+1
    employer_days = max(0,(min(leave.end_date,evidence.case_start+timedelta(days=4))-leave.start_date).days+1)
    if care:
        employer_days = 0
    insurer_days = days-employer_days
    # High-income cases require monthly ceiling allocation across certificates
    # and jobs. Do not silently apply a daily ceiling to the wrong month.
    average = D(basis['eligible_earnings'])/D(basis['eligible_days'])
    maximum_reference_base = D(160000) if evidence.case_start.month == 1 else D(172940)
    if version == LEGACY_RULE_VERSION and not limited and (average > maximum_reference_base/D('30.44') or average*percent/100*31 > maximum_reference_base):
        raise PayrollSickLeaveDerivationError('High-income sick pay requires monthly maximum-base allocation')
    allocation = None
    if version in DATED_ALLOCATION_VERSIONS:
        daily, maximum_reference_base = daily_benefit(earnings=basis['eligible_earnings'],
            days=basis['eligible_days'], percent=percent, reference_end=basis.get('limit_reference_end') or basis['reference_period_end'], limited=limited)
        # Count prior ordinary benefits for this employee, including a former
        # primary contract in the same month. Later saved certificates require
        # a correction rather than retroactively consuming their ceiling.
        other_rows = (await db.execute(select(PayrollSickLeaveCalculation, LeaveRequest)
            .join(LeaveRequest, (LeaveRequest.company_id == PayrollSickLeaveCalculation.company_id) &
                  (LeaveRequest.id == PayrollSickLeaveCalculation.leave_request_id))
            .join(EmploymentContract, (EmploymentContract.company_id == PayrollSickLeaveCalculation.company_id) &
                  (EmploymentContract.id == PayrollSickLeaveCalculation.employment_contract_id))
            .where(PayrollSickLeaveCalculation.company_id == company_id,
                   EmploymentContract.employee_id == evidence.employee_id,
                   current_sick_calculation_filter(),
               PayrollSickLeaveCalculation.id.not_in(_correction_excluded_ids),
                   PayrollSickLeaveCalculation.id != _preview_replacement_of if _preview_replacement_of is not None else True,
                   LeaveRequest.status == 'approved',
                   True))).all()
        spent = {}
        for previous, certificate in other_rows:
            certificate=effective_sick_leave(previous,certificate)
            upper=(leave.end_date.replace(day=28)+timedelta(days=4)).replace(day=1)-timedelta(days=1)
            if certificate.end_date<leave.start_date.replace(day=1) or certificate.start_date>upper:continue
            if certificate.end_date >= leave.start_date and (
                    previous.employment_contract_id == contract.id
                    or certificate.start_date > leave.start_date):
                raise PayrollSickLeaveConflictError('Later or overlapping sick calculation requires a correction before allocating monthly limits')
            # Concurrent contracts can cover the same medical days. Their
            # already allocated benefit still consumes the employee's shared
            # monthly ceiling; overlapping days within one contract cannot.

            if previous.benefit_case_code not in {'ORDINARY_TEMPORARY_INCAPACITY', *CHILD_CARE_CASE_CODES.values()}:
                raise PayrollSickLeaveConflictError('Other benefit cases require a combined monthly allocation')
            month = leave.start_date.replace(day=1)
            while month <= leave.end_date:
                next_month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
                _, used = sick_period_amount(previous, certificate, month, next_month - timedelta(days=1))
                key = month.strftime('%Y-%m')
                spent[key] = spent.get(key, D(0)) + used
                month = next_month
        allocation = allocate_sick_days(start=leave.start_date, end=leave.end_date,
            case_start=evidence.case_start, daily=daily, maximum=maximum_reference_base, previous=spent, employer_paid_days=0 if care else 5)
        if (version == FIRST_DAY_VERSION and evidence.case_start.month == 1
                and basis['reference_period_start'] is None):
            from app.services.payroll_sick_replacement_limits import require_january_reference_invariance
            require_january_reference_invariance(amount=basis['eligible_earnings'], limited=limited,
                percent=percent)
            # A previous contract can consume part of the shared monthly
            # ceiling. Equal standalone daily amounts do not prove that the
            # actual certificate still has the same dated payment schedule.
            alternate = allocate_sick_days(start=leave.start_date, end=leave.end_date,
                case_start=evidence.case_start, daily=daily, maximum=maximum_contribution_base(evidence.case_start),
                previous=spent, employer_paid_days=0 if care else 5)
            if alternate != allocation:
                raise PayrollSickLeaveDerivationError('January shared monthly ceiling needs verified allocation')
    sources = list(basis['sources'])+[dict(source_type='insurance_service_evidence',source_id=evidence.id,
        source_reference=evidence.document_reference[:255],earnings_amount=D(0),eligible_days=D(0))]
    row, preview_sources = await calculate_sick_leave_pay(db,company_id=company_id,leave_request_id=leave.id,
        benefit_case_code=benefit_case,reference_period_start=basis['reference_period_start'],
        reference_period_end=basis['reference_period_end'],eligible_earnings=basis['eligible_earnings'],
        eligible_days=basis['eligible_days'],insurance_service_months=evidence.total_service_months,
        benefit_percent=percent,limited_service_rule_applied=limited,employer_days=D(employer_days),
        insurer_days=D(insurer_days),rule_code=RULE_CODE,rule_version=version,calculated_by=calculated_by,sources=sources, _preview=_preview_replacement_of is not None, _defer_insert=True,
        _leave_override=leave if _preview_replacement_of is not None else None)
    if allocation is not None:
        row.daily_benefit_amount = daily
        row.employer_amount = sum((D(e['amount']) for e in allocation if e['payer'] == 'employer'), D(0))
        row.insurer_amount = sum((D(e['amount']) for e in allocation if e['payer'] == 'insurer'), D(0))
        row.sick_pay_amount = row.employer_amount + row.insurer_amount
    row.insurance_evidence_id = evidence.id
    row.insurance_assessment = dict(rule_version=version,case_start=evidence.case_start.isoformat(),
        total_service_months=evidence.total_service_months,service_days=evidence.service_days,
        recent_service_months=str(evidence.recent_service_months),entitlement=evidence.entitlement,
        entitlement_reference=evidence.entitlement_reference,benefit_percent=str(percent),limited_service=limited,
        daily_limit='284.07' if limited else None,reviewed_by=evidence.reviewed_by,
        reviewed_at=evidence.reviewed_at.isoformat(),document_reference=evidence.document_reference,
        initial_calculation_id=prior[0][0].id if prior else (saved.id if _preview_replacement_of is not None else row.id),
        basis_method=basis.get('basis_method', 'actual_history'),
        limit_reference_end=(basis.get('limit_reference_end') or basis['reference_period_end']).isoformat(),
        sources=['https://zakon.rada.gov.ua/laws/show/1105-14',
                 'https://zakon.rada.gov.ua/laws/show/1266-2001-%D0%BF'])
    row.insurance_assessment.update(certificate_dates=dict(start=leave.start_date.isoformat(),end=leave.end_date.isoformat()),calendar_request_id=_calendar_request_id)
    if evidence.reference_absences is not None:
        row.insurance_assessment['reference_absences']=evidence.reference_absences
    if evidence.minimum_salary is not None:
        row.insurance_assessment['minimum_salary']=evidence.minimum_salary
    if evidence.excluded_reference is not None:
        row.insurance_assessment['excluded_reference']=evidence.excluded_reference
    if evidence.short_earnings is not None:
        row.insurance_assessment['short_earnings']=evidence.short_earnings
    if external_assessment is not None:
        row.insurance_assessment['external_employment']=external_assessment
    if care is not None:
        row.insurance_assessment.update(child_care=care.model_dump(mode='json'), care_rule_version='1105-art15-17-2026')
    if secondary_salary_snapshot is not None:
        row.insurance_assessment['internal_salary_basis']=secondary_salary_snapshot
    if secondary_joint_months is not None:
        row.insurance_assessment.update(
            combined_insurance_months=secondary_joint_months,
            combined_basis_scope='same_company_imported_internal_secondary',
        )
    if allocation is not None:
        row.insurance_assessment.update(daily_allocation=allocation, monthly_maximum=str(maximum_reference_base))
    if (version == FIRST_DAY_VERSION and (
            (secondary_salary_snapshot or {}).get('payment_bound')
            or (external_assessment and external_assessment['monthly_basis'][0].get('payment_bound')))):
        # Newly supported upper-range cases must also pass the independent,
        # month-by-month salary proof before creating any payable source.
        from app.services.payroll_sick_mixed_release import require_releasable_sick_source
        try:
            await require_releasable_sick_source(db, row, sources=preview_sources)
        except ValueError as exc:
            raise PayrollSickLeaveDerivationError(str(exc)) from exc
    if _preview_replacement_of is not None:
        return row, preview_sources
    # Persist final allocated amounts once; immutable financial columns never
    # require UPDATE privileges merely to create a calculation.
    db.add(row)
    await db.flush()
    if not prior:
        row.insurance_assessment = dict(row.insurance_assessment, initial_calculation_id=row.id)
    for source in preview_sources:
        source.sick_leave_calculation_id = row.id
    db.add_all(preview_sources)
    await db.flush()
    return row
