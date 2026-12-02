"""Rich-text helpers: sanitise HTML (cells are rendered with innerHTML) and flatten to text."""
from __future__ import annotations

import html
import re

from bs4 import BeautifulSoup, NavigableString

ALLOWED_TAGS = {
    "p", "br", "strong", "b", "em", "i", "u", "ul", "ol", "li", "span", "h1", "h2", "h3",
    "table", "thead", "tbody", "tr", "th", "td", "a", "sub", "sup",
}
ALLOWED_ATTRS = {"a": {"href"}, "td": {"colspan", "rowspan"}, "th": {"colspan", "rowspan"}}
DROP_WITH_CONTENT = {"script", "style", "iframe", "object", "embed", "noscript", "template"}
_TAG_RE = re.compile(r"<[^>]+>")


def looks_like_html(s: str) -> bool:
    return bool(s) and bool(re.search(r"<\s*/?\s*[a-zA-Z][^>]*>", s))


def sanitize_html(value) -> str:
    """Allow-list sanitiser. Plain text is HTML-escaped into <p> blocks."""
    if value is None:
        return ""
    s = str(value)
    if not s.strip():
        return ""
    if not looks_like_html(s):
        paras = [p.strip() for p in re.split(r"\n\s*\n|\r\n\s*\r\n", s) if p.strip()]
        return "".join("<p>" + html.escape(p).replace("\n", "<br>") + "</p>" for p in paras)
    soup = BeautifulSoup(s, "html.parser")
    for el in soup.find_all(DROP_WITH_CONTENT):
        el.decompose()
    for el in list(soup.find_all(True)):
        if el.name not in ALLOWED_TAGS:
            el.unwrap()
            continue
        keep = ALLOWED_ATTRS.get(el.name, set())
        for attr in list(el.attrs):
            if attr not in keep:
                del el.attrs[attr]
        if el.name == "a":
            href = (el.attrs.get("href") or "").strip()
            if not re.match(r"^(https?://|mailto:)", href, re.I):
                el.unwrap()
            else:
                el.attrs["rel"] = "noopener noreferrer"
                el.attrs["target"] = "_blank"
    out = str(soup).strip()
    return "" if is_blank_html(out) else out


def is_blank_html(s) -> bool:
    if not s:
        return True
    txt = html.unescape(_TAG_RE.sub("", str(s).replace("<br>", " ").replace("<br/>", " ")))
    return not txt.replace("\xa0", " ").strip()


def html_to_text(value) -> str:
    """Readable plain text (bullets and line breaks kept) for search, CSV and Excel."""
    if value is None:
        return ""
    s = str(value)
    if not looks_like_html(s):
        return s.strip()
    soup = BeautifulSoup(s, "html.parser")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for li in soup.find_all("li"):
        parent = li.parent.name if li.parent else "ul"
        idx = len(li.find_previous_siblings("li")) + 1
        li.insert(0, NavigableString(f"{idx}. " if parent == "ol" else "• "))
        li.append(NavigableString("\n"))
    for td in soup.find_all(["td", "th"]):
        td.append(NavigableString(" | "))
    for blk in soup.find_all(["p", "tr", "h1", "h2", "h3"]):
        blk.append(NavigableString("\n"))
    text = soup.get_text()
    text = text.replace("\xa0", " ")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"( \|\s*)+\n", "\n", text)
    return text.strip()


def plain(value) -> str:
    """Single-line plain text (for dropdowns, search)."""
    return re.sub(r"\s+", " ", html_to_text(value)).strip()


def split_people(value) -> list[str]:
    """'A; B' -> ['A', 'B'] (several responsible persons are stored separated by semicolons)."""
    out, seen = [], set()
    for p in str(value or "").split(";"):
        p = re.sub(r"\s+", " ", p).strip()
        if p and p.lower() not in seen:
            seen.add(p.lower())
            out.append(p)
    return out


def join_people(people) -> str:
    return "; ".join(split_people(";".join(people)))
