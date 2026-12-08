"""Pure native-boundary tests; genuine service/SQL acceptance remains a DB gate."""
import copy
from datetime import date
from types import SimpleNamespace
import unittest
from pydantic import ValidationError

from app.schemas.payroll_psp import PSPDocumentCreate, PSPClaimCreate, PSPClaimReviewCreate
from app.services.payroll_psp_proof import (inspect_document_content, document_proof_body, digest,
    document_manifest_entry, claim_document_manifest, claim_payload, to_verified_claim)
from app.services.payroll_psp_resolver import PSPBlocked, resolve_psp_entitlement


def document_data(**changes):
    values = dict(request_key='test-document', document_kind='application',
        subject_key='employee', issued_on='2026-01-03', received_on='2026-01-03',
        internal_registration_id='SYNTHETIC-INTERNAL-1', source_kind='uploaded_copy',
        content_media_type='text/plain')
    values.update(changes)
    return PSPDocumentCreate.model_validate(values)


def row(data=None, *, content=b'SYNTHETIC TEST APPLICATION', identifier=1):
    data = data or document_data()
    sha, size = inspect_document_content(data, content)
    body = document_proof_body(company_id=1, employee_id=2, data=data,
        content_sha256=sha, content_size=size)
    values = data.model_dump()
    values['document_kind'] = data.document_kind.value
    return SimpleNamespace(id=identifier, company_id=1, employee_id=2, **values,
        content_bytes=content, content_sha256=sha, content_size=size,
        source_evidence_snapshot=None, fingerprint=digest(body))


def claim_data(**changes):
    values = dict(request_key='SYNTHETIC-CLAIM-1', received_on='2026-01-03',
        event_kind='application', facts=dict(application_document_id=1, employer_elected=True,
            grounds=[dict(category='base')], prohibited_simultaneous_budget_income=False))
    values.update(changes)
    return PSPClaimCreate.model_validate(values)


