"""Saved version replay, AM/RI links and differences by revision. No live DB."""
from copy import deepcopy
from datetime import date
from decimal import Decimal
import json

import pytest

from app.schemas.profit_tax import Calculate
from app.services.profit_tax_am import _project
from app.services.profit_tax_report import build_report
from app.services.profit_tax_ri import project_ri
from app.services.profit_tax_rules import ProfitTaxRuleError, QUARTER_ENDS, calculate_profit_tax
from app.services.profit_tax_service import fingerprint


_Q1 = date(2026, 3, 31)
_ASSET = dict(asset_id=8, tax_group=4, business_use=True, no_special_rules=True, source="Акт ОЗ-8")
_LOSS = dict(kind="loss", source="Звіт за 2025 рік", amount=5000, line="Рядок 04")


def _line(n, when, amount, dep=None):
    return dict(journal_entry_id=n, journal_line_id=n * 2, line_no=1, entry_date=when,
                account_id=10 if dep else 11, account_code="92" if dep else "702",
                debit=amount if dep else "0.00", credit="0.00" if dep else amount,
                kind="expenses" if dep else "income", amount=amount, reversal_of_id=None,
                sources={"fixed_asset_depreciation_id": dep} if dep else {})


def _view(*, revision=1, asset=False, legacy=False, change=None, waiver=False):
    end = QUARTER_ENDS[-1] if waiver else _Q1
    prior = Decimal("40000000.00" if waiver else "41000000.00")
    profile = dict(id=45, company_id=6, tax_year=2026, regime="standard_resident",
                   prior_income=str(prior), source="Звіт за 2025", revision=1, reason=None,
                   frequency="annual" if waiver else "quarterly",
                   periods=[d.isoformat() for d in ((end,) if waiver else QUARTER_ENDS)])
    data = Calculate(profile_id=45, period_end=end, differences_mode="waiver" if waiver else "all",
                     adjustments=[change] if change else [], assets=[_ASSET] if asset else [],
                     differences_checked=True, waiver_source="Рішення №1" if waiver else None)
    lines = [_line(101, "2026-01-03", "100000.00")]
    details = []
    if asset:
        months = []
        for n, day in enumerate(("2026-02-28", "2026-03-31"), 1):
            months.append(dict(period_end=day, book="3333.33", tax="2000.00",
                               journal_id=101+n, depreciation_id=n))
            lines.append(_line(101+n, day, "3333.33", dep=n))
        details.append(dict(company_id=6, asset_id=8, tax_group=4, end=end.isoformat(),
                            in_service_date="2026-01-19", source="Акт ОЗ-8", original_cost="120000.00",
                            salvage_value="0.00", tax_life_months=60, book_life_months=36,
                            purchase_line_id=90, purchase_journal_id=88, commissioning_id=6,
                            commissioning_journal_id=89, months=months, book_depreciation="6666.66",
                            tax_depreciation="4000.00", difference="2666.66"))
    am = None if waiver else _project(6, end, details)
    ri = project_ri(data, am)
    income = Decimal("100000.00")
    expense = Decimal("6666.66" if asset else "0.00")
    results = calculate_profit_tax(
        end=end, prior_income=prior, income=income, expenses=expense, differences_mode=data.differences_mode,
        increase=Decimal(ri["increase"]), decrease=Decimal(ri["decrease"]), previous_tax=Decimal(0))
    tax = str(results["tax"])
    indicators = {"01": "100000", "02": "93333" if asset else "100000", "03": ri["net"],
                  "04": str(results["taxable_result"]), "06": tax, "17": tax, "18": "0", "19": tax}
    raw = data.model_dump(mode="json")
    payload = dict(kind="internal", official_generation="BLOCKED", rules="UA-standard-2026-v2",
                   company_id=6, company_name="Тестове підприємство", profile_id=45,
                   profile=profile, period_start="2026-01-01", period_end=end.isoformat(),
                   input=raw, lines=lines, income=str(income), expenses=str(expense),
                   increase=ri["increase"], decrease=ri["decrease"], previous_tax="0",
                   result={key: str(value) for key, value in results.items()}, indicators=indicators)
    if legacy:
        payload["rules"] = "UA-standard-2026-v1"
        raw.pop("assets")
        for item in raw["adjustments"]:
            item.pop("grant_limit")
            item.pop("asset_id")
    else:
        payload.update(ri=ri, am=am)
    return dict(id=revision + 100, revision=revision, reason="Уточнення суми" if revision > 1 else None,
                payload=payload, digest=fingerprint(payload))


