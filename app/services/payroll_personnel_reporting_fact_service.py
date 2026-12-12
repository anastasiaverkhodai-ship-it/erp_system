"""Private documented facts; immutable history and independently reviewed use."""
from datetime import timedelta
from hashlib import sha256
from sqlalchemy import select
from app.models.employee import Employee
from app.models.employment_contract import EmploymentContract
from app.models.employment_event import EmploymentEvent
from app.models.payroll_personnel_reporting_fact import PayrollPersonnelReportingFact as Fact, PayrollPersonnelReportingFactReview as Review
from app.schemas.payroll_personnel_reporting_fact import PersonnelReportingFactCreate, PersonnelReportingFactReview
from app.services.payroll_mutation_guard import serialized_payroll_mutation
from app.services.payroll_tax_policy_correction_source import canonical, source_hash, snapshot_row

MAX_DOCUMENT_BYTES = 2097152
EMPLOYEE_FIELDS = ('id','company_id','tax_number','first_name','last_name','middle_name','birth_date')
CONTRACT_FIELDS = ('id','company_id','employee_id','contract_type','employment_kind','work_arrangement','start_date','end_date','status')
EVENT_FIELDS = ('id','company_id','employment_contract_id','event_type','effective_date','order_number','order_date','reversal_of_id')


class PersonnelFactError(ValueError):
    pass


def document_digest(document, content_bytes):
    if document.source_kind == 'paper_archive':
        if content_bytes is not None:
            raise PersonnelFactError('PAPER_FACT_MUST_NOT_CLAIM_UPLOADED_BYTES')
        return None, 0
    if not isinstance(content_bytes, bytes) or not 1 <= len(content_bytes) <= MAX_DOCUMENT_BYTES:
        raise PersonnelFactError('ACTUAL_DOCUMENT_COPY_REQUIRED')
    signatures = {'application/pdf': b'%PDF-', 'image/png': b'\x89PNG\r\n\x1a\n', 'image/jpeg': b'\xff\xd8\xff'}
    if document.content_media_type == 'text/plain':
        try:
            if '\x00' in content_bytes.decode('utf-8'):
                raise PersonnelFactError('INVALID_DOCUMENT_MEDIA')
        except UnicodeDecodeError as exc:
            raise PersonnelFactError('INVALID_DOCUMENT_MEDIA') from exc
    elif not content_bytes.startswith(signatures.get(document.content_media_type, b'\x00INVALID')):
        raise PersonnelFactError('INVALID_DOCUMENT_MEDIA')
    return sha256(content_bytes).hexdigest(), len(content_bytes)


def fact_payload(data, *, company_id, employee_id, document_sha256, document_size):
    body = data.model_dump(mode='json')
    body['document'].update(content_sha256=document_sha256, content_size=document_size)
    return canonical(dict(schema='payroll-personnel-reporting-fact-v1',
        company_id=company_id, employee_id=employee_id, **body))


def data_from_fact(fact):
    body = {key:value for key,value in fact.payload.items() if key not in {'schema','company_id','employee_id'}}
    body['document'] = {key:value for key,value in body['document'].items() if key not in {'content_sha256','content_size'}}
    return PersonnelReportingFactCreate.model_validate(body)


def verify_fact_integrity(fact):
    try:
        data = data_from_fact(fact)
        digest, size = document_digest(data.document, fact.document_content)
        expected = fact_payload(data, company_id=fact.company_id, employee_id=fact.employee_id,
            document_sha256=digest, document_size=size)
        typed = ('employment_contract_id','employment_event_id','fact_kind','valid_from','valid_to','supersedes_id','request_key')
        if (expected != fact.payload or source_hash(expected) != fact.fingerprint
                or source_hash(fact.source_snapshot) != fact.source_sha256
                or digest != fact.document_sha256 or size != fact.document_size
                or any(getattr(data,key) != getattr(fact,key) for key in typed)):
            raise PersonnelFactError('PERSONNEL_FACT_INTEGRITY_MISMATCH')
    except (ValueError, KeyError, TypeError) as exc:
        raise PersonnelFactError('PERSONNEL_FACT_INTEGRITY_MISMATCH') from exc
    return data


def verify_review_integrity(fact, review):
    if (review is None or review.company_id != fact.company_id or review.fact_id != fact.id
            or review.reviewed_by == fact.created_by or review.reviewed_fingerprint != fact.fingerprint
            or review.reviewed_source_sha256 != fact.source_sha256 or review.decision not in {'approved','rejected'}):
        raise PersonnelFactError('INDEPENDENT_PERSONNEL_FACT_REVIEW_REQUIRED')


