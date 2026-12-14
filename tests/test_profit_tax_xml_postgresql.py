"""Authenticated XML exports over migrated, synthetic PostgreSQL data only."""
from calendar import monthrange
from datetime import date
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from profit_tax_fixtures import _profit_runtime, profit_db
from test_profit_tax_depreciation_postgresql import _commission, _charge
from test_profit_tax_ledger_postgresql import _account, _open_month, post_pair
from test_profit_tax_postgresql import READ, api, calc, ok, profile, request, rights

from app.models.company import Company
from app.models.fixed_asset import (
    FixedAsset, FixedAssetDepreciationMethod, FixedAssetGroup, FixedAssetStatus,
)
from app.models.fixed_asset_acquisition import FixedAssetAcquisitionCost, FixedAssetAcquisitionCostType
from app.models.journal_entry import JournalEntry
from app.models.journal_entry_line import JournalEntryLine
from app.models.user import User
from app.services.profit_tax_service import fingerprint


pytestmark = pytest.mark.asyncio
_Q1 = "2026-03-31"
_Q3 = "2026-09-30"


async def _actor(db):
    user = User(email=uuid4().hex + "@example.invalid", password_hash="SYNTHETIC",
                first_name="Тест", last_name="Бухгалтер", is_active=True)
    db.add(user)
    await db.flush()
    return user


async def _company(db, months=3):
    user = await _actor(db)
    # Use a distinct synthetic code at INSERT, never update an existing tenant.
    company = Company(name=f"Тестове підприємство {user.id}", edrpou=f"{70000000 + user.id:08d}")
    db.add(company)
    await db.flush()
    await rights(db, company, user)
    for m in range(1, months + 1):
        await _open_month(db, company.id, date(2026, m, 1))
    await post_pair(db, company.id, user.id, date(2026, 1, 15), "361", "702", "100000.00")
    await db.commit()
    return company, user


async def _asset(db, company, actor):
    cid, when = company.id, date(2026, 1, 10)
    group = FixedAssetGroup(company_id=cid, code="EQ", name="Тестове обладнання")
    db.add(group)
    await db.flush()
    source = await post_pair(db, cid, actor.id, when, "152", "631", "120000.00")
    debit = await db.scalar(select(JournalEntryLine.id).where(
        JournalEntryLine.journal_entry_id == source.id, JournalEntryLine.debit > 0))
    asset = FixedAsset(
        company_id=cid, asset_group_id=group.id, asset_number="XML-1", name="Тестова машина",
        acquisition_date=when, status=FixedAssetStatus.READY_FOR_COMMISSIONING,
        original_cost=Decimal("120000.00"), salvage_value=Decimal("0.00"), useful_life_months=36,
        depreciation_method=FixedAssetDepreciationMethod.STRAIGHT_LINE,
        asset_account_id=(await _account(db, cid, "104")).id,
        accumulated_depreciation_account_id=(await _account(db, cid, "131")).id,
        depreciation_expense_account_id=(await _account(db, cid, "92")).id,
        created_by=actor.id)
    db.add(asset)
    await db.flush()
    db.add(FixedAssetAcquisitionCost(
        company_id=cid, fixed_asset_id=asset.id, source_journal_entry_line_id=debit,
        cost_type=FixedAssetAcquisitionCostType.ACQUISITION, recognition_date=when,
        amount=asset.original_cost, request_key="xml-purchase", created_by=actor.id))
    await db.flush()
    await _commission(db, asset, actor)
    for month in range(2, 10):
        await _charge(db, asset, actor, date(2026, month, monthrange(2026, month)[1]))
    await db.commit()
    return dict(asset_id=asset.id, tax_group=4, business_use=True, no_special_rules=True, source="Тестовий акт 1")


async def _config(client):
    return await ok(client, "profiles", profile(prior_income="42000000.00"))


async def _draft(client, config, end=_Q1, *, prior=None, replaces=None, **facts):
    data = calc(config, period_end=end, previous_draft_id=prior["id"] if prior else None, **facts)
    revision = dict(replaces_id=replaces["id"], reason="Уточнення суми") if replaces else {}
    return await ok(client, "drafts", await request(client, data, **revision))


