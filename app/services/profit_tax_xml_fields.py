"""Map a verified build_report to the shared numeric fields of DPS versions 29/30."""
import re

from app.services.profit_tax_rules import ProfitTaxRuleError, QUARTER_ENDS, YEAR_START


# Explicit allowlist. Other rows in the DPS schema need their own source checks.
_RI = {
    "1.1.1": ("R0111G3", "increase", "138.1"),
    "1.2.1": ("R0121G3", "decrease", "138.2"),
    "2.1.1": ("R0211G3", "increase", "139.1.1"),
    "2.2.1": ("R0221G3", "decrease", "139.1.2"),
    "2.2.1.1": ("R02211G3", "decrease", "139.1.2"),
    "3.2.4": ("R0324G3", "decrease", "140.4.4"),
    "3.1.14": ("R03114G3", "increase", "140.5.16"),
    "3.2.6": ("R0326G3", "decrease", "140.4.8"),
    "3.1.16": ("R03116G3", "increase", "140.6.1"),
    "3.1.17": ("R03117G3", "increase", "140.6.3"),
}
_AM = {4: "R0104", 5: "R0105", 6: "R0106"}
_MAIN = {"01", "02", "03", "04", "06", "17", "18", "19"}


def _require(ok):
    if not ok:
        raise ProfitTaxRuleError("Перевірте цілісність звіту, рядки РІ та графи АМ.")


def _amount(value, *, signed=False):
    _require(isinstance(value, str) and re.fullmatch(r"0|-?[1-9][0-9]{0,16}", value))
    _require(signed or not value.startswith("-"))
    return int(value)


def _am_fields(am):
    if am is None:
        return None
    if not am["rows"]:
        _require(am["a17"] is None and not am["assets"] and am["book_total"] == am["tax_total"] == "0")
        return None
    fields = {}
    totals = {"opening": 0, "closing": 0, "tax": 0}
    seen = set()
    for row in am["rows"]:
        group = row["tax_group"]
        _require(type(group) is int and group in _AM and group not in seen)
        _require(row["code"] == f"A{group}" and row["asset_ids"])
        seen.add(group)
        for column, key in enumerate(totals, 3):
            totals[key] += _amount(row[key])
            fields[f"{_AM[group]}G{column}"] = row[key]
    _require(am["a17"]["code"] == "A17" and am["tax_total"] == am["a17"]["tax"])
    for column, (key, total) in enumerate(totals.items(), 3):
        _require(am["a17"][key] == str(total))
        fields[f"R0117G{column}"] = str(total)
    # The *printed* amount in column 5 has this distinct name in both schemas.
    fields["R00121G3"] = am["tax_total"]
    return fields


def _ri_fields(ri, am, expected_net):
    _require(ri["complete"] is True and ri["unallocated"] == [])
    amounts = {}
    totals = {"increase": 0, "decrease": 0}
    for row in ri["rows"]:
        code = row["code"]
        _require(code in _RI and code not in amounts and row["sources"])
        field, side, rule = _RI[code]
        _require(row["side"] == side and row["rule"] == rule)
        amounts[code] = row["amount"]
        totals[side] += _amount(row["amount"])
    inc, dec = totals.values()
    _require(ri["increase"] == str(inc) and ri["decrease"] == str(dec))
    _require(ri["net"] == str(inc - dec) == expected_net)
    _require(ri["totals"] == {"01": str(inc), "02": str(dec), "03": expected_net})
    depreciation = {"1.1.1", "1.2.1"} & amounts.keys()
    if am is not None and am["rows"]:
        _require(amounts.get("1.1.1") == am["book_total"] and amounts.get("1.2.1") == am["tax_total"])
    else:
        _require(not depreciation and "3.1.17" not in amounts)
    _require(int(amounts.get("3.1.17", "0")) <= int(amounts.get("1.2.1", "0")))
    if not amounts:
        return None
    fields = {_RI[code][0]: value for code, value in amounts.items()}
    for side, field in (("increase", "R001G3"), ("decrease", "R002G3")):
        if any(_RI[code][1] == side for code in amounts):
            fields[field] = str(totals[side])
    fields["R003G3"] = expected_net
    return fields


def _map(report):
    from app.services.profit_tax_service import fingerprint

    _require(report["kind"] == "internal" and report["official_generation"] == "BLOCKED")
    _require(report["rules"] == "UA-standard-2026-v2" and report["period_start"] == YEAR_START.isoformat())
    _require(report["period_end"] in {day.isoformat() for day in QUARTER_ENDS})
    _require(report["report_digest"] == fingerprint({k: v for k, v in report.items() if k != "report_digest"}))
    rows = report["indicators"]
    _require(rows.keys() == _MAIN)
    n = {key: _amount(value, signed=key in {"02", "03", "04", "19"}) for key, value in rows.items()}
    _require(n["02"] + n["03"] == n["04"])
    _require(n["06"] == n["17"] == (max(0, n["04"]) * 18 + 50) // 100)
    _require(n["17"] - n["18"] == n["19"])
    _require(not n["18"] or report["period_end"] != QUARTER_ENDS[0].isoformat())
    am = _am_fields(report["am"])
    ri = _ri_fields(report["ri"], report["am"], rows["03"])

    # Distinguish an absent input from a measured zero (including offsetting rows).
    main = {"R006G1": "18.00"}
    for key in ("01", "02", "04", "06", "17", "18", "19"):
        if (n[key] or (key == "02" and n["01"]) or (key == "04" and (n["01"] or n["02"] or ri))
                or (key in {"06", "17", "19"} and n["04"] > 0)):
            main[f"R0{key}G3"] = rows[key]
    if ri:
        main.update(HD6="1", R003G3=rows["03"])
    if am:
        main["HD8"] = "1"
    return {"main": main, "ri": ri, "am": am}


def map_fields(report):
    """Use build_report's current revision. Filing metadata and corrections belong to the caller."""
    try:
        return _map(report)
    except ProfitTaxRuleError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise ProfitTaxRuleError("Перевірте склад і формат даних звіту для заповнення полів.") from None
