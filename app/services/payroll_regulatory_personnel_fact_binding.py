"""Join reviewed personnel facts to the existing native D1/D5/D6 sources.

No alternate financial/HR projector, no statutory approval and no caller rows.
Missing or conflicting documentary facts block the requested binding.
"""
from copy import deepcopy
from datetime import date
from sqlalchemy import select
from app.models.employment_contract import EmploymentContract
from app.models.payroll import PayrollPeriod
from app.services.payroll_personnel_reporting_fact_service import load_personnel_reporting_facts, PersonnelFactError
from app.services.payroll_tax_policy_correction_source import canonical, source_hash
from app.services.payroll_regulatory_form_fields import field_contract, _date


def physical_personnel_values(kind, binding):
    if binding.get('statutory_mapping_approved') is not False or binding.get('official_generation') != 'BLOCKED':
        raise PersonnelFactError('PERSONNEL_BINDING_CANNOT_APPROVE_STATUTORY_MAPPING')
    facts=binding['facts'];values={}
    if 'citizenship' in facts:values['citizenship']=int(facts['citizenship']['value'])
    if kind=='d1':
        if 'gender' in facts:values['gender']=facts['gender']['value']
        for key in ('new_workplace','nonfixed_work_time'):
            if key in facts:values[key]=int(facts[key]['value'])
    elif kind=='d5' and 'new_workplace' in facts and facts['new_workplace']['value']:
        values['workplace_created_on']=facts['new_workplace']['workplace_created_on']
    elif kind not in {'d5','d6'}:
        raise PersonnelFactError('UNSUPPORTED_PERSONNEL_REPORT_FORM')
    fields={field['key']:field for field in field_contract(kind)['fields'] if field['section']=='rows'}
    if set(values)-set(fields):raise PersonnelFactError('PERSONNEL_FIELD_CONTRACT_MISMATCH')
    # The existing complete-row mapper owns gender's separate XML encoding
    # and its unapproved external-documentation dependency. Do not duplicate
    # that mapping or fabricate other mandatory fields to invoke it here.
    xml={}
    for key,value in values.items():
        rule=fields[key]['rule']
        if rule=='gender':continue
        xml[fields[key]['xml_tag']]=_date(value,key).strftime('%d%m%Y') if rule=='optional_date' else str(value)
    return values,xml


async def bind_personnel_to_d1_sources(db, *, company_id, payroll_period_id):
    from app.services.payroll_regulatory_d1_review_projection import build_verified_d1_review
    from app.services.payroll_regulatory_d1_dated_sources import build_d1_dated_source_review
    financial=await build_verified_d1_review(db,company_id=company_id,payroll_period_id=payroll_period_id)
    dated=await build_d1_dated_source_review(db,company_id=company_id,payroll_period_id=payroll_period_id)
    period=await db.scalar(select(PayrollPeriod).where(PayrollPeriod.company_id==company_id,PayrollPeriod.id==payroll_period_id))
    if period is None:raise PersonnelFactError('PERSONNEL_REPORT_PERIOD_NOT_FOUND')
    rows=[]
    for row in financial['rows']:
        contract=await db.scalar(select(EmploymentContract).where(EmploymentContract.company_id==company_id,
            EmploymentContract.id==row['employment_contract_id'],EmploymentContract.employee_id==row['employee_id']))
        if contract is None:raise PersonnelFactError('PERSONNEL_REPORT_CONTRACT_NOT_FOUND')
        start=max(period.start_date,contract.start_date)
        end=min(period.end_date,contract.end_date or period.end_date)
        bound=await load_personnel_reporting_facts(db,company_id=company_id,employee_id=row['employee_id'],
            date_from=start,date_to=end,employment_contract_id=contract.id,
            required_kinds=('citizenship','gender','new_workplace','nonfixed_work_time'))
        values,xml=physical_personnel_values('d1',bound)
        rows.append(dict(payroll_calculation_id=row['payroll_calculation_id'],employee_id=row['employee_id'],
            employment_contract_id=contract.id,personnel_binding=bound,values=values,physical_xml_candidates=xml))
    body=canonical(dict(schema='D1_NATIVE_PERSONNEL_SOURCE_BINDINGS_V1',company_id=company_id,
        payroll_period_id=payroll_period_id,native_financial_review=financial,native_dated_review=dated,
        rows=rows,statutory_mapping_approved=False,official_generation='BLOCKED',
        unresolved_dependencies=['D1_INSURED_CATEGORY_AND_PERIOD_ROW_MAPPING','D1_SPECIAL_SERVICE_APPLICABILITY',
            'INDEPENDENT_D1_MAPPING_APPROVAL','TAXPAYER_IDENTITY_REVIEW','D1_GENDER_ENCODING_OFFICIAL_CONFIRMATION']))
    return dict(body,source_sha256=source_hash(body))