async def capture_personnel_fact_source(db, *, company_id, employee_id, data):
    employee = await db.scalar(select(Employee).where(Employee.company_id == company_id,
        Employee.id == employee_id).execution_options(populate_existing=True))
    if employee is None:
        raise PersonnelFactError('PERSONNEL_FACT_EMPLOYEE_NOT_FOUND')
    contract = event = None
    if data.employment_contract_id is not None:
        contract = await db.scalar(select(EmploymentContract).where(EmploymentContract.company_id == company_id,
            EmploymentContract.employee_id == employee_id, EmploymentContract.id == data.employment_contract_id)
            .execution_options(populate_existing=True))
        if (contract is None or contract.status == 'cancelled' or data.valid_from < contract.start_date
                or contract.end_date is not None and data.valid_to > contract.end_date):
            raise PersonnelFactError('PERSONNEL_FACT_CONTRACT_APPLICABILITY_MISMATCH')
    if data.employment_event_id is not None:
        event = await db.scalar(select(EmploymentEvent).where(EmploymentEvent.company_id == company_id,
            EmploymentEvent.employment_contract_id == contract.id, EmploymentEvent.id == data.employment_event_id)
            .execution_options(populate_existing=True))
        if (event is None or event.event_type not in {'hire','transfer'} or event.reversal_of_id is not None
                or not data.valid_from <= event.effective_date <= data.valid_to
                or await db.scalar(select(EmploymentEvent.id).where(EmploymentEvent.company_id == company_id,
                    EmploymentEvent.reversal_of_id == event.id).limit(1)) is not None):
            raise PersonnelFactError('PERSONNEL_FACT_ACTIVE_EVENT_REQUIRED')
    return canonical(dict(schema='payroll-personnel-reporting-fact-source-v1', company_id=company_id,
        employee={name:getattr(employee,name) for name in EMPLOYEE_FIELDS},
        contract={name:getattr(contract,name) for name in CONTRACT_FIELDS} if contract else None,
        event={name:getattr(event,name) for name in EVENT_FIELDS} if event else None))


async def _scope(db, *, company_id, employee_id, fact_kind, contract_id):
    facts = list((await db.scalars(select(Fact).where(Fact.company_id == company_id,
        Fact.employee_id == employee_id, Fact.fact_kind == fact_kind,
        Fact.employment_contract_id.is_(None) if contract_id is None else Fact.employment_contract_id == contract_id)
        .order_by(Fact.id).execution_options(populate_existing=True))).all())
    reviews = list((await db.scalars(select(Review).where(Review.company_id == company_id,
        Review.fact_id.in_([fact.id for fact in facts])).execution_options(populate_existing=True))).all()) if facts else []
    return facts, {review.fact_id:review for review in reviews}


def _overlap(first_start, first_end, second_start, second_end):
    return first_start <= second_end and second_start <= first_end


def current_fact_states(facts, reviews, *, exclude_id=None):
    selected = [fact for fact in facts if fact.id != exclude_id]
    approved = [fact for fact in selected if fact.id in reviews and reviews[fact.id].decision == 'approved']
    superseded = {fact.supersedes_id for fact in approved if fact.supersedes_id is not None}
    leaves = [fact for fact in approved if fact.id not in superseded]
    pending = [fact for fact in selected if fact.id not in reviews]
    return leaves, pending


def check_fact_chain(data, facts, reviews, *, exclude_id=None):
    leaves, pending = current_fact_states(facts, reviews, exclude_id=exclude_id)
    by_id = {fact.id:fact for fact in facts}
    parent = by_id.get(data.supersedes_id)
    if data.supersedes_id is not None:
        if parent is None or parent not in leaves:
            raise PersonnelFactError('CURRENT_APPROVED_PERSONNEL_FACT_PARENT_REQUIRED')
        if any(fact.supersedes_id == parent.id for fact in pending):
            raise PersonnelFactError('PERSONNEL_FACT_CORRECTION_ALREADY_PENDING')
    for other in leaves + pending:
        if parent is not None and other.id == parent.id:
            continue
        spans = [(other.valid_from,other.valid_to)]
        if other in pending and other.supersedes_id in by_id:
            old = by_id[other.supersedes_id]
            spans.append((old.valid_from,old.valid_to))
        if any(_overlap(data.valid_from,data.valid_to,start,end) for start,end in spans):
            raise PersonnelFactError('OVERLAPPING_PERSONNEL_FACT_REQUIRES_EXPLICIT_CORRECTION')
    return parent


