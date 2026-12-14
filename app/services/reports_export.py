"""In-memory copies of an authorized projection. No input paths, formulas or network."""
import csv
from datetime import date
from decimal import Decimal
from io import BytesIO, StringIO
from pathlib import Path
from threading import Lock

from app.services.management_analysis import ManagementError

MIME = {"csv": "text/csv", "pdf": "application/pdf",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}
NUMBERS = {"money", "qty", "percent"}
_PDF = Lock()


def _csv_text(value):
    clean = value.lstrip(" \r\n\t\v\f\ufeff\u200b\u00a0").lstrip()
    if clean.startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")) or value.startswith(("\t", "\r", "\n")):
        return "'" + value
    return value


def _csv(data):
    out = StringIO(newline="")
    writer = csv.writer(out, delimiter=";", quoting=csv.QUOTE_ALL)
    cols = data["columns"]
    writer.writerow([c["label"] for c in cols])
    for item in data["rows"]:
        fields = []
        for c in cols:
            value = item["values"][c["key"]]
            if value is None:
                fields.append("")
            elif c["type"] in NUMBERS:
                fields.append(format(Decimal(value), "f").replace(".", ","))
            else:
                fields.append(_csv_text(str(value)))
        writer.writerow(fields)
    return out.getvalue().encode("utf-8-sig")


def _heading(data):
    return f"{data['company_name']}   ·   {data['start']} — {data['end']}   ·   {len(data['rows'])} ряд."


def _notes(data):
    return [*data["filters"], *data["warnings"]]


def _metrics(data):
    return "    /    ".join(m["label"] + "   " + (
        f"{m['value']} {m['unit']}" if m["value"] is not None else "—") for m in data["metrics"])


def _xlsx(data):
    import xlsxwriter
    buf = BytesIO()
    with xlsxwriter.Workbook(buf, {"in_memory": True, "strings_to_urls": False,
                                   "strings_to_formulas": False}) as book:
        sheet = book.add_worksheet("Звіт")
        sheet.hide_gridlines(2)
        sheet.set_landscape()
        sheet.fit_to_pages(1, 0)
        cols = data["columns"]
        navy, teal = "#163453", "#006E69"
        title = book.add_format({"bold": True, "font_size": 16, "font_color": "#FFFFFF", "bg_color": navy})
        head = book.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": teal, "text_wrap": True})
        note = book.add_format({"font_color": navy, "text_wrap": True, "valign": "vcenter"})
        styles = {}
        for alt in (0, 1):
            for key, pattern in (("text", "@"), ("date", "dd.mm.yyyy"), ("money", "#,##0.00;[Red](#,##0.00)"),
                                 ("percent", '0.00"%"'), ("qty", "#,##0.####")):
                styles[alt, key] = book.add_format({"num_format": pattern, "valign": "vcenter",
                    "text_wrap": True, "font_color": navy, "bg_color": "#EFF6FA" if alt else "#FFFFFF"})

        def string(page, r, c, val, fmt):
            if page.write_string(r, c, str(val), fmt) != 0:
                raise ManagementError("Текст не вміщується в клітинку Excel. Скористайтеся CSV або фільтром.")

        for i, col in enumerate(cols):
            sheet.set_column(i, i, 31 if col["type"] == "text" else 17 if col["type"] == "date" else 23)
        for i, value in enumerate([data["title"], _heading(data), _metrics(data)]):
            fmt = note if i else title
            sheet.merge_range(i, 0, i, len(cols)-1, "", fmt)
            string(sheet, i, 0, value, fmt)
            sheet.set_row(i, 36 if i == 2 else 29)
        for j, c in enumerate(cols):
            string(sheet, 3, j, c["label"], head)
        sheet.set_row(3, 35)
        sheet.freeze_panes(4, 1)
        sheet.repeat_rows(0, 3)
        if data["rows"]:
            sheet.autofilter(3, 0, 3 + len(data["rows"]), len(cols)-1)
        for i, item in enumerate(data["rows"], 4):
            for j, c in enumerate(cols):
                value = item["values"][c["key"]]
                kind = c["type"]
                style = styles[i % 2, kind]
                if value is None:
                    sheet.write_blank(i, j, None, style)
                elif kind in NUMBERS and len(Decimal(value).as_tuple().digits) <= 15:
                    sheet.write_number(i, j, Decimal(value), style)
                elif kind == "date" and str(value) >= "1900-03-01":
                    sheet.write_datetime(i, j, date.fromisoformat(value), style)
                else:
                    string(sheet, i, j, value, styles[i % 2, "text"])
        meta = book.add_worksheet("Умови й джерела")
        meta.set_column(0, 0, 27)
        meta.set_column(1, 1, 89)
        meta.freeze_panes(1, 0)
        extra = [("Параметр", "Значення"), ("Підприємство", data["company_name"]),
                 ("SHA-256", data["hash"]), *(("Фільтр", v) for v in data["filters"]),
                 *(("Увага", v) for v in data["warnings"])]
        for n, item in enumerate(data["rows"], 5):
            extra.extend((f"Рядок {n} · {k}", v) for k, v in item["details"].items() if v is not None)
        for i, pair in enumerate(extra):
            for j, v in enumerate(pair):
                string(meta, i, j, v, head if not i else styles[i % 2, "text"])
    return buf.getvalue()


