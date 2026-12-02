"""Audit action-plan tracker (Streamlit). All project-specific text lives in config.py."""
from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import re
import sqlite3
import tempfile
import time
from datetime import date, datetime

import pandas as pd
import streamlit as st
from st_aggrid import AgGrid, DataReturnMode, GridOptionsBuilder, JsCode
from streamlit_quill import st_quill

import backup
import config
import db
import exports
import logic
from importer import parse_action_plan
from richtext import html_to_text, is_blank_html, join_people, plain, split_people

st.set_page_config(page_title=config.APP_NAME, page_icon="📋", layout="wide", initial_sidebar_state="collapsed")


# =============================================================== small helpers
def stretch(fn, *args, **kwargs):
    """Full-width widget on every Streamlit version (`width='stretch'` is new, `use_container_width` is old)."""
    try:
        return fn(*args, width="stretch", **kwargs)
    except TypeError:
        return fn(*args, use_container_width=True, **kwargs)


def user() -> str:
    return (st.session_state.get("user_name") or "").strip() or "Anonymous"


def guarded(fn, *args, **kwargs):
    """Run a DB action; show a friendly error instead of a traceback. Returns (ok, result)."""
    try:
        return True, fn(*args, **kwargs)
    except (ValueError, KeyError) as e:
        st.error(f"⚠️ {e.args[0] if e.args else e}")
    except sqlite3.OperationalError as e:
        st.error(f"⚠️ The database is busy or unavailable ({e}). Please try again in a moment.")
    return False, None


def admin_ok(key: str) -> bool:
    """Extra password for risky actions (restore / replace). Falls back to APP_PASSWORD; open if neither is set."""
    need = os.getenv("ADMIN_PASSWORD") or os.getenv("APP_PASSWORD")
    if not need:
        return True
    pw = st.text_input("Admin password", type="password", key=key)
    return bool(pw) and hmac.compare_digest(pw.encode(), need.encode())


def fmt_size(n: int) -> str:
    return f"{n / 1024:.0f} KB" if n < 1024 * 1024 else f"{n / 1024 / 1024:.1f} MB"


def pick_or_type(label: str, options: list[str], current: str = "", key: str = "") -> str:
    """Pick an existing value or type a new one (works inside st.form, unlike a conditional text box)."""
    opts = [""] + [o for o in options if o]
    if current and current not in opts:
        opts.append(current)
    sel = st.selectbox(label, opts, index=opts.index(current) if current in opts else 0, key=f"{key}_sel")
    typed = st.text_input(f"…or type a new {label.lower()}", key=f"{key}_new")
    return typed.strip() or sel


def people_input(options: list[str], current: str, key: str) -> str:
    """Choose one or more responsible persons/titles, and optionally type new ones (separated by ';')."""
    cur = split_people(current)
    opts = list(dict.fromkeys(list(options) + cur))
    chosen = st.multiselect("Responsible person(s)", opts, default=cur, key=f"{key}_multi",
                            help="Pick one or more. Manage the list itself in the “Manage Lists” tab.")
    typed = st.text_input("…or add new person/title (separate several with ;)", key=f"{key}_new")
    return join_people(chosen + split_people(typed))


def kpi_card(title, value, bg, fg, border, pct=None):
    p = f"{pct:.1f}%" if pct is not None else "&nbsp;"
    return (f"<div style='background:{bg};padding:6px 5px;border-radius:8px;text-align:center;border:1px solid {border};"
            f"box-shadow:0 1px 3px rgba(0,0,0,.05);margin-bottom:6px;min-height:76px;display:flex;flex-direction:column;"
            f"justify-content:space-between'><p style='margin:0;color:{fg};font-size:11px;font-weight:700;text-transform:uppercase'>{title}</p>"
            f"<h2 style='margin:0;color:{fg};font-size:22px;font-weight:800;padding:0;line-height:1.2'>{value}</h2>"
            f"<p style='margin:0;font-size:11px;color:{fg};font-weight:600;opacity:.8'>{p}</p></div>")


def next_ref_suggestion(df: pd.DataFrame) -> str:
    nums = [int(m.group(1)) for r in df["ref"] if (m := re.fullmatch(r"(\d+)", str(r)))]
    return str(max(nums) + 1) if nums else "1"


# =============================================================== styling
st.markdown("""
<style>
    header {visibility: hidden;} #MainMenu {visibility: hidden;} footer {visibility: hidden;}
    .block-container { padding-top: 1rem !important; padding-bottom: 1rem !important; }
    .custom-title { margin-top:0; font-size:22px; font-weight:800; background:-webkit-linear-gradient(45deg,#1e3c72,#2a5298);
        -webkit-background-clip:text; -webkit-text-fill-color:transparent; margin-bottom:2px; line-height:1.25; }
    .custom-subtitle { color:#6c757d; font-size:14px; margin-bottom:0; }
</style>""", unsafe_allow_html=True)


# =============================================================== bootstrap (once per server process)
@st.cache_resource(show_spinner=False)
def bootstrap() -> dict:
    db.init_db()
    info = {"seeded": 0}
    if db.get_meta("seeded") is None:
        if db.count_items() == 0 and os.path.exists(config.SEED_DOCX):
            res = parse_action_plan(config.SEED_DOCX)
            if res.items:
                db.import_items(res.items, "add", "System", os.path.basename(config.SEED_DOCX), res.extra_columns)
                info["seeded"] = len(res.items)
        db.set_meta("seeded", db.stamp())
    return info


bootstrap()
backup.maybe_daily_backup()


