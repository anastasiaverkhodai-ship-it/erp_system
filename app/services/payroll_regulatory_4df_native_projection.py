"""Join existing financial/identity groups with immutable native PSP evidence.

Every row is an INTERNAL candidate. A gross-payment candidate must have its own
source references; net disbursements are never promoted to gross income paid.
The combined 02/04 layout is explicitly pending current normative verification.
"""
from copy import deepcopy
from decimal import Decimal as D
import re
from app.services.payroll_regulatory_form_fields import FormFieldError, _money
from app.services.payroll_tax_policy_correction_source import source_hash

MONEY_FIELDS = ('gross_accrued', 'gross_paid', 'pit_accrued', 'pit_remitted', 'levy_accrued', 'levy_remitted')


def verify_packet(packet):
    if type(packet) is not dict or packet.get('schema') != '4df-native-preview-v1':
        raise FormFieldError('Native 4DF projection packet required')
    body = {key: value for key, value in packet.items() if key != 'packet_sha256'}
    if (source_hash(body) != packet.get('packet_sha256') or packet.get('official_generation') != 'BLOCKED'
            or packet.get('statutory_mapping_approved') is not False):
        raise FormFieldError('Native 4DF packet integrity mismatch')
    return body


def _seal(body):
    return dict(body, packet_sha256=source_hash(body))


def project_native_4df(*, company_id, payroll_period_id, income_month, financial_groups,
                       psp_proofs, gross_payment_candidates=None):
    """Produce explicit source-bound candidates, retaining unknown values as None.

    This version supports one complete employee/month group with income code101.
    Other income codes need their own dated classifications, not a PSP guess.
    Existing reviewed financial groups and reviewed identities are accepted as
    upstream internal evidence, not promoted to approved statutory mappings.
    """
    if not financial_groups or len(financial_groups) != len(psp_proofs):
        raise FormFieldError('Complete financial and PSP employee sets required')
    payments = gross_payment_candidates or {}
    proofs, used = {}, set()
    for proof in psp_proofs:
        body = {key: value for key, value in proof.items() if key != 'proof_sha256'}
        if (proof.get('schema') != '4df-native-psp-proof-v1' or source_hash(body) != proof.get('proof_sha256')
                or proof.get('official_generation') != 'BLOCKED' or proof['employee_id'] in proofs):
            raise FormFieldError('Invalid or duplicate native PSP source proof')
        proofs[proof['employee_id']] = proof
    rows, missing, dependencies = [], [], {'INDEPENDENT_4DF_MAPPING_APPROVAL',
        'REPORT_HEADER_SOURCE_BINDING', 'SECTION_II_III_ACTIVITY_APPLICABILITY'}
    source_totals = {field: D(0) for field in MONEY_FIELDS}
    source_totals['gross_paid'] = None
    if payments and set(payments) != set(proofs):
        raise FormFieldError('Gross-payment candidates must cover the exact employee set')
    if payments:
        source_totals['gross_paid'] = D(0)
        dependencies.add('PERSISTED_GROSS_PAYMENT_SOURCE_BINDING')
    for group in sorted(financial_groups, key=lambda row: row['employee_id']):
        employee = group['employee_id']
        proof = proofs.get(employee)
        if employee in used or proof is None:
            raise FormFieldError('Duplicate or unmatched 4DF employee group')
        used.add(employee)
        for field, value in [('company_id', company_id), ('payroll_period_id', payroll_period_id), ('income_month', income_month)]:
            if group.get(field) != value or proof.get(field) != value:
                raise FormFieldError('4DF source scope mismatch')
        if sorted(group.get('payroll_calculation_ids', [])) != proof['calculation_ids']:
            raise FormFieldError('4DF source must include every native PSP peer')
        if group.get('reviewed_category_code') != '101':
            raise FormFieldError('Native PSP projection requires separately classified income101')
        if (_money(group['gross_accrued'], 'gross_accrued') != _money(proof['gross_accrued'], 'gross_accrued')
                or _money(group['pit_accrued'], 'pit_accrued') != _money(proof['pit_accrued'], 'pit_accrued')):
            raise FormFieldError('4DF financial group disagrees with native statutory sources')
        if not re.fullmatch('[0-9a-f]{64}', group.get('source_fingerprint', '')):
            raise FormFieldError('Financial group fingerprint required')
        identity = group.get('taxpayer_identity', {})
        if not identity.get('tax_number') or not identity.get('evidence_reference') or not identity.get('reviewed_by'):
            raise FormFieldError('Existing reviewed taxpayer identity required')
        values = {field: _money(group[field], field) for field in MONEY_FIELDS if field != 'gross_paid'}
        values.update(taxpayer_identity=identity['tax_number'], income_code='101', gross_paid=None)
        provenance = dict(financial_group_sha256=group['source_fingerprint'],
            identity_evidence_reference=identity['evidence_reference'], psp_proof_sha256=proof['proof_sha256'],
            decision_id=proof['decision_id'], calculation_ids=proof['calculation_ids'],
            gross_payment_source=None, source_rule_anchors={
                'gross_accrued': ['n1769', 'n1770', 'n1771'], 'gross_paid': ['n1772', 'n1773'],
                'pit_accrued': ['n1774'], 'pit_remitted': ['n1775'],
                'levy_accrued': ['n1776'], 'levy_remitted': ['n1777'],
                'tax_relief_code': ['n1787', 'n1788']})
        if employee in payments:
            payment = payments[employee]
            if (payment.get('income_month') != income_month or not payment.get('source_references')
                    or not all(type(ref) is str and ref.strip() for ref in payment['source_references'])
                    or not re.fullmatch('[0-9a-f]{64}', payment.get('source_fingerprint', ''))):
                raise FormFieldError('Separate gross-income payment source candidate required')
            values['gross_paid'] = _money(payment['gross_paid'], 'gross_paid')
            provenance['gross_payment_source'] = deepcopy(payment)
            # This input is not a native persisted approval and remains explicit.
            provenance['gross_payment_source_status'] = 'CANDIDATE_UNVERIFIED_PERSISTED_BINDING'
        else:
            missing.append(dict(employee_id=employee, field='gross_paid',
                reason='NET_DISBURSEMENT_DOES_NOT_ESTABLISH_GROSS_INCOME_PAID'))
            dependencies.add('GROSS_PAYMENT_AND_TIMELY_SALARY_PERIOD_ATTRIBUTION')
        for field in MONEY_FIELDS:
            if values[field] is not None:
                source_totals[field] += D(values[field])
        codes = proof['candidate_codes']
        if codes not in ([], ['01'], ['02'], ['03'], ['04'], ['02', '04']):
            raise FormFieldError('Unsupported native PSP candidate code set')
        dependencies.update(proof['unresolved_dependencies'])
        dependencies.add('DATED_101_INCOME_CLASSIFICATION_APPROVAL')
        first = dict(values)
        if codes:
            first['tax_relief_code'] = codes[0]
        rows.append(dict(employee_id=employee, role='financial', values=first, provenance=provenance))
        if len(codes) == 2:
            # No invented zero amounts. One physical financial row owns all six
            # monetary cells. Extra code row remains a visibly unapproved layout.
            rows.append(dict(employee_id=employee, role='additional_relief_candidate',
                values=dict(taxpayer_identity=values['taxpayer_identity'], income_code='101', tax_relief_code=codes[1]),
                provenance=dict(provenance, layout_status='PENDING_CURRENT_NORMATIVE_DECISION')))
    if used != set(proofs):
        raise FormFieldError('Unused native PSP proofs')
    return _seal(dict(schema='4df-native-preview-v1', company_id=company_id,
        payroll_period_id=payroll_period_id, income_month=income_month, report_type='original',
        rows=rows, missing_fields=missing,
        source_totals={key: format(value, '.2f') if value is not None else None for key, value in source_totals.items()},
        unresolved_dependencies=sorted(dependencies),
        status='INCOMPLETE_INTERNAL_PREVIEW' if missing else 'INTERNAL_CANDIDATE_NOT_FOR_FILING',
        statutory_mapping_approved=False, official_generation='BLOCKED'))


