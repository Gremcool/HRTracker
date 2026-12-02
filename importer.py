"""Parse an audit action-plan Word table (.docx) into structured items.

Handles: merged cells, full-width section rows, nested tables, bullets/numbering,
bold/italic/underline, blank or duplicate refs, and unknown extra columns.
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field

import docx
from docx.oxml.ns import qn
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph

from richtext import html_to_text, is_blank_html, plain

# (field, keywords) -- first match wins, order matters
HEADER_RULES = [
    ("ref", ["ref"]),
    ("recommendations", ["recommend"]),
    ("issue", ["issue", "finding", "observation"]),
    ("corrective", ["way forward", "corrective", "management response", "management comment", "action"]),
    ("deadline", ["deadline", "timeline", "due date", "implementation date"]),
    ("responsible", ["responsible", "owner"]),
    ("status", ["status"]),
    ("comments", ["comment", "remark", "progress"]),
    ("section", ["directorate", "section", "department"]),
]
RICH_FIELDS = {"issue", "recommendations", "corrective"}
PLAIN_FIELDS = {"ref", "deadline", "responsible", "status", "section"}


@dataclass
class ParseResult:
    items: list = field(default_factory=list)
    extra_columns: list = field(default_factory=list)   # [(key, label)]
    warnings: list = field(default_factory=list)
    sections: list = field(default_factory=list)
    table_rows: int = 0


def _norm_header(text: str) -> str:
    return re.sub(r"[^a-z0-9/ ]+", " ", text.lower()).strip()


def map_headers(headers: list[str]):
    """Return ([field or None per column], [extra (key,label)])."""
    mapping, used, extras = [], set(), []
    for i, h in enumerate(headers):
        nh = _norm_header(h)
        chosen = None
        if nh:
            for fld, kws in HEADER_RULES:
                if fld in used:
                    continue
                if any((nh == kw) if kw == "ref" else (kw in nh) for kw in kws) or (fld == "ref" and nh.startswith("ref")):
                    chosen = fld
                    break
        if chosen:
            used.add(chosen)
            mapping.append(chosen)
        else:
            mapping.append(None)
            if nh:
                extras.append((i, h.strip()))
    return mapping, extras


# ---------- cell -> HTML ----------
def _numbering_kinds(document) -> dict:
    """numId -> {ilvl: 'bullet'|'decimal'|...}"""
    kinds: dict = {}
    try:
        root = document.part.numbering_part.element
    except Exception:
        return kinds
    abstract = {}
    for an in root.findall(qn("w:abstractNum")):
        lv = {}
        for l in an.findall(qn("w:lvl")):
            fmt = l.find(qn("w:numFmt"))
            lv[int(l.get(qn("w:ilvl")))] = fmt.get(qn("w:val")) if fmt is not None else "decimal"
        abstract[an.get(qn("w:abstractNumId"))] = lv
    for num in root.findall(qn("w:num")):
        aid = num.find(qn("w:abstractNumId"))
        if aid is not None:
            kinds[num.get(qn("w:numId"))] = abstract.get(aid.get(qn("w:val")), {})
    return kinds


def _para_html(par: Paragraph) -> str:
    segs: list[list] = []  # [fmt tuple, text]
    try:
        inner = list(par.iter_inner_content())
    except Exception:
        inner = list(par.runs)
    runs = []
    for it in inner:
        runs.extend(it.runs if hasattr(it, "runs") and not hasattr(it, "bold") else [it])
    for r in runs:
        t = r.text
        if not t:
            continue
        fmt = (bool(r.bold), bool(r.italic), bool(r.underline))
        if segs and segs[-1][0] == fmt:
            segs[-1][1] += t
        else:
            segs.append([fmt, t])
    out = ""
    for (b, i, u), t in segs:
        if not t.strip() and not out:
            continue
        s = html.escape(t).replace("\t", " ").replace("\n", "<br>")
        if u: s = f"<u>{s}</u>"
        if i: s = f"<em>{s}</em>"
        if b: s = f"<strong>{s}</strong>"
        out += s
    return out.strip()


def _table_html(tbl: Table, kinds, doc) -> str:
    rows = []
    for tr in tbl._tbl.tr_lst:
        cells = []
        for tc in tr.tc_lst:
            c = _Cell(tc, tbl)
            inner = _cell_html(c, kinds, doc) or ""
            span = tc.grid_span
            attr = f' colspan="{span}"' if span and span > 1 else ""
            cells.append(f"<td{attr}>{inner}</td>")
        rows.append("<tr>" + "".join(cells) + "</tr>")
    return "<table>" + "".join(rows) + "</table>"


def _cell_html(cell: _Cell, kinds, doc) -> str:
    out, list_buf, list_tag = [], [], None

    def flush():
        nonlocal list_buf, list_tag
        if list_buf:
            out.append(f"<{list_tag}>" + "".join(f"<li>{x}</li>" for x in list_buf) + f"</{list_tag}>")
        list_buf, list_tag = [], None

    for child in cell._tc.iterchildren():
        if child.tag == qn("w:p"):
            par = Paragraph(child, cell)
            h = _para_html(par)
            if not h:
                continue
            numpr = child.find(qn("w:pPr") + "/" + qn("w:numPr"))
            if numpr is not None:
                nid = numpr.find(qn("w:numId"))
                lvl = numpr.find(qn("w:ilvl"))
                fmt = kinds.get(nid.get(qn("w:val")) if nid is not None else None, {}).get(
                    int(lvl.get(qn("w:val"))) if lvl is not None else 0, "bullet")
                tag = "ul" if fmt == "bullet" else "ol"
                if list_tag and tag != list_tag:
                    flush()
                list_tag = tag
                list_buf.append(h)
            else:
                flush()
                out.append(f"<p>{h}</p>")
        elif child.tag == qn("w:tbl"):
            flush()
            out.append(_table_html(Table(child, cell), kinds, doc))
    flush()
    return "".join(out)


# ---------- table scanning ----------
def _row_cells(tbl: Table, tr):
    """[(start_col, span, _Cell)] for the real <w:tc> elements of a row."""
    res, col = [], 0
    for tc in tr.tc_lst:
        span = tc.grid_span or 1
        res.append((col, span, _Cell(tc, tbl)))
        col += span
    return res


def _find_table(document):
    best = None
    for t in document.tables:
        if not t.rows:
            continue
        hdr = " ".join(_norm_header(c.text) for c in t.rows[0].cells)
        score = ("ref" in hdr) + ("recommend" in hdr) + ("responsible" in hdr) + ("issue" in hdr or "finding" in hdr)
        if best is None or score > best[0] or (score == best[0] and len(t.rows) > len(best[1].rows)):
            best = (score, t)
    return best[1] if best and best[0] >= 2 else None


def finding_title(issue_html: str) -> str:
    """Normalised title of a finding: the leading bold text if there is one, else the first 60 chars."""
    m = re.match(r"\s*(?:<p>)?\s*<strong>(.*?)</strong>", issue_html or "", re.S)
    base = plain(m.group(1)) if m and len(plain(m.group(1))) >= 12 else plain(issue_html)[:60]
    return re.sub(r"[^a-z0-9]+", "", base.lower())[:50]


def duplicate_groups(items) -> list[list[str]]:
    """Groups of refs whose findings share the same title. `items`: iterable of dicts with ref + issue."""
    groups: dict = {}
    for it in items:
        key = finding_title(it.get("issue", ""))
        if key:
            groups.setdefault(key, []).append(str(it["ref"]))
    return [refs for refs in groups.values() if len(refs) > 1]


def clean_ref(s: str) -> str:
    s = re.sub(r"\s+", "", s or "")
    return s.rstrip(".:)")


def parse_action_plan(source) -> ParseResult:
    """`source`: path or file-like object of a .docx."""
    res = ParseResult()
    try:
        document = docx.Document(source)
    except Exception as e:  # corrupt / not a docx
        res.warnings.append(f"Could not open the file as a Word document: {e}")
        return res
    table = _find_table(document)
    if table is None:
        res.warnings.append("No action-plan table found (expected columns such as Ref, Issue, Recommendations, Responsible Person).")
        return res
    kinds = _numbering_kinds(document)
    rows = table._tbl.tr_lst
    res.table_rows = len(rows)

    hdr_cells = _row_cells(table, rows[0])
    headers = [c.text.strip() for _, span, c in hdr_cells for _ in range(span)]
    mapping, extras = map_headers(headers)
    if "ref" not in mapping or "issue" not in mapping:
        res.warnings.append("Header row must contain a 'Ref' and an 'Issue' column.")
        return res
    res.extra_columns = []
    extra_idx = {}
    for idx, label in extras:
        key = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")[:40] or f"col{idx}"
        res.extra_columns.append((key, label))
        extra_idx[idx] = key

    section, prev_ref, seen = "", None, set()
    for r_i, tr in enumerate(rows[1:], start=2):
        cells = _row_cells(table, tr)
        by_col = {}
        for start, span, cell in cells:
            by_col[start] = (span, cell)
        texts = {s: plain(_cell_html(c, kinds, document)) for s, (sp, c) in by_col.items()}
        nonempty = {s: t for s, t in texts.items() if t}
        ref_col = mapping.index("ref")
        # section / banner row: a single non-empty cell that is not a ref-like value
        if len(nonempty) == 1:
            s, t = next(iter(nonempty.items()))
            span = by_col[s][0]
            ref_like = s == ref_col and re.fullmatch(r"[\dA-Za-z]{1,4}([.\-]\d+)*\.?", t) is not None
            if not ref_like and (span >= max(2, len(mapping) - 1) or s == 0 or len(by_col) == 1 or s != ref_col):
                section = t
                if t not in res.sections:
                    res.sections.append(t)
                continue
        if not nonempty:
            continue

        rec: dict = {f: "" for f in ["ref", "issue", "recommendations", "corrective", "deadline", "responsible", "status", "comments"]}
        extra: dict = {}
        sect_cell = ""
        for start, (span, cell) in by_col.items():
            fld = mapping[start] if start < len(mapping) else None
            if fld in RICH_FIELDS:
                rec[fld] = _cell_html(cell, kinds, document)
            elif fld == "section":
                sect_cell = texts[start]
            elif fld in PLAIN_FIELDS or fld == "comments":
                rec[fld] = texts[start]
            elif start in extra_idx:
                h = _cell_html(cell, kinds, document)
                if not is_blank_html(h):
                    extra[extra_idx[start]] = h
        ref = clean_ref(rec["ref"])
        if not ref:
            if is_blank_html(rec["issue"]) and is_blank_html(rec["recommendations"]):
                continue
            base = prev_ref or "0"
            n = 1
            ref = f"{base}A"
            while ref in seen:
                n += 1
                ref = f"{base}{chr(64 + n)}" if n <= 26 else f"{base}-{n}"
            res.warnings.append(
                f"Row {r_i}: no Ref in the document - assigned '{ref}'. Rename it in the tracker if needed.")
        if ref in seen:
            n = 2
            while f"{ref}-{n}" in seen:
                n += 1
            res.warnings.append(f"Row {r_i}: duplicate Ref '{ref}' - imported as '{ref}-{n}'.")
            ref = f"{ref}-{n}"
        seen.add(ref)
        if is_blank_html(rec["issue"]):
            res.warnings.append(f"Ref {ref}: the Issue/Findings cell is empty.")
        prev_ref = ref
        rec["ref"] = ref
        rec["section"] = sect_cell or section
        rec["extra"] = extra
        if not rec["status"]:
            rec["status"] = "Pending"
        res.items.append(rec)

    for refs in duplicate_groups(res.items):
        res.warnings.append("Possible duplicate findings (same title): refs " + ", ".join(refs) + ".")
    if not res.items:
        res.warnings.append("The table was found but contained no data rows.")
    return res
