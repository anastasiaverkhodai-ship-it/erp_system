"""Offline number mapping, checked against build_report and the two retained DPS schemas."""
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest

from app.schemas.profit_tax import Calculate
from app.services.profit_tax_am import _project
from app.services.profit_tax_report import build_report
from app.services.profit_tax_ri import project_ri
from app.services.profit_tax_rules import ProfitTaxRuleError, calculate_profit_tax
from app.services.profit_tax_service import fingerprint
from app.services.profit_tax_xml_fields import map_fields
from test_profit_tax_report import _LOSS, _view


def _report(*, changes=(), group=None, previous=None):
    """Reuse the verified ledger and run the actual calculations for the changed inputs."""
    draft = _view(asset=group is not None)
    p = draft["payload"]
    raw = p["input"]
    if previous is not None:
        raw.update(period_end="2026-06-30", previous_draft_id=19)
        p.update(period_end=raw["period_end"], previous_tax=str(previous))
    raw["adjustments"] = [
        dict(source="Тестова підстава", line=f"Позиція {i}", **item)
        for i, item in enumerate(changes)
    ]
    assets = p["am"]["assets"]
    if group:
        assets[0]["tax_group"] = raw["assets"][0]["tax_group"] = group
        if group == 6:
            assets[0].update(tax_life_months=48, tax_depreciation="5000.00", difference="1666.66")
            for month in assets[0]["months"]:
                month["tax"] = "2500.00"
    data = Calculate.model_validate(raw)
    p["input"] = data.model_dump(mode="json")
    p["am"] = _project(p["company_id"], data.period_end, assets)
    p["ri"] = ri = project_ri(data, p["am"])
    p.update(increase=ri["increase"], decrease=ri["decrease"])
    values = calculate_profit_tax(
        end=data.period_end, prior_income=Decimal(p["profile"]["prior_income"]),
        income=Decimal(p["income"]), expenses=Decimal(p["expenses"]), differences_mode="all",
        increase=Decimal(p["increase"]), decrease=Decimal(p["decrease"]), previous_tax=Decimal(p["previous_tax"]))
    p["result"] = result = {k: str(v) for k, v in values.items()}
    p["indicators"].update({"03": ri["net"], "04": result["taxable_result"], "06": result["tax"],
                            "17": result["tax"], "18": p["previous_tax"], "19": result["tax_due"]})
    draft["digest"] = fingerprint(p)
    return build_report(draft)


def test_no_fictitious_annex_or_previous_period_and_no_mutation():
    report = build_report(_view())
    original = deepcopy(report)
    fields = map_fields(report)
    assert fields == {"main": {"R001G3": "100000", "R002G3": "100000", "R004G3": "100000",
                               "R006G1": "18.00", "R006G3": "18000", "R017G3": "18000",
                               "R019G3": "18000"}, "am": None, "ri": None}
    fields["main"].clear()
    assert report == original


def test_revised_annual_waiver_retains_loss_only_without_filing_correction_fields():
    report = build_report(_view(waiver=True, revision=2, change=_LOSS), previous=_view(waiver=True))
    fields = map_fields(report)
    assert report["changes"]
    assert fields["ri"] == {"R0324G3": "5000", "R002G3": "5000", "R003G3": "-5000"}
    assert fields["am"] is None
    assert fields["main"]["R003G3"] == "-5000" and fields["main"]["HD6"] == "1"
    assert fields["main"]["R019G3"] == fields["main"]["R017G3"] == "17100"
    assert {"R018G3", "HD8", *(f"R0{n}G3" for n in range(26, 48))}.isdisjoint(fields["main"])


def test_supported_changes_with_zero_net_keep_their_amounts():
    changes = [dict(kind="provision_create", amount=150), dict(kind="provision_reduce", amount=50),
               dict(kind="provision_use", amount=100), dict(kind="140.4.8", amount=300),
               dict(kind="140.5.16", amount=200, grant_limit=300), dict(kind="140.6.1", amount=100)]
    fields = map_fields(_report(changes=changes))
    assert fields["ri"] == {"R0211G3": "150", "R02211G3": "50", "R0221G3": "100",
                             "R0326G3": "300", "R03114G3": "200", "R03116G3": "100",
                             "R001G3": "450", "R002G3": "450", "R003G3": "0"}
    assert fields["main"]["R003G3"] == "0" and fields["main"]["HD6"] == "1"
    assert "HD8" not in fields["main"] and fields["am"] is None


