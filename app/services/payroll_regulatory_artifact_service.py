"""Persist and retrieve exact internal XML without changing report status.

Retries return retained bytes. A new revision re-reads current sources; no old
artifact is relabelled or silently regenerated. The transaction belongs to the
caller and an official generate call remains independently blocked.
"""
from datetime import date
from hashlib import sha256
import xml.etree.ElementTree as ET
from sqlalchemy import select
from app.models.payroll_regulatory_artifact import PayrollRegulatoryArtifact as Artifact
from app.models.payroll_regulatory_report import PayrollRegulatoryReport, PayrollRegulatoryReportRow
from app.services.payroll_mutation_guard import serialized_payroll_mutation
from app.services.payroll_tax_policy_correction_source import canonical, source_hash
from app.services.payroll_regulatory_artifact_source import (
    RegulatoryArtifactError, RegulatoryArtifactNotFound, capture_regulatory_artifact_source)
from app.services.payroll_regulatory_4df_native_document import build_native_4df_preview
from app.services.payroll_regulatory_4df_native_projection import project_4df_replacement, verify_packet
from app.schemas.payroll_regulatory_artifact import RegulatoryArtifactCreate
from app.services.payroll_regulatory_artifact_financial import (
    verify_retained_financial, verify_retained_replacement,
)
from app.services.payroll_regulatory_artifact_header import verify_retained_header


def _verify_xml_period_and_type(row):
    """Check retained bytes against their own source, including prior revisions."""
    types = {'original': ('1', 'HZ'), 'new': ('2', 'HZN'), 'correction': ('3', 'HZU')}
    raw = bytes(row.xml_bytes)
    error = 'Retained XML reporting month or document type is inconsistent'
    if (not 0 < len(raw) <= 20 * 1024 * 1024 or b'\x00' in raw or b'<!DOCTYPE' in raw
            or b'<!ENTITY' in raw or row.document_type not in types):
        raise RegulatoryArtifactError(error)
    original = row.source_snapshot['original_packet']
    emitted = row.manifest['emitted_packet']
    month = original.get('income_month')
    try:
        first = date.fromisoformat(month + '-01')
        root = ET.fromstring(raw.decode('utf-8'))
    except (TypeError, ValueError, ET.ParseError) as exc:
        raise RegulatoryArtifactError(error) from exc
    if (month != first.isoformat()[:7] or row.source_snapshot.get('reporting_month', month) != month
            or original.get('report_type') != 'original' or emitted.get('report_type') != row.document_type
            or row.request.get('document_type', 'original') != row.document_type
            or any(packet.get('company_id') != row.company_id
                   or packet.get('payroll_period_id') != row.payroll_period_id
                   or packet.get('income_month') != month for packet in (original, emitted))
            or row.manifest.get('render', {}).get('document_sha256') != row.xml_sha256
            or root.tag != 'DECLAR' or [element.tag for element in root] != ['DECLARHEAD', 'DECLARBODY']):
        raise RegulatoryArtifactError(error)
    status, marker = types[row.document_type]
    expected = {
        'DECLARHEAD': {'C_DOC': 'J05', 'C_DOC_SUB': '104', 'C_DOC_VER': '11',
                       'C_DOC_STAN': status, 'PERIOD_MONTH': str(first.month),
                       'PERIOD_YEAR': str(first.year), 'PERIOD_TYPE': '1'},
        'DECLARBODY': {'HZM': str(first.month), 'HZY': str(first.year), marker: '1'},
    }
    critical = set(expected['DECLARHEAD']) | {'HZM', 'HZY', 'HZ', 'HZN', 'HZU'}
    for section in root:
        pending = expected[section.tag].copy()
        for cell in section:
            if cell.tag.rsplit('}', 1)[-1] not in critical:
                continue
            if (cell.tag not in pending or cell.attrib or len(cell)
                    or cell.text != pending.pop(cell.tag)):
                raise RegulatoryArtifactError(error)
        if pending:
            raise RegulatoryArtifactError(error)
    return root


def verify_retained_artifact(row):
    try:
        return _verify_retained_artifact(row)
    except RegulatoryArtifactError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise RegulatoryArtifactError('Malformed retained internal artifact') from exc


