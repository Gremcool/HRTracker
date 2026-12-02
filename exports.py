"""CSV / Excel / Word exports. Rich text is converted to readable text (Excel/CSV) or real formatting (Word)."""
from __future__ import annotations

import io
import re
from datetime import date

import pandas as pd
from bs4 import BeautifulSoup, NavigableString, Tag
from docx import Document
from docx.enum.section import WD_ORIENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

import config
from richtext import html_to_text, looks_like_html, sanitize_html

# field, width (cm, for A4 landscape = 27.7 usable), excel width
BASE_COLS = [("ref", 1.1, 7), ("issue", 5.7, 55), ("recommendations", 4.9, 45), ("corrective", 4.9, 45),
             ("deadline", 2.9, 22), ("responsible", 2.6, 26), ("status", 1.9, 15), ("comments", 3.3, 35)]


def columns(df: pd.DataFrame, custom: list[tuple[str, str]], include_section: bool = True):
    cols = [(f, config.FIELD_LABELS[f], w, xw) for f, w, xw in BASE_COLS]
    if "due_date" in df.columns:  # place the computed due date right after the deadline text
        i = [c[0] for c in cols].index("deadline") + 1
        cols.insert(i, ("due_date", config.FIELD_LABELS["due_date"], 1.9, 13))
    for k, label in custom:
        cols.append((f"cf_{k}", label, 3.0, 30))
    return cols


def plain_frame(df: pd.DataFrame, custom, labels=True) -> pd.DataFrame:
    cols = columns(df, custom)
    out = pd.DataFrame({(lab if labels else f): df[f].map(html_to_text) if f in df else "" for f, lab, *_ in cols})
    if "section" in df.columns:
        out.insert(1, config.FIELD_LABELS["section"] if labels else "section", df["section"].values)
    return out


def to_csv_bytes(df, custom) -> bytes:
    return plain_frame(df, custom).to_csv(index=False).encode("utf-8-sig")   # BOM so Excel reads UTF-8 correctly


# ---------------------------------------------------------------- Excel
def to_xlsx_bytes(df: pd.DataFrame, custom, kpi: dict | None = None) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Action Plan"
    cols = columns(df, custom)
    has_section = "section" in df.columns
    heads = [c[1] for c in cols]
    widths = [c[3] for c in cols]
    if has_section:
        heads.insert(1, config.FIELD_LABELS["section"]); widths.insert(1, 24)
    ws.append([config.REPORT_TITLE]); ws["A1"].font = Font(bold=True, size=13, color="1E3C72")
    ws.append([f"Exported {date.today():%d %b %Y}  |  {len(df)} item(s)"]); ws["A2"].font = Font(italic=True, color="666666")
    ws.append([])
    ws.append(heads)
    thin = Side(style="thin", color="BBBBBB")
    for c in ws[4]:
        c.font = Font(bold=True, color="FFFFFF"); c.fill = PatternFill("solid", fgColor="2C3E50")
        c.alignment = Alignment(wrap_text=True, vertical="center"); c.border = Border(top=thin, bottom=thin, left=thin, right=thin)
    status_col = heads.index(config.FIELD_LABELS["status"]) + 1
    for _, r in df.iterrows():
        vals = []
        for f, *_ in cols:
            vals.append(html_to_text(r[f]) if f in df.columns else "")
        if has_section:
            vals.insert(1, r["section"])
        ws.append(vals)
        row = ws.max_row
        for c in ws[row]:
            c.alignment = Alignment(wrap_text=True, vertical="top"); c.border = Border(top=thin, bottom=thin, left=thin, right=thin)
        bg, fg = config.STATUS_COLOURS.get(r["status"], ("#6c757d", "white"))
        cell = ws.cell(row=row, column=status_col)
        cell.fill = PatternFill("solid", fgColor=bg.lstrip("#")); cell.font = Font(bold=True, color="FFFFFF" if fg == "white" else "000000")
        if "overdue" in df.columns and bool(r["overdue"]):
            dd = ws.cell(row=row, column=heads.index(config.FIELD_LABELS["due_date"]) + 1)
            dd.font = Font(bold=True, color="C00000")
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "B5"
    ws.auto_filter.ref = f"A4:{get_column_letter(len(heads))}{max(ws.max_row, 5)}"
    ws.page_setup.orientation = "landscape"; ws.page_setup.fitToWidth = 1; ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_title_rows = "4:4"
    s = wb.create_sheet("Summary")
    s.append(["Status", "Items"]); [setattr(c, "font", Font(bold=True)) for c in s[1]]
    for stt, n in df["status"].value_counts().items():
        s.append([stt, int(n)])
    if kpi:
        s.append([]); s.append(["Overdue (open and past due date)", kpi.get("overdue", 0)])
        s.append(["Total", kpi.get("total", len(df))])
    s.column_dimensions["A"].width = 38
    buf = io.BytesIO(); wb.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------- Word
