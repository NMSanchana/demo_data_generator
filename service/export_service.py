import csv
import io
import json
import re
import zipfile
from datetime import date, datetime
from decimal import Decimal

FORMATS = {
    "json": ("application/json", "json"),
    "xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xlsx"),
    "pdf": ("application/pdf", "pdf"),
    "csv": ("text/csv; charset=utf-8", "csv"),
}

PDF_ROWS_PER_SCREEN = 2000
PDF_MAX_COLUMNS = 12
_ILLEGAL_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def normalise_format(value: str | None) -> str:
    fmt = (value or "json").strip().lower()
    if fmt == "excel":
        fmt = "xlsx"
    if fmt not in FORMATS:
        raise ValueError(f"Unsupported format '{value}'. Use one of: json, xlsx, pdf, csv")
    return fmt


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


def _cell(value):
    if value is None:
        return None
    if isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, Decimal):
        return float(value)
    return _ILLEGAL_XML.sub("", _text(value))


def _columns(screen: dict) -> list[str]:
    names: list[str] = []
    for f in screen.get("fields") or []:
        name = f.get("field_name") if isinstance(f, dict) else f
        if name and name not in names:
            names.append(name)
    for row in screen.get("rows") or []:
        if isinstance(row, dict):
            for key in row:
                if key not in names:
                    names.append(key)
    return names


def _screen_label(screen: dict) -> str:
    return screen.get("screen") or screen.get("screen_id") or "screen"


def _safe(text: str, fallback: str = "screen") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", text or "").strip("._")
    return cleaned or fallback


def _sheet_title(label: str, used: set[str]) -> str:
    base = re.sub(r"[\[\]\*\?/\\:]", " ", label).strip()[:28] or "Screen"
    title, n = base, 2
    while title.lower() in used:
        suffix = f" {n}"
        title = base[: 31 - len(suffix)] + suffix
        n += 1
    used.add(title.lower())
    return title


def to_json(bundle: dict) -> bytes:
    return json.dumps(bundle, ensure_ascii=False, indent=2, default=str).encode("utf-8")


def to_csv(bundle: dict) -> tuple[bytes, str, str]:
    screens = bundle.get("screens") or []

    def one(screen: dict) -> bytes:
        cols = _columns(screen)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(cols)
        for row in screen.get("rows") or []:
            writer.writerow([_text(row.get(c)) for c in cols])
        return ("﻿" + buf.getvalue()).encode("utf-8")

    if len(screens) == 1:
        return one(screens[0]), FORMATS["csv"][0], "csv"
    out = io.BytesIO()
    used: set[str] = set()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for s in screens:
            name = _safe(_screen_label(s))
            base, n = name, 2
            while name.lower() in used:
                name = f"{base}_{n}"
                n += 1
            used.add(name.lower())
            z.writestr(f"{name}.csv", one(s))
    return out.getvalue(), "application/zip", "zip"


