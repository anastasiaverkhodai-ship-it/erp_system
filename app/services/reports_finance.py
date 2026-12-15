"""Read the same posted ledger, sales links and VAT controls used by accounting."""
from collections import defaultdict
from datetime import datetime
from decimal import Decimal as D
from itertools import groupby
from zoneinfo import ZoneInfo

from sqlalchemy import and_, select
from sqlalchemy.orm import aliased

from app.models.account import Account
from app.models.document import Document
from app.models.fx import FxEvent
from app.models.payment import Payment
from app.models.journal_entry import JournalEntry as Entry
from app.models.journal_entry_line import JournalEntryLine as Line
from app.services.management_analysis import ManagementError, _percent
from app.services.management_ledger import read_management_ledger
from app.services.management_sales import read_management_sales
from app.services.reports_common import ZERO, metric, money, report, row
from app.services.trial_balance_service import REPORTABLE_STATUSES, get_trial_balance
from app.services.vat_register_service import VatRegisterError, get_vat_register


CASH = ("30", "31")
BALANCES = (("opening_debit", "Поч. Дт"), ("opening_credit", "Поч. Кт"),
            ("period_debit", "Оборот Дт"), ("period_credit", "Оборот Кт"),
            ("closing_debit", "Кін. Дт"), ("closing_credit", "Кін. Кт"))
GROUPS = {"revenue": "Чистий дохід", "cogs": "Собівартість реалізації",
          "other_operating_income": "Інші операційні доходи", "other_income": "Інші доходи",
          "administrative": "Адміністративні витрати", "selling": "Витрати на збут",
          "other_operating_expenses": "Інші операційні витрати", "other_expenses": "Інші витрати",
          "profit_tax": "Податок на прибуток"}


def ids(items):
    return ", ".join(str(x) for x in sorted(set(items) - {None})) or None


def _totals(lines):
    return {key: sum((getattr(line, key) for line in lines), ZERO) for key, _ in BALANCES}


def _trial(lines, spec):
    selected = [a for a in lines if not spec.account_id or a.account_id == spec.account_id]
    totals = _totals(selected)
    rows = [row(dict(account=f"{a.account_code} · {a.account_name}",
                     **{k: money(getattr(a, k)) for k, _ in BALANCES}),
                {"ID рахунку": str(a.account_id), "Деталізація": "Журнал проводок за цим рахунком"})
            for a in selected]
    return report([("account", "Рахунок", "text"), *((k, v, "money") for k, v in BALANCES)],
                  rows, [metric(label, money(totals[key])) for key, label in BALANCES])


def _ledger(items, spec):
    rows = []
    debit = credit = ZERO
    for a in items:
        if spec.account_id and a.account_id != spec.account_id:
            continue
        debit += a.debit
        credit += a.credit
        rows.append(row(dict(date=a.entry_date.isoformat(), entry=str(a.entry_id),
                             account=f"{a.code} · {a.name}", debit=money(a.debit), credit=money(a.credit),
                             reversal=str(a.reversal_of_id) if a.reversal_of_id else None), _detail(a)))
    return report([("date", "Дата", "date"), ("entry", "Запис №", "text"),
                   ("account", "Рахунок", "text"), ("debit", "Дебет", "money"),
                   ("credit", "Кредит", "money"), ("reversal", "Сторно №", "text")], rows,
                  [metric("Дебет", money(debit)), metric("Кредит", money(credit)),
                   metric("Дт мінус Кт", money(debit-credit))])


def _detail(a):
    values = {"Запис журналу": a.entry_id, "Рядок": a.line_id, "Рахунок": a.code,
              "Документ": a.document_id, "Номер документа": a.document_number,
              "Платіж": a.payment_id, "Номер платежу": a.payment_number, "Початковий залишок": a.opening_balance_id,
              "Визнання продажу": a.sales_recognition_event_id, "Податкова подія": a.tax_recognition_event_id,
              "Сторно запису": a.reversal_of_id}
    return {k: str(v) for k, v in values.items() if v is not None}