def _shade(cell, hex_fill: str):
    tcPr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd"); shd.set(qn("w:val"), "clear"); shd.set(qn("w:color"), "auto"); shd.set(qn("w:fill"), hex_fill)
    tcPr.append(shd)


def _add_runs(par, node, bold=False, italic=False, underline=False, size=Pt(8)):
    for ch in node.children:
        if isinstance(ch, NavigableString):
            t = str(ch).replace("\xa0", " ")
            if t:
                r = par.add_run(t); r.bold, r.italic, r.underline = bold or None, italic or None, underline or None
                r.font.size = size
        elif isinstance(ch, Tag):
            if ch.name == "br":
                par.add_run().add_break()
            elif ch.name in ("strong", "b"):
                _add_runs(par, ch, True, italic, underline, size)
            elif ch.name in ("em", "i"):
                _add_runs(par, ch, bold, True, underline, size)
            elif ch.name == "u":
                _add_runs(par, ch, bold, italic, True, size)
            else:
                _add_runs(par, ch, bold, italic, underline, size)


def _fmt_par(p):
    p.paragraph_format.space_after = Pt(2); p.paragraph_format.space_before = Pt(0)


def html_into_cell(cell, value, size=Pt(8)):
    """Write sanitised HTML (paragraphs, lists, bold/italic/underline, nested tables) into a docx cell."""
    value = "" if value is None else str(value)
    if not value.strip():
        return
    html_s = sanitize_html(value)
    soup = BeautifulSoup(html_s, "html.parser")
    first = True

    def new_par():
        nonlocal first
        if first:
            first = False
            p = cell.paragraphs[0]
        else:
            p = cell.add_paragraph()
        _fmt_par(p)
        return p

    for el in soup.children:
        if isinstance(el, NavigableString):
            if str(el).strip():
                p = new_par(); r = p.add_run(str(el).strip()); r.font.size = size
        elif el.name in ("ul", "ol"):
            for i, li in enumerate(el.find_all("li", recursive=False), start=1):
                p = new_par(); p.paragraph_format.left_indent = Cm(0.35); p.paragraph_format.first_line_indent = Cm(-0.35)
                r = p.add_run(f"{i}. " if el.name == "ol" else "• "); r.font.size = size
                _add_runs(p, li, size=size)
        elif el.name == "table":
            rows = el.find_all("tr")
            ncols = max((len(r.find_all(["td", "th"], recursive=False)) for r in rows), default=1)
            if first:
                first = False
            t = cell.add_table(rows=len(rows), cols=ncols)
            t.style = "Table Grid"
            for ri, tr in enumerate(rows):
                for ci, td in enumerate(tr.find_all(["td", "th"], recursive=False)[:ncols]):
                    c = t.cell(ri, ci); c.paragraphs[0].text = ""
                    html_into_cell(c, "".join(str(x) for x in td.contents), Pt(7))
            cell.add_paragraph().paragraph_format.space_after = Pt(0)
        else:
            p = new_par(); _add_runs(p, el, size=size)
    if first is True:  # nothing written
        return


def _field(par, instr):
    for t, txt in (("begin", None), (None, instr), ("end", None)):
        r = par.add_run(); r.font.size = Pt(8)
        if t:
            fc = OxmlElement("w:fldChar"); fc.set(qn("w:fldCharType"), t); r._r.append(fc)
        else:
            it = OxmlElement("w:instrText"); it.set(qn("xml:space"), "preserve"); it.text = txt; r._r.append(it)