def _fonts():
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    if "ERPRegular" in pdfmetrics.getRegisteredFontNames() and "ERPBold" in pdfmetrics.getRegisteredFontNames():
        return
    for folder, regular, bold in (
            ("/usr/share/fonts/truetype/dejavu", "DejaVuSans.ttf", "DejaVuSans-Bold.ttf"),
            ("/System/Library/Fonts/Supplemental", "Arial.ttf", "Arial Bold.ttf"),
            ("C:/Windows/Fonts", "arial.ttf", "arialbd.ttf")):
        if all((Path(folder) / filename).is_file() for filename in (regular, bold)):
            pdfmetrics.registerFont(TTFont("ERPRegular", str(Path(folder)/regular)))
            pdfmetrics.registerFont(TTFont("ERPBold", str(Path(folder)/bold)))
            return
    raise ManagementError("Для PDF встановіть DejaVu Sans або Arial зі звичайним і жирним накресленнями.")


def _pdf(data):
    from reportlab.lib.colors import HexColor
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.pdfbase.pdfmetrics import stringWidth
    from reportlab.pdfgen.canvas import Canvas
    from reportlab.lib.utils import simpleSplit
    _fonts()
    regular, bold = "ERPRegular", "ERPBold"
    navy, teal = "#153451", "#006E69"
    buf = BytesIO()
    width, height = landscape(A4)
    pdf = Canvas(buf, pagesize=(width, height), pageCompression=1)
    pdf.setTitle(data["title"])
    cols = data["columns"]
    weights = [{"text": 1.55, "date": 0.97}.get(c["type"], 1.15) for c in cols]
    span = width-60
    widths = [span * w / sum(weights) for w in weights]

    def lines(value, available, font=regular, size=9):
        result = []
        for part in simpleSplit(value, font, size, available):
            # Also split an unusually long single token, e.g. a catalogue number.
            while stringWidth(part, font, size) > available:
                lo, hi = 1, len(part)
                while lo+1 < hi:
                    mid = (lo+hi)//2
                    if stringWidth(part[:mid], font, size) <= available:
                        lo = mid
                    else:
                        hi = mid
                result.append(part[:lo])
                part = part[lo:]
            result.append(part)
        return result or [""]

    def band(y, values, heading=False, shade=False):
        font = bold if heading else regular
        grid, sizes = [], []
        for c, w, v in zip(cols, widths, values):
            if not heading and c["type"] in NUMBERS:
                size = min(9, (w-10) / max(1, stringWidth(v, font, 1)))
                if size < 6:
                    raise ManagementError("Сума не вміщується в PDF. Використайте Excel або CSV.")
                grid.append([v])
                sizes.append(size)
            else:
                grid.append(lines(v, w-10, font))
                sizes.append(9)
        depth = max(len(cell) for cell in grid)*12+10
        if depth > height-184:
            raise ManagementError("Рядок перевищує сторінку PDF. Використайте Excel або CSV.")
        if y-depth < 41:
            y = page(True)
        pdf.setFillColor(HexColor(teal if heading else "#EEF5F8" if shade else "#FFFFFF"))
        pdf.rect(30, y-depth, span, depth, fill=1, stroke=0)
        pdf.setFillColor(HexColor("#FFFFFF" if heading else navy))
        pdf.setFont(font, 9)
        x = 30
        for c, w, cell, size in zip(cols, widths, grid, sizes):
            pdf.setFont(font, size)
            right = c["type"] in NUMBERS
            for i, value in enumerate(cell):
                draw = pdf.drawRightString if right else pdf.drawString
                draw(x+w-5 if right else x+5, y-14-i*12, value)
            x += w
        return y-depth

    def page(table=False, first=False):
        if not first:
            pdf.showPage()
        pdf.setFillColor(HexColor(navy))
        pdf.setFont(bold, 17)
        pdf.drawString(30, height-39, data["title"])
        pdf.setFont(regular, 8)
        pdf.drawString(30, 21, "ERP   /   Внутрішній звіт    ·    SHA-256   " + data["hash"])
        pdf.drawRightString(width-30, 21, "Сторінка " + str(pdf.getPageNumber()))
        y = height-57
        pdf.setFont(regular, 10)
        for v in lines(_heading(data), span, regular, 10):
            pdf.drawString(30, y, v)
            y -= 13
        return band(y-5, [c["label"] for c in cols], True) if table else y-7

    y = page(first=True)
    for i, note in enumerate([_metrics(data), *_notes(data)]):
        font = regular if i else bold
        for label in lines(note, span, font, 10):
            if y < 54:
                y = page()
            pdf.setFillColor(HexColor(navy if i else teal))
            pdf.setFont(font, 10)
            pdf.drawString(30, y, label)
            y -= 14
        y -= 5
    y = page(True) if y < 120 else band(y, [c["label"] for c in cols], True)
    for i, item in enumerate(data["rows"]):
        values = []
        for c in cols:
            value = item["values"][c["key"]]
            if value is None:
                value = "—"
            elif c["type"] in NUMBERS:
                value = str(value).replace(".", ",")
            values.append(str(value))
        y = band(y, values, shade=i % 2)
    pdf.save()
    return buf.getvalue()


def render(data, fmt):
    try:
        if fmt == "csv":
            return _csv(data)
        if fmt == "xlsx":
            return _xlsx(data)
        if fmt == "pdf":
            with _PDF:
                return _pdf(data)
    except ImportError as exc:
        raise ManagementError("Перевірте встановлення пакетів експорту на сервері ERP.") from exc
    raise ManagementError("Формат недоступний.")