def test_internal_report_recomputes_tax_and_never_mutates_sources():
    view = _view(asset=True)
    origin = deepcopy(view)
    report = build_report(view)
    assert report == json.loads(json.dumps(report))
    assert report["digest"] == view["digest"]
    assert report["kind"] == "internal" and report["official_generation"] == "BLOCKED"
    assert report["indicators"] == {
        "01": "100000", "02": "93333", "03": "2667", "04": "96000",
        "06": "17280", "17": "17280", "18": "0", "19": "17280"}
    assert report["am"]["a17"]["tax"] == report["ri"]["rows"][1]["amount"] == "4000"
    assert report["previous"] is None and not report["changes"]
    assert report.pop("report_digest") == fingerprint(report)
    report["indicators"]["01"] = "0"
    report["am"]["assets"].clear()
    report["ri"]["rows"].clear()
    assert view == origin


def test_revised_report_compares_the_same_return_and_marks_missing_rows():
    old, current = _view(), _view(revision=2, asset=True)
    saved = deepcopy((old, current))
    report = build_report(current, previous=old)
    assert report["previous"]["digest"] == old["digest"]
    assert report["compared_sections"] == ["main", "RI", "AM"]
    changes = {(x["section"], x["code"], x["field"]): x for x in report["changes"]}
    assert changes["main", "19", "amount"]["delta"] == "-720"
    assert changes["RI", "1.1.1", "amount"]["previous"] is None
    assert changes["AM", "A4", "closing"]["current"] == "116000"
    assert changes["AM", "A17", "tax"]["delta"] == "4000"
    assert saved == (old, current)


@pytest.mark.parametrize("legacy", [True, False])
def test_unallocated_original_does_not_invent_zero_annexes(legacy):
    old = _view(legacy=legacy, change={**_LOSS, "kind": "decrease"})
    with pytest.raises(ProfitTaxRuleError):
        build_report(old)
    revised = build_report(_view(revision=2), previous=old)
    assert revised["compared_sections"] == ["main"]
    assert {x["section"] for x in revised["changes"]} == {"main"}
    assert next(x for x in revised["changes"] if x["code"] == "19")["delta"] == "900"


def test_annual_waiver_retains_mandatory_loss_but_no_am():
    result = build_report(_view(waiver=True, change=_LOSS))
    assert result["indicators"]["19"] == "17100"
    assert result["am"] is None and result["ri"]["rows"][0]["code"] == "3.2.4"


@pytest.mark.parametrize("path,value", [
    (("official_generation",), "READY"), (("rules",), "unsupported"),
    (("profile", "company_id"), 7), (("profile", "frequency"), "annual"),
    (("input", "differences_checked"), False), (("period_end",), "2026-06-30"),
    (("lines", 0, "amount"), "99000.00"), (("lines", 1, "journal_line_id"), 202),
    (("lines", 1, "sources", "fixed_asset_depreciation_id"), 4),
    (("lines", 2, "entry_date"), "2026-05-01"), (("expenses",), "0.00"),
    (("result", "rate"), "0.19"), (("indicators", "19"), "17100"),
    (("indicators", "03"), "0"), (("previous_tax",), "10"),
    (("am", "a17", "tax"), "0"), (("am", "assets", 0, "book_life_months"), 48),
    (("am", "assets", 0, "months", 0, "tax"), "1200.00"),
    (("am", "assets", 0, "months", 1, "journal_id"), 102),
    (("am", "rows", 0, "closing"), "0"), (("ri", "totals", "03"), "0"),
    (("ri", "rows", 0, "amount"), "0"), (("ri", "complete"), False),
])
def test_rehashed_but_inconsistent_snapshot_is_rejected(path, value):
    view = _view(asset=True)
    target = view["payload"]
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    view["digest"] = fingerprint(view["payload"])
    with pytest.raises(ProfitTaxRuleError):
        build_report(view)


@pytest.mark.parametrize("case", ["missing", "extra", "digest", "gap", "other", "different_period", "same"])
def test_previous_must_be_the_actual_preceding_revision(case):
    old, current = _view(), _view(revision=2, change=_LOSS)
    if case == "missing":
        old = None
    if case == "extra":
        current = _view()
    if case == "digest":
        old["digest"] = "0" * 64
    if case == "gap":
        current = _view(revision=3)
    if case == "other":
        old["payload"]["company_id"] = old["payload"]["profile"]["company_id"] = 100
        old["payload"]["am"]["company_id"] = 100
        old["digest"] = fingerprint(old["payload"])
    if case == "different_period":
        old = _view(waiver=True)
    if case == "same":
        current = _view(revision=2)
    with pytest.raises(ProfitTaxRuleError):
        build_report(current, previous=old)
