"""Independent examples for internal allocation, margin and P&L. No database or HTTP."""
from copy import deepcopy
from decimal import Decimal, localcontext

import pytest
from pydantic import ValidationError

from app.schemas.management import Assignment, CenterInput, ReportInput, SaveReport
from app.services.management_analysis import ManagementError, analyze, split_cents


_PERIOD = dict(start="2026-03-01", end="2026-03-31")
_DIVISION = dict(id=45, name="Продаж")
_CENTERS = {
    1: dict(id=1, kind="profit", department=_DIVISION),
    2: dict(id=2, kind="profit", department=_DIVISION),
    3: dict(id=3, kind="cost", department=None),
}
_CATEGORIES = {
    70: "revenue", 71: "other_operating_income", 73: "other_income", 90: "cogs",
    92: "administrative", 93: "selling", 94: "other_operating_expenses",
    95: "other_expenses", 98: "profit_tax",
}


def _line(n, account, value, *, original=None, entry=None):
    return dict(journal_line_id=n, journal_entry_id=entry or n, account_id=account,
                amount=value, category=_CATEGORIES[account], original_line_id=original,
                kind="income" if account < 80 else "expenses")


def _direct(account, center, behavior=None, *, line=None):
    return dict(account_id=account, journal_line_id=line, method="direct",
                targets=[dict(center_id=center)], behavior=behavior)


def _shared(account, method, behavior="fixed", weights=None):
    return dict(account_id=account, method=method, behavior=behavior, targets=[
        dict(center_id=key, weight=weight) for key, weight in (weights or {1: None, 2: None}).items()
    ])


def _report(lines, rules, *, departments=False, drafts=0, warnings=()):
    spec = ReportInput(**_PERIOD, include_departments=departments, assignments=rules)
    ledger = dict(lines=lines, draft_count=drafts, warnings=list(warnings))
    centers = deepcopy(_CENTERS)
    if not departments:
        for center in centers.values():
            center["department"] = None
    original = deepcopy((spec, ledger, centers))
    report = analyze(spec, ledger, centers)
    assert (spec, ledger, centers) == original
    return report


def test_management_statement_reconciles_income_costs_returns_and_tax_by_center_and_department():
    # 120,000 sales less a 20,000 return. Posted COGS already includes the return's reversal.
    lines = [
        _line(1, 70, "80000.00"), _line(2, 70, "40000.00"), _line(3, 70, "-20000.00"),
        _line(4, 90, "36000.00", entry=1), _line(5, 90, "24000.00", entry=2),
        _line(6, 92, "10000.00"), _line(7, 93, "5000.00"), _line(8, 94, "1000.00"),
        _line(9, 71, "2500.00"), _line(10, 73, "1500.00"),
        _line(11, 95, "500.00"), _line(12, 98, "4950.00"),
    ]
    rules = [
        _direct(70, 1), _direct(None, 2, line=2),
        _direct(90, 1, "variable"), _direct(None, 2, "variable", line=5),
        _shared(92, "revenue"), _direct(93, 1, "variable"), _direct(94, 3, "fixed"),
        _direct(71, 1), _direct(73, 1), _direct(95, 1), _direct(98, 1),
    ]
    report = _report(lines, rules, departments=True)
    assert report["reconciled"] and report["complete"] and not report["warnings"]
    assert report["entry_count"] == 10 and report["unassigned_lines"] == 0
    assert report["totals"] == dict(
        revenue="100000.00", other_operating_income="2500.00", other_income="1500.00",
        cogs="60000.00", administrative="10000.00", selling="5000.00",
        other_operating_expenses="1000.00", other_expenses="500.00", profit_tax="4950.00",
        variable="65000.00", fixed="11000.00", unclassified="0.00", indirect="10000.00",
        gross_profit="40000.00", gross_profit_pct="40.00",
        contribution="35000.00", contribution_pct="35.00",
        operating_profit="26500.00", operating_profit_pct="26.50",
        profit_before_tax="27500.00", net_profit="22550.00", net_profit_pct="22.55",
    )
    assert report["lines"][5]["parts"] == [
        dict(center_id=1, basis="60000.00", amount="6000.00"),
        dict(center_id=2, basis="40000.00", amount="4000.00"),
    ]
    assert [row["center"]["id"] for row in report["centers"]] == [1, 2, 3]
    assert [row["totals"]["net_profit"] for row in report["centers"]] == ["11550.00", "12000.00", "-1000.00"]
    assert [row["department"] for row in report["departments"]] == [_DIVISION, None]
    assert [row["totals"]["net_profit"] for row in report["departments"]] == ["23550.00", "-1000.00"]
    for key, company in report["totals"].items():
        if not key.endswith("_pct"):
            for dimension in ("centers", "departments"):
                assert sum(Decimal(row["totals"][key]) for row in report[dimension]) == Decimal(company)
    hidden = _report(lines, rules)
    assert hidden["departments"] == [] and hidden["totals"] == report["totals"]