def _cash(items, balances, spec, events):
    accounts = [a for a in balances if a.account_code.startswith(CASH)
                and (not spec.account_id or a.account_id == spec.account_id)]
    amounts = _totals(accounts)
    opening = current = amounts["opening_debit"] - amounts["opening_credit"]
    total_in = total_out = adjusted = ZERO
    rows, warnings = [], []
    for key, lines in groupby(items, lambda a: a.entry_id):
        entry = list(lines)
        all_cash = [a for a in entry if a.code.startswith(CASH)]
        selected = [a for a in all_cash if not spec.account_id or a.account_id == spec.account_id]
        if not selected:
            continue
        a = selected[0]
        delta = sum((x.debit-x.credit for x in selected), ZERO)
        internal = min(sum(x.debit for x in all_cash), sum(x.credit for x in all_cash))
        effects = [x for x in entry if not x.code.startswith(CASH)]
        adjustment = ZERO
        incoming = outgoing = ZERO
        label = "Переказ" if internal else "Банк" if a.code.startswith("31") else "Каса"
        event = events.get(key)
        if event and (event.original or event.kind) == "settle":
            # Bank remeasurement and settlement may share a journal entry.
            # Only the change of the bank carrying amount belongs in other changes.
            if event.cash_effect is None or event.uah is None or len({x.account_id for x in all_cash}) != 1:
                raise ManagementError("Немає однозначного поділу валютного платежу.")
            adjustment = D(event.cash_effect)
            payment = delta - adjustment
            if abs(payment) != D(event.uah):
                raise ManagementError("Сума валютного платежу не збігається з журналом.")
            incoming, outgoing = max(payment, ZERO), max(-payment, ZERO)
            label = "Валютний платіж"
        elif event and (event.original or event.kind) == "revalue":
            # The same valuation may change other bank accounts and open debts.
            adjustment, label = delta, "Переоцінка валюти"
        elif a.opening_balance_id:
            adjustment, label = delta, "Введення залишків"
        elif internal and not effects:
            adjustment = delta
        elif effects and all(x.code.startswith(("714", "945", "711", "942")) for x in effects):
            adjustment, label = delta, "Валютна різниця"
        elif internal or (any(x.debit for x in effects) and any(x.credit for x in effects)):
            adjustment, label = delta, "Змішаний запис"
            warnings.append(f"Запис №{key} потребує розподілу. Зміна залишку показана окремо.")
        else:
            incoming, outgoing = max(delta, ZERO), max(-delta, ZERO)
        if a.reversal_of_id:
            label = "Сторно · " + label
        total_in += incoming
        total_out += outgoing
        adjusted += adjustment
        current += delta
        details = _detail(a)
        if event:
            details["Валютна подія"] = str(event.id)
        details.update({"Рахунки запису": " / ".join(x.code for x in entry),
                        "Рядки журналу": ids(x.line_id for x in entry),
                        "Внутрішній оборот, грн": money(internal)})
        rows.append(row(dict(date=a.entry_date.isoformat(), source=f"{label} №{key}",
                             incoming=money(incoming), outgoing=money(outgoing),
                             transfer=money(adjustment), closing=money(current)), details))
    if current != amounts["closing_debit"] - amounts["closing_credit"]:
        raise ManagementError("Залишки коштів розходяться з оборотно-сальдовою відомістю.")
    metrics = [metric("На початок", money(opening)), metric("Надійшло", money(total_in)),
               metric("Вибуло", money(total_out)), metric("На кінець", money(current))]
    if adjusted:
        warnings.append(f"Окремі зміни поза надходженнями й вибуттям — {money(adjusted)} грн.")
    return report([("date", "Дата", "date"), ("source", "Операція", "text"),
                   ("incoming", "Надійшло", "money"), ("outgoing", "Вибуло", "money"),
                   ("transfer", "Інші зміни", "money"), ("closing", "Залишок", "money")],
                  rows, metrics, warnings)