async def _requisites(client, company, draft, **changes):
    report = await client.get(f"drafts/{draft['id']}/report")
    assert report.status_code == 200, report.text[:340]
    view = report.json()
    assert view["digest"] == draft["digest"]
    assert view["report_digest"] == fingerprint({k: v for k, v in view.items() if k != "report_digest"})
    data = dict(report_digest=view["report_digest"], edrpou=company.edrpou, kved="62.01",
                address="Тестова адреса 1", zip_code="01001", authority_code="2650",
                authority_name="Тестовий податковий орган", director="Тестовий Керівник",
                director_tax_id="1111111111", accountant=None, accountant_tax_id=None,
                financials="interim", financials_reference="Тестова фінансова звітність №1",
                filled_on="2026-04-15", status="regular", number=1, sequence=0,
                accepted_draft_id=None, receipt=None, confirmed=True)
    return {**data, **changes}


async def _export(client, draft, data, status=200):
    response = await client.post(f"drafts/{draft['id']}/xml", json=data)
    assert response.status_code == status, (response.status_code, response.text[:340] if response.is_error else "")
    if status != 200:
        assert not response.content.startswith(b"PK")
        assert "1111111111" not in response.text
        return None
    assert response.headers["content-type"].split(";")[0] == "application/zip"
    assert response.headers["X-ERP-Filing-Status"] == "BLOCKED"
    assert response.headers["X-ERP-XML-Validation"] == "PASS"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["X-ERP-Package-SHA256"] == sha256(response.content).hexdigest()
    documents = {}
    with ZipFile(BytesIO(response.content)) as archive:
        assert archive.testzip() is None
        names = archive.namelist()
        assert names and len(names) == len(set(names))
        for filename in names:
            assert filename.lower().endswith(".xml") and "/" not in filename and "\\" not in filename
            payload = archive.read(filename)
            assert b"<!DOCTYPE" not in payload and b"<!ENTITY" not in payload
            root = ET.fromstring(payload)
            assert root.tag == "DECLAR"
            head, body = root.find("DECLARHEAD"), root.find("DECLARBODY")
            code = "".join(head.findtext(f) for f in ("C_DOC", "C_DOC_SUB", "C_DOC_VER"))
            state = {"regular": "1", "replacement": "2", "correction": "3"}[data["status"]]
            month = draft["payload"]["period_end"][5:7]
            period_type = {"03": "2", "06": "3", "09": "4", "12": "5"}[month]
            expected = (f"{data['authority_code']}00{data['edrpou']}{code}{state}"
                        f"{data['sequence']:02d}{data['number']:07d}{period_type}{month}2026"
                        f"{data['authority_code']}")
            assert filename[:-4] == expected and code not in documents
            assert code[-2:] == response.headers["X-ERP-Schema-Version"]
            assert head.findtext("TIN") == data["edrpou"]
            assert head.findtext("C_DOC_STAN") == state
            assert int(head.findtext("C_DOC_TYPE")) == data["sequence"]
            assert int(head.findtext("C_DOC_CNT")) == data["number"]
            assert head.findtext("D_FILL") == date.fromisoformat(data["filled_on"]).strftime("%d%m%Y")
            assert head.findtext("PERIOD_YEAR") == "2026"
            assert head.findtext("C_STI_ORIG") == data["authority_code"]
            assert head.findtext("PERIOD_TYPE") == period_type
            assert int(head.findtext("PERIOD_MONTH")) == int(month)
            links = head.findall("LINKED_DOCS/DOC")
            assert len({x.get("NUM") for x in links}) == len(links)
            for link in links:
                target = link.findtext("FILENAME")
                assert target in names and target != filename
                assert link.get("TYPE") == ("1" if code.startswith("J01001") else "2")
                assert target[14:22] == "".join(
                    link.findtext(key) for key in ("C_DOC", "C_DOC_SUB", "C_DOC_VER"))
            if code.startswith("J01001"):
                assert {x.findtext("FILENAME") for x in links} == set(names) - {filename}
                assert body.findtext("HTIN") == data["edrpou"]
                assert body.findtext("HKBOS") == data["director_tax_id"]
                assert body.findtext("HKBUH") in (data["accountant_tax_id"], data["accountant_tax_id"] or "")
            else:
                assert len(links) == 1 and links[0].findtext("FILENAME")[14:20] == "J01001"
            documents[code] = body
    return documents