def project_4df_replacement(previous, replacement, *, report_type='correction'):
    """Produce exact old/new rows and signed financial delta, without claiming acceptance.

    Retained packets are internal source witnesses. Authentic accepted-report
    lineage is still required before official correction generation is possible.
    """
    old, new = verify_packet(previous), verify_packet(replacement)
    if report_type not in {'new', 'correction'} or old['report_type'] != 'original' or new['report_type'] != 'original':
        raise FormFieldError('Original source packets and explicit correction type required')
    if any(old[key] != new[key] for key in ('company_id', 'payroll_period_id', 'income_month')):
        raise FormFieldError('Correction source scope mismatch')
    if old['missing_fields'] or new['missing_fields']:
        raise FormFieldError('Complete monetary source packets required for correction')
    def by_employee(packet):
        result = {}
        for row in packet['rows']:
            result.setdefault(row['employee_id'], []).append(row)
        return result
    before, after = by_employee(old), by_employee(new)
    rows = []
    delta = {key: D(0) for key in MONEY_FIELDS}
    for employee in sorted(set(before) | set(after)):
        a, b = before.get(employee, []), after.get(employee, [])
        if [r['values'] for r in a] == [r['values'] for r in b]:
            continue
        for originals, marker in ((a, 1), (b, 0)):
            for source in originals:
                row = deepcopy(source)
                row['values']['correction_marker'] = marker
                row['provenance']['retained_packet_sha256'] = previous['packet_sha256'] if marker else replacement['packet_sha256']
                rows.append(row)
                for key in MONEY_FIELDS:
                    if key in row['values']:
                        delta[key] += D(row['values'][key]) * (-1 if marker else 1)
    if not rows:
        raise FormFieldError('Correction has no changed rows')
    expected = {key: D(new['source_totals'][key]) - D(old['source_totals'][key]) for key in MONEY_FIELDS}
    if delta != expected:
        raise FormFieldError('Correction row delta does not reconcile with source snapshots')
    return _seal(dict(schema='4df-native-preview-v1', company_id=old['company_id'],
        payroll_period_id=old['payroll_period_id'], income_month=old['income_month'], report_type=report_type,
        rows=rows, missing_fields=[], source_totals={key: format(value, '.2f') for key, value in delta.items()},
        source_totals_basis='SIGNED_CORRECTION_DELTA_NOT_XML_ROW_TOTAL',
        previous_packet_sha256=previous['packet_sha256'], replacement_packet_sha256=replacement['packet_sha256'],
        unresolved_dependencies=sorted(set(old['unresolved_dependencies']) | set(new['unresolved_dependencies'])
            | {'AUTHENTIC_ACCEPTED_REPORT_ROW_LINEAGE', 'CORRECTION_HEADER_AND_TOTALS_APPROVAL'}),
        status='INTERNAL_CANDIDATE_NOT_FOR_FILING', statutory_mapping_approved=False, official_generation='BLOCKED'))
