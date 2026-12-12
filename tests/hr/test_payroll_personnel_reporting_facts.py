from datetime import date
from types import SimpleNamespace as Row
import pytest
from pydantic import ValidationError
from app.schemas.payroll_personnel_reporting_fact import PersonnelReportingFactCreate
from app.services.payroll_personnel_reporting_fact_service import document_digest, check_fact_chain, PersonnelFactError


def body(**changes):
    value=dict(request_key='SYNTHETIC-personnel-fact',fact_kind='citizenship',value=False,
        valid_from='2026-01-01',valid_to='2026-12-31',document=dict(document_kind='identity_document',
            document_reference='SYNTHETIC actual private identity record',issued_on='2025-12-01',received_on='2025-12-02',
            source_kind='paper_archive',archive_reference='SYNTHETIC paper archive / employee file'))
    value.update(changes);return value


@pytest.mark.parametrize('bad',[dict(value=None),dict(value=0),dict(value='false'),dict(fact_kind='gender',value=False),
    dict(fact_kind='gender',value='F'),dict(employment_contract_id=8),dict(valid_to='2025-12-31'),
    dict(supersedes_id=8),dict(fact_kind='new_workplace',value=False),dict(workplace_created_on='2026-01-01')])
def test_missing_guessed_or_mis_scoped_personnel_values_are_rejected(bad):
    with pytest.raises(ValidationError):PersonnelReportingFactCreate.model_validate(body(**bad))


def test_false_is_documented_not_a_missing_value_and_paper_has_no_fake_hash():
    data=PersonnelReportingFactCreate.model_validate(body())
    assert data.value is False and document_digest(data.document,None)==(None,0)
    with pytest.raises(PersonnelFactError):document_digest(data.document,b'SYNTHETIC fabricated copy')


@pytest.mark.parametrize('content',[b'',b'wrong pdf prefix',b'%PDF-'+b'x'*2097152])
def test_digital_copy_needs_real_bounded_matching_bytes(content):
    data=body();data['document'].update(source_kind='uploaded_copy',archive_reference=None,content_media_type='application/pdf')
    with pytest.raises(PersonnelFactError):document_digest(PersonnelReportingFactCreate.model_validate(data).document,content)


@pytest.mark.parametrize('content',[b'\xff',b'SYNTHETIC\x00private'])
def test_utf8_text_document_matches_postgresql_character_contract(content):
    data=body();data['document'].update(source_kind='uploaded_copy',archive_reference=None,content_media_type='text/plain')
    with pytest.raises(PersonnelFactError,match='MEDIA'):
        document_digest(PersonnelReportingFactCreate.model_validate(data).document,content)


def test_rejected_successor_does_not_replace_approved_fact_and_pending_branch_blocks():
    old=Row(id=1,supersedes_id=None,revision=1,valid_from=date(2026,1,1),valid_to=date(2026,12,31))
    rejected=Row(id=2,supersedes_id=1,revision=2,valid_from=old.valid_from,valid_to=old.valid_to)
    reviews={1:Row(decision='approved'),2:Row(decision='rejected')}
    request=PersonnelReportingFactCreate.model_validate(body(supersedes_id=1,correction_reason='SYNTHETIC genuine correction'))
    assert check_fact_chain(request,[old,rejected],reviews) is old
    reviews.pop(2)
    with pytest.raises(PersonnelFactError,match='PENDING'):check_fact_chain(request,[old,rejected],reviews)
