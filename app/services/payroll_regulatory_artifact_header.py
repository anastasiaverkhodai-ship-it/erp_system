"""Cross-check retained 4DF v1 headers against their own immutable snapshots."""
from calendar import monthrange
from datetime import date
import re

from app.schemas.payroll_regulatory_artifact import RegulatoryArtifactCreate
from app.services.payroll_regulatory_artifact_source import RegulatoryArtifactError
from app.services.payroll_tax_policy_correction_source import source_hash


def _require(ok):
    if not ok:
        raise RegulatoryArtifactError('Retained XML header differs from its source or request')


def _employees(source, request, first, last):
    # A replacement may emit only changed workers, and combined PSP has two
    # rows per worker. Headcount always belongs to the complete current packet.
    employees = sorted(request.identity_review_ids)
    _require(source_hash(source['employee_ids']) == source_hash(employees))
    reviews = {}
    for review in source['identity_reviews']:
        employee = review['employee_id']
        _require(type(employee) is int and employee not in reviews
                 and type(review['id']) is int and review['id'] == request.identity_review_ids[employee]
                 and type(review['company_id']) is int and review['company_id'] == source['company_id']
                 and review['review_status'] == 'verified' and review['identity_kind'] == 'rnokpp'
                 and review['reviewed_at'] and review['reviewed_by'] and review['created_by']
                 and review['reviewed_by'] != review['created_by']
                 and date.fromisoformat(review['valid_from']) <= first
                 and (review['valid_to'] is None or date.fromisoformat(review['valid_to']) >= last)
                 and re.fullmatch('[0-9]{10}', review['tax_number']))
        reviews[employee] = review['tax_number']
    owners = []
    for line in source['original_packet']['rows']:
        employee = line['employee_id']
        _require(type(employee) is int and line['values']['taxpayer_identity'] == reviews[employee])
        if line['role'] == 'financial':
            owners.append(employee)
    _require(sorted(owners) == employees == sorted(reviews) and len(set(request.identity_review_ids.values())) == len(employees))
    return employees


def _verify(row, root):
    source = row.source_snapshot
    data = RegulatoryArtifactCreate.model_validate({k: v for k, v in row.request.items() if k != 'report_id'})
    _require(source_hash(row.request) == source_hash(dict(report_id=row.report_id, **data.model_dump(mode='json')))
             and data.request_key == row.request_key and data.previous_artifact_id == row.previous_artifact_id
             and data.document_type == row.document_type and source['company_id'] == row.company_id
             and source['payroll_period_id'] == row.payroll_period_id and source['report_kind'] == '4df'
             and source['schema'] == 'payroll-regulatory-artifact-source-v1'
             and source['membership'] == 'COMPLETE_STORED_COMPANY_PAYROLL_MONTH'
             and source['official_generation'] == 'BLOCKED' and source['statutory_mapping_approved'] is False)
    first = date.fromisoformat(source['reporting_month'] + '-01')
    last = first.replace(day=monthrange(first.year, first.month)[1])
    period = dict(id=row.payroll_period_id, start_date=first.isoformat(), end_date=last.isoformat(), status='finalized')
    _require(first >= date(2026, 7, 1) and data.header.filing_date >= last
             and source_hash(source['period']) == source_hash(period))
    employees = _employees(source, data, first, last)
    company = source['company']
    _require(type(company['id']) is int and company['id'] == row.company_id
             and company['name'] and company['name'] == company['name'].strip()
             and re.fullmatch('[0-9]{8}', company['edrpou']))
    declared = data.header.model_dump(mode='json', exclude_none=True)
    reference = declared.pop('source_reference')
    expected = dict(declared, company_name=company['name'], company_tax_number=company['edrpou'],
                    employment_count=len(employees), civil_contract_count=0)
    provenance = {key: dict(status='OPERATOR_DECLARATION_PENDING_AUTHORITY', source_reference=reference)
                  for key in (*declared, 'tax_office_code')}
    provenance.update(company_name=dict(status='NATIVE_COMPANY_SNAPSHOT', company_id=row.company_id),
        company_tax_number=dict(status='NATIVE_COMPANY_SNAPSHOT', company_id=row.company_id),
        employment_count=dict(status='NATIVE_CLASSIFIED_PAYROLL_EMPLOYEE_COUNT', employee_ids=employees),
        civil_contract_count=dict(status='ZERO_WITHIN_SUPPORTED_STANDARD_PAYROLL_SCOPE_ONLY'))
    _require(source_hash(source['header']) == source_hash(expected)
             and source_hash(source['header_provenance']) == source_hash(provenance))

    # Period/type markers are checked first by _verify_xml_period_and_type.
    # Preserve the v1 transport and body field names independently of renderers.
    office = data.tax_office_code
    filing = data.header.filing_date.strftime('%d%m%Y')
    head = dict(TIN=company['edrpou'], C_DOC_TYPE='0', C_DOC_CNT=str(data.document_number),
                C_REG=str(int(office[:2])), C_RAJ=str(int(office[2:])), C_STI_ORIG=office, D_FILL=filing)
    body = dict(HNAME=company['name'], HTIN=company['edrpou'], HKBOS=data.header.director_identity,
                HBOS=data.header.director_name, HKATOTTG=data.header.territorial_code,
                HNUM=str(data.header.report_number), R00G01I=str(len(employees)), R00G02I='0', HFILL=filing)
    if data.header.accountant_name is not None:
        body.update(HKBUH=data.header.accountant_identity, HBUH=data.header.accountant_name)
    reserved = set(head) | set(body) | {'HKBUH', 'HBUH'}
    period_tags = {'C_DOC', 'C_DOC_SUB', 'C_DOC_VER', 'C_DOC_STAN', 'PERIOD_MONTH', 'PERIOD_TYPE', 'PERIOD_YEAR'}
    _require(root.tag == 'DECLAR' and not root.attrib and [node.tag for node in root] == ['DECLARHEAD', 'DECLARBODY'])
    for section, pending in zip(root, (head, body), strict=True):
        _require(not section.attrib)
        for cell in section:
            if section.tag == 'DECLARHEAD' and cell.tag not in period_tags:
                _require(cell.tag in pending)
            if cell.tag.rsplit('}', 1)[-1] in reserved:
                _require(cell.tag in pending and not cell.attrib and not len(cell)
                         and cell.text == pending.pop(cell.tag))
        _require(not pending)


def verify_retained_header(row, root):
    """Read-only check. Never expose the retained person's identifiers in errors."""
    try:
        _verify(row, root)
    except RegulatoryArtifactError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        raise RegulatoryArtifactError('Retained XML header has invalid source metadata') from None