def test_shared_costs_do_not_change_each_others_direct_cost_base_or_depend_on_input_order():
    lines = [_line(1, 92, "100.01"), _line(2, 93, "9.99"), _line(3, 94, "40.00"),
             _line(4, 90, "25.00"), _line(5, 90, "75.00")]
    rules = [_shared(92, "direct_cost"), _shared(93, "direct_cost", "variable"),
             _shared(94, "weights", weights={2: 1, 1: 3}),
             _direct(90, 1, "variable"), _direct(None, 2, "variable", line=5)]
    report = _report(lines, rules)
    reversed_input = _report(lines[::-1], rules[::-1])
    assert report["totals"] == reversed_input["totals"]
    assert report["centers"] == reversed_input["centers"]
    assert report["lines"] == reversed_input["lines"][::-1]
    a, b, c = report["lines"][:3]
    assert a["parts"] == [dict(center_id=1, basis="25.00", amount="25.00"),
                          dict(center_id=2, basis="75.00", amount="75.01")]
    assert b["parts"] == [dict(center_id=1, basis="25.00", amount="2.50"),
                          dict(center_id=2, basis="75.00", amount="7.49")]
    assert c["parts"] == [dict(center_id=1, basis="3", amount="30.00"),
                          dict(center_id=2, basis="1", amount="10.00")]
    assert report["totals"]["indirect"] == "150.00"
    assert report["totals"]["variable"] == "109.99"
    assert report["totals"]["net_profit"] == "-250.00"


def test_reversal_reuses_the_original_line_override_and_cancels_every_signed_kopeck():
    lines = [_line(2, 92, "-0.05", original=1), _line(1, 92, "0.05"), _line(3, 92, "100.00")]
    override = dict(_shared(None, "weights", weights={2: 1, 1: 1}), journal_line_id=1)
    rules = [_direct(92, 3, "fixed"), override]
    report = _report(lines, rules, departments=True)
    assert report["complete"] and report["totals"]["indirect"] == "0.00"
    assert report["totals"]["net_profit"] == "-100.00"
    assert [row["amount"] for row in report["lines"][0]["parts"]] == ["-0.03", "-0.02"]
    assert [row["amount"] for row in report["lines"][1]["parts"]] == ["0.03", "0.02"]
    assert [row["totals"]["net_profit"] for row in report["centers"]] == ["0.00", "0.00", "-100.00"]
    with pytest.raises(ManagementError, match="сторно|Сторно"):
        _report(lines, rules + [_direct(None, 3, "fixed", line=2)])


@pytest.mark.parametrize("revenue", ["0.00", "-1.01"])
def test_no_percentage_for_zero_or_negative_revenue(revenue):
    lines = [_line(1, 70, "5.00"), _line(2, 70, str(Decimal(revenue) - 5)), _line(3, 90, "3.00")]
    totals = _report(lines, [_direct(70, 1), _direct(90, 1, "variable")])["totals"]
    assert totals["revenue"] == revenue
    assert Decimal(totals["contribution"]) == Decimal(revenue) - 3
    metrics = ("gross_profit", "contribution", "operating_profit", "net_profit")
    assert all(totals[key + "_pct"] is None for key in metrics)


def test_tax_reversal_and_negative_individual_revenue_cannot_distort_weights():
    lines = [_line(1, 70, "110.00"), _line(2, 70, "-10.00"), _line(3, 92, "20.00"),
             _line(4, 98, "18.00"), _line(5, 98, "-18.00", original=4), _line(6, 98, "14.40")]
    rules = [_direct(70, 1), _direct(None, 2, line=2), _direct(98, 1)]
    with pytest.raises(ManagementError, match="База"):
        _report(lines, rules + [_shared(92, "revenue")])
    report = _report(lines, rules + [_shared(92, "weights", weights={1: 3, 2: 1})])
    assert report["complete"]
    assert report["totals"]["profit_before_tax"] == "80.00"
    assert report["totals"]["profit_tax"] == "14.40" and report["totals"]["net_profit"] == "65.60"
    assert [row["totals"]["administrative"] for row in report["centers"]] == ["15.00", "5.00"]


def test_percentage_half_up_including_negative_profit_is_independent_of_global_precision():
    with localcontext() as ctx:
        ctx.prec = 3
        lines = [_line(1, 70, "32.00"), _line(2, 90, "31.00"), _line(3, 93, "2.00")]
        totals = _report(lines, [_direct(70, 1), _direct(90, 1, "variable"), _direct(93, 1, "variable")])["totals"]
        assert totals["gross_profit_pct"] == "3.13"
        assert totals["contribution_pct"] == totals["net_profit_pct"] == "-3.13"


def test_unassigned_offsets_keep_margin_unknown_and_preserve_signed_totals_and_warnings():
    lines = [_line(1, 70, "50.00"), _line(2, 92, "7.00"), _line(3, 92, "-7.00", original=2)]
    report = _report(lines, [_direct(70, 1)], departments=True, drafts=2, warnings=["Перевірте рахунок"])
    assert report["reconciled"] and not report["complete"]
    assert report["unassigned_lines"] == report["draft_count"] == 2
    assert report["warnings"][0] == "Перевірте рахунок" and len(report["warnings"]) == 3
    assert report["centers"][-1]["center"] is report["departments"][-1]["department"] is None
    assert report["totals"]["unclassified"] == "0.00"
    assert report["totals"]["contribution"] is report["totals"]["contribution_pct"] is None
    assert report["totals"]["net_profit"] == "50.00"
    assert report["centers"][0]["totals"]["contribution"] == "50.00"


