"""Only explicit, current-tax accruals in an open period. Caller owns the transaction."""
from datetime import date
from decimal import Decimal

from sqlalchemy import select

from app.models.account import Account
from app.models.accounting_period import AccountingPeriod
from app.models.journal_entry import JournalEntry, JournalEntryStatus
from app.models.journal_entry_line import JournalEntryLine
from app.models.profit_tax import ProfitTaxDraft as Draft, ProfitTaxPosting as Posting
from app.services.accounting_posting import AccountingPostingError, post_journal_entry
from app.services.accounting_reversal import AccountingReversalError, reverse_journal_entry
from app.services.profit_tax_ledger import read_current_tax
from app.services.profit_tax_rules import QUARTER_ENDS
from app.services.profit_tax_service import (TaxConflict, active_company, draft_view, fingerprint,
                                             reconcile, verified_report)


async def _accounts(db, company_id, *, lock=False):
    stmt = select(Account).where(Account.company_id == company_id, Account.code.in_(("98", "641")),
                                 Account.is_active.is_(True), Account.is_postable.is_(True)).order_by(Account.id)
    if lock:
        stmt = stmt.with_for_update()
    accounts = {a.code: a for a in await db.scalars(stmt.execution_options(populate_existing=True))}
    if (len(accounts) != 2 or accounts["98"].account_type != "expense"
            or accounts["641"].account_type != "liability"):
        return None
    return accounts


async def _prior(db, draft):
    return await db.scalar(select(Posting).join(Draft, Posting.draft_id == Draft.id).where(
        Posting.company_id == draft.company_id, Draft.company_id == draft.company_id,
        Draft.period_end == draft.period_end).order_by(Draft.revision.desc()).limit(1))


async def _check(db, draft, prior, balance):
    end = draft.period_end
    company_id = draft.company_id
    if end > date.today():
        raise TaxConflict("Проведення стане доступним після настання дати завершення періоду.")
    if not draft.payload.get("ri", {}).get("complete"):
        raise TaxConflict("Уточніть усі рядки РІ.")
    if not await db.scalar(select(AccountingPeriod.id).where(
        AccountingPeriod.company_id == company_id, AccountingPeriod.end_date == end,
        AccountingPeriod.status == "open", AccountingPeriod.is_locked.is_(False))):
        raise TaxConflict("Період закритий. Виправлення потребує окремої бухгалтерської довідки.")
    if prior and prior.draft_id == draft.id:
        raise TaxConflict("Цю версію вже проведено.")
    if not await _accounts(db, company_id):
        raise TaxConflict("Перевірте доступність рахунків 98 і 641 для проведення.")
    if await db.scalar(select(Posting.id).join(Draft, Draft.id == Posting.draft_id).where(
            Posting.company_id == company_id, Draft.period_end > end).limit(1)):
        raise TaxConflict("Є проведення за наступний період. Потрібна окрема звірка.")
    expected = Decimal(draft.payload["indicators"]["18"])
    if draft.payload["input"].get("previous_draft_id"):
        preceding = QUARTER_ENDS[QUARTER_ENDS.index(end) - 1]
        earlier = await read_current_tax(db, company_id=company_id, start=date(end.year, 1, 1),
                                         end=preceding)
        if earlier is None or earlier[0] != expected:
            raise TaxConflict("Рядок 18 не збігається з нарахуванням на кінець попереднього періоду.")
    if prior and prior.journal_id:
        previous = await db.get(Draft, prior.draft_id)
        original = await db.scalar(select(JournalEntry.id).where(
            JournalEntry.id == prior.journal_id, JournalEntry.company_id == company_id,
            JournalEntry.status == JournalEntryStatus.POSTED, JournalEntry.entry_date == end))
        if not original or original not in balance["journal_ids"]:
            raise TaxConflict("Попереднє нарахування змінено або сторновано в журналі.")
        expected += Decimal(draft_view(previous)["payload"]["indicators"]["19"])
    if expected != Decimal(balance["recorded"]):
        raise TaxConflict("Спершу звірте попередні нарахування та ручні записи за рахунком 98.")
    if Decimal(balance["difference"]) == 0:
        raise TaxConflict("Розбіжності немає. Додаткового запису не потрібно.")


