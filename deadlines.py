"""Best-effort parser that turns free-text deadlines ("end of September 2026",
"by 18 August 2026", "third week of August 2026", "before Q.1 ends") into a date.

The original wording is always kept by the app; the parsed date is only used to
work out what is overdue, and users can override it manually.
"""
from __future__ import annotations

import calendar
import re
from datetime import date, timedelta

MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10,
    "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_MONTH_RE = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_WEEK_WORDS = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3,
               "fourth": 4, "4th": 4, "last": 5, "final": 5}


def _eom(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def _add_months(d: date, n: int) -> date:
    m = d.month - 1 + n
    return date(d.year + m // 12, m % 12 + 1, 1)


def _next_month_end(month: int, ref: date) -> date:
    """Month given without a year: the next such month-end on/after `ref`."""
    d = _eom(ref.year, month)
    return d if d >= ref else _eom(ref.year + 1, month)


def parse_deadline(text, reference: date, fy_start: date | None = None) -> date | None:
    """Return the (latest) date implied by `text`, or None if there isn't one.

    reference: roughly when the action plan was written (used for year-less months).
    fy_start : first day of the financial year the actions fall in, used for
               "Q1".."Q4" (quarter N ends 3*N months after fy_start).
    """
    if not text:
        return None
    s = re.sub(r"\s+", " ", str(text)).strip().lower()
    if not s:
        return None
    found: list[tuple[int, date]] = []  # (span start, date)
    taken: list[tuple[int, int]] = []

    def free(a, b):
        return not any(a < y and x < b for x, y in taken)

    def add(m, d):
        if d and free(m.start(), m.end()):
            found.append((m.start(), d))
            taken.append((m.start(), m.end()))

    def safe(y, mo, d):
        try:
            return date(y, mo, d)
        except ValueError:
            return None

    for m in re.finditer(r"\b(20\d{2})-(\d{1,2})-(\d{1,2})\b", s):
        add(m, safe(int(m[1]), int(m[2]), int(m[3])))
    for m in re.finditer(r"\b(\d{1,2})[/.](\d{1,2})[/.](20\d{2})\b", s):
        add(m, safe(int(m[3]), int(m[2]), int(m[1])))
    # "20th August 2026", "18 august 2026"
    for m in re.finditer(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH_RE}\.?,?\s+(20\d{{2}})\b", s):
        add(m, safe(int(m[3]), MONTHS[m[2]], int(m[1])))
    # "August 20, 2026"
    for m in re.finditer(rf"\b{_MONTH_RE}\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(20\d{{2}})\b", s):
        add(m, safe(int(m[3]), MONTHS[m[1]], int(m[2])))
    # "third week of August 2026" -> end of that week (day 7*n, capped at month end)
    for m in re.finditer(rf"\b(first|second|third|fourth|last|final|1st|2nd|3rd|4th)\s+week\s+of\s+(?:the\s+month\s+of\s+)?{_MONTH_RE}\.?(?:\s+(20\d{{2}}))?", s):
        mo = MONTHS[m[2]]
        yr = int(m[3]) if m[3] else _next_month_end(mo, reference).year
        n = _WEEK_WORDS[m[1]]
        last = calendar.monthrange(yr, mo)[1]
        add(m, date(yr, mo, last if n == 5 else min(7 * n, last)))
    # "end of September 2026", "by September 2026", "September 2026"
    for m in re.finditer(rf"\b{_MONTH_RE}\.?,?\s+(20\d{{2}})\b", s):
        add(m, _eom(int(m[2]), MONTHS[m[1]]))
    # Quarter: "Q1", "Q.3", "Q 2 2027" (financial-year quarters)
    for m in re.finditer(r"\bq\.?\s?([1-4])\b(?:\s+(20\d{2}))?", s):
        if fy_start is None and not m[2]:
            continue
        if m[2]:  # calendar quarter of the stated year
            add(m, _eom(int(m[2]), 3 * int(m[1])))
        else:
            add(m, _add_months(fy_start, 3 * int(m[1])) - timedelta(days=1))
    # Month with no year at all: "end of August"
    for m in re.finditer(rf"\b(?:end of|by|before|in)\s+(?:the\s+)?(?:month\s+of\s+)?{_MONTH_RE}\b(?!\.?,?\s+\d)", s):
        mo = MONTHS[m[1]]
        add(m, _next_month_end(mo, reference))

    if not found:
        return None
    return max(d for _, d in found)
