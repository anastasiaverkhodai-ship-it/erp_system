"""Separate external-job average using independently reviewed monthly documents."""
from calendar import monthrange
from datetime import date
from decimal import Decimal as D
from sqlalchemy import select
from app.models.employee import Employee
from app.models.company import Company
from app.models.employment_contract import EmploymentContract
from app.schemas.payroll_external_insurance_evidence import ExternalInsuranceEvidence
from app.services.payroll_sick_allocation import maximum_contribution_base
from app.services.payroll_insurance_evidence_service import PayrollInsuranceEvidenceError


async def validate_external_packet(db, *, company_id, employee_id, case_start, packet):
    packet=ExternalInsuranceEvidence.model_validate(packet)
    employee=await db.scalar(select(Employee).where(Employee.company_id==company_id,Employee.id==employee_id))
    contract=await db.scalar(select(EmploymentContract).where(EmploymentContract.company_id==company_id,
        EmploymentContract.id==packet.employment_contract_id))
    if (employee is None or employee.tax_number!=packet.insured_tax_number or contract is None
            or contract.employee_id!=employee_id or contract.employment_kind!='external_secondary'
            or packet.case_start!=case_start or contract.start_date>case_start
            or (contract.end_date is not None and contract.end_date<case_start)
            or contract.status=='cancelled'):
        raise PayrollInsuranceEvidenceError('External evidence does not match employee, contract and case')
    company=await db.get(Company,company_id)
    if company.edrpou and company.edrpou in packet.declared_other_employer_identifiers:
        raise PayrollInsuranceEvidenceError('Other-employer packet includes the current employer')
    return packet


def external_monthly_basis(basis, packet):
    """Cap only this job's wages; never merge other jobs' earnings or days.

    Months with zero earnings must be explicitly documented. No interpolation
    or invented other-employer wages is permitted.
    """
    from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError
    if basis.get('basis_method') in {'first_day_monthly_salary','documented_no_earnings_monthly_salary','first_day_minimum_wage','documented_no_earnings_minimum_wage'}:
        if any(c.case_average_daily is None for c in packet.certificates):
            raise PayrollSickLeaveDerivationError('External first-day replacement requires documented other-job case averages')
        from app.services.payroll_external_replacement_proof import external_replacement_proof
        proof = external_replacement_proof(basis, packet)
        if any(m['observed_comparison'] == 'ABOVE_MAXIMUM' for m in proof['actual_months']):
            raise PayrollSickLeaveDerivationError('Documented external wages exceed the month maximum and need verified allocation')
        own=D(basis['eligible_earnings'])/D(basis['eligible_days'])
        others=sum((c.case_average_daily for c in packet.certificates),D(0))
        maximum=maximum_contribution_base(basis['limit_reference_end'])
        # Salary/30.44 follows p5/p28. No fictional reference earnings are
        # created. Accept only the unambiguous range below BOTH combined
        # daily and 31-day monthly ceilings; contested high cases stay blocked.
        if (own+others)*31 > maximum:
            raise PayrollSickLeaveDerivationError('Combined first-day maximum-base treatment requires independent normative review')
        return [dict(scope='first_day_documented_separate_averages' if basis['reference_period_start'] is None else 'documented_no_earnings_separate_averages',
            own_monthly_salary=str(basis['eligible_earnings']),own_daily_average=str(own),
            other_job_daily_averages=str(others),maximum=str(maximum),
            limit_reference_end=basis['limit_reference_end'].isoformat(), monthly_source_proof=proof)]
    if basis['reference_period_start'] is None:
        raise PayrollSickLeaveDerivationError('External first-day replacement requires a reviewed combined salary basis')
    groups={}
    for source in basis['sources']:
        start,end=source['source_period_start'],source['source_period_end']
        if (start is None or end is None or start.replace(day=1)!=end.replace(day=1)):
            raise PayrollSickLeaveDerivationError('External earnings require attributable calendar-month sources')
        groups.setdefault(start.replace(day=1),[]).append(source)
    expected=set(groups)
    if not expected:
        raise PayrollSickLeaveDerivationError('External insurance reference period has no earnings sources')
    certificate_months={}
    for certificate in packet.certificates:
        months={row.month:row.contribution_bearing_earnings for row in certificate.months}
        if set(months)!=expected:
            raise PayrollSickLeaveDerivationError('Other-employer certificate must cover every reference month, including zeros')
        for month,amount in months.items():
            item=next(row for row in certificate.months if row.month==month)
            end=item.covered_through or month.replace(day=monthrange(month.year,month.month)[1])
            required_end=max(source['source_period_end'] for source in groups[month])
            if end < required_end:
                raise PayrollSickLeaveDerivationError('Other-employer certificate ends before the required reference period')
            if certificate.document.issued_on < end:
                raise PayrollSickLeaveDerivationError('Other-employer certificate predates the completed earnings month')
            if end < certificate.employed_from and amount:
                raise PayrollSickLeaveDerivationError('Other-employer wages predate the documented employment')
        certificate_months[certificate.employer_identifier]=months
    result=[]
    for month,sources in sorted(groups.items()):
        maximum=maximum_contribution_base(month.replace(day=monthrange(month.year,month.month)[1]))
        others=sum((months[month] for months in certificate_months.values()),D(0))
        own=sum((D(source['earnings_amount']) for source in sources),D(0))
        capacity=max(D(0),maximum-others)
        used=min(own,capacity)
        remaining=used
        for source in sources:
            original=D(source['earnings_amount'])
            applied=min(original,remaining)
            remaining-=applied
            source['earnings_amount']=applied
            if applied!=original:
                source['source_reference']=('Reviewed other-employer monthly USC ceiling; '+(source.get('source_reference') or ''))[:255]
        result.append(dict(month=month.isoformat(),own_original_earnings=str(own),
            other_employer_earnings=str(others),maximum=str(maximum),own_eligible_earnings=str(used)))
    basis['eligible_earnings']=sum((D(source['earnings_amount']) for source in basis['sources']),D(0))
    return result