def test_empty_period_is_incomplete():
    report = _report([], [])
    assert not report["complete"] and report["warnings"]
    assert report["entry_count"] == 0 and not report["centers"]
    assert report["totals"]["net_profit"] == "0.00"
    assert report["totals"]["net_profit_pct"] is None


def test_signed_largest_remainders_conserve_amount_with_zero_weights_and_large_totals():
    assert split_cents(2, {3: 1, 2: 1, 1: 1}) == {1: 1, 2: 1, 3: 0}
    assert split_cents(1, {1: 0, 2: 1, 3: 4}) == {1: 0, 2: 0, 3: 1}
    for weights in ({4: 0, 2: 5, 3: 7}, {3: 3, 1: 999_999_997, 7: 1_000_000_000}):
        for cents in [*range(40), 999_999_999_999_999_999]:
            split = split_cents(cents, weights)
            assert sum(split.values()) == cents
            assert split == split_cents(cents, dict(reversed(weights.items())))
            assert split_cents(-cents, weights) == {key: -value for key, value in split.items()}
            for key, part in split.items():
                assert abs(part * sum(weights.values()) - cents * weights[key]) < sum(weights.values())


@pytest.mark.parametrize("weights", [{}, {1: 0, 2: 0}, {1: 5, 2: -1}])
def test_zero_or_negative_base_fails_closed(weights):
    with pytest.raises(ManagementError):
        split_cents(100, weights)


@pytest.mark.parametrize("method", ["revenue", "direct_cost"])
def test_missing_calculated_base_never_silently_splits_equally(method):
    with pytest.raises(ManagementError, match="База"):
        _report([_line(1, 92, "5.00")], [_shared(92, method)])


@pytest.mark.parametrize("bad", [
    _direct(70, 3), _direct(70, 999), _direct(70, 1, "fixed"), _shared(70, "weights", None, {1: 1, 2: 1}),
    _direct(90, 2), _direct(98, 1, "fixed"), _shared(98, "revenue", None),
    _direct(777, 1), _direct(None, 1, line=999),
])
def test_wrong_center_account_line_or_behavior_blocks_the_statement(bad):
    with pytest.raises(ManagementError):
        _report([_line(1, 70, "1.00"), _line(2, 90, "0.75"), _line(3, 98, "0.02")], [bad])


@pytest.mark.parametrize("lines", [
    [_line(1, 90, "1.001")], [_line(1, 90, "NaN")], [_line(1, 90, "Infinity")],
    [_line(1, 70, "1.00"), _line(1, 90, "1.00")],
    [dict(_line(1, 70, "1.00"), category="suspense")],
    [dict(_line(1, 70, "1.00"), kind="expenses")],
    [dict(_line(1, 90, "1.00"), kind="income")],
    [dict(_line(1, 90, "1.00"), kind="unknown")],
])
def test_invalid_ledger_inputs_cannot_produce_a_valid_report(lines):
    with pytest.raises(ManagementError):
        _report(lines, [])


@pytest.mark.parametrize("bad", [
    dict(account_id=None), dict(journal_line_id=8), dict(account_id=True), dict(account_id="70"),
    dict(targets=[]), dict(targets=[dict(center_id=1), dict(center_id=2)]), dict(method="direct_cost"),
    dict(method="weights", targets=[dict(center_id=1, weight=1), dict(center_id=1, weight=2)]),
    dict(method="weights", targets=[dict(center_id=1, weight=2), dict(center_id=2)]),
    dict(method="weights", targets=[dict(center_id=1, weight=0), dict(center_id=2, weight=1)]),
    dict(targets=[dict(center_id=1, weight=1)]), dict(amount="999.00"),
])
def test_assignment_rejects_ambiguous_source_weights_and_client_amounts(bad):
    with pytest.raises(ValidationError):
        Assignment.model_validate(_direct(70, 1) | bad)


def test_period_center_and_review_schema_disallow_duplicate_sources_and_silent_replacement():
    valid = dict(code="  київ-1 ", name="  Відділ   продажу  ", kind="profit", request_key="setup-01")
    center = CenterInput(**valid)
    assert center.code == "КИЇВ-1" and center.name == "Відділ продажу"
    for bad in (dict(replaces_id=1), dict(reason="Зміна"), dict(name="\x00тест"), dict(active=1)):
        with pytest.raises(ValidationError):
            CenterInput.model_validate(valid | bad)
    for bad in (dict(end="2026-02-28"), dict(end="2026-02-30"), dict(include_departments=1),
                dict(assignments=[_direct(70, 1), _direct(70, 2)]), dict(totals={"net_profit": "1.00"})):
        with pytest.raises(ValidationError):
            ReportInput.model_validate(_PERIOD | bad)
    with pytest.raises(ValidationError):
        SaveReport(report=ReportInput(**_PERIOD), request_key="snapshot-1", expected_digest="broken")