# =============================================================== login
def gate():
    pw = os.getenv("APP_PASSWORD")
    if not pw or st.session_state.get("auth_ok"):
        return
    st.markdown(f"<div class='custom-title'>{config.APP_NAME}</div>", unsafe_allow_html=True)
    with st.form("login"):
        entered = st.text_input("Password", type="password")
        if st.form_submit_button("Sign in", type="primary"):
            if hmac.compare_digest(entered.encode(), pw.encode()):
                st.session_state["auth_ok"] = True
                st.rerun()
            else:
                time.sleep(1.0)            # slows down guessing
                st.error("Wrong password.")
    st.stop()


gate()


# =============================================================== cached exports / snapshots
@st.cache_data(show_spinner=False, max_entries=2)
def cached_snapshot(fp: int) -> bytes:
    return backup.snapshot_bytes()


def note_backup_download(kind: str):
    db.set_meta("last_backup_download", db.stamp())
    db.log_action(f"💾 Backup downloaded ({kind})", user(), "backup")


# =============================================================== data for this run
fp = db.fingerprint()
raw_df = db.load_items()
custom = db.custom_columns()
df_all = logic.add_computed(raw_df, db.today())


# =============================================================== header
c_logo, c_title, c_right = st.columns([1, 11, 4])
with c_logo:
    if os.path.exists("logo.jpg"):
        stretch(st.image, "logo.jpg")
with c_title:
    st.markdown(f"<div class='custom-title'>{config.HEADER_TITLE}</div><div class='custom-subtitle'>{config.SUBTITLE}</div>",
                unsafe_allow_html=True)
with c_right:
    st.text_input("Your name", key="user_name", placeholder="Your name (for the activity log)", label_visibility="collapsed")
    stretch(st.download_button, "⬇️ Download database backup", cached_snapshot(fp),
            file_name=backup.backup_filename("db"), mime="application/octet-stream",
            on_click=note_backup_download, args=("db",), key="quick_backup",
            help="A complete, restorable copy of all data (.db file).")

last_dl = db.get_meta("last_backup_download")
def _slim_note(text):
    st.markdown(f"<div style='background:#fff8e1;border:1px solid #f3e2a9;color:#7a5b00;border-radius:6px;padding:3px 10px;"
                f"font-size:12px;line-height:1.4;margin:2px 0 4px 0'>💾 {text}</div>", unsafe_allow_html=True)


if df_all.shape[0]:
    if not last_dl:
        _slim_note("No backup downloaded yet — use <b>Download database backup</b> (top right).")
    else:
        age = (db.now().replace(tzinfo=None) - datetime.strptime(last_dl, "%Y-%m-%d %H:%M:%S")).days
        if age >= 7:
            _slim_note(f"Last backup download was {age} days ago — please download a fresh one.")
st.markdown("<hr style='margin:4px 0 2px 0;border:0;border-top:1px solid #eee'/>", unsafe_allow_html=True)

tab_tracker, tab_summary, tab_import, tab_lists, tab_logs, tab_backup = st.tabs(
    ["📊 Action Items Tracker", "📈 Summary & Data Health", "📂 Import Document", "⚙️ Manage Lists", "📝 Activity Log", "💾 Backup & Restore"])

status_options = db.get_options("status")
resp_options = db.get_options("responsible")
section_options = db.get_options("section")


# =============================================================== dialogs
@st.dialog("✏️ Edit action item", width="large")
def edit_dialog(ref: str):
    item = db.get_item(ref)
    if item is None:
        st.error("This item no longer exists (it may have been deleted by someone else).")
        return
    snap_key = f"snap_{ref}"
    if snap_key not in st.session_state:                  # what the user was looking at when the form opened
        st.session_state[snap_key] = item
    snap = st.session_state[snap_key]
    st.caption(f"Last updated {snap['updated_at'] or '—'} by {snap['updated_by'] or '—'}")

    new_ref = st.text_input("Ref", value=ref, key=f"e_ref_{ref}")
    c1, c2, c3 = st.columns(3)
    with c1:
        sec = pick_or_type("Section", section_options, snap["section"], f"e_sec_{ref}")
    with c2:
        resp = people_input(resp_options, snap["responsible"], f"e_resp_{ref}")
    with c3:
        status = st.selectbox("Status", status_options,
                              index=status_options.index(snap["status"]) if snap["status"] in status_options else 0, key=f"e_st_{ref}")
    d1, d2 = st.columns([3, 2])
    with d1:
        deadline = st.text_input("Deadline for implementation (as written)", value=snap["deadline"], key=f"e_dl_{ref}",
                                 help="Free text, e.g. 'end of September 2026'. A due date is detected automatically unless you set one yourself.")
    with d2:
        try:
            cur_due = datetime.strptime(snap["due_date"], "%Y-%m-%d").date() if snap["due_date"] else None
        except ValueError:
            cur_due = None
        has_due = st.checkbox("Has a due date", value=cur_due is not None, key=f"e_hd_{ref}")
        due = st.date_input("Due date", value=cur_due or db.today(), key=f"e_due_{ref}", disabled=not has_due)
    st.divider()

    def rich(label, field_key, value, k):
        st.markdown(f"**{label}**")
        out = st_quill(value=value or "", html=True, key=k, placeholder=f"Write {label.lower()} here…")
        return value if out is None else out

    issue = rich("Issue Title / Findings", "issue", snap["issue"], f"q_issue_{ref}")
    rec = rich("Recommendations", "recommendations", snap["recommendations"], f"q_rec_{ref}")
    corr = rich(config.FIELD_LABELS["corrective"], "corrective", snap["corrective"], f"q_corr_{ref}")
    comments = st.text_area("Progress / comments", value=snap["comments"], height=110, key=f"e_cm_{ref}")
    cf_vals = {}
    for k, label in custom:
        cf_vals[f"cf_{k}"] = rich(label, k, snap.get(f"cf_{k}", ""), f"q_cf_{k}_{ref}")

    wanted = {"section": sec, "responsible": resp, "status": status, "deadline": deadline,
              "issue": issue, "recommendations": rec, "corrective": corr, "comments": comments, **cf_vals}
    wanted["due_date"] = due.strftime("%Y-%m-%d") if has_due else ""
    # only send what the user actually changed (so we never overwrite other people's edits to other fields)
    changes = db.diff_changes(snap, wanted)
    new_ref_clean = re.sub(r"\s+", " ", new_ref).strip()
    cur = db.get_item(ref) or {}
    conflicts = db.conflicting_fields(snap, cur, changes)
    force = True
    if conflicts:
        who = f"{cur.get('updated_by') or 'someone'} at {cur.get('updated_at')}"
        st.warning("Someone else changed these fields while you were editing (" + who + "): "
                   + ", ".join(config.FIELD_LABELS.get(f, f) for f in conflicts))
        force = st.checkbox("Overwrite their changes with mine", key=f"e_force_{ref}")
    if st.button("💾 Save changes", type="primary", disabled=not force, key=f"e_save_{ref}"):
        if not changes and new_ref_clean == ref:
            st.info("Nothing was changed.")
            return
        if changes:
            ok, _ = guarded(db.update_item, ref, changes, user())
            if not ok:
                return
        if new_ref_clean != ref:
            ok, _ = guarded(db.rename_ref, ref, new_ref_clean, user())
            if not ok:
                return
        st.session_state.pop(snap_key, None)
        st.toast("Changes saved ✅")
        st.rerun()


