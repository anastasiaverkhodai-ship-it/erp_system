"""Resolve reviewed contract-specific proof for an atomic case correction."""
from app.services.payroll_insurance_evidence_service import get_insurance_evidence

SCOPED_PACKETS=('external_employment','short_earnings','excluded_reference','minimum_salary','reference_absences')

def normalize_contract_evidence(mapping):
    if mapping is None:return None
    if not isinstance(mapping,dict) or not mapping or any(type(k) is not int or k<=0 or type(v) is not int or v<=0 for k,v in mapping.items()):
        raise ValueError('Contract evidence map requires positive integer contract and evidence IDs')
    return dict(sorted(mapping.items()))

async def correction_evidence_by_source(db, *, company_id, original, case_start, sources, insurance_evidence_id, mapping=None, allow_case_change=False):
    mapping=normalize_contract_evidence(mapping)
    case_sources=[(source,old) for source,_,old in sources if old.case_start==case_start]
    contracts={source.employment_contract_id for source,_ in case_sources}
    if mapping is not None and (set(mapping)!=contracts or mapping.get(original.employment_contract_id)!=insurance_evidence_id):
        raise ValueError('Contract evidence map must cover exactly the corrected case and match its target evidence')
    employee_ids={old.employee_id for _,old in case_sources}
    if len(employee_ids)!=1:raise ValueError('Correction evidence scope has inconsistent employees')
    result={source.id:old.id for source,_,old in sources}
    target=await get_insurance_evidence(db,company_id=company_id,evidence_id=insurance_evidence_id,lock=True)
    replacement_case_start=target.case_start if allow_case_change else case_start
    loaded={insurance_evidence_id:target}
    for source,old in case_sources:
        identifier=mapping[source.employment_contract_id] if mapping is not None else insurance_evidence_id
        if identifier not in loaded:
            loaded[identifier]=await get_insurance_evidence(db,company_id=company_id,evidence_id=identifier,lock=True)
        proof=loaded[identifier]
        if proof.status!='verified' or proof.employee_id!=old.employee_id or proof.case_start!=replacement_case_start:
            raise ValueError('Each contract requires verified evidence for the same employee and insurance case')
        for name in SCOPED_PACKETS:
            packet=getattr(proof,name)
            if packet is not None and packet.get('employment_contract_id')!=source.employment_contract_id:
                raise ValueError('Contract-scoped evidence requires a matching per-contract correction map')
        result[source.id]=identifier
    return result