async def accounting(db, cid, spec):
    balances = await get_trial_balance(db, company_id=cid, date_from=spec.start, date_to=spec.end)
    totals = _totals(balances.lines)
    if any(totals[k+"_debit"] != totals[k+"_credit"] for k in ("opening", "period", "closing")):
        raise ManagementError("Дебет і кредит по підприємству не збігаються.")
    if spec.kind == "trial":
        return _trial(balances.lines, spec)
    stmt = (select(Entry.id.label("entry_id"), Entry.entry_date, Entry.reversal_of_id,
                   Payment.id.label("payment_id"), Payment.number.label("payment_number"), Entry.opening_balance_id,
                   Document.id.label("document_id"), Document.number.label("document_number"),
                   Entry.sales_recognition_event_id, Entry.tax_recognition_event_id,
                   Line.id.label("line_id"), Line.account_id, Line.debit, Line.credit, Account.code, Account.name)
            .select_from(Entry).join(Line, Line.journal_entry_id == Entry.id)
            .join(Account, and_(Account.id == Line.account_id, Account.company_id == cid))
            .outerjoin(Payment, and_(Payment.id == Entry.payment_id, Payment.company_id == cid))
            .outerjoin(Document, and_(Document.id == Entry.document_id, Document.company_id == cid))
            .where(Entry.company_id == cid, Entry.entry_date.between(spec.start, spec.end),
                   Entry.status.in_(REPORTABLE_STATUSES))
            .order_by(Entry.entry_date, Entry.id, Line.line_no, Line.id))
    items = (await db.execute(stmt)).all()
    if any(sum(x.debit - x.credit for x in group) for _, group in groupby(items, lambda x: x.entry_id)):
        raise ManagementError("Не вдалося звірити всі рядки запису журналу.")
    if spec.kind == "ledger":
        return _ledger(items, spec)
    original = aliased(FxEvent)
    events = await db.execute(select(
        FxEvent.id, FxEvent.journal_id, FxEvent.kind, original.kind.label("original"),
        FxEvent.payload["cash_effect"].astext.label("cash_effect"), FxEvent.payload["uah"].astext.label("uah"))
        .outerjoin(original, and_(original.company_id == cid, original.id == FxEvent.reversal_of))
        .where(FxEvent.company_id == cid, FxEvent.day.between(spec.start, spec.end),
               FxEvent.journal_id.is_not(None)))
    return _cash(items, balances.lines, spec, {e.journal_id: e for e in events})


def _sales(lines, links, spec, warnings):
    warnings.extend(links["warnings"])
    products = {p["id"]: p["name"] for p in links["products"]}
    customers = {p["id"]: p["name"] for p in links["customers"]}
    index = {x["journal_line_id"]: x for x in lines}
    groups = defaultdict(list)
    for source in links["sources"]:
        p, c = source["product_id"], source["customer_id"]
        if spec.product_id and spec.product_id != p or spec.counterparty_id and spec.counterparty_id != c:
            continue
        groups[p, c].append((source, index[source["journal_line_id"]]))
    revenue = cost = ZERO
    rows = []
    complete = not links["warnings"]
    for (p, c), data in sorted(groups.items(), key=lambda item: tuple(x or 0 for x in item[0])):
        sold = sum((D(x["amount"]) for _, x in data if x["category"] == "revenue"), ZERO)
        costs = [D(x["amount"]) for _, x in data if x["category"] == "cogs"]
        spent = sum(costs, ZERO)
        valid = not links["warnings"] and bool(costs)
        complete &= valid
        revenue += sold
        cost += spent
        rows.append(row(dict(product=products[p], customer=customers[c], revenue=money(sold),
                             cost=money(spent), profit=money(sold-spent) if valid else None,
                             margin=_percent(sold-spent, sold) if valid else None),
                        {"Товар": str(p) if p else None, "Покупець": str(c) if c else None,
                         "Рахунки на оплату": ids(s["invoice_id"] for s, _ in data),
                         "Документи": ids(s["document_id"] for s, _ in data),
                         "Записи журналу": ids(x["journal_entry_id"] for _, x in data),
                         "Рядки журналу": ids(x["journal_line_id"] for _, x in data)}))
    if not complete:
        warnings.append("Прибуток і маржа потребують прив’язки виручки та собівартості.")
    return report([("product", "Товар", "text"), ("customer", "Покупець", "text"),
                   ("revenue", "Дохід", "money"), ("cost", "Собівартість", "money"),
                   ("profit", "Валовий прибуток", "money"), ("margin", "Маржа, %", "percent")],
                  rows, [metric("Чистий дохід", money(revenue)), metric("Собівартість", money(cost)),
                         metric("Валовий прибуток", money(revenue-cost) if complete else None),
                         metric("Маржа", _percent(revenue-cost, revenue) if complete else None, "%")], warnings)