def to_xlsx(bundle: dict) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook(write_only=False)
    index = wb.active
    index.title = "Index"
    head_fill = PatternFill("solid", start_color="1F3A5F")
    head_font = Font(bold=True, color="FFFFFF")

    profile = bundle.get("profile") or {}
    index.append(["Profile", profile.get("name") or profile.get("id") or ""])
    index.append(["Exported at", _text(bundle.get("exported_at"))])
    index.append([])
    index_header = ["Sheet", "Screen", "Module", "Feature", "Version", "Status", "APM ready", "Rows"]
    index.append(index_header)
    header_row = index.max_row
    for c in range(1, len(index_header) + 1):
        index.cell(row=header_row, column=c).font = head_font
        index.cell(row=header_row, column=c).fill = head_fill
    index["A1"].font = Font(bold=True)
    index["A2"].font = Font(bold=True)

    used = {"index"}
    for screen in bundle.get("screens") or []:
        title = _sheet_title(_screen_label(screen), used)
        ws = wb.create_sheet(title)
        cols = _columns(screen)
        ws.append(cols)
        for c in range(1, len(cols) + 1):
            cell = ws.cell(row=1, column=c)
            cell.font = head_font
            cell.fill = head_fill
            cell.alignment = Alignment(vertical="center")
        widths = [len(str(c)) for c in cols]
        rows = screen.get("rows") or []
        for row in rows:
            values = [_cell(row.get(c)) for c in cols]
            ws.append(values)
            for i, v in enumerate(values):
                if v is not None:
                    widths[i] = max(widths[i], min(len(str(v)), 50))
        for i, w in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(i)].width = max(10, min(w + 2, 52))
        ws.freeze_panes = "A2"
        if cols:
            ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{max(len(rows) + 1, 1)}"
        index.append([
            title, _screen_label(screen), screen.get("module") or screen.get("kms_module") or "",
            screen.get("feature_name") or "", screen.get("version_no"), screen.get("status") or "",
            "Yes" if screen.get("apm_ready") else "No", len(rows),
        ])
        link = index.cell(row=index.max_row, column=1)
        link.hyperlink = f"#'{title}'!A1"
        link.font = Font(color="0563C1", underline="single")
    for i, w in enumerate([24, 32, 18, 28, 10, 12, 11, 8], start=1):
        index.column_dimensions[get_column_letter(i)].width = w
    index.freeze_panes = f"A{header_row + 1}"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def to_pdf(bundle: dict) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    styles = getSampleStyleSheet()
    cell_style = ParagraphStyle("cell", parent=styles["BodyText"], fontSize=6.5, leading=8)
    head_style = ParagraphStyle("head", parent=cell_style, textColor=colors.white, fontName="Helvetica-Bold")
    note_style = ParagraphStyle("note", parent=styles["BodyText"], fontSize=8, textColor=colors.HexColor("#555555"))

    def esc(text: str) -> str:
        return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def clip(text: str, n: int = 120) -> str:
        return text if len(text) <= n else text[: n - 1] + "…"

    buf = io.BytesIO()
    page = landscape(A4)
    profile = bundle.get("profile") or {}
    doc = SimpleDocTemplate(
        buf, pagesize=page, leftMargin=12 * mm, rightMargin=12 * mm, topMargin=12 * mm, bottomMargin=14 * mm,
        title=f"Demo data - {profile.get('name') or profile.get('id') or ''}",
    )
    usable = page[0] - 24 * mm
    screens = bundle.get("screens") or []
    story = [
        Paragraph("Demo data bundle", styles["Title"]),
        Paragraph(esc(str(profile.get("name") or profile.get("id") or "")), styles["Heading2"]),
        Paragraph(f"Exported at {esc(_text(bundle.get('exported_at')))}", note_style),
        Spacer(1, 6 * mm),
    ]
    summary = [[Paragraph(h, head_style) for h in ("Screen", "Module", "Feature", "Version", "Status", "Rows")]]
    for s in screens:
        summary.append([
            Paragraph(esc(_screen_label(s)), cell_style),
            Paragraph(esc(s.get("module") or s.get("kms_module") or ""), cell_style),
            Paragraph(esc(s.get("feature_name") or ""), cell_style),
            Paragraph(esc(_text(s.get("version_no"))), cell_style),
            Paragraph(esc(s.get("status") or ""), cell_style),
            Paragraph(str(len(s.get("rows") or [])), cell_style),
        ])
    sw = [usable * f for f in (0.26, 0.16, 0.26, 0.08, 0.14, 0.10)]
    st = Table(summary, colWidths=sw, repeatRows=1)
    st.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F3A5F")),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#CCCCCC")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F4F6F9")]),
    ]))
    story.append(st)

    for s in screens:
        story.append(PageBreak())
        cols = _columns(s)
        rows = s.get("rows") or []
        story.append(Paragraph(esc(_screen_label(s)), styles["Heading2"]))
        meta = f"{len(rows)} rows"
        if s.get("version_no") is not None:
            meta += f" · version {s['version_no']}"
        if s.get("module"):
            meta += f" · {esc(s['module'])}"
        story.append(Paragraph(meta, note_style))
        story.append(Spacer(1, 3 * mm))
        if not cols or not rows:
            story.append(Paragraph("No rows.", note_style))
            continue
        shown_cols = cols[:PDF_MAX_COLUMNS]
        extra = len(cols) - len(shown_cols)
        shown_rows = rows[:PDF_ROWS_PER_SCREEN]
        data = [[Paragraph(esc(c), head_style) for c in shown_cols]]
        for row in shown_rows:
            data.append([Paragraph(esc(clip(_text(row.get(c)))), cell_style) for c in shown_cols])
        t = Table(data, colWidths=[usable / len(shown_cols)] * len(shown_cols), repeatRows=1)
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F3A5F")),
            ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#CCCCCC")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F4F6F9")]),
            ("LEFTPADDING", (0, 0), (-1, -1), 3), ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ]))
        story.append(t)
        notes = []
        if extra > 0:
            notes.append(f"{extra} more column(s) not shown; download Excel or CSV for every column.")
        if len(rows) > len(shown_rows):
            notes.append(f"Showing the first {len(shown_rows)} of {len(rows)} rows; download Excel or CSV for all rows.")
        for n in notes:
            story.append(Spacer(1, 2 * mm))
            story.append(Paragraph(n, note_style))

    def footer(canvas, d):
        canvas.saveState()
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(colors.HexColor("#777777"))
        canvas.drawRightString(page[0] - 12 * mm, 7 * mm, f"Page {d.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


def _normalise_rows(bundle: dict) -> dict:
    screens = []
    for s in bundle.get("screens") or []:
        rows = []
        for r in s.get("rows") or []:
            if isinstance(r, str):
                try:
                    r = json.loads(r)
                except ValueError:
                    r = {}
            rows.append(r if isinstance(r, dict) else {})
        screens.append({**s, "rows": rows})
    return {**bundle, "screens": screens}


def render(bundle: dict, fmt: str) -> tuple[bytes, str, str]:
    fmt = normalise_format(fmt)
    bundle = _normalise_rows(bundle)
    if fmt == "json":
        return to_json(bundle), FORMATS["json"][0], "json"
    if fmt == "xlsx":
        return to_xlsx(bundle), FORMATS["xlsx"][0], "xlsx"
    if fmt == "pdf":
        return to_pdf(bundle), FORMATS["pdf"][0], "pdf"
    return to_csv(bundle)