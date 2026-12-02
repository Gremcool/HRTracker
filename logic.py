"""Pure functions on the items DataFrame (no Streamlit, no database): easy to test."""
from __future__ import annotations

from datetime import date

import pandas as pd

import config
from importer import duplicate_groups
from richtext import is_blank_html, plain, split_people


def is_open(status) -> bool:
    return str(status).strip() not in config.CLOSED_STATUSES


def add_computed(df: pd.DataFrame, today: date) -> pd.DataFrame:
    """Adds `days_left` (due - today, only for items with a due date) and `overdue` (open + past due)."""
    out = df.copy()
    due = pd.to_datetime(out["due_date"].replace("", pd.NA), errors="coerce")
    days = (due - pd.Timestamp(today)).dt.days
    out["days_left"] = days.astype("Int64")
    open_mask = out["status"].map(is_open)
    out["overdue"] = (days < 0).fillna(False) & open_mask
    return out


def kpis(df: pd.DataFrame) -> dict:
    n = len(df)
    st = df["status"].astype(str).str.strip()
    d = {
        "total": n,
        "completed": int((st == "Completed").sum()),
        "in_progress": int((st == "In Progress").sum()),
        "not_started": int(st.isin(["Pending", "Not Implemented"]).sum()),
        "overdue": int(df["overdue"].sum()) if "overdue" in df else 0,
    }
    for k in ("completed", "in_progress", "not_started", "overdue"):
        d[f"{k}_pct"] = (d[k] / n * 100) if n else 0.0
    return d


def apply_filters(df: pd.DataFrame, search="", section="All", responsible="All", statuses=None, overdue_only=False):
    out = df
    if section and section != "All":
        out = out[out["section"] == section]
    if responsible and responsible != "All":
        out = out[out["responsible"].map(lambda v: responsible in split_people(v))]
    if statuses:
        out = out[out["status"].isin(statuses)]
    if overdue_only and "overdue" in out:
        out = out[out["overdue"]]
    q = (search or "").strip().lower()
    if q:
        blob_cols = [c for c in out.columns if c in ("ref", "section", "issue", "recommendations", "corrective",
                                                      "deadline", "responsible", "status", "comments") or c.startswith("cf_")]
        mask = pd.Series(False, index=out.index)
        for c in blob_cols:
            mask |= out[c].map(lambda v: q in plain(v).lower())
        out = out[mask]
    return out


def health_checks(df: pd.DataFrame) -> list[dict]:
    """Data-quality issues worth fixing: [{'check', 'refs', 'detail'}]."""
    checks = []
    open_df = df[df["status"].map(is_open)]

    def add(name, refs, detail):
        if refs:
            checks.append({"check": name, "count": len(refs), "refs": ", ".join(map(str, refs)), "detail": detail})

    add("No responsible person", list(open_df[open_df["responsible"].str.strip() == ""]["ref"]),
        "Assign an owner so the item can be followed up.")
    add("No deadline", list(open_df[open_df["deadline"].str.strip().eq("") & open_df["due_date"].eq("")]["ref"]),
        "No deadline text and no due date.")
    add("Deadline text without a date", list(open_df[open_df["deadline"].str.strip().ne("") & open_df["due_date"].eq("")]["ref"]),
        "The wording could not be turned into a date, so overdue tracking skips it. Set a Due Date manually.")
    add("No way forward / corrective action", list(df[df["corrective"].map(is_blank_html)]["ref"]),
        "Management response is empty.")
    add("No recommendation", list(df[df["recommendations"].map(is_blank_html)]["ref"]), "Recommendations cell is empty.")
    dup_refs = [", ".join(g) for g in duplicate_groups(df[["ref", "issue"]].to_dict("records"))]
    add("Possible duplicate findings", dup_refs, "Findings with the same title - merge or delete the repeats if they really are duplicates.")
    for c in checks:
        if c["check"] == "Possible duplicate findings":
            c["count"] = len(dup_refs)
    return checks
