"""Account 64 regression for both Ukrainian chart profiles and the budget projection."""
from types import SimpleNamespace

import pytest

from app.services.accounting_account_roles import AccountingAccountRole as Role
from app.services.accounting_account_role_resolver import (
    AccountingRoleAccountInvalidError, _payroll_tax_codes,
)
from app.services.budget_actuals import ManagementLedgerError
from app.services.chart_of_accounts_template_types import ChartOfAccountsTemplateType as Chart
from app.services.ukrainian_chart_working_profiles import (
    get_ukrainian_chart_working_profile, validate_ukrainian_chart_working_profiles,
)
from app.services.ukrainian_working_subaccount_metadata import validate_ukrainian_working_subaccount_metadata
from app.services.ukrainian_working_system_account_catalog_builder import build_ukrainian_working_system_account_catalog
from tests.test_budget_actuals import _entry, _month

TAX = {Role.PAYROLL_PIT_PAYABLE: "641", Role.PAYROLL_MILITARY_LEVY_PAYABLE: "642"}


def test_general_chart_tax_roles_and_vat_are_postable():
    validate_ukrainian_chart_working_profiles()
    validate_ukrainian_working_subaccount_metadata()
    profile = get_ukrainian_chart_working_profile(Chart.GENERAL_291)
    chart = {item.code: item for item in build_ukrainian_working_system_account_catalog(Chart.GENERAL_291).seed_order()}
    assert not chart["64"].is_postable
    for role, code in {**TAX, Role.TAX_SETTLEMENT: "641", Role.VAT_OUTPUT: "643", Role.VAT_INPUT: "644"}.items():
        assert profile.get_code(role) == code
        assert chart[code].is_postable and chart[code].parent_code == "64"


def test_simplified_profile_keeps_flat_tax_account():
    profile = get_ukrainian_chart_working_profile(Chart.SIMPLIFIED_186)
    assert all(profile.get_code(role) == "64" for role in (*TAX, Role.PAYROLL_USC_PAYABLE))


def test_historical_leaf_is_only_for_a_flat_ledger():
    leaf = SimpleNamespace(is_system=True, is_active=True, is_postable=True, account_type="liability")
    assert set(_payroll_tax_codes(TAX, {"64": leaf}).values()) == {"64"}
    with pytest.raises(AccountingRoleAccountInvalidError):
        _payroll_tax_codes(TAX, {"64": leaf, "641": leaf})
    leaf.is_active = False
    with pytest.raises(AccountingRoleAccountInvalidError):
        _payroll_tax_codes(TAX, {"64": leaf})


@pytest.mark.parametrize("linked", [{"payroll_calculation_id": 7}, {"severance": True}])
@pytest.mark.parametrize("sign", [1, -1])
def test_gross_projection_counts_split_taxes_once(linked, sign):
    values = (("92", 100), ("92", 22), ("66", -77), ("641", -18), ("642", -5), ("65", -22))
    result = _month(_entry(*[(k, v * sign) for k, v in values], **linked))
    assert result["available"] and result["payroll"] == f"{100 * sign}.00"
    assert result["opex"] == f"{122 * sign}.00"


@pytest.mark.parametrize("code", ["64", "643", "644", "649", "6411"])
def test_mixed_or_unrelated_tax_leg_is_not_gross(code):
    with pytest.raises(ManagementLedgerError):
        _month(_entry(("92", 100), ("66", -77), ("641", -18), (code, -5), payroll_calculation_id=7))


def test_source_versions_and_tax_mapping_match_the_release():
    from hashlib import sha256
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    sources = json.loads((root / "docs/payroll_64_sources.json").read_text())
    for item, path_key, hash_key in ((sources["justice"], "index", "index_sha256"),
                                     (sources["law_996"], "path", "sha256")):
        assert sha256((root / item[path_key]).read_bytes()).hexdigest() == item[hash_key]
    assert sources["control_dates"] == ["2026-11-30", "2026-12-15"]
    acts = {a["nreg"]: a["as_of"] for a in sources["rada"]["acts"]}
    for day in sources["control_dates"]:
        assert acts["z0893-99"][day]["edition"] == "2026-11-20"
        assert acts["z0892-99"][day]["edition"] == "2022-07-29"
    for role, code in TAX.items():
        assert sources["general_291"][role.value] == code