async def analysis(db, cid, spec):
    data = await read_management_ledger(db, company_id=cid, start=spec.start, end=spec.end)
    warnings = list(data["warnings"])
    if data["draft_count"]:
        warnings.append(f"Не враховано чернеток — {data['draft_count']}.")
    if spec.kind == "sales":
        links = await read_management_sales(db, company_id=cid, lines=data["lines"])
        return _sales(data["lines"], links, spec, warnings)
    income = expenses = ZERO
    rows = []
    for x in data["lines"]:
        if x["kind"] == "income":
            income += D(x["amount"])
        else:
            expenses += D(x["amount"])
        details = {"Запис журналу": str(x["journal_entry_id"]), "Рядок": str(x["journal_line_id"])}
        if x["reversal_of_id"]:
            details["Сторно запису"] = str(x["reversal_of_id"])
        details.update({k: str(v) for k, v in x["sources"].items()})
        rows.append(row(dict(date=x["entry_date"], account=x["account_code"], group=GROUPS[x["category"]],
                             income=x["amount"] if x["kind"] == "income" else None,
                             expenses=x["amount"] if x["kind"] == "expenses" else None), details))
    return report([("date", "Дата", "date"), ("account", "Рахунок", "text"), ("group", "Стаття", "text"),
                   ("income", "Доходи", "money"), ("expenses", "Витрати", "money")], rows,
                  [metric("Доходи", money(income)), metric("Витрати", money(expenses)),
                   metric("Результат", money(income-expenses))], warnings)


VAT_CHECKS = {
    "credit_before_available_date": "Податковий кредит відображено раніше доступної дати",
    "document_evidence_amount_mismatch": "Суми документа й підтвердження не збігаються",
    "document_not_registered": "Реєстрація документа не підтверджена",
    "document_source_amount_mismatch": "Суми документа й джерела не збігаються",
    "document_source_direction_mismatch": "Перевірте напрям ПДВ документа",
    "document_without_lines": "У документі немає рядків",
    "duplicate_source_coverage": "Джерело повторюється в документах",
    "invalid_credit_evidence": "Перевірте підтвердження податкового кредиту",
    "journal_accounts_or_amounts_mismatch": "Рахунки або суми проводки не збігаються",
    "journal_date_mismatch": "Перевірте дату проводки",
    "journal_not_posted_at_cutoff": "Запис не проведений на дату перевірки",
    "missing_calculation": "Відсутній розрахунок",
    "missing_credit_evidence": "Бракує підтвердження податкового кредиту",
    "missing_journal": "Відсутня проводка",
    "duplicate_journal": "Кілька проводок на одне джерело",
    "missing_legal_source": "Відсутня підстава документа",
    "missing_posting_timestamp": "Відсутня часова позначка проведення",
    "missing_registration_timing_evidence": "Потрібна підтверджена дата реєстрації",
    "missing_tax_document": "Відсутня податкова накладна або розрахунок коригування",
    "missing_vat_posting_contract": "Немає зв’язку події з проводкою ПДВ",
    "pending_output_vat_decrease": "Зменшення зобов’язань очікує підтвердження",
    "premature_output_vat_decrease": "Перевірте дату зменшення зобов’язань",
    "reversal_link_mismatch": "Не збігається підстава сторно",
    "source_document_not_registered": "Реєстрація документа-підстави не підтверджена",
    "unclassified_tax_settlement_journal": "Звірте нерозподілений запис за розрахунками з бюджетом",
    "unexpected_journal_reversal": "Перевірте сторно проводки",
    "unexpected_zero_tax_journal": "Перевірте проводку за нульової суми ПДВ",
    "unsupported_currency": "Перевірте валюту операції",
}