def _verify_retained_artifact(row):
    if (row.status != 'internal_review_only' or row.report_kind != '4df'
            or sha256(bytes(row.xml_bytes)).hexdigest() != row.xml_sha256
            or source_hash(row.source_snapshot) != row.source_sha256
            or source_hash(row.request) != row.request_sha256
            or source_hash(row.manifest) != row.artifact_sha256):
        raise RegulatoryArtifactError('Retained internal artifact integrity failed')
    if ((row.version == 1 and (row.document_type != 'original' or row.previous_artifact_id is not None or row.previous_sha256 is not None))
            or (row.version > 1 and (row.document_type not in {'new','correction'} or not row.previous_artifact_id or not row.previous_sha256))
            or row.version < 1):
        raise RegulatoryArtifactError('Retained artifact chain metadata is invalid')
    expected = dict(company_id=row.company_id,payroll_period_id=row.payroll_period_id,
        report_kind=row.report_kind,report_id=row.report_id,version=row.version,
        document_type=row.document_type,previous_artifact_id=row.previous_artifact_id,
        previous_sha256=row.previous_sha256,request_sha256=row.request_sha256,
        source_sha256=row.source_sha256,xml_sha256=row.xml_sha256)
    if (any(row.manifest.get(key) != value for key,value in expected.items())
            or row.manifest.get('schema') != 'payroll-internal-xml-artifact-v1'
            or row.manifest.get('official_generation') != 'BLOCKED'
            or row.manifest.get('statutory_mapping_approved') is not False
            or row.manifest.get('regulator_accepted') is not False
            or any(row.source_snapshot.get(key) != value for key,value in
                [('company_id',row.company_id),('payroll_period_id',row.payroll_period_id),('report_kind',row.report_kind)])):
        raise RegulatoryArtifactError('Retained artifact envelope mismatch')
    verify_packet(row.source_snapshot['original_packet'])
    verify_packet(row.manifest['emitted_packet'])
    root = _verify_xml_period_and_type(row)
    verify_retained_financial(row, root)
    verify_retained_header(row, root)
    return row


def artifact_response(row, *, created=False):
    verify_retained_artifact(row)
    return dict(id=row.id,company_id=row.company_id,payroll_period_id=row.payroll_period_id,
        report_id=row.report_id,report_kind=row.report_kind,version=row.version,
        document_type=row.document_type,previous_artifact_id=row.previous_artifact_id,
        status='INTERNAL_REVIEW_NOT_FOR_FILING',created=created,xml_sha256=row.xml_sha256,
        artifact_sha256=row.artifact_sha256,source_sha256=row.source_sha256,
        byte_length=len(row.xml_bytes),row_count=row.manifest['render']['row_count'],
        unresolved_dependencies=row.manifest['render']['unresolved_dependencies'],
        official_generation='BLOCKED',statutory_mapping_approved=False,regulator_accepted=False)


async def read_regulatory_artifact(db, *, company_id, artifact_id):
    row = await db.scalar(select(Artifact).where(Artifact.company_id==company_id,
        Artifact.id==artifact_id).execution_options(populate_existing=True))
    if row is None:
        raise RegulatoryArtifactNotFound('Internal artifact not found')
    verify_retained_artifact(row)
    current, seen = row, {row.id}
    while current.previous_artifact_id is not None:
        if current.previous_artifact_id in seen or len(seen) > 10000:
            raise RegulatoryArtifactError('Cyclic or unbounded retained artifact history')
        predecessor = await db.scalar(select(Artifact).where(Artifact.company_id==company_id,
            Artifact.id==current.previous_artifact_id).execution_options(populate_existing=True))
        if predecessor is None:
            raise RegulatoryArtifactError('Retained predecessor missing')
        verify_retained_artifact(predecessor)
        if (predecessor.artifact_sha256 != current.previous_sha256 or predecessor.version+1 != current.version
                or predecessor.payroll_period_id != row.payroll_period_id or predecessor.report_kind != row.report_kind):
            raise RegulatoryArtifactError('Retained artifact chain mismatch')
        verify_retained_replacement(predecessor, current)
        seen.add(predecessor.id)
        current = predecessor
    return row


