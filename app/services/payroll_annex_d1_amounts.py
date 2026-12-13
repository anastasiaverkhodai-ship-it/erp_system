"""Read-only v11 D1 differences for two complete ordinary payroll previews.

The caller reconstructs both previews and checks the receipt, company, deadline
and history. These rows alone cannot establish what was accepted or authorize
an adjustment, filing or posting.
"""
from decimal import Decimal

from app.services.payroll_regulatory_form_fields import FormFieldError, map_review_row
from app.services.payroll_regulatory_xsd_contract import FORMS


# Deliberately exclude minimum-base adjustments and historical withholding.
_COLUMNS = {
    'gross_accrued': ('T1RXXXXG16', 'R01G16'),
    'usc_base': ('T1RXXXXG17', 'R01G17'),
    'usc_accrued': ('T1RXXXXG20', 'R01G20'),
}


def _ordinary(month, values, dependencies):
    if type(values) is not dict or {'correction_marker', 'accrual_type'} & values.keys():
        raise FormFieldError('Unmarked ordinary D1 source rows required')
    source = map_review_row('d1', values, reporting_month=month)
    dependencies.update(source['unresolved_dependencies'])
    fields = source['xml_fields']
    if (values['insured_category'] != '1' or values['special_service'] != 0
            or any(values.get(k) is not None for k in (
                'sick_days', 'unpaid_leave_days', 'maternity_days', 'minimum_base_difference'))
            or any(tag not in fields for tag, _ in _COLUMNS.values())
            or month != f"{values['income_year']:04d}-{values['income_month']:02d}"):
        raise FormFieldError('Only ordinary D1 earnings of the selected month are supported')
    return {key: Decimal(fields[tag]) for key, (tag, _) in _COLUMNS.items()}


def _validate_preview(preview, count, computed):
    expected = {key: format(value, '.2f') for key, value in computed.items()}
    if (type(preview) is not dict or preview.get('form_code') != FORMS['d1']
            or preview.get('structure_valid') is not True
            or preview.get('official_generation') != 'BLOCKED'
            or preview.get('statutory_mapping_approved') is not False
            or type(preview.get('row_count')) is not int or preview['row_count'] != count
            or preview.get('totals') != expected):
        raise FormFieldError('D1 preview scope or full source totals do not reconcile')


def amount_changes(month, before, after, previous, draft):
    """Derive positive type 2/3 cells and separately signed changes without writing a report."""
    if (type(before) not in (list, tuple) or type(after) not in (list, tuple)
            or not 1 <= len(before) == len(after) <= 10000):
        raise FormFieldError('Complete position-aligned D1 statements required')
    changed, positions, seen, dependencies = [], [], set(), set()
    original, revised, physical, economic = (
        dict.fromkeys(_COLUMNS, Decimal(0)) for _ in range(4))
    for index, (old, new) in enumerate(zip(before, after, strict=True), 1):
        left = _ordinary(month, old, dependencies)
        right = _ordinary(month, new, dependencies)
        if ({k: v for k, v in old.items() if k not in _COLUMNS}
                != {k: v for k, v in new.items() if k not in _COLUMNS}):
            raise FormFieldError('D1 details and order must remain identical for monetary corrections')
        identity = old['insured_identity']
        if identity in seen:
            raise FormFieldError('Ambiguous D1 identity in the selected month')
        seen.add(identity)
        delta = {key: right[key] - left[key] for key in _COLUMNS}
        for key in _COLUMNS:
            original[key] += left[key]
            revised[key] += right[key]
        if any(delta.values()) and not (
                all(value > 0 for value in delta.values()) or all(value < 0 for value in delta.values())):
            raise FormFieldError('A single nonzero D1 direction including the USC change is required')
        # Constrain this preview to exact, unrounded ordinary 22% examples.
        # Neither the applicable rate nor a rounding rule is inferred here.
        for amounts in (left, right):
            if (not amounts['gross_accrued'] == amounts['usc_base'] > 0
                    or amounts['usc_accrued'] * 100 != amounts['usc_base'] * 22):
                raise FormFieldError('D1 source outside the exact ordinary 22% comparison')
        if not any(delta.values()):
            continue

        # Do not add a second copy of already reported employment days.
        values = {key: value for key, value in new.items() if key != 'employment_days'}
        values.update({key: format(abs(value), '.2f') for key, value in delta.items()})
        values['accrual_type'] = 2 if delta['usc_accrued'] > 0 else 3
        mapped = map_review_row('d1', values, reporting_month=month, report_type='correction',
                                correction_kind='amounts')
        dependencies.update(mapped['unresolved_dependencies'])
        cells = mapped['xml_fields']
        if ('T1RXXXXG25' in cells or 'T1RXXXXG14' in cells
                or cells.get('T1RXXXXG9') != str(values['accrual_type'])):
            raise FormFieldError('D1 monetary correction does not match the derived mechanism')
        for key, (tag, _) in _COLUMNS.items():
            value = Decimal(cells[tag])
            physical[key] += value
            economic[key] += value if cells['T1RXXXXG9'] == '2' else -value
        changed.append(cells)
        positions.append(index)

    if not changed:
        raise FormFieldError('At least one changed D1 amount required')
    _validate_preview(previous, len(before), original)
    _validate_preview(draft, len(after), revised)
    if any(economic[k] != revised[k] - original[k] for k in _COLUMNS):
        raise FormFieldError('D1 monetary movements differ from the full source totals')
    totals = {tag: format(physical[k], '.2f') for k, (_, tag) in _COLUMNS.items()}
    signed = {k: format(economic[k], '.2f') for k in _COLUMNS}
    dependencies.add('D1_CORRECTION_EMPLOYMENT_DAYS_REVIEW')
    return changed, positions, dependencies, totals, signed


def check_detail_balances(before, after):
    """Do not hide value transfers between retained people/months in detail edits.

    The row mapper already validates the two inventories and checks amounts by
    position. A genuine correction to an unseen identifier still needs source
    review. For people or months present on both sides, check their own totals.
    """
    def balances(rows):
        totals = {}
        for row in rows:
            person = row["insured_identity"]
            for key in ((person,), (person, row["income_year"], row["income_month"])):
                subtotal = totals.setdefault(key, {})
                for field in (*_COLUMNS, "minimum_base_difference"):
                    value = row.get(field)
                    if value is not None:
                        subtotal[field] = subtotal.get(field, Decimal(0)) + Decimal(value)
        return totals

    old, new = balances(before), balances(after)
    if any(old[key] != new[key] for key in old.keys() & new.keys()):
        raise FormFieldError("D1 details would transfer values between people or months")