def _vat_warning(issue):
    code = issue["code"]
    fields = {"journal_id": "запис", "source_id": "подія", "document_id": "документ",
              "line_id": "рядок", "evidence_id": "підтвердження", "credit_minus_debit": "Кт мінус Дт"}
    refs = [f"{label} {issue[k]}" for k, label in fields.items() if issue.get(k) is not None]
    return " · ".join([VAT_CHECKS.get(code, "Перевірте облік ПДВ"), *refs, code])


def _vat(data):
    direction = {"input": "Вхідний", "output": "Вихідний"}
    rows = []
    statuses = {"registered": "Зареєстровано", "prepared": "Підготовлено", "submitted": "Подано",
                "suspended": "Зупинено", "rejected": "Відхилено", "unknown": "Невідомо"}
    for d in data["register"]:
        label = "ПН" if d["document_type"] == "PN" else "РК"
        rows.append(row(dict(date=d["document_date"].isoformat(), source=f"{label} №{d['document_number']}",
                             side=direction[d["direction"]], base=money(d["taxable_base"]),
                             document=money(d["tax_amount"]), expected=None, posted=None, difference=None),
                        {"ID документа": str(d["document_id"]), "Стан реєстрації": statuses.get(
                             d["registration_status"], d["registration_status"]),
                         "Рядки": ids(x["line_id"] for x in d["lines"])}))
    for e in data["events"]:
        rows.append(row(dict(date=e["effective_date"].isoformat(), source=f"Подія №{e['source_id']}",
                             side=direction[e["direction"]], base=money(e["taxable_base"]), document=None,
                             expected=money(e["expected_vat"]), posted=money(e["posted_vat"]),
                             difference=money(e["difference"])),
                        {"Вид події": e["source_kind"], "Записи журналу": ids(e["journal_ids"]),
                         "Документи": ids(doc["document_id"] for doc in e["documents"])}))
    warnings = ["ПДВ документів та облікових подій показано окремо. Суми цих груп не додаються."]
    warnings.extend(_vat_warning(issue) for issue in data["issues"])
    return report([("date", "Дата", "date"), ("source", "Джерело", "text"), ("side", "ПДВ", "text"),
                   ("base", "База", "money"), ("document", "За ПН/РК", "money"),
                   ("expected", "Очікується", "money"), ("posted", "Проведено", "money"),
                   ("difference", "Відхилення", "money")], rows,
                  [metric(direction[s]+" · "+label, money(data["totals"][s][k]))
                   for s in ("output", "input") for k, label in (("expected_vat", "події"), ("posted_vat", "облік"))],
                  warnings)


async def vat(db, cid, spec):
    try:
        # The period selects business dates. Include subsequent registrations known at query time.
        data = await get_vat_register(db, company_id=cid, date_from=spec.start, date_to=spec.end,
                                      as_of=datetime.now(ZoneInfo("Europe/Kyiv")))
    except VatRegisterError as exc:
        if "10000" in str(exc):
            raise ManagementError("Перевищено ліміт реєстру ПДВ. Звіт не скорочено.") from exc
        raise ManagementError("Перевірте налаштування рахунків ПДВ та первинних документів.") from exc
    return _vat(data)