@st.dialog("🗑️ Delete action item")
def delete_dialog(ref: str):
    item = db.get_item(ref)
    if item is None:
        st.info("Already deleted.")
        return
    st.warning(f"Delete **{ref}**: {plain(item['issue'])[:160]}…")
    st.caption("It moves to the recycle bin (Backup & Restore tab) and can be restored.")
    if st.button("Yes, delete it", type="primary", key=f"del_{ref}"):
        backup.auto_backup("before-delete")
        guarded(db.delete_item, ref, user())
        st.toast(f"Deleted {ref}")
        st.rerun()


@st.dialog("🕘 Change history", width="large")
def history_dialog(ref: str):
    h = db.get_logs(limit=300, ref=ref)
    st.markdown(f"**Ref {ref}**")
    if h.empty:
        st.info("No recorded changes yet.")
        return
    view = pd.DataFrame({"When": h["ts"], "Who": h["user"], "What": h["message"],
                         "Old": h["old_value"].map(lambda v: plain(v)[:200] if v else ""),
                         "New": h["new_value"].map(lambda v: plain(v)[:200] if v else "")})
    stretch(st.dataframe, view, hide_index=True)


# =============================================================== TAB 1: tracker
INLINE_COLS = ["status", "deadline", "due_date", "comments"]