@serialized_payroll_mutation(RegulatoryArtifactError)
async def persist_regulatory_xml_artifact(db, *, company_id, report_id, data, actor_id):
    if not isinstance(data, RegulatoryArtifactCreate):
        raise RegulatoryArtifactError('Typed internal artifact request required')
    report = await db.scalar(select(PayrollRegulatoryReport).where(PayrollRegulatoryReport.company_id==company_id,
        PayrollRegulatoryReport.id==report_id).with_for_update().execution_options(populate_existing=True))
    if report is None:
        raise RegulatoryArtifactNotFound('Regulatory report not found')
    if report.report_kind!='4df' or report.status!='draft':
        raise RegulatoryArtifactError('Native XML source adapter currently requires a draft 4DF report')
    request=canonical(dict(report_id=report_id,**data.model_dump(mode='json')))
    request_sha=source_hash(request)
    existing=await db.scalar(select(Artifact).where(Artifact.company_id==company_id,
        Artifact.payroll_period_id==report.payroll_period_id,Artifact.report_kind==report.report_kind,
        Artifact.request_key==data.request_key).execution_options(populate_existing=True))
    if existing is not None:
        # Exact retry is an immutable historical read, not a new source capture.
        row=await read_regulatory_artifact(db,company_id=company_id,artifact_id=existing.id)
        if row.request_sha256!=request_sha or row.request!=request:
            raise RegulatoryArtifactError('Idempotency key already identifies another artifact request')
        return artifact_response(row)
    if await db.scalar(select(Artifact.id).where(Artifact.company_id==company_id,Artifact.report_id==report_id)):
        raise RegulatoryArtifactError('Create a new draft report for a new immutable artifact')
    if await db.scalar(select(PayrollRegulatoryReportRow.id).where(PayrollRegulatoryReportRow.company_id==company_id,
            PayrollRegulatoryReportRow.payroll_regulatory_report_id==report_id).limit(1)):
        raise RegulatoryArtifactError('Native XML artifact cannot silently replace other draft report rows')
    latest=await db.scalar(select(Artifact).where(Artifact.company_id==company_id,
        Artifact.payroll_period_id==report.payroll_period_id,Artifact.report_kind==report.report_kind)
        .order_by(Artifact.version.desc()).limit(1).execution_options(populate_existing=True))
    if (latest.id if latest else None)!=data.previous_artifact_id:
        raise RegulatoryArtifactError('Exact latest internal artifact predecessor required')
    if latest is not None:
        verify_retained_artifact(latest)
    try:
        source=await capture_regulatory_artifact_source(db,company_id=company_id,
            payroll_period_id=report.payroll_period_id,data=data)
        original=source['original_packet']
        packet=original if latest is None else project_4df_replacement(
            latest.source_snapshot['original_packet'],original,report_type=data.document_type)
        render=build_native_4df_preview(packet,header=source['header'],tax_office_code=data.tax_office_code,
            document_number=data.document_number)
    except RegulatoryArtifactError:
        raise
    except ValueError as exc:
        raise RegulatoryArtifactError('Native report source or XML validation failed: '+str(exc)) from exc
    if render['official_generation']!='BLOCKED' or not render['structure_valid']:
        raise RegulatoryArtifactError('Invalid internal XML validation state')
    # We proved all *stored payroll* sources. Other tax activities and header
    # authority still remain unresolved; no applicability is fabricated.
    render['unresolved_dependencies']=sorted((set(render['unresolved_dependencies'])
        - {'FULL_COMPANY_REPORT_SOURCE_COVERAGE'}) | {'NONPAYROLL_COMPANY_ACTIVITY_SCOPE_REVIEW'})
    xml=render.pop('xml')
    if not 0<len(xml)<=20*1024*1024:
        raise RegulatoryArtifactError('Internal artifact byte size is out of bounds')
    source_sha=source_hash(source)
    version=latest.version+1 if latest else 1
    manifest=canonical(dict(schema='payroll-internal-xml-artifact-v1',company_id=company_id,
        payroll_period_id=report.payroll_period_id,report_id=report_id,report_kind='4df',version=version,
        document_type=data.document_type,previous_artifact_id=latest.id if latest else None,
        previous_sha256=latest.artifact_sha256 if latest else None,request_sha256=request_sha,
        source_sha256=source_sha,xml_sha256=sha256(xml).hexdigest(),emitted_packet=packet,render=render,
        official_generation='BLOCKED',statutory_mapping_approved=False,regulator_accepted=False))
    row=Artifact(company_id=company_id,payroll_period_id=report.payroll_period_id,report_id=report_id,
        report_kind='4df',version=version,document_type=data.document_type,
        previous_artifact_id=latest.id if latest else None,previous_sha256=latest.artifact_sha256 if latest else None,
        request_key=data.request_key,request=request,request_sha256=request_sha,
        source_snapshot=source,source_sha256=source_sha,manifest=manifest,artifact_sha256=source_hash(manifest),
        xml_bytes=xml,xml_sha256=sha256(xml).hexdigest(),status='internal_review_only',created_by=actor_id)
    db.add(row)
    await db.flush()
    return artifact_response(row,created=True)