class ProofTests(unittest.TestCase):
    def blocked(self, code, function):
        with self.assertRaises(PSPBlocked) as caught:
            function()
        self.assertEqual(caught.exception.code, code)

    def test_hash_computed_from_received_bytes_not_client_value(self):
        data = document_data()
        a = inspect_document_content(data, b'first original')[0]
        b = inspect_document_content(data, b'changed original')[0]
        self.assertNotEqual(a, b)
        with self.assertRaises(ValidationError):
            document_data(content_sha256='0' * 64)

    def test_archive_mode_accepts_no_fake_external_document_number(self):
        data = document_data(source_kind='paper_archive', archive_reference='HR archive shelf 7 item 3',
                             content_media_type=None)
        native = row(data, content=None)
        self.assertIsNone(native.document_number)
        self.assertEqual(document_manifest_entry(native)['body']['data']['archive_reference'], data.archive_reference)
        self.blocked('DOCUMENT_SOURCE_CANNOT_ACCEPT_BYTES', lambda: inspect_document_content(data, b'fake'))

    def test_archive_reference_is_required_and_source_modes_cannot_mix(self):
        with self.assertRaises(ValidationError):
            document_data(source_kind='paper_archive', content_media_type=None)
        with self.assertRaises(ValidationError):
            document_data(source_kind='uploaded_copy', existing_tax_evidence_id=8)
        with self.assertRaises(ValidationError):
            document_data(source_kind='existing_tax_evidence', existing_tax_evidence_id=8,
                          archive_reference='manufactured reference', content_media_type=None)

    def test_uploaded_bytes_media_type_and_size_must_match(self):
        data = document_data(content_media_type='application/pdf')
        self.blocked('DOCUMENT_CONTENT_TYPE_MISMATCH', lambda: inspect_document_content(data, b'not PDF'))
        self.blocked('DOCUMENT_BYTES_REQUIRED_OR_TOO_LARGE', lambda: inspect_document_content(data, None))
        self.blocked('DOCUMENT_BYTES_REQUIRED_OR_TOO_LARGE', lambda: inspect_document_content(data, b''))
        self.blocked('DOCUMENT_BYTES_REQUIRED_OR_TOO_LARGE', lambda: inspect_document_content(data, b'x' * (8388608 + 1)))
        self.assertEqual(inspect_document_content(data, b'%PDF-SYNTHETIC')[1], 14)

    def test_plain_text_rejects_non_utf8_and_null_bytes(self):
        self.blocked('DOCUMENT_TEXT_MUST_BE_UTF8', lambda: inspect_document_content(document_data(), b'\xff'))
        self.blocked('INVALID_PLAIN_TEXT_DOCUMENT', lambda: inspect_document_content(document_data(), b'\x00hi'))

    def test_manifest_has_no_private_document_bytes(self):
        native = row()
        data = claim_data()
        manifest = claim_document_manifest(data, [native], company_id=1, employee_id=2)
        self.assertNotIn('content_bytes', repr(manifest))
        self.assertNotIn('SYNTHETIC TEST APPLICATION', repr(manifest))
        self.assertEqual(manifest['documents'][0]['body']['content_sha256'], native.content_sha256)

    def test_changed_bytes_and_metadata_rejected_before_review(self):
        native = row()
        native.content_bytes = b'changed'
        self.blocked('DOCUMENT_BYTES_FINGERPRINT_MISMATCH', lambda: document_manifest_entry(native))
        native = row()
        native.received_on = date(2026, 2, 1)
        self.blocked('DOCUMENT_METADATA_FINGERPRINT_MISMATCH', lambda: document_manifest_entry(native))

    def test_claim_manifest_exact_membership_and_company_employee(self):
        data, native = claim_data(), row()
        self.blocked('DOCUMENT_MEMBERSHIP_OR_OWNERSHIP_MISMATCH',
            lambda: claim_document_manifest(data, [], company_id=1, employee_id=2))
        self.blocked('DOCUMENT_MEMBERSHIP_OR_OWNERSHIP_MISMATCH',
            lambda: claim_document_manifest(data, [native, native], company_id=1, employee_id=2))
        self.blocked('DOCUMENT_MEMBERSHIP_OR_OWNERSHIP_MISMATCH',
            lambda: claim_document_manifest(data, [native], company_id=1, employee_id=9))

    def test_claim_payload_is_exact_and_repeatable(self):
        data, native = claim_data(), row()
        manifest = claim_document_manifest(data, [native], company_id=1, employee_id=2)
        payload = claim_payload(data, manifest)
        self.assertEqual(payload, claim_payload(data, copy.deepcopy(manifest)))
        altered = copy.deepcopy(payload)
        altered['data']['facts']['employer_elected'] = False
        self.assertNotEqual(digest(payload), digest(altered))

    def test_claim_native_adapter_uses_actual_receipt_and_does_not_invent_proof(self):
        data, native = claim_data(), row()
        verified = to_verified_claim(claim_id=1, company_id=1, employee_id=2, data=data, rows=[native])
        self.assertEqual(verified.application.id, '1')
        self.assertEqual(verified.received_on, date(2026, 1, 3))
        outcome = resolve_psp_entitlement(income_month=date(2026, 9, 1), company_id=1,
                                         employee_id=2, claim=verified, incomes=())
        self.assertEqual(outcome.lawful_entitlement, 1664)

    def test_claim_review_month_does_not_force_annual_application(self):
        prior = document_data(issued_on='2025-01-03', received_on='2025-01-03')
        native = row(prior)
        data = claim_data(received_on='2025-01-03')
        verified = to_verified_claim(claim_id=1, company_id=1, employee_id=2, data=data, rows=[native])
        result = resolve_psp_entitlement(income_month=date(2026, 9, 1), company_id=1,
                                         employee_id=2, claim=verified, incomes=())
        self.assertEqual(result.lawful_entitlement, 1664)

    def test_claim_cannot_predate_real_document_receipt(self):
        data = claim_data(received_on='2025-01-03')
        self.blocked('APPLICATION_RECEIPT_MISMATCH', lambda: to_verified_claim(
            claim_id=1, company_id=1, employee_id=2, data=data, rows=[row()]))

    def test_unimplemented_withdrawal_or_restoration_is_explicit(self):
        for event_kind in ('restoration_evidence',):
            data = claim_data(event_kind=event_kind)
            self.blocked('UNIMPLEMENTED_PSP_LIFECYCLE_BRANCH', lambda: to_verified_claim(
                claim_id=1, company_id=1, employee_id=2, data=data, rows=[row()]))

    def test_new_numeric_psp_override_approval_flags_or_financial_paid_boolean_are_not_inputs(self):
        for field in ('benefit_amount', 'income_limit', 'approved', 'paid', 'verified_by'):
            payload = claim_data().model_dump(mode='json')
            payload['facts'][field] = True
            with self.assertRaises(ValidationError):
                PSPClaimCreate.model_validate(payload)

    def test_document_id_bool_and_string_are_not_native_identifiers(self):
        for identifier in (True, '2', 0, -1):
            payload = claim_data().model_dump(mode='json')
            payload['facts']['grounds'][0]['document_ids'] = [identifier]
            with self.assertRaises(ValidationError):
                PSPClaimCreate.model_validate(payload)

    def test_monetary_claim_reviewer_or_duplicate_child_are_rejected(self):
        payload = claim_data().model_dump(mode='json')
        payload['facts']['employer_elected'] = 'true'
        with self.assertRaises(ValidationError):
            PSPClaimCreate.model_validate(payload)
        with self.assertRaises(ValidationError):
            PSPClaimReviewCreate.model_validate(dict(decision='approved', review_month='2026-09-02',
                                                      review_reference='actual factual review'))


if __name__ == '__main__':
    unittest.main()
