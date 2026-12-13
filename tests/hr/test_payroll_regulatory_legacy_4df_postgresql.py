"""Synthetic archives and persisted quarter-end drafts. No accepted return is manufactured."""
from calendar import monthrange
from copy import deepcopy
from datetime import date, datetime, timezone
from hashlib import sha256
import json
import os
import xml.etree.ElementTree as ET

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.company import Company
from app.models.payroll import PayrollPeriod
from app.models.payroll_regulatory_report import PayrollRegulatoryReport, PayrollRegulatoryReportRow
from app.services.payroll_regulatory_4df_activities import ActivityEvidence
from app.services.payroll_regulatory_form_fields import FormFieldError
from app.services.payroll_regulatory_legacy_4df import review_legacy_levy, verify_legacy_levy
from app.services.payroll_regulatory_report_service import create_payroll_regulatory_report
from app.services.payroll_tax_policy_correction_source import source_hash
from test_employee_foundation import employee_engine, seed


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]


def _digest(raw):
    return sha256(raw).hexdigest()


def _json(data):
    return json.dumps(data, sort_keys=True, separators=(',', ':')).encode()


async def _draft(db, fixture, year, month, *, finalized=True, partial=False, kind='4df'):
    company = await db.get(Company, fixture['company'])
    company.edrpou = '98765432'
    period = PayrollPeriod(company_id=company.id, year=year, month=month,
        start_date=date(year, month, 2 if partial else 1),
        end_date=date(year, month, monthrange(year, month)[1]), created_by=fixture['actor'],
        status='finalized' if finalized else 'draft', finalized_by=fixture['actor'] if finalized else None,
        finalized_at=datetime.now(timezone.utc) if finalized else None)
    db.add(period)
    await db.flush()
    report = await create_payroll_regulatory_report(db, company_id=company.id,
        payroll_period_id=period.id, report_kind=kind, created_by=fixture['actor'])
    await db.commit()
    return dict(company_id=company.id, report_id=report.id)


def _records(period, *, six=True):
    common = dict(employer='98765432', period=period)
    rows = {
        'previous': dict(issued_on='2026-08-03' if six else '2021-01-21',
            amounts=dict(gross_accrued='10000.00', gross_paid='8000.00',
                         levy_accrued='150.00', levy_remitted='120.00')),
        'current': dict(issued_on='2026-09-10',
            amounts=dict(gross_accrued='11000.00', gross_paid='9000.00',
                         levy_accrued='165.00', levy_remitted='135.00')),
        'receipt': dict(received_on='2026-08-04' if six else '2021-01-22'),
        'header': dict(tax_office_code='2601', declaration=dict(
            employment_count=2, civil_contract_count=1,
            report_number=7, filing_date='2026-09-30', territorial_code='UA80000000000093317',
            director_identity='0012345678', director_name='SYNTHETIC director',
            accountant_identity='0012345679', accountant_name='SYNTHETIC accountant')),
    }
    if six:
        rows['previous']['amounts'].update(pit_accrued='1800.00', pit_remitted='1440.00')
        rows['current']['amounts'].update(pit_accrued='1980.00', pit_remitted='1620.00')
    for role, row in rows.items():
        row.update(common, role=role)
        if 'amounts' in row:
            row['layout'] = 'documented_six' if six else 'levy_only'
    return rows