async def bind_personnel_to_d5_event(db, *, company_id, employment_event_id):
    from app.services.payroll_d5_database_field_projection import project_persisted_d5_event
    original=await project_persisted_d5_event(db,company_id=company_id,employment_event_id=employment_event_id)
    identity=original['candidate']['identity']
    day=date.fromisoformat(identity['effective_date'])
    kinds=['citizenship']
    if identity['event_kind'] in {'hire','transfer'}:kinds.append('new_workplace')
    bound=await load_personnel_reporting_facts(db,company_id=company_id,employee_id=identity['employee_id'],
        date_from=day,date_to=day,employment_contract_id=identity['contract_id'],
        employment_event_id=employment_event_id,required_kinds=kinds)
    values,xml=physical_personnel_values('d5',bound)
    body=canonical(dict(schema='D5_NATIVE_PERSONNEL_SOURCE_BINDINGS_V1',company_id=company_id,
        employment_event_id=employment_event_id,native_event_projection=original,personnel_binding=bound,
        values=values,physical_xml_candidates=xml,statutory_mapping_approved=False,official_generation='BLOCKED',
        unresolved_dependencies=['D5_DATED_PROFESSION_CLASSIFIER_APPROVAL','INDEPENDENT_D5_MAPPING_APPROVAL',
            'TAXPAYER_IDENTITY_REVIEW']+(['WORKPLACE_CREATION_APPLICABILITY_FOR_TERMINATION'] if len(kinds)==1 else [])))
    return dict(body,source_sha256=source_hash(body))


async def bind_personnel_to_d6_sources(db, *, company_id, payroll_period_id):
    from app.services.payroll_regulatory_d5_d6_workflow import project_reviewed_d6_physical_candidates
    original=await project_reviewed_d6_physical_candidates(db,company_id=company_id,payroll_period_id=payroll_period_id)
    period=await db.scalar(select(PayrollPeriod).where(PayrollPeriod.company_id==company_id,PayrollPeriod.id==payroll_period_id))
    if period is None:raise PersonnelFactError('PERSONNEL_REPORT_PERIOD_NOT_FOUND')
    rows=[]
    for base in original['rows']:
        start=date(period.year,period.month,base['values']['start_day'])
        end=date(period.year,period.month,base['values']['end_day'])
        bound=await load_personnel_reporting_facts(db,company_id=company_id,employee_id=base['employee_id'],
            date_from=start,date_to=end,required_kinds=('citizenship',))
        values,xml=physical_personnel_values('d6',bound)
        row=deepcopy(base)
        if any(key in row['values'] and row['values'][key]!=value for key,value in values.items()):
            raise PersonnelFactError('PERSONNEL_FACT_CONFLICTS_WITH_NATIVE_D6_SOURCE')
        row['values'].update(values);row['physical_xml_candidates'].update(xml)
        row['missing_required_fields']=[key for key in row['missing_required_fields'] if key not in values]
        row['personnel_binding']=bound
        row['unresolved_dependencies']=sorted((set(row['unresolved_dependencies'])
            - {'DATED_REVIEWED_PERSONAL_ATTRIBUTES'})|{'TAXPAYER_IDENTITY_REVIEW'})
        rows.append(row)
    body=canonical(dict(schema='D6_NATIVE_PERSONNEL_SOURCE_BINDINGS_V1',company_id=company_id,
        payroll_period_id=payroll_period_id,native_projection_sha256=original['projection_sha256'],
        native_projection=original,rows=rows,statutory_mapping_approved=False,official_generation='BLOCKED',
        source_coverage=original['source_coverage'],applicability=original['applicability'],
        status='INTERNAL_DOCUMENTED_PERSONNEL_PROJECTION' if rows else original['status']))
    return dict(body,source_sha256=source_hash(body))