@serialized_payroll_mutation(PersonnelFactError)
async def create_personnel_reporting_fact(db, *, company_id, employee_id, data, actor_id, content_bytes=None):
    data = PersonnelReportingFactCreate.model_validate(data)
    digest, size = document_digest(data.document, content_bytes)
    payload = fact_payload(data, company_id=company_id, employee_id=employee_id,
        document_sha256=digest, document_size=size)
    fingerprint = source_hash(payload)
    prior = await db.scalar(select(Fact).where(Fact.company_id == company_id, Fact.request_key == data.request_key))
    if prior is not None:
        verify_fact_integrity(prior)
        if prior.fingerprint != fingerprint or prior.payload != payload or prior.document_content != content_bytes:
            raise PersonnelFactError('PERSONNEL_FACT_REQUEST_KEY_CONFLICT')
        return prior
    source = await capture_personnel_fact_source(db, company_id=company_id, employee_id=employee_id, data=data)
    facts, reviews = await _scope(db, company_id=company_id, employee_id=employee_id,
        fact_kind=data.fact_kind, contract_id=data.employment_contract_id)
    parent = check_fact_chain(data, facts, reviews)
    row = Fact(company_id=company_id,employee_id=employee_id,fact_kind=data.fact_kind,
        employment_contract_id=data.employment_contract_id,employment_event_id=data.employment_event_id,
        valid_from=data.valid_from,valid_to=data.valid_to,supersedes_id=data.supersedes_id,
        revision=parent.revision+1 if parent else 1,request_key=data.request_key,
        payload=payload,fingerprint=fingerprint,source_snapshot=source,source_sha256=source_hash(source),
        document_content=content_bytes,document_sha256=digest,document_size=size,created_by=actor_id)
    db.add(row);await db.flush();return row


async def get_personnel_fact(db, *, company_id, employee_id, fact_id):
    row = await db.scalar(select(Fact).where(Fact.company_id == company_id,Fact.employee_id == employee_id,
        Fact.id == fact_id).execution_options(populate_existing=True))
    if row is None:
        raise PersonnelFactError('PERSONNEL_FACT_NOT_FOUND')
    verify_fact_integrity(row)
    return row


@serialized_payroll_mutation(PersonnelFactError)
async def review_personnel_reporting_fact(db, *, company_id, employee_id, fact_id, data, actor_id):
    data = PersonnelReportingFactReview.model_validate(data)
    fact = await get_personnel_fact(db, company_id=company_id, employee_id=employee_id, fact_id=fact_id)
    if fact.created_by == actor_id:
        raise PersonnelFactError('INDEPENDENT_PERSONNEL_FACT_REVIEWER_REQUIRED')
    existing = await db.scalar(select(Review).where(Review.company_id == company_id,Review.fact_id == fact.id))
    if existing is not None:
        verify_review_integrity(fact, existing)
        if (existing.reviewed_by != actor_id or existing.decision != data.decision
                or existing.review_reference != data.review_reference):
            raise PersonnelFactError('PERSONNEL_FACT_REVIEW_ALREADY_RECORDED')
        return existing
    if data.decision == 'approved':
        request = verify_fact_integrity(fact)
        source = await capture_personnel_fact_source(db,company_id=company_id,employee_id=employee_id,data=request)
        if source != fact.source_snapshot:
            raise PersonnelFactError('PERSONNEL_FACT_SOURCE_CHANGED_BEFORE_REVIEW')
        facts,reviews = await _scope(db,company_id=company_id,employee_id=employee_id,
            fact_kind=fact.fact_kind,contract_id=fact.employment_contract_id)
        check_fact_chain(request,facts,reviews,exclude_id=fact.id)
    row = Review(company_id=company_id,fact_id=fact.id,decision=data.decision,reviewed_by=actor_id,
        review_reference=data.review_reference,reviewed_fingerprint=fact.fingerprint,
        reviewed_source_sha256=fact.source_sha256)
    db.add(row);await db.flush();return row


def fact_snapshot(fact):
    return canonical({column.name:getattr(fact,column.name) for column in fact.__table__.columns
        if column.name != 'document_content'})


