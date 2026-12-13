"""Read-only, draft-scoped v11 D1/D5/D6 comparisons for the independent review.

Only the company, reporting period and draft come from ERP in this adapter.
Declared rows, header particulars and document references remain candidates.
No official report, authority, acceptance or accounting entry is created.
"""
from datetime import date
from sqlalchemy import select

from app.models.company import Company
from app.models.payroll import PayrollPeriod
from app.models.payroll_regulatory_report import PayrollRegulatoryReport as Report
from app.services.payroll_regulatory_artifact_source import require_period
from app.services.payroll_regulatory_form_document import build_original_form_preview
from app.services.payroll_regulatory_form_fields import FormFieldError
from app.services.payroll_tax_policy_correction_source import source_hash


async def draft_preview(db, *, company_id, report_id, kind, declaration, rows,
                        tax_office_code, document_number=1):
    """Render a distinct original draft, retaining the supplied evidence fingerprint."""
    if type(kind) is not str or kind not in ('d1', 'd5', 'd6'):
        raise FormFieldError('D1, D5 or D6 draft required')
    if any(type(x) is not int or x <= 0 for x in (company_id, report_id)):
        raise FormFieldError('Invalid draft scope')
    if type(declaration) is not dict or {'company_name', 'company_tax_number'} & declaration.keys():
        raise FormFieldError('Company identity comes from the draft')
    # In all three pinned v11 schemas HTIN1 belongs only to the HZU branch.
    if 'predecessor_tax_number' in declaration:
        raise FormFieldError('A predecessor belongs only to a correction')
    # Use scalar columns. A review must not refresh or flush pending ORM edits.
    with db.no_autoflush:
        record = (await db.execute(select(
            Report.revision, PayrollPeriod.id, PayrollPeriod.status, PayrollPeriod.start_date,
            PayrollPeriod.end_date, PayrollPeriod.year, PayrollPeriod.month,
            Company.name, Company.edrpou,
        ).select_from(Report).join(Company, Company.id == Report.company_id).join(
            PayrollPeriod, (PayrollPeriod.id == Report.payroll_period_id)
            & (PayrollPeriod.company_id == Report.company_id)
        ).where(Report.id == report_id, Report.company_id == company_id, Report.report_kind == kind,
                Report.status == 'draft', Report.generated_at.is_(None), Report.generated_by.is_(None)))).one_or_none()
    if record is None:
        raise FormFieldError('Matching draft not found')
    period = record
    require_period(period)
    header = dict(declaration, company_name=record.name, company_tax_number=record.edrpou)
    month = period.start_date.strftime('%Y-%m')
    result = build_original_form_preview(kind, reporting_month=month, header=header,
        rows=rows, tax_office_code=tax_office_code, document_number=document_number,
        source_company_id=company_id)
    if date.fromisoformat(str(header['filing_date'])) < period.end_date:
        raise FormFieldError('Complete-month preview cannot predate month end')
    scope = dict(company_id=company_id, report_id=report_id, revision=record.revision,
                 kind=kind, period_id=period.id, reporting_month=month)
    result['unresolved_dependencies'] = sorted(set(result['unresolved_dependencies']) | {
        'INDEPENDENT_DECLARATION_AND_ROW_SOURCE_REVIEW'})
    return dict(result, draft_scope=scope, statutory_mapping_approved=False, regulator_accepted=False,
                input_sha256=source_hash(dict(scope=scope, header=header, rows=rows,
                    tax_office_code=tax_office_code, document_number=document_number)))


async def verify_draft_preview(db, *, candidate, **inputs):
    """Verify exact bytes and controls. The inputs must come from the reviewer's own sources."""
    expected = await draft_preview(db, **inputs)
    if (type(candidate) is not dict or type(candidate.get('xml')) is not bytes
            or candidate != expected or candidate.get('regulator_accepted') is not False
            or candidate.get('statutory_mapping_approved') is not False
            or candidate.get('structure_valid') is not True
            or type(candidate.get('row_count')) is not int
            or source_hash(candidate.get('draft_scope')) != source_hash(expected['draft_scope'])):
        raise FormFieldError('Draft preview differs from its sources')
    return True