@pytest.mark.parametrize("group,tax,closing", [(4, "4000", "116000"), (5, "4000", "116000"), (6, "5000", "115000")])
def test_three_asset_groups_carry_into_am_and_ri(group, tax, closing):
    fields = map_fields(_report(group=group, changes=[dict(kind="140.6.3", amount=900, asset_id=8)]))
    assert fields["am"] == {
        f"R010{group}G3": "0", f"R010{group}G4": closing, f"R010{group}G5": tax,
        "R0117G3": "0", "R0117G4": closing, "R0117G5": tax, "R00121G3": tax,
    }
    assert fields["ri"]["R0111G3"] == "6667"
    assert fields["ri"]["R0121G3"] == fields["am"]["R00121G3"]
    assert fields["ri"]["R03117G3"] == "900"
    assert fields["main"]["HD6"] == fields["main"]["HD8"] == "1"


@pytest.mark.parametrize("previous,due", [(19000, "-1000"), (18000, "0"), (100, "17900")])
def test_previous_quarter_can_reduce_cancel_or_leave_tax(previous, due):
    main = map_fields(_report(previous=previous))["main"]
    assert main["R018G3"] == str(previous) and main["R019G3"] == due


def test_zero_base_and_negative_base_do_not_manufacture_tax():
    for loss, expected in ((100000, "0"), (110000, "-10000")):
        main = map_fields(_report(changes=[dict(kind="loss", amount=loss)]))["main"]
        assert main["R004G3"] == expected
        assert {"R006G3", "R017G3", "R019G3"}.isdisjoint(main)


@pytest.mark.parametrize("bad", ["digest", "unknown_row", "unknown_group", "extra", "summary",
                                  "AM", "missing", "duplicate", "side", "fraction", "wrong_rate"])
def test_changed_or_unsupported_reports_fail_closed(bad):
    report = build_report(_view(asset=True))
    ri = report["ri"]
    if bad == "digest":
        report["company_name"] = "Інша назва"
    elif bad == "unknown_row":
        ri["rows"][0]["code"] = "3.1.15"
    elif bad == "unknown_group":
        report["am"]["rows"][0].update(tax_group=11, code="A11")
    elif bad == "extra":
        report["indicators"]["29"] = "100"
    elif bad == "summary":
        ri["totals"]["03"] = "0"
    elif bad == "AM":
        report["am"]["a17"]["closing"] = "0"
    elif bad == "missing":
        report["am"] = None
    elif bad == "duplicate":
        ri["rows"].append(deepcopy(ri["rows"][0]))
    elif bad == "side":
        ri["rows"][0]["side"] = "decrease"
    elif bad == "fraction":
        report["indicators"]["02"] = "93333.20"
    else:
        report["indicators"].update({"06": "1", "17": "1", "19": "1"})
    if bad != "digest":
        report.pop("report_digest")
        report["report_digest"] = fingerprint(report)
    with pytest.raises(ProfitTaxRuleError):
        map_fields(report)


@pytest.mark.parametrize("version", ["29", "30"])
def test_all_supported_numeric_names_and_types_exist_in_both_dps_schemas(version):
    root = Path(__file__).resolve().parents[1] / "app" / "data" / "profit_tax_forms" / "2026"
    changes = [dict(kind=kind, amount=1) for kind in (
        "provision_create", "provision_reduce", "provision_use", "140.4.8", "loss", "140.6.1")]
    changes.extend([dict(kind="140.5.16", amount=5, grant_limit=10), dict(kind="140.6.3", asset_id=8, amount=1)])
    reports = [_report(group=g, changes=changes) for g in (4, 5, 6)] + [_report(previous=150)]
    for section, base in (("main", "J01001"), ("ri", "J01118"), ("am", "J01106")):
        xsd = ET.fromstring((root / f"{base}{version}.xsd").read_bytes().decode("cp1251"))
        body = xsd.find("{*}complexType[@name='DBody']")
        elements = {node.get("name"): node for node in body.iterfind(".//{*}element")}
        names = {name for report in reports for name in (map_fields(report)[section] or {})}
        assert len(names) == {"main": 11, "ri": 13, "am": 13}[section]
        for name in names:
            expected = "DGchk" if name.startswith("HD") else "DGpercentAlloc" if name == "R006G1" else "DGdecimal0"
            assert elements[name].get("type") == expected
            assert elements[name].get("minOccurs") == "0"