def _packet(scope, period, rows, **override):
    docs = {}
    manifest = dict(**scope, schema='4df-legacy-levy-correction-v1', employer='98765432',
                    period=period, quarter=int(period[-2:]) // 3)
    for role, record in rows.items():
        source = b'SYNTHETIC archive, no regulator approval: ' + role.encode() + _json(record)
        docs[_digest(source)] = source
        extract = dict(record, document_sha256=_digest(source))
        if role == 'previous':
            prior = _digest(source)
        if role in ('receipt', 'current'):
            extract.setdefault('previous_sha256', prior)
        contents = _json(extract)
        docs[_digest(contents)] = contents
        manifest[role] = _digest(contents)
    manifest.update(override)
    raw = _json(manifest)
    return ActivityEvidence(raw, _digest(raw), docs)


def _reseal(candidate):
    candidate['document_sha256'] = _digest(candidate['xml'])
    candidate['review_sha256'] = source_hash({k: v for k, v in candidate.items()
                                              if k not in ('xml', 'review_sha256')})


async def test_twelve_dated_levy_cells_and_resealed_replacements(employee_engine):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        fixture = await seed(db)
        scope = await _draft(db, fixture, 2020, 6)
    rows = _records('2020-06')
    packet = _packet(scope, '2020-06', rows)
    args = dict(scope, packet=packet)
    async with AsyncSession(employee_engine) as db:
        result = await review_legacy_levy(db, **args)
        assert result['structure_valid'] and result['form_code'] == 'J0510411'
        assert result['official_generation'] == 'BLOCKED' and result['regulator_accepted'] is False
        assert result['statutory_mapping_approved'] is False
        assert result['source_dates'] == dict(previous='2026-08-03', receipt='2026-08-04',
                                              current='2026-09-10', filing='2026-09-30')
        expected = {
            'R0207G03A': '11000.00', 'R0207G03': '9000.00', 'R0207G04A': '1980.00',
            'R0207G04': '1620.00', 'R0207G5A': '165.00', 'R0207G5': '135.00',
            'R0208G03A': '10000.00', 'R0208G03': '8000.00', 'R0208G04A': '1800.00',
            'R0208G04': '1440.00', 'R0208G5A': '150.00', 'R0208G5': '120.00',
        }
        xml = ET.fromstring(result['xml'])
        assert xml.findtext('DECLARHEAD/C_DOC_STAN') == '3'
        assert xml.findtext('DECLARHEAD/PERIOD_MONTH') == '6'
        assert xml.findtext('DECLARHEAD/PERIOD_YEAR') == '2020'
        body = xml.find('DECLARBODY')
        assert body.findtext('HZU') == '1' and body.findtext('HFILL') == '30092026'
        assert body.findtext('HZY') == '2020' and body.findtext('HZM') == '6'
        assert not any(c.tag.startswith(('T1R', 'R01', 'T3R')) for c in body)
        assert {c.tag: c.text for c in body if c.tag.startswith('R02')} == expected == result['section_ii']
        assert await verify_legacy_levy(db, candidate=result, **args)
        for tag in expected:
            candidate = deepcopy(result)
            candidate['section_ii'][tag] = '0.01'
            tree = ET.fromstring(candidate['xml'])
            tree.find('DECLARBODY/' + tag).text = '0.01'
            candidate['xml'] = ET.tostring(tree, encoding='utf-8', xml_declaration=True)
            _reseal(candidate)
            with pytest.raises(FormFieldError, match='differs from the draft'):
                await verify_legacy_levy(db, candidate=candidate, **args)
        with pytest.raises(FormFieldError, match='draft not found'):
            await review_legacy_levy(db, **dict(args, company_id=fixture['other_company']))
        for key in ('regulator_accepted', 'statutory_mapping_approved'):
            altered = deepcopy(result)
            altered[key] = True
            _reseal(altered)
            with pytest.raises(FormFieldError):
                await verify_legacy_levy(db, candidate=altered, **args)
        assert not db.new and not db.dirty and not db.deleted
        await db.commit()
    async with AsyncSession(employee_engine) as db:
        assert await review_legacy_levy(db, **args) == result
        report = await db.get(PayrollRegulatoryReport, scope['report_id'])
        assert report.status == 'draft' and report.generated_at is None and report.generated_by is None
        assert await db.scalar(select(PayrollRegulatoryReportRow.id).where(
            PayrollRegulatoryReportRow.payroll_regulatory_report_id == report.id)) is None
        assert not db.new and not db.dirty and not db.deleted


async def test_quarter_edges_and_absent_pit_not_replaced_with_levy_or_zero(employee_engine):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        fixture = await seed(db)
        for year, month in [(2015, 3), (2017, 6), (2019, 9), (2020, 12)]:
            scope = await _draft(db, fixture, year, month)
            period = f'{year}-{month:02}'
            packet = _packet(scope, period, _records(period, six=False))
            result = await review_legacy_levy(db, **scope, packet=packet)
            assert result['draft_scope']['quarter'] == month // 3
            body = ET.fromstring(result['xml']).find('DECLARBODY')
            assert body.findtext('HZM') == str(month) and body.findtext('HZY') == str(year)
            assert len(result['section_ii']) == 8
            for prefix, levy in [('R0207', '165.00'), ('R0208', '150.00')]:
                assert body.findtext(prefix + 'G5A') == levy
                assert body.find(prefix + 'G04A') is None and body.find(prefix + 'G04') is None
        for year, month, opts in [(2014, 12, {}), (2021, 3, {}), (2026, 9, {}), (2019, 5, {}),
                                  (2018, 3, dict(partial=True)), (2019, 6, dict(finalized=False)),
                                  (2018, 9, dict(kind='d1'))]:
            scope = await _draft(db, fixture, year, month, **opts)
            period = f'{year}-{month:02}'
            with pytest.raises(FormFieldError):
                await review_legacy_levy(db, **scope, packet=_packet(scope, period, _records(period)))


async def test_missing_or_contradictory_legacy_evidence_never_generates_a_report(employee_engine):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        fixture = await seed(db)
        scope = await _draft(db, fixture, 2020, 6)
        period = '2020-06'
        rows = _records(period)
        packet = _packet(scope, period, rows)
        for digest in packet.documents:
            docs = dict(packet.documents)
            docs[digest] += b' changed'
            with pytest.raises(FormFieldError, match='bytes differ'):
                await review_legacy_levy(db, **scope,
                    packet=ActivityEvidence(packet.statement, packet.expected_sha256, docs))
        for override in [dict(quarter=1), dict(quarter=True), dict(quarter=2.0),
                         dict(report_id=scope['report_id'] + 1), dict(accepted=True),
                         dict(employer='00000000'), dict(current='0' * 64)]:
            with pytest.raises(FormFieldError):
                await review_legacy_levy(db, **scope, packet=_packet(scope, period, rows, **override))
        for change in [
            lambda r: r['previous'].update(issued_on='2020-06-29'),
            lambda r: r['previous'].update(issued_on='2020-07-01'),
            lambda r: r['previous'].update(period='2020-09'),
            lambda r: r['current'].update(issued_on='2026-08-01'),
            lambda r: r['current'].update(previous_sha256='e' * 64),
            lambda r: r['receipt'].update(received_on='2026-08-02'),
            lambda r: r['receipt'].update(previous_sha256='e' * 64),
            lambda r: r['receipt'].update(employer='12345678'),
            lambda r: r['receipt'].update(accepted=True),
            lambda r: r['header']['declaration'].update(filing_date='2026-07-16'),
            lambda r: r['header']['declaration'].update(company_name='replaced'),
            lambda r: r['current']['amounts'].update(levy_accrued='1.001'),
            lambda r: r['current']['amounts'].pop('gross_paid'),
            lambda r: r['previous']['amounts'].pop('pit_accrued'),
            lambda r: r['current'].update(amounts=dict(r['previous']['amounts'])),
        ]:
            changed = deepcopy(rows)
            change(changed)
            with pytest.raises(FormFieldError):
                await review_legacy_levy(db, **scope, packet=_packet(scope, period, changed))
        assert not db.new and not db.dirty and not db.deleted
