"""Integrity validation for pre-mapped statutory report rows.

Does not create statutory codes or authorize source mappings.
A separate trusted mapping approval remains mandatory.
"""
import hashlib
import json
from math import isfinite


class RegulatoryGeneratedIntegrityError(ValueError):
    pass


KINDS = {
    "d1": "D1",
    "4df": "4DF",
    "d5": "D5",
    "d6": "D6",
}


def _unique_keys(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Ambiguous statutory row")
    return result


def _finite(value):
    result = float(value)
    if not isfinite(result):
        raise ValueError("Non-finite statutory value")
    return result


def validate_mapped_report_rows(
    *,
    report_kind,
    company_id,
    period_id,
    rows,
    approved_mapping_ids,
    expected_source_ids=None,
):
    if type(report_kind) is not str or report_kind not in KINDS:
        raise RegulatoryGeneratedIntegrityError(
            "Unsupported report kind"
        )

    if any(type(x) is not int or x <= 0 for x in (company_id, period_id)):
        raise RegulatoryGeneratedIntegrityError("Invalid report scope")

    if not rows:
        raise RegulatoryGeneratedIntegrityError(
            "No statutory rows available"
        )

    if not approved_mapping_ids or any(
        type(item) is not int or item <= 0 for item in approved_mapping_ids
    ):
        raise RegulatoryGeneratedIntegrityError(
            "No independently approved normative mapping"
        )

    expected_prefix = KINDS[report_kind] + "_"
    seen = set()
    source_digests = {}
    slices_by_source = {}
    previous_number = 0
    fingerprints = []

    for row in rows:
        if type(row.company_id) is not int or row.company_id != company_id:
            raise RegulatoryGeneratedIntegrityError(
                "Cross-company report row"
            )

        if type(row.row_no) is not int or row.row_no != previous_number + 1:
            raise RegulatoryGeneratedIntegrityError(
                "Non-contiguous report row numbering"
            )
        previous_number = row.row_no

        if (
            type(row.row_code) is not str
            or not row.row_code.startswith(expected_prefix)
            or not row.row_code.removeprefix(expected_prefix).strip()
            or row.row_code != row.row_code.strip()
            or row.row_code == "SOURCE_EVIDENCE_V1"
            or row.row_code.endswith("_EVIDENCE_V1")
            or row.row_code.endswith("_REVIEWED_SOURCE_V1")
        ):
            raise RegulatoryGeneratedIntegrityError(
                "Internal source evidence is not a statutory row"
            )

        try:
            if type(row.payload_json) is not str:
                raise ValueError("Expected text")
            raw = row.payload_json.encode("utf-8")
            payload = json.loads(row.payload_json, object_pairs_hook=_unique_keys,
                                 parse_constant=_finite, parse_float=_finite)
        except (ValueError, TypeError, RecursionError) as exc:
            raise RegulatoryGeneratedIntegrityError(
                "Invalid statutory row payload"
            ) from exc

        if not isinstance(payload, dict):
            raise RegulatoryGeneratedIntegrityError(
                "Statutory row must be a JSON object"
            )

        if (
            type(payload.get("company_id")) is not int
            or type(payload.get("payroll_period_id")) is not int
            or payload.get("company_id") != company_id
            or payload.get("payroll_period_id") != period_id
            or payload.get("report_kind") != report_kind
        ):
            raise RegulatoryGeneratedIntegrityError(
                "Report source identity mismatch"
            )

        mapping_id = payload.get("normative_mapping_id")
        if (
            type(mapping_id) is not int
            or mapping_id not in approved_mapping_ids
        ):
            raise RegulatoryGeneratedIntegrityError(
                "Unapproved normative mapping"
            )

        source_id = payload.get("source_id")
        if type(source_id) is not int or source_id <= 0:
            raise RegulatoryGeneratedIntegrityError(
                "Verified source identifier required"
            )

        slice_number = payload.get("slice_number")
        slice_count = payload.get("slice_count")

        if "slice_number" not in payload and "slice_count" not in payload:
            key = (row.row_code, source_id)
            if key in seen or key in slices_by_source:
                raise RegulatoryGeneratedIntegrityError(
                    "Duplicate statutory row source"
                )
        else:
            if (
                report_kind != "4df"
                or type(slice_number) is not int
                or type(slice_count) is not int
                or slice_count < 1
                or not 1 <= slice_number <= slice_count
            ):
                raise RegulatoryGeneratedIntegrityError(
                    "Invalid dated statutory slice"
                )

            key = (row.row_code, source_id, slice_number)

            group_key = (row.row_code, source_id)
            if group_key in seen:
                raise RegulatoryGeneratedIntegrityError("Duplicate statutory row source")
            group = slices_by_source.setdefault(
                group_key,
                {"count": slice_count, "numbers": set()},
            )

            if group["count"] != slice_count:
                raise RegulatoryGeneratedIntegrityError(
                    "Inconsistent dated slice count"
                )

            group["numbers"].add(slice_number)

        if key in seen:
            raise RegulatoryGeneratedIntegrityError(
                "Duplicate statutory row source"
            )

        seen.add(key)

        source_fingerprint = payload.get("source_sha256")
        if (
            not isinstance(source_fingerprint, str)
            or len(source_fingerprint) != 64
            or any(c not in "0123456789abcdef"
                   for c in source_fingerprint)
        ):
            raise RegulatoryGeneratedIntegrityError(
                "Source fingerprint required"
            )

        if source_digests.setdefault(source_id, source_fingerprint) != source_fingerprint:
            raise RegulatoryGeneratedIntegrityError("Inconsistent source fingerprint")
        fingerprints.append(hashlib.sha256(raw).hexdigest())

    if not fingerprints:
        raise RegulatoryGeneratedIntegrityError("No statutory rows available")
    if expected_source_ids is not None:
        expected = tuple(expected_source_ids)
        if (any(type(i) is not int or i <= 0 for i in expected)
                or len(expected) != len(set(expected)) or set(expected) != set(source_digests)):
            raise RegulatoryGeneratedIntegrityError("Statutory source inventory mismatch")

    for group in slices_by_source.values():
        # All numbers were bounded and unique. Do not allocate a range based
        # on an untrusted count in the document.
        if len(group["numbers"]) != group["count"]:
            raise RegulatoryGeneratedIntegrityError(
                "Incomplete dated statutory slice sequence"
            )

    return tuple(fingerprints)