def to_docx_bytes(df: pd.DataFrame, custom, subtitle: str = "", kpi: dict | None = None) -> bytes:
    doc = Document()
    sec = doc.sections[0]
    sec.orientation = WD_ORIENT.LANDSCAPE
    sec.page_width, sec.page_height = Cm(29.7), Cm(21.0)
    for side in ("left_margin", "right_margin"):
        setattr(sec, side, Cm(1.0))
    sec.top_margin = sec.bottom_margin = Cm(1.5)
    doc.styles["Normal"].font.name = "Calibri"; doc.styles["Normal"].font.size = Pt(9)

    h = doc.add_paragraph(); r = h.add_run(config.REPORT_TITLE); r.bold = True; r.font.size = Pt(14); r.font.color.rgb = RGBColor(0x1E, 0x3C, 0x72)
    sub = f"Exported {date.today():%d %B %Y}  |  {len(df)} item(s)" + (f"  |  {subtitle}" if subtitle else "")
    if kpi:
        sub += (f"  |  Completed {kpi['completed']}, In progress {kpi['in_progress']}, "
                f"Not started {kpi['not_started']}, Overdue {kpi['overdue']}")
    p = doc.add_paragraph(); rr = p.add_run(sub); rr.italic = True; rr.font.size = Pt(8.5); rr.font.color.rgb = RGBColor(0x66, 0x66, 0x66)

    cols = columns(df, custom)
    table = doc.add_table(rows=1, cols=len(cols)); table.style = "Table Grid"; table.autofit = False
    hdr = table.rows[0]
    trPr = hdr._tr.get_or_add_trPr(); th = OxmlElement("w:tblHeader"); th.set(qn("w:val"), "true"); trPr.append(th)  # repeat on every page
    total_w = 27.6; scale = total_w / sum(c[2] for c in cols)
    widths = [Cm(c[2] * scale) for c in cols]
    tblPr = table._tbl.tblPr
    layout = OxmlElement("w:tblLayout"); layout.set(qn("w:type"), "fixed"); tblPr.append(layout)   # honour the widths below
    for i, col in enumerate(table.columns):
        col.width = widths[i]                                                                         # <w:tblGrid>
    for i, (f, label, *_rest) in enumerate(cols):
        c = hdr.cells[i]; c.width = widths[i]; _shade(c, "2C3E50")
        c.paragraphs[0].text = ""; rn = c.paragraphs[0].add_run(label); rn.bold = True; rn.font.size = Pt(8.5); rn.font.color.rgb = RGBColor(255, 255, 255)
    last_section = object()
    for _, row in df.iterrows():
        if "section" in df.columns and row["section"] != last_section:
            last_section = row["section"]
            if last_section:
                sr = table.add_row(); m = sr.cells[0].merge(sr.cells[-1]); _shade(m, "DCE6F1")
                m.paragraphs[0].text = ""; rn = m.paragraphs[0].add_run(str(last_section)); rn.bold = True; rn.font.size = Pt(9)
        tr = table.add_row()
        for i, (f, *_r) in enumerate(cols):
            c = tr.cells[i]; c.width = widths[i]
            val = row[f] if f in df.columns else ""
            if f in db_rich() or f.startswith("cf_"):
                html_into_cell(c, val)
            else:
                txt = "" if pd.isna(val) else str(val)
                c.paragraphs[0].text = ""; rn = c.paragraphs[0].add_run(txt); rn.font.size = Pt(8)
                if f == "status":
                    bg, fg = config.STATUS_COLOURS.get(txt, ("#6c757d", "white")); _shade(c, bg.lstrip("#"))
                    rn.bold = True; rn.font.color.rgb = RGBColor(255, 255, 255) if fg == "white" else RGBColor(0, 0, 0)
                if f == "due_date" and "overdue" in df.columns and bool(row["overdue"]):
                    rn.bold = True; rn.font.color.rgb = RGBColor(0xC0, 0, 0)
            _fmt_par(c.paragraphs[0])
    fp = sec.footer.paragraphs[0]; fp.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r0 = fp.add_run("Page "); r0.font.size = Pt(8); _field(fp, "PAGE"); r1 = fp.add_run(" of "); r1.font.size = Pt(8); _field(fp, "NUMPAGES")
    buf = io.BytesIO(); doc.save(buf)
    return buf.getvalue()


def db_rich():
    return {"issue", "recommendations", "corrective"}
