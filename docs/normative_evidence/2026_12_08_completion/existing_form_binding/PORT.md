# Existing D1/D5/D6 integration and evidence refresh,2026-12-08

Scratch only; no repo writes, DB, tests, Git, SQL or approvals. Runtime gates are ROOT-owned. This package extends existing services rather than adding a second D6 evidence implementation.

## Existing functionality confirmed

The baseline's183PENDING_APPROVAL rows mean pending normative field approval, not183missing software implementations. It already recorded68AVAILABLE_PARTIAL_SOURCE and106NO_VERIFIED_PERSISTED_BINDING; these are per-field states, not service counts.

`205_existing_implementation_evidence.json` retains all205 identities and all independent approvals pending, and enriches33field references with exact actual path/symbol/line/SHA. It confirms existing D1 source verification/USC/dates/completeness/controlled immutable snapshots; existing D5 database event-to-field candidates and history/correction/review bridges; existing independently reviewed D6 evidence lifecycle and live HR checks. One D5 workplace-date reference is explicitly only a pure optional container: the native projector does not actually populate it. No fictitious implementation credit is assigned.

## Concrete missing integration closed in scratch

`payroll_regulatory_d5_d6_workflow.py` retains all old functions and appends:

- `d6_interval_physical_fields`: exact reviewed days or decimal-hours→hours/minutes conversion. Fractions of minutes/days fail instead of rounding; cross-month intervals fail instead of prorating; actual full-month norm stays distinct from service quantity. Candidate code remains a candidate.
- `project_reviewed_d6_physical_candidates`: existing `build_verified_d5_d6_workflow`→existing reviewed `period_evidence`→existing `validate_context`→existing `bind_d6_candidates_to_live_hr`→physical interval fields. Full period evidence coverage required; real reviewed non-applicability remains traceable to reviewed records. Distinct basis intervals preserved. No new evidence tables, approvals, SQL or alternative HR guards.

Current Employee name/identity fields are traced as candidates; absent citizenship stays missing. No invented attestation date/number, seasonal flag or basis approval. Returned partial physical rows are not official rows or complete XML. A new approved D6 correction changes the current projection while the prior evidence remains immutable.

## Real format mismatch fixed

The pinned current J0510611 elementT1RXXXXG7S uses StrColumn→xs:string, not a numeric type. Current retained Order4 n1871/n1886 specifies eight positions; n1887 points to Appendix3. A primary earlier Appendix3 explicitly contains ЗПЗ013А1. Current dictionary membership/eligibility remains independently unapproved.

The existing physical mapper already accepts eight uppercase Cyrillic/Latin letters and digits, including its existing ЗПЗ013А1 test. The old liveHR candidate gate incorrectly required eight digits. `payroll_regulatory_4df_d6_evidence_gate.py` now accepts the SAME physical alphabet/length as the existing mapper, and still sets normative_mapping_approved=false, statutory_basis_approved=false, official_generation=BLOCKED. This is format compatibility, not permission to use an unknown code.

Its existing format test is meaningfully updated: bad length, lowercase, punctuation, padding and None rejected; known alphanumeric ЗПЗ013А1 plus numeric and unknown syntactically validABCDEFGH remain explicitly not approved. No bypass of live HR is used for letter-containing codes.

## Files and validation

Existing copies(merge narrow diffs against recorded baseline):

1. app/services/payroll_regulatory_d5_d6_workflow.py
2. app/services/payroll_regulatory_4df_d6_evidence_gate.py
3. tests/hr/test_payroll_regulatory_4df_d6_evidence_gate.py

New files:

4. tests/hr/test_payroll_regulatory_d6_physical_intervals.py(9purecases)
5. tests/hr/test_payroll_regulatory_d6_physical_postgresql.py(3PGcases)

PG uses existing employee_engine, D6 seed, actual create/review/correction services. Positive day/hour cases include real alphanumeric code through liveHR binding, pending rejection before independent review, exact source proofs, immutable old payloads and genuine reviewed non-applicability correction. Negative native approved1.001hours cannot silently become an integer-minute form quantity. No tests run here; static compile only. ROOT should run the modified gate tests,9newpure,3newPG plus existing D6 liveHR/form fields/XSD/workflow/evidence tests.
