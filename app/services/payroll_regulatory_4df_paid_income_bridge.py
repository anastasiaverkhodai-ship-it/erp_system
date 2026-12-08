"""Read native gross-paid attribution into the existing internal 4DF projector.

This establishes financial source provenance only. Income classifications,
Appendix2, remittance-period rules, independent mapping and filing stay separate.
"""
from copy import deepcopy
from decimal import Decimal as D
from sqlalchemy import select
from app.models.employment_contract import EmploymentContract
from app.models.payroll import PayrollCalculation
from app.models.payroll_paid_income import PayrollPaidIncome
from app.services.payroll_paid_income_service import project_paid_income_month,allocation_from_record
from app.services.payroll_regulatory_4df_native_projection import project_native_4df
from app.services.payroll_regulatory_form_fields import FormFieldError
from app.services.payroll_tax_policy_correction_source import source_hash


async def load_native_4df_gross_paid(db, *, company_id, reporting_month, calculation_ids_by_employee):
    """Use complete native company-month payment coverage; never drop old debt.

    This first binding accepts retained prospective payment snapshots only.
    Advances/legacy aggregates and overdue sources outside the supplied payroll
    set require their dedicated row projection rather than silent omission.
    A complete native result with no active payments proves financial zero.
    """
    if (type(calculation_ids_by_employee) is not dict or not calculation_ids_by_employee
            or any(type(e) is not int or e<=0 for e in calculation_ids_by_employee)):
        raise FormFieldError('Exact 4DF employee/payment source set required')
    owner={}
    for employee,ids in calculation_ids_by_employee.items():
        if (type(ids) not in {list,tuple} or not ids or any(type(i) is not int or i<=0 for i in ids)
                or len(set(ids))!=len(ids) or set(ids)&set(owner)):
            raise FormFieldError('Unique payroll membership required for gross-paid binding')
        owner.update({identifier:employee for identifier in ids})
    sources=list((await db.execute(select(PayrollCalculation,EmploymentContract).join(EmploymentContract,
        (EmploymentContract.id==PayrollCalculation.employment_contract_id)
        & (EmploymentContract.company_id==PayrollCalculation.company_id)).where(
            PayrollCalculation.company_id==company_id,PayrollCalculation.id.in_(owner)))).all())
    if (len(sources)!=len(owner) or any(contract.employee_id!=owner[calc.id] for calc,contract in sources)):
        raise FormFieldError('Gross-paid source ownership mismatch')
    monthly=await project_paid_income_month(db,company_id=company_id,reporting_month=reporting_month)
    if monthly['status']!='COMPLETE' or monthly['issues']:
        raise FormFieldError('Incomplete native gross-paid reporting-month attribution')
    totals={employee:D('0.00') for employee in calculation_ids_by_employee}
    proofs={employee:[] for employee in calculation_ids_by_employee}
    records=[]
    for row in monthly['rows']:
        calculation_id=row.get('payroll_calculation_id')
        if calculation_id not in owner:
            raise FormFieldError('Unprojected prior-period or other-employee payment source')
        if row['source']!='payment' or not row.get('snapshot_id') or row.get('component_issue') is not None:
            raise FormFieldError('Dedicated advance/legacy/component classification projection required')
        record=await db.scalar(select(PayrollPaidIncome).where(PayrollPaidIncome.company_id==company_id,
            PayrollPaidIncome.id==row['snapshot_id']))
        if record is None:
            raise FormFieldError('Native gross-paid snapshot missing')
        body=allocation_from_record(record)
        if (body['calculation_id']!=calculation_id or body['payment_id'] not in row['source_ids']
                or D(body['allocation']['gross'])!=D(row['gross_paid']) or record.id in records):
            raise FormFieldError('Native gross-paid source mismatch or duplicate')
        records.append(record.id)
        employee=owner[calculation_id]
        totals[employee]+=D(row['gross_paid'])
        proofs[employee].append(dict(snapshot_id=record.id,payment_id=body['payment_id'],
            journal_id=body['journal_id'],calculation_id=calculation_id,payment_date=body['payment_date'],
            reporting_month=row['reporting_month'],gross_paid=row['gross_paid'],source_sha256=source_hash(body)))
    if sum(totals.values(),D(0))!=D(monthly['verified_gross_paid_total']):
        raise FormFieldError('Native gross-paid employee totals do not reconcile')
    witness=dict(schema='4df-native-gross-paid-v1',company_id=company_id,reporting_month=reporting_month,
        calculation_ids_by_employee=calculation_ids_by_employee,allocation_digest=monthly['allocation_digest'],
        employee_sources=proofs,totals={employee:format(value,'.2f') for employee,value in totals.items()},
        zero_basis='COMPLETE_NATIVE_REPORT_MONTH_WITH_NO_ACTIVE_PAYMENT_ALLOCATION',
        official_generation='BLOCKED',statutory_mapping_approved=False)
    return dict(witness,source_sha256=source_hash(witness))


async def project_native_4df_with_paid_income(db, *, company_id, payroll_period_id, income_month,
                                             financial_groups,psp_proofs):
    membership={group['employee_id']:group['payroll_calculation_ids'] for group in financial_groups}
    if len(membership)!=len(financial_groups):
        raise FormFieldError('Unique employee groups required for native gross-paid projection')
    paid=await load_native_4df_gross_paid(db,company_id=company_id,reporting_month=income_month,
        calculation_ids_by_employee=membership)
    candidates={employee:dict(income_month=income_month,gross_paid=paid['totals'][employee],
        source_references=['payroll_paid_income:'+str(row['snapshot_id']) for row in paid['employee_sources'][employee]]
            or ['native_complete_paid_income_month:'+paid['allocation_digest']],
        source_fingerprint=paid['source_sha256']) for employee in membership}
    packet=project_native_4df(company_id=company_id,payroll_period_id=payroll_period_id,income_month=income_month,
        financial_groups=financial_groups,psp_proofs=psp_proofs,gross_payment_candidates=candidates)
    packet=deepcopy(packet)
    for row in packet['rows']:
        row['provenance']['gross_payment_source_status']='NATIVE_FINANCIAL_ATTRIBUTION_VERIFIED'
        row['provenance']['native_gross_payment_source']=deepcopy(paid['employee_sources'][row['employee_id']])
        row['provenance']['native_gross_payment_scope_sha256']=paid['source_sha256']
    packet['verified_financial_sources']={'GROSS_PAID_NATIVE_ATTRIBUTION':paid['source_sha256']}
    packet['unresolved_dependencies']=[item for item in packet['unresolved_dependencies']
        if item!='PERSISTED_GROSS_PAYMENT_SOURCE_BINDING']
    packet['packet_sha256']=source_hash({key:value for key,value in packet.items() if key!='packet_sha256'})
    return packet
