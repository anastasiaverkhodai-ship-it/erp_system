"""AM carries whole group rows into RI and keeps exact amounts for review."""
from datetime import date

import pytest

from app.services.profit_tax_am import _events, _project, build_am
from app.services.profit_tax_rules import ProfitTaxRuleError


_END = date(2026, 3, 31)
_ITEM = dict(asset_id=1, tax_group=4, business_use=True, no_special_rules=True, source="Акт ОЗ-1")


def _detail(asset_id, group):
    return dict(asset_id=asset_id, tax_group=group, original_cost="126010.20", salvage_value="6000.00",
                book_depreciation="6667.24", tax_depreciation="4000.34",
                purchase_line_id=asset_id, commissioning_journal_id=10 * asset_id,
                months=[dict(journal_id=10 * asset_id + 1, book="3333.62"),
                        dict(journal_id=10 * asset_id + 2, book="3333.62")])


def test_group_rounding_precedes_a17_and_salvage_is_part_of_closing_value():
    result = _project(1, _END, [_detail(1, 4), _detail(2, 5), _detail(3, 4), _detail(4, 5)])
    assert result["rows"] == [
        dict(code="A4", tax_group=4, opening="0", closing="244020", tax="8001", asset_ids=[1, 3]),
        dict(code="A5", tax_group=5, opening="0", closing="244020", tax="8001", asset_ids=[2, 4]),
    ]
    assert result["a17"] == dict(code="A17", opening="0", closing="488040", tax="16002")
    assert result["tax_total"] == "16002" and result["tax_exact"] == "16001.36"
    assert result["book_total"] == "26669" and result["book_exact"] == "26668.96"


@pytest.mark.parametrize("repeat", [
    dict(purchase_line_id=1), dict(commissioning_journal_id=10),
    dict(months=[dict(journal_id=11, book="3333.62")]),
])
def test_one_source_cannot_feed_two_cards(repeat):
    with pytest.raises(ProfitTaxRuleError):
        _events([_detail(1, 4), {**_detail(2, 4), **repeat}])


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    dict(company_id=False), dict(company_id=0), dict(end=date(2026, 2, 28)),
    dict(assets=None), dict(assets=[_ITEM, _ITEM]), dict(assets=[dict(asset_id=1)]),
    dict(assets=[{**_ITEM, "company_id": 1}]), dict(assets=[{**_ITEM, "asset_id": True}]),
    dict(assets=[{**_ITEM, "tax_depreciation": "1.00"}]),
])
async def test_bad_contract_is_rejected_before_data_access(change):
    with pytest.raises(ProfitTaxRuleError):
        await build_am(None, **{**dict(company_id=1, end=_END, assets=[]), **change})