async def personnel_fact_response(db, fact):
    verify_fact_integrity(fact)
    review = await db.scalar(select(Review).where(Review.company_id == fact.company_id,Review.fact_id == fact.id))
    if review is not None:
        verify_review_integrity(fact, review)
    return dict(id=fact.id,company_id=fact.company_id,employee_id=fact.employee_id,
        revision=fact.revision,supersedes_id=fact.supersedes_id,payload=fact.payload,
        fingerprint=fact.fingerprint,source_sha256=fact.source_sha256,
        document_content_available=fact.document_content is not None,
        review=snapshot_row(review) if review else None,
        statutory_mapping_approved=False,official_generation='BLOCKED')


async def load_personnel_reporting_facts(db, *, company_id, employee_id, date_from, date_to,
        required_kinds, employment_contract_id=None, employment_event_id=None):
    if (date_to < date_from or (date_to-date_from).days > 366 or not required_kinds
            or len(set(required_kinds)) != len(required_kinds)
            or set(required_kinds) - {'citizenship','gender','nonfixed_work_time','new_workplace'}):
        raise PersonnelFactError('INVALID_PERSONNEL_FACT_REPORT_SCOPE')
    output = {}
    for kind in sorted(required_kinds):
        contract_id = None if kind in {'citizenship','gender'} else employment_contract_id
        if kind in {'nonfixed_work_time','new_workplace'} and contract_id is None:
            raise PersonnelFactError('PERSONNEL_FACT_CONTRACT_SCOPE_REQUIRED')
        facts,reviews = await _scope(db,company_id=company_id,employee_id=employee_id,
            fact_kind=kind,contract_id=contract_id)
        by_id = {fact.id:fact for fact in facts}
        leaves,pending = current_fact_states(facts,reviews)
        for unresolved in pending:
            spans = [(unresolved.valid_from,unresolved.valid_to)]
            if unresolved.supersedes_id in by_id:
                parent = by_id[unresolved.supersedes_id];spans.append((parent.valid_from,parent.valid_to))
            if any(_overlap(date_from,date_to,start,end) for start,end in spans):
                raise PersonnelFactError('PERSONNEL_FACT_REVIEW_PENDING')
        applicable = [fact for fact in leaves if _overlap(date_from,date_to,fact.valid_from,fact.valid_to)]
        days = {date_from+timedelta(days=offset):[] for offset in range((date_to-date_from).days+1)}
        values,proofs = set(),[]
        for fact in applicable:
            request = verify_fact_integrity(fact);review = reviews[fact.id]
            verify_review_integrity(fact,review)
            source = await capture_personnel_fact_source(db,company_id=company_id,employee_id=employee_id,data=request)
            if source != fact.source_snapshot:
                raise PersonnelFactError('PERSONNEL_FACT_SOURCE_CHANGED_REQUIRES_CORRECTION')
            if contract_id is not None and employment_event_id is not None and fact.employment_event_id != employment_event_id:
                raise PersonnelFactError('PERSONNEL_FACT_EVENT_SCOPE_MISMATCH')
            value = (type(request.value).__name__,request.value,request.workplace_created_on)
            values.add(value)
            for day in days:
                if fact.valid_from <= day <= fact.valid_to:days[day].append(fact.id)
            proofs.append(dict(fact=fact_snapshot(fact),review=snapshot_row(review),
                covered_from=max(date_from,fact.valid_from),covered_to=min(date_to,fact.valid_to)))
        if not days or any(len(members) != 1 for members in days.values()):
            raise PersonnelFactError('COMPLETE_NONOVERLAPPING_PERSONNEL_FACT_EVIDENCE_REQUIRED')
        if len(values) != 1:
            raise PersonnelFactError('CHANGED_PERSONNEL_FACT_REQUIRES_SPLIT_REPORT_ROWS')
        _,value,created_on = next(iter(values))
        output[kind] = dict(value=value,workplace_created_on=created_on,proofs=proofs,
            date_from=date_from,date_to=date_to,status='NATIVE_FACTS_INDEPENDENTLY_REVIEWED_MAPPING_PENDING')
    return canonical(dict(schema='payroll-personnel-reporting-bindings-v1',company_id=company_id,
        employee_id=employee_id,employment_contract_id=employment_contract_id,
        employment_event_id=employment_event_id,date_from=date_from,date_to=date_to,
        facts=output,statutory_mapping_approved=False,official_generation='BLOCKED'))