async def posting_state(db, draft, balance, *, can_create, can_reverse):
    prior = await _prior(db, draft)
    note = ""
    if not can_create or (prior and prior.journal_id and not can_reverse):
        note = "Для проведення бракує прав у цьому підприємстві."
    else:
        try:
            await _check(db, draft, prior, balance)
        except TaxConflict as exc:
            note = str(exc)
    return dict(**balance, can_post=not note, posting_note=note,
                prior_posting_id=prior.id if prior else None, amount=draft.payload["indicators"]["19"])


def response(link, draft):
    return dict(id=link.id, draft_id=draft.id, journal_id=link.journal_id, reversal_id=link.reversal_id,
                amount=draft.payload["indicators"]["19"])


async def post_accrual(db, draft, actor_id, data, *, can_reverse):
    cid, end = draft.company_id, draft.period_end
    if not data.confirmed or data.expected_digest != draft.digest:
        raise TaxConflict("Перевірте версію та підтвердьте підставу проведення.")
    await active_company(db, cid, lock=True)
    identity = fingerprint([actor_id, draft.id, data.model_dump(mode="json")])
    existing = await db.scalar(select(Posting).where(
        Posting.company_id == cid, Posting.request_key == data.request_key))
    if existing:
        if existing.request_hash != identity:
            raise TaxConflict("Повторний запит має інші реквізити.")
        return response(existing, draft)
    prior = await _prior(db, draft)
    if data.prior_posting_id != (prior.id if prior else None):
        raise TaxConflict("Нарахування змінилося. Повторіть звірку.")
    if prior and prior.journal_id and not can_reverse:
        raise PermissionError("journal_entries.reverse")
    await db.execute(select(AccountingPeriod.id).where(
        AccountingPeriod.company_id == cid, AccountingPeriod.year == end.year,
        AccountingPeriod.month <= end.month).order_by(AccountingPeriod.month).with_for_update())
    balance = await reconcile(db, cid, draft.id)
    await _check(db, draft, prior, balance)
    await verified_report(db, draft)
    accounts = await _accounts(db, cid, lock=True)
    if not accounts:
        raise TaxConflict("Змінилися налаштування рахунків.")
    due = Decimal(draft.payload["indicators"]["19"])
    reversal = posted = None
    try:
        if prior and prior.journal_id:
            reversal = await reverse_journal_entry(db, cid, prior.journal_id, end, actor_id)
        if due:
            entry = JournalEntry(company_id=cid, entry_date=end, created_by=actor_id,
                                 status=JournalEntryStatus.DRAFT,
                                 description=f"ERP profit tax #{draft.id} {draft.digest}")
            debit, credit = ("98", "641") if due > 0 else ("641", "98")
            entry.lines = [
                JournalEntryLine(line_no=1, account_id=accounts[debit].id, debit=abs(due),
                                 credit=Decimal(0), description="Поточний податок на прибуток"),
                JournalEntryLine(line_no=2, account_id=accounts[credit].id, debit=Decimal(0),
                                 credit=abs(due), description="Поточний податок на прибуток"),
            ]
            db.add(entry)
            await db.flush()
            posted = await post_journal_entry(db, cid, entry.id)
    except (AccountingPostingError, AccountingReversalError):
        raise TaxConflict("Журнал відхилив проведення. Перевірте період і рахунки.") from None
    link = Posting(company_id=cid, draft_id=draft.id, actor_id=actor_id, source=data.source,
                   request_key=data.request_key, request_hash=identity,
                   journal_id=posted.id if posted else None, reversal_id=reversal.id if reversal else None)
    db.add(link)
    await db.flush()
    if (await reconcile(db, cid, draft.id))["status"] != "matched":
        raise TaxConflict("Після проведення сума не збігається. Зміни скасовано.")
    return response(link, draft)
