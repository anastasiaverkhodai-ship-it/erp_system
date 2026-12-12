"""Synthetic reviewer input is never activated or stored in the repository."""
import csv
from hashlib import sha256
import json
from pathlib import Path
import shutil

import pytest

from scripts.check_phase13_review_return import inspect_return, ReturnError, TARGET

ROOT=Path(__file__).resolve().parents[2]


@pytest.fixture
def copies(tmp_path):
    for name in ('field_review.csv','evidence_receipt.csv','review_manifest.json'):
        shutil.copyfile(ROOT/TARGET/name,tmp_path/name)
    return tmp_path


def edit(folder, action, file='field_review.csv'):
    path=folder/file
    with path.open(encoding='utf-8-sig',newline='') as stream:
        reader=csv.DictReader(stream)
        data=list(reader)
    action(data)
    with path.open('w',encoding='utf-8-sig',newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=reader.fieldnames)
        writer.writeheader()
        writer.writerows(data)


def test_empty_review_and_reordering_do_not_create_approval(copies):
    edit(copies,lambda rows:rows.reverse())
    result=inspect_return(ROOT,copies)
    assert (result['fields']['outstanding'],result['evidence']['outstanding'])==(205,7)
    assert not result['approval_written'] and result['official_generation']=='BLOCKED'


@pytest.mark.parametrize('bad', [
    lambda rows:rows.pop(),
    lambda rows:rows[0].update(candidate_sha256='0'*64),
    lambda rows:rows[1].update(review_id=rows[0]['review_id']),
    lambda rows:rows[0].update(decision='closed'),
    lambda rows:rows[0].update(positive_pg_ref='x',label='other'),
])
def test_substitution_fails_closed(copies,bad):
    edit(copies,bad)
    with pytest.raises(ReturnError):
        inspect_return(ROOT,copies)


def test_changed_template_generation_is_rejected(copies):
    with (copies/'review_manifest.json').open('ab') as f:
        f.write(b' ')
    with pytest.raises(ReturnError,match='different candidate'):
        inspect_return(ROOT,copies)


def test_approval_claim_requires_auditable_bytes_and_never_activates(copies):
    private=b'SYNTHETIC file only - not a signature'
    path=copies/'synthetic.bin'
    path.write_bytes(private)
    digest=sha256(private).hexdigest()
    def change(rows):
        rows[0].update(decision='approve',signed_decision_sha256=digest,reviewer_ref='SYNTHETIC_PRIVATE',
            applicable_from='2026-10-01',applicable_through='2026-09-30')
    edit(copies,change)
    invalid=inspect_return(ROOT,copies)
    key='d1:header:HZ'
    assert 'signed_decision_sha256_bytes_not_verified' in invalid['fields']['needs_correction'][key]
    result=inspect_return(ROOT,copies,[path])
    assert set(result['fields']['needs_correction'][key])=={
        'interval_invalid','legal_reason_and_exceptions','positive_pg_ref','negative_pg_ref'}
    assert not result['signed_identity_verified'] and result['independent_validation_required']
    assert 'SYNTHETIC_PRIVATE' not in json.dumps(result) and result['phase13']=='OPEN'
    assert not result['approval_written'] and result['official_generation']=='BLOCKED'


def test_evidence_without_document_does_not_count_as_verified(copies):
    edit(copies,lambda rows:rows[0].update(decision='approve',document_sha256='bad'),'evidence_receipt.csv')
    result=inspect_return(ROOT,copies)
    issues=result['evidence']['needs_correction']['REVIEWER']
    assert 'document_sha256_invalid' in issues and 'issuer_authority_ref' in issues