async def test_q1_regular_replacement_and_later_correction_use_the_applicable_versions(profit_db):
    db = profit_db
    company, actor = await _company(db)
    async with api(db, company, actor) as client:
        config = await _config(client)
        first = await _draft(client, config)
        data = await _requisites(client, company, first)
        files = await _export(client, first, data)
        assert set(files) == {"J0100129"}
        assert files["J0100129"].findtext("HZ") == "1"
        assert files["J0100129"].findtext("R019G3") == "18000"
        changes = [dict(kind="loss", amount=1000, source="Тестова декларація 2025", line="Рядок 04")]
        second = await _draft(client, config, replaces=first, adjustments=changes)
        replacement = await _requisites(client, company, second, status="replacement",
                                        sequence=1, accepted_draft_id=first["id"], receipt="Тестова квитанція 1")
        updated = await _export(client, second, replacement)
        assert set(updated) == {"J0100129", "J0111829"}
        assert updated["J0100129"].findtext("HZN") == "1"
        assert updated["J0100129"].findtext("R019G3") == "17820"
        assert not updated["J0100129"].findtext("R029G3")
        corrected = await _export(client, second, {
            **replacement, "status": "correction", "filled_on": "2026-10-12",
            "accountant": "Тестова Бухгалтерка", "accountant_tax_id": "2222222222"})
        assert set(corrected) == {"J0100130", "J0111830"}
        main = corrected["J0100130"]
        assert main.findtext("HZU") == "1"
        assert main.findtext("H1KV") == main.findtext("H1KVP") == "1"
        assert main.findtext("HZY") == main.findtext("HZYP") == "2026"
        assert main.findtext("R019G3") == "17820"
        assert main.findtext("R029G3") == "-180"
        assert corrected["J0111830"].findtext("R0324G3") == "1000"
        assert corrected["J0111830"].findtext("R003G3") == main.findtext("R003G3") == "-1000"
        assert (await client.get(f"drafts/{first['id']}")).json() == first
        assert (await client.get(f"drafts/{second['id']}")).json() == second
        assert len((await client.get("status")).json()["drafts"]) == 2


async def test_three_cumulative_periods_asset_ledger_and_linked_xml(profit_db):
    db = profit_db
    company, actor = await _company(db, months=9)
    asset = await _asset(db, company, actor)

    async def journals():
        return set(await db.scalars(select(JournalEntry.id).where(JournalEntry.company_id == company.id)))

    before = await journals()
    async with api(db, company, actor) as client:
        config = await _config(client)
        q1 = await _draft(client, config, assets=[asset])
        half = await _draft(client, config, "2026-06-30", prior=q1, assets=[asset])
        interim = await _requisites(client, company, half, filled_on="2026-08-10")
        earlier = await _export(client, half, interim)
        assert set(earlier) == {"J0100129", "J0110629", "J0111829"}
        assert earlier["J0100129"].findtext("HHY") == "1"
        assert earlier["J0100129"].findtext("R017G3") == "16200"
        nine = await _draft(client, config, _Q3, prior=half, assets=[asset])
        data = await _requisites(client, company, nine, filled_on="2026-10-12")
        files = await _export(client, nine, data)
        assert set(files) == {"J0100130", "J0110630", "J0111830"}
        main, am, ri = files["J0100130"], files["J0110630"], files["J0111830"]
        assert main.findtext("H3KV") == main.findtext("HD6") == main.findtext("HD8") == "1"
        assert am.findtext("R0104G4") == "104000"
        assert am.findtext("R0104G5") == am.findtext("R0117G5") == am.findtext("R00121G3") == "16000"
        assert ri.findtext("R0111G3") == "26667"
        assert ri.findtext("R0121G3") == am.findtext("R00121G3")
        assert ri.findtext("R003G3") == main.findtext("R003G3") == "10667"
        assert main.findtext("R017G3") == "15120"
        assert main.findtext("R018G3") == half["payload"]["indicators"]["17"] == "16200"
        assert main.findtext("R019G3") == "-1080"
        assert (await client.get(f"drafts/{nine['id']}")).json() == nine
    assert before == await journals()


