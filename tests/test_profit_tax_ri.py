from datetime import date

import pytest
from pydantic import ValidationError

from app.schemas.profit_tax import Calculate, SaveDraft
from app.services.profit_tax_ri import project_ri
from app.services.profit_tax_rules import ProfitTaxRuleError
from app.services.profit_tax_service import fingerprint, request_digest


def change(kind, amount=100, **kw):
    return dict(dict(kind=kind, source="Акт 110", line="рядок " + kind, amount=amount), **kw)


def facts(*adjustments, **kw):
    return Calculate(**dict(dict(period_end="2026-12-31", profile_id=1, adjustments=list(adjustments),
                                 differences_checked=True, differences_mode="all"), **kw))


def worksheet(*items, with_asset=False, waiver=False):
    args = dict(differences_mode="waiver", waiver_source="Наказ 220") if waiver else {}
    am = None
    if not waiver:
        am = dict(end="2026-12-31", company_id=1, assets=[], book_total="0", tax_total="0", a17=None)
    if with_asset:
        args["assets"] = [dict(asset_id=5, business_use=True, tax_group=4,
                               no_special_rules=True, source="Картка № 5")]
        am.update(assets=[dict(asset_id=5, tax_depreciation="4000.00")], book_total="6667",
                  tax_total="4000", a17={"tax": "4000"})
    return project_ri(facts(*items, **args), am)


@pytest.mark.parametrize("kind,code,side", [
    ("provision_create", "2.1.1", "increase"), ("provision_use", "2.2.1", "decrease"),
    ("provision_reduce", "2.2.1.1", "decrease"), ("loss", "3.2.4", "decrease"),
    ("140.4.8", "3.2.6", "decrease"), ("140.5.16", "3.1.14", "increase"),
    ("140.6.1", "3.1.16", "increase"),
])
def test_row_source_sum_and_sign(kind, code, side):
    kw = dict(grant_limit=201) if kind == "140.5.16" else {}
    ri = worksheet(change(kind, **kw), change(kind, 101, line="Рядок Б", **kw))
    assert len(ri["rows"]) == 1
    row = ri["rows"][0]
    assert (row["code"], row["side"], row["amount"]) == (code, side, "201")
    assert [s["amount"] for s in row["sources"]] == [100, 101]
    assert ri["totals"]["03"] == ("201" if side == "increase" else "-201")


def test_am_and_ri_transfer_no_double_count():
    ri = worksheet(change("140.6.3", 4000, asset_id=5), change("loss", 500),
                   change("140.6.1", 250), with_asset=True)
    assert ri["totals"] == {"01": "10917", "02": "4500", "03": "6417"}
    assert {row["code"]: row["amount"] for row in ri["rows"]} == {
        "1.1.1": "6667", "1.2.1": "4000", "3.2.4": "500", "3.1.16": "250", "3.1.17": "4000"}
    assert ri["complete"] and ri["unallocated"] == []


@pytest.mark.parametrize("item", [
    change("140.6.3", 4001, asset_id=5), change("140.6.3", 20, asset_id=6),
    change("increase"), change("decrease"), change("140.6"),
])
def test_ambiguous_or_excess_asset_adjustment_rejected(item):
    with pytest.raises(ProfitTaxRuleError):
        worksheet(item, with_asset=True)


def test_same_asset_limit_is_cumulative():
    with pytest.raises(ProfitTaxRuleError):
        worksheet(change("140.6.3", 3000, asset_id=5),
                  change("140.6.3", 1001, line="Інша", asset_id=5), with_asset=True)


@pytest.mark.parametrize("limit", [None, 99, 150, 500])
def test_same_grant_in_two_rows_cannot_reset_or_change_limit(limit):
    with pytest.raises(ProfitTaxRuleError):
        worksheet(change("140.5.16", 100, grant_limit=150),
                  change("140.5.16", 51, source="  АКТ   110 ", line="Інша", grant_limit=limit))


def test_waiver_retains_mandatory_exceptions():
    ri = worksheet(change("140.4.8", 1000), change("140.5.16", 700, grant_limit=1000),
                   change("loss", 200), change("140.6.1", 10), waiver=True)
    assert ri["net"] == "-490"
    with pytest.raises(ProfitTaxRuleError):
        worksheet(change("140.6.3", asset_id=1), waiver=True)


@pytest.mark.parametrize("item", [
    change("140.6.2"), change("1.2.1"), change("loss", grant_limit=100), change("loss", asset_id=1),
    change("140.6.3"), change("140.5.16", grant_limit=True),
])
def test_unsupported_or_misplaced_fields(item):
    with pytest.raises(ValidationError):
        facts(item)


@pytest.mark.parametrize("kind", ["provision_create", "provision_use", "provision_reduce"])
def test_waiver_excludes_ordinary_provisions(kind):
    with pytest.raises(ValidationError):
        worksheet(change(kind), waiver=True)


def test_unclassified_estimate_cannot_claim_ri():
    ri = worksheet(change("increase"), change("decrease", 10))
    assert ri["net"] == "90" and not ri["complete"] and ri["totals"] is None
    assert len(ri["unallocated"]) == 2 and not ri["rows"]


def test_pre_upgrade_request_hash_is_replayable():
    old = dict(request_key="old-test-key", replaces_id=None, reason=None, expected_digest="0"*64,
               calculation=dict(period_end=date(2026, 12, 31).isoformat(), profile_id=1,
                                adjustments=[change("loss")], differences_mode="all",
                                differences_checked=True, waiver_source=None, previous_draft_id=None))
    assert request_digest(11, SaveDraft.model_validate(old)) == fingerprint([11, old])