with tab_tracker:
    if df_all.empty:
        st.info("📭 The tracker is empty. Use the **Import Document** tab to load a Word action plan, or add an item below.")
        view_df = df_all
    else:
        f1, f2, f3, f4, f5 = st.columns([3, 2, 2, 2, 1])
        search = f1.text_input("🔍 Search", key="f_search", placeholder="Search any text…")
        sec_f = f2.selectbox("Section", ["All"] + section_options, key="f_sec") if len(section_options) > 1 else "All"
        resp_f = f3.selectbox("Responsible", ["All"] + resp_options, key="f_resp")
        stat_f = f4.multiselect("Status", status_options, key="f_stat")
        f5.markdown("<div style='height:22px'></div>", unsafe_allow_html=True)
        over_f = f5.toggle("Overdue only", key="f_over")
        view_df = logic.apply_filters(df_all, search, sec_f, resp_f, stat_f, over_f)
        if len(view_df) != len(df_all):
            st.caption(f"Filtered: showing {len(view_df)} of {len(df_all)} items")

        k = logic.kpis(view_df)
        m1, m2, m3, m4, m5 = st.columns(5)
        m1.markdown(kpi_card("Total Findings", k["total"], "#f8f9fa", "#2c3e50", "#e9ecef"), unsafe_allow_html=True)
        m2.markdown(kpi_card("Completed ✅", k["completed"], "#d4edda", "#155724", "#c3e6cb", k["completed_pct"]), unsafe_allow_html=True)
        m3.markdown(kpi_card("In Progress 🔄", k["in_progress"], "#fff3cd", "#856404", "#ffeeba", k["in_progress_pct"]), unsafe_allow_html=True)
        m4.markdown(kpi_card("Not Started ⏳", k["not_started"], "#e2e3e5", "#383d41", "#d6d8db", k["not_started_pct"]), unsafe_allow_html=True)
        m5.markdown(kpi_card("Overdue 🚨", k["overdue"], "#f8d7da", "#721c24", "#f5c6cb", k["overdue_pct"]), unsafe_allow_html=True)

    # ---- add item
    with st.expander("➕ Add New Action Item", expanded=False):
        with st.form("add_row_form", clear_on_submit=True):
            a1, a2 = st.columns(2)
            with a1:
                n_ref = st.text_input("Ref *", value=next_ref_suggestion(df_all))
                n_sec = pick_or_type("Section", section_options, "", "add_sec")
                n_dl = st.text_input("Deadline for implementation", placeholder="e.g. end of September 2026")
                n_resp = people_input(resp_options, "", "add_resp")
                n_stat = st.selectbox("Initial status", status_options, index=0)
            with a2:
                n_issue = st.text_area("Issue title / findings", height=110)
                n_rec = st.text_area("Recommendations", height=110)
                n_corr = st.text_area(config.FIELD_LABELS["corrective"], height=110)
            if st.form_submit_button("Save to database", type="primary"):
                ok, _ = guarded(db.add_item, {"ref": n_ref, "section": n_sec, "issue": n_issue, "recommendations": n_rec,
                                              "corrective": n_corr, "deadline": n_dl, "responsible": n_resp, "status": n_stat}, user())
                if ok:
                    st.toast(f"Added {n_ref.strip()} ✅")
                    st.rerun()

    with st.expander("🛠️ Custom columns", expanded=False):
        cc1, cc2 = st.columns(2)
        with cc1:
            with st.form("add_col_form", clear_on_submit=True):
                new_col = st.text_input("New column name (e.g. 'Budget', 'Priority')")
                if st.form_submit_button("Create column"):
                    ok, _ = guarded(db.add_custom_column, new_col, user())
                    if ok:
                        st.toast("Column created ✅")
                        st.rerun()
        with cc2:
            if custom:
                rm = st.selectbox("Remove a custom column", [k for k, _ in custom], format_func=dict(custom).get, key="rm_col")
                sure = st.checkbox("I understand its values will be deleted for every item", key="rm_col_ok")
                if st.button("Remove column", disabled=not sure):
                    backup.auto_backup("before-remove-column")
                    ok, n = guarded(db.remove_custom_column, rm, user())
                    if ok:
                        st.toast(f"Column removed ({n} values cleared)")
                        st.rerun()
            else:
                st.caption("No custom columns yet.")

    # ---- grid
    if not df_all.empty and len(view_df) == 0:
        st.info("No items match the current filters.")
    elif not df_all.empty:
        cols = ["ref", "section", "issue", "recommendations", "corrective", "deadline", "due_date", "days_left",
                "responsible", "comments", "status", "overdue"] + [f"cf_{k}" for k, _ in custom]
        if len(section_options) <= 1:
            cols.remove("section")
        grid_df = view_df[cols].copy()
        grid_df["days_left"] = pd.to_numeric(grid_df["days_left"], errors="coerce").astype("float64")
        grid_df["overdue"] = grid_df["overdue"].astype(bool)

        status_js = "function(params){" + "".join(
            f"if (params.value === {json.dumps(s)}) return {{'backgroundColor':'{bg}','color':'{fg}','fontWeight':'bold'}};"
            for s, (bg, fg) in config.STATUS_COLOURS.items()
        ) + "return {'backgroundColor':'#6c757d','color':'white','fontWeight':'bold'};}"
        rich_renderer = JsCode("""
        class RichTextRenderer {
          init(params) {
            this.eGui = document.createElement('div');
            this.eGui.style.whiteSpace = 'normal'; this.eGui.style.wordBreak = 'break-word'; this.eGui.style.lineHeight = '1.35';
            this.eGui.innerHTML = params.value ? params.value : '';
            this.eGui.querySelectorAll('p').forEach(p => { p.style.margin = '0 0 4px 0'; p.style.padding = '0'; });
            this.eGui.querySelectorAll('ul,ol').forEach(l => { l.style.margin = '2px 0 4px 0'; l.style.paddingLeft = '18px'; });
            this.eGui.querySelectorAll('table').forEach(t => { t.style.borderCollapse = 'collapse'; t.style.margin = '4px 0'; });
            this.eGui.querySelectorAll('td,th').forEach(c => { c.style.border = '1px solid #bbb'; c.style.padding = '2px 6px'; c.style.fontSize = '12px'; });
          }
          getGui() { return this.eGui; }
        }""")
        days_fmt = JsCode("function(p){ if (p.value===null||p.value===undefined||isNaN(p.value)) return ''; "
                          "return p.value<0 ? Math.abs(p.value)+' d overdue' : p.value+' d left'; }")
        red_if_overdue = JsCode("function(p){ if (p.data && p.data.overdue===true) return {'color':'#c00000','fontWeight':'bold'}; return null; }")

        gb = GridOptionsBuilder.from_dataframe(grid_df)
        gb.configure_default_column(wrapText=True, autoHeight=True, editable=False, resizable=True, sortable=True, filter=True)
        gb.configure_grid_options(singleClickEdit=True, alwaysShowVerticalScroll=True, stopEditingWhenCellsLoseFocus=True,
                                  enableCellTextSelection=True, ensureDomOrder=True)
        gb.configure_selection(selection_mode="single", use_checkbox=True)
        gb.configure_column("ref", header_name="Ref", width=95, minWidth=95, pinned="left", wrapText=False)
        if "section" in grid_df.columns:
            gb.configure_column("section", header_name="Section", width=170, wrapText=True)
        rich_opts = {"cellRenderer": rich_renderer}
        gb.configure_column("issue", header_name=config.FIELD_LABELS["issue"], width=480, minWidth=300, **rich_opts)
        gb.configure_column("recommendations", header_name=config.FIELD_LABELS["recommendations"], width=330, minWidth=250, **rich_opts)
        gb.configure_column("corrective", header_name=config.FIELD_LABELS["corrective"], width=330, minWidth=250, **rich_opts)
        gb.configure_column("deadline", header_name=config.FIELD_LABELS["deadline"], width=180, editable=True)
        gb.configure_column("due_date", header_name="Due Date", width=130, editable=True, wrapText=False,
                            cellEditor="agDateStringCellEditor", cellStyle=red_if_overdue)
        gb.configure_column("days_left", header_name="Days Left", width=120, wrapText=False, valueFormatter=days_fmt, cellStyle=red_if_overdue)
        gb.configure_column("responsible", header_name=config.FIELD_LABELS["responsible"], width=220, minWidth=220)
        gb.configure_column("comments", header_name=config.FIELD_LABELS["comments"], width=260, editable=True,
                            cellEditor="agLargeTextCellEditor", cellEditorPopup=True,
                            cellEditorParams={"maxLength": 5000, "rows": 8, "cols": 50}, cellStyle={"whiteSpace": "pre-wrap"})
        gb.configure_column("status", header_name="Status", pinned="right", width=170, editable=True, wrapText=False,
                            cellEditor="agSelectCellEditor", cellEditorParams={"values": status_options}, cellStyle=JsCode(status_js))
        gb.configure_column("overdue", hide=True)
        for k_, label in custom:
            gb.configure_column(f"cf_{k_}", header_name=label, width=280, **rich_opts)

        action_bar = st.container()          # filled after the grid reports the selected row, but shown ABOVE the grid
        grid_opts = gb.build()
        grid_opts.pop("autoSizeStrategy", None)   # builder default "fitGridWidth" would squash every column to fit the screen
        sig = hashlib.md5(("|".join(map(str, grid_df["ref"])) + str(fp)).encode()).hexdigest()[:10]
        grid_response = AgGrid(
            grid_df, gridOptions=grid_opts, update_on=["cellValueChanged", "selectionChanged"],
            data_return_mode=DataReturnMode.AS_INPUT, fit_columns_on_grid_load=False, height=620, theme="streamlit",
            allow_unsafe_jscode=True, key=f"grid_{sig}",
            custom_css={".ag-header": {"background-color": "#2c3e50 !important"},
                        ".ag-header-cell-label": {"font-weight": "bold !important", "color": "white !important", "font-size": "14px !important"}},
        )

        # ---- row actions
        sel = grid_response["selected_rows"]
        sel_ref = None
        if isinstance(sel, pd.DataFrame) and not sel.empty:
            sel_ref = str(sel.iloc[0]["ref"])
        elif isinstance(sel, list) and sel:
            sel_ref = str(sel[0]["ref"])
        with action_bar:
            if sel_ref:
                b0, b1, b2, b3, _ = st.columns([2.2, 1.6, 1.3, 1.3, 6])
                b0.markdown(f"<div style='padding-top:6px'><b>Selected:</b> <code>{sel_ref}</code></div>", unsafe_allow_html=True)
                if stretch(b1.button, "✏️ Edit", type="primary", key="act_edit"):
                    st.session_state.pop(f"snap_{sel_ref}", None)
                    edit_dialog(sel_ref)
                if stretch(b2.button, "🕘 History", key="act_hist"):
                    history_dialog(sel_ref)
                if stretch(b3.button, "🗑️ Delete", key="act_del"):
                    delete_dialog(sel_ref)
            else:
                st.caption("☑️ Tick a row's checkbox to edit, delete or see its history. Status, deadline, due date and comments can be edited directly in the table; use ✏️ Edit for responsible persons.")

        # ---- inline edits -> one transaction
        edited = grid_response["data"]
        if isinstance(edited, pd.DataFrame) and not edited.empty and "ref" in edited.columns:
            base = grid_df.set_index("ref")[INLINE_COLS].to_dict("index")
            updates, errors = [], []
            for rec in edited[["ref"] + INLINE_COLS].to_dict("records"):
                ref = str(rec["ref"])
                if ref not in base:
                    continue
                ch = {}
                for c in INLINE_COLS:
                    old = "" if pd.isna(base[ref][c]) else str(base[ref][c]).strip()
                    new = "" if rec[c] is None or (isinstance(rec[c], float) and pd.isna(rec[c])) else str(rec[c]).strip()
                    if old != new:
                        try:
                            db._clean(c, new)
                            ch[c] = new
                        except ValueError as e:
                            errors.append(f"{ref}: {e}")
                if ch:
                    updates.append((ref, ch))
            for e in errors:
                st.error(f"⚠️ {e}")
            if updates:
                ok, n = guarded(db.bulk_update, updates, user())
                if ok:
                    st.toast(f"Saved {n} change(s) ✅")
                    st.rerun()

        # ---- exports
        st.markdown("<hr style='margin:18px 0;border:0;border-top:1px solid #eee'/>", unsafe_allow_html=True)
        st.subheader("📤 Export (current filtered view)")
        stem = f"{config.EXPORT_PREFIX}_{db.today():%Y%m%d}"
        e1, e2, e3 = st.columns([1, 1, 2])
        with e1:
            stretch(st.download_button, "Download CSV", exports.to_csv_bytes(view_df, custom), file_name=f"{stem}.csv", mime="text/csv")
        with e2:
            if stretch(st.button, "Prepare Excel + Word files"):
                with st.spinner("Building files…"):
                    kk = logic.kpis(view_df)
                    st.session_state["export_files"] = {
                        "sig": sig, "xlsx": exports.to_xlsx_bytes(view_df, custom, kk),
                        "docx": exports.to_docx_bytes(view_df, custom, kpi=kk,
                                                      subtitle="filtered view" if len(view_df) != len(df_all) else "")}
        with e3:
            files = st.session_state.get("export_files")
            if files and files["sig"] == sig:
                x1, x2 = st.columns(2)
                stretch(x1.download_button, "⬇️ Excel (.xlsx)", files["xlsx"], file_name=f"{stem}.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", type="primary")
                stretch(x2.download_button, "⬇️ Word (.docx)", files["docx"], file_name=f"{stem}.docx",
                        mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document", type="primary")
            elif files:
                st.caption("Data or filters changed since the files were prepared - click “Prepare” again.")
            else:
                st.caption("Excel and Word are built on demand so the page stays fast.")


# =============================================================== TAB 2: summary
with tab_summary:
    if df_all.empty:
        st.info("Nothing to summarise yet.")
    else:
        k = logic.kpis(df_all)
        st.subheader("Overall progress")
        done = df_all["status"].isin(config.CLOSED_STATUSES).sum()
        st.progress(done / len(df_all), text=f"{done} of {len(df_all)} items closed (Completed / Not Applicable / Beyond Management Control)")
        s1, s2 = st.columns([1, 2])
        with s1:
            counts = df_all["status"].value_counts().rename_axis("Status").reset_index(name="Items")
            stretch(st.dataframe, counts, hide_index=True)
        with s2:
            st.bar_chart(counts.set_index("Status")["Items"])

        st.subheader("By responsible person")
        st.caption("Items with several responsible persons count once for each person.")
        by_person = df_all.assign(r=df_all["responsible"].map(lambda v: split_people(v) or ["(none)"])).explode("r")
        x = pd.crosstab(by_person["r"], by_person["status"])
        x["Total"] = x.sum(axis=1)
        x["Overdue"] = by_person.groupby("r")["overdue"].sum()
        stretch(st.dataframe, x.sort_values(["Overdue", "Total"], ascending=False))
        if len(section_options) > 1:
            st.subheader("By section")
            y = pd.crosstab(df_all["section"].replace("", "(none)"), df_all["status"])
            y["Total"] = y.sum(axis=1)
            stretch(st.dataframe, y)

        st.subheader("🚨 Overdue items")
        od = df_all[df_all["overdue"]].sort_values("days_left")
        if od.empty:
            st.success("Nothing is overdue.")
        else:
            stretch(st.dataframe, pd.DataFrame({"Ref": od["ref"], "Finding": od["issue"].map(lambda v: plain(v)[:110]),
                                                "Responsible": od["responsible"], "Due": od["due_date"],
                                                "Days overdue": -od["days_left"].astype("float"), "Status": od["status"]}), hide_index=True)
        st.subheader("📅 Due in the next 30 days")
        up = df_all[(df_all["days_left"].notna()) & (df_all["days_left"] >= 0) & (df_all["days_left"] <= 30)
                    & df_all["status"].map(logic.is_open)].sort_values("days_left")
        if up.empty:
            st.caption("No open items are due in the next 30 days.")
        else:
            stretch(st.dataframe, pd.DataFrame({"Ref": up["ref"], "Finding": up["issue"].map(lambda v: plain(v)[:110]),
                                                "Responsible": up["responsible"], "Due": up["due_date"], "Days left": up["days_left"].astype("float")}),
                    hide_index=True)

        st.subheader("🩺 Data health")
        hc = logic.health_checks(df_all)
        if not hc:
            st.success("No data-quality problems found.")
        else:
            st.caption("Things worth cleaning up so follow-up and overdue tracking are reliable.")
            for c in hc:
                with st.expander(f"{c['check']} — {c['count']}"):
                    st.write(c["detail"])
                    st.code(c["refs"], language=None)


# =============================================================== TAB 3: import
with tab_import:
    st.subheader("📂 Import an audit action plan (.docx)")
    st.markdown("Upload the Word action plan. Formatting (bold, italics, bullets, nested tables) is preserved. "
                "**Nothing is changed until you click Import**, and a safety backup is taken first.")
    up_file = st.file_uploader("Word document (.docx)", type=["docx"], key="imp_file")
    if up_file is not None:
        data = up_file.getvalue()
        h = hashlib.md5(data).hexdigest()
        if st.session_state.get("imp_hash") != h:
            with st.spinner("Reading the document…"):
                st.session_state["imp_res"] = parse_action_plan(io.BytesIO(data))
            st.session_state["imp_hash"] = h
        res = st.session_state["imp_res"]
        if not res.items:
            for w in res.warnings:
                st.error(w)
        else:
            existing = set(df_all["ref"])
            new_n = sum(1 for i in res.items if i["ref"] not in existing)
            q1, q2, q3, q4 = st.columns(4)
            q1.metric("Items found", len(res.items)); q2.metric("New refs", new_n)
            q3.metric("Already in tracker", len(res.items) - new_n); q4.metric("Sections", len(res.sections))
            if res.warnings:
                with st.expander(f"⚠️ {len(res.warnings)} thing(s) to check", expanded=True):
                    for w in res.warnings:
                        st.write("• " + w)
            prev = pd.DataFrame({
                "Ref": [i["ref"] for i in res.items], "Section": [i["section"] for i in res.items],
                "Finding": [plain(i["issue"])[:100] for i in res.items],
                "Responsible": [i["responsible"] for i in res.items], "Deadline": [i["deadline"] for i in res.items],
                "In tracker?": ["yes" if i["ref"] in existing else "new" for i in res.items]})
            with st.expander("Preview", expanded=False):
                stretch(st.dataframe, prev, hide_index=True)
            mode_label = st.radio("What should happen?", [
                "Add new items only (existing items are left untouched)",
                "Add new + refresh wording of existing items (Status & Comments are kept)",
                "Replace everything with this document (progress is lost)"], key="imp_mode")
            mode = ["add", "update", "replace"][[
                "Add new items only (existing items are left untouched)",
                "Add new + refresh wording of existing items (Status & Comments are kept)",
                "Replace everything with this document (progress is lost)"].index(mode_label)]
            allowed = True
            if mode == "replace":
                st.error("This deletes every current item (including Status and Comments). A backup is saved first, but proceed with care.")
                allowed = admin_ok("imp_admin") and st.text_input("Type REPLACE to confirm", key="imp_confirm").strip() == "REPLACE"
            if st.button("Import into tracker", type="primary", disabled=not allowed):
                with st.spinner("Importing…"):
                    backup.auto_backup("before-import")
                    ok, r = guarded(db.import_items, res.items, mode, user(), up_file.name, res.extra_columns)
                if ok:
                    st.success(f"Done: {r['added']} added, {r['updated']} updated, {r['unchanged']} unchanged, "
                               f"{r['skipped']} skipped" + (f", {r['removed']} replaced" if r["removed"] else "") + ".")
                    st.session_state.pop("imp_hash", None)
                    time.sleep(1.2)
                    st.rerun()


# =============================================================== TAB: manage lists
with tab_lists:
    st.subheader("⚙️ Manage dropdown lists")
    st.caption("Add, rename or remove the choices offered in the dropdowns. Renaming or removing a choice updates every item that uses it, "
               "and is recorded in the activity log.")
    kind = st.radio("List to manage", list(db.OPTION_LABELS), format_func=db.OPTION_LABELS.get, horizontal=True, key="ml_kind")
    opts = db.get_options(kind)
    usage = db.option_usage(kind)
    protected = db.protected_options(kind)
    lc, rc = st.columns([2, 3])
    with lc:
        stretch(st.dataframe, pd.DataFrame({"Choice": [("🔒 " if o in protected else "") + o for o in opts],
                                            "Used by": [usage.get(o, 0) for o in opts]}), hide_index=True, height=420)
        if protected:
            st.caption("🔒 Built-in statuses drive the KPI cards and overdue logic, so they can't be renamed or removed. You can add your own (they count as open items).")
    with rc:
        with st.form(f"ml_add_{kind}", clear_on_submit=True):
            hint = " (separate several with ;)" if kind == "responsible" else ""
            new_val = st.text_input(f"➕ Add a choice{hint}", placeholder="e.g. Director of Finance and Administration" if kind == "responsible" else "")
            if st.form_submit_button("Add"):
                ok, added = guarded(db.add_option, kind, new_val, user())
                if ok:
                    st.toast("Added: " + "; ".join(added))
                    st.rerun()
        editable = [o for o in opts if o not in protected]
        if editable:
            with st.form(f"ml_ren_{kind}"):
                old = st.selectbox("✏️ Rename a choice", editable, key=f"ml_old_{kind}")
                ren_hint = "New name (type several separated by ; to split one choice into many)" if kind == "responsible" else "New name"
                newn = st.text_input(ren_hint)
                if st.form_submit_button("Rename everywhere"):
                    backup.auto_backup("before-list-change")
                    ok, n = guarded(db.rename_option, kind, old, newn, user())
                    if ok:
                        st.toast(f"Renamed ({n} item(s) updated)")
                        st.rerun()
            with st.form(f"ml_rm_{kind}"):
                rm = st.selectbox("🗑️ Remove a choice", editable, key=f"ml_rm_sel_{kind}")
                repl_opts = [""] + [o for o in opts if o != rm]
                lbl = {"": "(none: just clear it)"} if kind != "status" else {"": "Pending"}
                repl = st.selectbox("Items using it will get", repl_opts, format_func=lambda v: lbl.get(v, v), key=f"ml_repl_{kind}")
                sure = st.checkbox(f"I understand this changes every item using it ({usage.get(rm, 0)} now)")
                if st.form_submit_button("Remove"):
                    if not sure:
                        st.error("Tick the box to confirm.")
                    else:
                        backup.auto_backup("before-list-change")
                        ok, n = guarded(db.remove_option, kind, rm, repl, user())
                        if ok:
                            st.toast(f"Removed ({n} item(s) updated)")
                            st.rerun()
        else:
            st.caption("No custom choices to rename or remove yet.")


# =============================================================== TAB 4: logs
with tab_logs:
    st.subheader("📝 Activity log")
    st.markdown("Who changed what, and when. Old and new values are kept for every field edit.")
    users, actions = db.log_users_and_actions()
    l1, l2, l3, l4 = st.columns([2, 2, 2, 1])
    q = l1.text_input("Search log", key="lg_q")
    u = l2.selectbox("User", ["All"] + users, key="lg_u")
    a = l3.selectbox("Action", ["All"] + actions, key="lg_a")
    lim = l4.selectbox("Rows", [100, 500, 2000], index=1, key="lg_lim")
    logs = db.get_logs(limit=lim, user=None if u == "All" else u, action=None if a == "All" else a, search=q or None)
    if logs.empty:
        st.info("No matching activity.")
    else:
        view = pd.DataFrame({"Time": logs["ts"], "User": logs["user"], "Action": logs["action"], "Ref": logs["ref"].fillna(""),
                             "Description": logs["message"],
                             "Old value": logs["old_value"].map(lambda v: plain(v)[:150] if isinstance(v, str) else ""),
                             "New value": logs["new_value"].map(lambda v: plain(v)[:150] if isinstance(v, str) else "")})
        stretch(st.dataframe, view, hide_index=True, height=520)
        stretch(st.download_button, "Download log (CSV)", logs.to_csv(index=False).encode("utf-8-sig"),
                file_name=f"{config.EXPORT_PREFIX}_log_{db.today():%Y%m%d}.csv", mime="text/csv")


# =============================================================== TAB 5: backup & restore
with tab_backup:
    st.subheader("💾 Download a backup")
    st.markdown("The **.db** file is a complete, restorable copy of everything (items, history, custom columns, recycle bin). "
                "The **.zip bundle** also contains readable CSV/JSON exports of the items and the activity log.")
    d1, d2, d3 = st.columns([1, 1, 2])
    with d1:
        stretch(st.download_button, "⬇️ Database (.db)", cached_snapshot(fp), file_name=backup.backup_filename("db"),
                mime="application/octet-stream", type="primary", on_click=note_backup_download, args=("db",), key="bk_db")
    with d2:
        bundle = st.session_state.get("bundle")
        if bundle and bundle["fp"] == fp:
            stretch(st.download_button, "⬇️ Full bundle (.zip)", bundle["data"], file_name=backup.backup_filename("zip"),
                    mime="application/zip", on_click=note_backup_download, args=("zip",), key="bk_zip")
        elif stretch(st.button, "Prepare full bundle (.zip)", help="Database + readable CSV/JSON exports + activity log"):
            with st.spinner("Building bundle…"):
                st.session_state["bundle"] = {"fp": fp, "data": backup.bundle_bytes()}
            st.rerun()
    with d3:
        st.caption(f"Last download recorded: {db.get_meta('last_backup_download') or 'never'}  •  "
                   f"{db.count_items()} items  •  database {fmt_size(os.path.getsize(db.DB_FILE)) if os.path.exists(db.DB_FILE) else '-'}")

    st.divider()
    st.subheader("🗂️ Safety copies kept on the server")
    st.caption("Created automatically every 24 h and before risky actions (import, delete, restore). "
               f"Latest {backup.KEEP_AUTO} are kept. They live next to the database (`{db.BACKUP_DIR}`), so they only survive restarts if that folder is on a persistent volume — "
               "download a copy you control as well.")
    copies = backup.list_backups()
    s1, s2 = st.columns([3, 1])
    with s2:
        st.markdown("<div style='height:28px'></div>", unsafe_allow_html=True)
        if stretch(st.button, "Create safety copy now"):
            p = backup.auto_backup("manual", force=True)
            st.toast("Safety copy created ✅" if p else "Could not create a copy")
            st.rerun()
    chosen = None
    if copies:
        with s1:
            chosen = st.selectbox("Saved copies", [c["name"] for c in copies], key="copy_sel",
                                  format_func=lambda n: next(f"{c['name']}  ({fmt_size(c['size'])})" for c in copies if c["name"] == n))
        blob = backup.read_backup_file(chosen)
        if blob:
            stretch(st.download_button, "⬇️ Download this copy", blob, file_name=chosen, mime="application/octet-stream", key="dl_copy")
    else:
        s1.caption("No safety copies yet.")

    st.divider()
    st.subheader("♻️ Restore from a backup")
    if not (os.getenv("APP_PASSWORD") or os.getenv("ADMIN_PASSWORD")):
        st.info("ℹ️ No `APP_PASSWORD` is set, so anyone with the link can view, edit and download this data. Set it in your hosting variables to protect the app.")
    st.warning("Restoring **replaces all current data** with the backup. A safety copy of the current data is saved first.")
    r_file = st.file_uploader("Backup file (.db or .zip bundle)", type=["db", "zip", "sqlite", "sqlite3"], key="restore_file")
    r_source = st.radio("…or restore a saved server copy", ["(use the uploaded file)"] + ([chosen] if chosen else []), key="restore_src",
                        horizontal=True) if chosen else "(use the uploaded file)"
    candidate = None
    with tempfile.TemporaryDirectory() as tmp:
        blob = None
        if r_source != "(use the uploaded file)":
            blob = backup.read_backup_file(r_source)
        elif r_file is not None:
            blob = r_file.getvalue()
        if blob:
            path, err = backup.extract_db_from_upload(blob, tmp)
            info = backup.validate_backup(path) if path else {"ok": False, "error": err}
            if not info["ok"]:
                st.error(f"❌ {info['error']}")
            else:
                st.success(f"✅ Valid backup: {info['items']} items, {info['logs']} log entries"
                           + (f", last change {info['last_change']}" if info["last_change"] else "") + f" ({fmt_size(info['size'])}).")
                st.write(f"Current data: **{db.count_items()}** items → will be replaced.")
                ok_pw = admin_ok("restore_admin")
                typed = st.text_input("Type RESTORE to confirm", key="restore_confirm")
                if st.button("Restore this backup", type="primary", disabled=not (ok_pw and typed.strip() == "RESTORE")):
                    good, out = guarded(backup.restore_from, path, user())
                    if good:
                        st.cache_data.clear()
                        st.success(f"Restored {out['items']} items. Reloading…")
                        time.sleep(1.2)
                        st.rerun()

    st.divider()
    st.subheader("🗑️ Recycle bin")
    trash = db.list_trash()
    if trash.empty:
        st.caption("Empty. Deleted items appear here and can be restored.")
    else:
        stretch(st.dataframe, pd.DataFrame({"Ref": trash["ref"], "Deleted": trash["deleted_at"], "By": trash["deleted_by"],
                                            "Finding": trash["issue"].map(lambda v: plain(v)[:110])}), hide_index=True)
        pick = st.selectbox("Entry", trash["id"].tolist(), key="trash_pick",
                            format_func=lambda i: f"{trash.loc[trash['id'] == i, 'ref'].iloc[0]} (deleted {trash.loc[trash['id'] == i, 'deleted_at'].iloc[0]})")
        t1, t2, t3 = st.columns([1, 1, 4])
        if stretch(t1.button, "♻️ Restore item"):
            ok, r = guarded(db.restore_trash, int(pick), user())
            if ok:
                st.toast(f"Restored {r}")
                st.rerun()
        if stretch(t2.button, "🔥 Delete forever"):
            guarded(db.purge_trash, int(pick), user())
            st.rerun()

    st.divider()
    with st.expander("ℹ️ Storage details"):
        if not os.getenv("DATABASE_PATH") and (os.getenv("RAILWAY_ENVIRONMENT") or os.getenv("RAILWAY_PROJECT_ID")):
            st.caption("⚠️ `DATABASE_PATH` is not set, so data is on temporary disk and is lost on redeploy. Attach a Volume and set it (see README).")
        st.code(f"Database : {db.DB_FILE}\nBackups  : {db.BACKUP_DIR}\nTimezone : {db.TZ}\nPassword : {'set' if os.getenv('APP_PASSWORD') else 'NOT set'}", language=None)