async def test_current_digest_period_and_input_contract_are_required(profit_db):
    db = profit_db
    company, actor = await _company(db)
    async with api(db, company, actor) as client:
        config = await _config(client)
        draft = await _draft(client, config)
        data = await _requisites(client, company, draft)
        for changes in (dict(edrpou="AB123456"), dict(kved="6201"), dict(confirmed="true"),
                        dict(accountant="Тестовий бухгалтер"), dict(number=0), dict(sequence=1),
                        dict(status="replacement"), dict(status="correction", sequence=1),
                        dict(director_tax_id="0000000000"), dict(financials_reference=""),
                        dict(indicators={"19": "1"})):
            await _export(client, draft, {**data, **changes}, 422)
        for changes in (dict(report_digest="0" * 64), dict(edrpou="99999999"),
                        dict(confirmed=False), dict(filled_on="2026-03-30")):
            await _export(client, draft, {**data, **changes}, 409)
        await post_pair(db, company.id, actor.id, date(2026, 3, 10), "92", "631", "200.00")
        await db.commit()
        await _export(client, draft, data, 409)


async def test_no_exports_for_unapproved_roles_or_foreign_or_unallocated_origin(profit_db):
    db = profit_db
    company, actor = await _company(db)
    other, outsider = await _company(db)
    reader = await _actor(db)
    await rights(db, company, reader, permissions=(READ,))
    await db.commit()
    async with api(db, other, outsider) as client:
        foreign = await _draft(client, await _config(client))
    async with api(db, company, actor) as client:
        config = await _config(client)
        ambiguous = await _draft(client, config, adjustments=[
            dict(kind="increase", amount=1000, source="Тестовий документ", line="Стаття 1")])
        draft = await _draft(client, config, replaces=ambiguous)
        data = await _requisites(client, company, draft)
        correction = {**data, "filled_on": "2026-10-12", "status": "correction", "sequence": 1,
                      "receipt": "Тестова квитанція 2"}
        for origin in (draft["id"], foreign["id"], ambiguous["id"]):
            await _export(client, draft, {**correction, "accepted_draft_id": origin}, 409)
        await _export(client, foreign, data, 404)
        await ok(client, "profiles", profile(prior_income="48000000.00", replaces_id=config["id"],
                                             reason="Змінено джерело доходу 2025"))
        await _export(client, draft, data, 409)
    async with api(db, company, reader) as client:
        await _export(client, draft, data, 403)
    async with api(db, company, outsider) as client:
        await _export(client, draft, data, 403)
    async with api(db, company, None) as client:
        await _export(client, draft, data, 401)


async def test_annual_copy_rejects_future_then_uses_waiver_and_preserves_history(profit_db, monkeypatch):
    db = profit_db
    company, actor = await _company(db, months=12)
    async with api(db, company, actor) as client:
        config = await ok(client, "profiles", profile())
        year = await _draft(client, config, "2026-12-31", differences_mode="waiver",
                            waiver_source="Наказ № 1-Т від 30.12.2026")
        data = await _requisites(client, company, year, filled_on="2027-01-21", financials="small")
        monkeypatch.setattr("app.services.profit_tax_xml._today", lambda: date(2026, 12, 14))
        await _export(client, year, data, 409)
        monkeypatch.setattr("app.services.profit_tax_xml._today", lambda: date(2027, 1, 21))
        files = await _export(client, year, data)
        assert set(files) == {"J0100130"}
        main = files["J0100130"]
        assert main.findtext("H02") == main.findtext("HY") == main.findtext("HJ2") == "1"
        assert main.findtext("T2RXXXXG2S") == year["payload"]["input"]["waiver_source"]
        assert main.findtext("HF6") == main.findtext("HF7") == "1"
        assert main.findtext("R019G3") == "18000"
        assert (await client.get(f"drafts/{year['id']}")).json() == year
