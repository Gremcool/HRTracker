# RMS HR Audit Action Plan Tracker

A Streamlit + SQLite tracker for an internal-audit action plan: every finding, the recommendation, management's way forward,
deadline, owner and status - editable in a table, with an audit trail, overdue tracking, exports and **database backup / restore**.

The first time it starts with an empty database it loads `seed/HR_Management_Action_Plan.docx` automatically. You can import an updated Word file at any time.

## What you get

| Area | What it does |
|---|---|
| **Tracker** | Editable table. Status, responsible, deadline, due date and comments are edited in the cell; the long text fields in a rich-text editor (✏️ *Edit selected*). Search + Section / Responsible / Status / Overdue filters, KPI cards, add / delete / history per row. |
| **Overdue tracking** | A due date is worked out from the deadline wording and compared with today. Overdue = open item past its due date (Completed, Not Applicable and Beyond Management Control are never overdue). |
| **Summary & Data Health** | Progress, status chart, workload by responsible person, overdue and due-soon lists, and data-quality checks (no owner, no deadline, duplicates…). |
| **Manage Lists** | Add, rename or remove the choices in the **Responsible person**, **Status** and **Section** dropdowns. Renaming updates every item that uses the choice (type several names separated by `;` to split one choice into several). Responsible is multi-select, so an item can have more than one owner. |
| **Import Document** | Previews a Word action plan, warns about problems (blank/duplicate refs, duplicate findings), then *adds new*, *refreshes wording but keeps Status & Comments*, or *replaces everything*. All-or-nothing, with a safety backup first. |
| **Activity Log** | Who changed what and when, with old and new values; per-row history from the tracker. |
| **Backup & Restore** | Download the database (`.db`) or a full bundle (`.zip`: db + CSV + JSON + log). Restore from a file with validation. Automatic safety copies. Recycle bin for deleted rows. |
| **Exports** | CSV, Excel (formatted, filterable) and Word (landscape, repeating header, colour-coded status, page numbers) of the current filtered view. |

## Run it locally

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
streamlit run app.py
```

Run the tests: `pip install pytest && python -m pytest tests -q`

## Deploy on Railway (keeps your data safe)

1. Push this folder to its own GitHub repository (the `.gitignore` keeps `*.db` and `backups/` out of git - **never commit the database**: a committed `.db` overwrites the live data on every deploy).
2. Create a Railway service from the repo. The `Procfile` starts the app.
3. **Add a Volume** to the service with mount path `/data`.
4. In *Variables* add:

| Variable | Value | Purpose |
|---|---|---|
| `DATABASE_PATH` | `/data/hr_audit_tracker.db` | **Required for persistence.** Without it the data sits on temporary disk and is lost on redeploy. |
| `APP_PASSWORD` | a strong password | Optional but recommended: nobody can open the app without it. Also protects restore / replace. |
| `ADMIN_PASSWORD` | another password | Optional: separate password for restore / replace (defaults to `APP_PASSWORD`). |
| `APP_TIMEZONE` | `Africa/Kigali` (default) | Timestamps and "today" for overdue tracking. |
| `BACKUP_DIR` | `/data/backups` (default: next to the database) | Where automatic safety copies go. |
| `BACKUP_KEEP` | `20` (default) | How many automatic safety copies to keep. |

5. Open the app, type your name in the top-right box (it is written to the activity log) and check **Backup & Restore -> Storage details** shows `/data/...`.

## Backups - what to do

* **Download a backup regularly**: the button *Download database backup* (top right of every page) or the *Backup & Restore* tab. The app warns when none was downloaded for 7 days.
* The download is a consistent snapshot taken with SQLite's online-backup API - safe even while others are editing.
* **Restore**: *Backup & Restore -> Restore from a backup* -> upload the `.db` (or the `.zip`) -> check the summary -> type `RESTORE`. The current data is saved as a safety copy first; backups from older versions of the app are upgraded automatically. A file that is not a valid backup of this tracker is rejected without touching your data.
* Safety copies are also taken automatically every 24 h and before an import, delete, column removal or restore.
* Deleted rows are kept in the **recycle bin** until you remove them for good.

## Data notes for this document

- **41 items** were loaded from the Word table (one section: *Human Resource Management Report FY ended 30 June 2026*).
- One row in the Word file has **no Ref** (the "Unexplained Payroll Adjustments…" finding between 22 and 23). It was loaded as **`22A`** - rename it with *Edit* if you prefer another number.
- Findings **1/10, 2/11, 3/14 and 4/21** appear twice in the Word file with the same titles. They were kept (nothing is silently dropped) and are listed under *Summary & Data Health -> Possible duplicate findings*; delete the repeats if they really are duplicates.
- Item **1**'s management comment sits in the *Recommendations* column and reviewer notes sit in the *Way forward* column; item **27**'s recommendation starts mid-sentence. They were imported exactly as written in the Word file.
- Deadlines are free text in the Word file, so each one is kept as written and a **Due Date** is worked out automatically ("end of September 2026" -> 30 Sep 2026; "third week of August 2026" -> 21 Aug 2026; "Q.1" -> end of the July-June financial-year quarter). 30 of 41 were parsed; 8 items have no deadline and 3 have wording that is not a date (e.g. "Immediately") - set a Due Date manually if you want them tracked as overdue.
- Items 5, 9, 15, 28, 30 and 33 have no responsible person.

## How the original app was improved

* **Re-uploading a Word file reset every Status to *Pending*** and the Edit window blanked *Comments* on each save -> imports now merge safely, comments are a real field.
* **Deadlines were thrown away** unless they were exact dates (free text like "end of September 2026" became empty) -> original wording kept, date derived, manual override possible.
* **"Overdue" was a hand-typed status** -> now calculated from the due date.
* The **Word export was rebuilt on every click/refresh**; Excel/Word are now built only when asked, and the database snapshot is cached until something changes.
* **One database connection per statement, no transactions** -> each action is one atomic transaction (including its log entry); WAL mode and a busy-timeout for several simultaneous users. A failed import can no longer leave half the rows.
* **Inline edits looped over every row with a lookup per row and two connections per change** -> only the five editable columns are compared, all changes are saved in one transaction, and the page reruns once. Sorting/filtering inside the grid no longer reruns the app.
* **SQL built from user-typed column names** -> fixed whitelists and parameters only; custom columns are stored as data (their original names are kept), not as `ALTER TABLE`.
* **No confirmation on delete** -> confirmation + recycle bin + safety copy.
* **Two people editing the same row** silently overwrote each other -> only changed fields are written and genuine clashes are shown.
* **No attribution** -> every change records who made it (name box) plus old/new values.
* **Rich text was rendered unfiltered** -> sanitised allow-list on save and import.
* The **database file and `__pycache__` were committed to git** -> ignored; the app seeds itself from the Word file instead.
* Dependencies pinned to tested ranges; `htmldocx` replaced by a built-in HTML-to-Word writer.

## Files

`app.py` UI · `db.py` data layer · `importer.py` Word parser · `deadlines.py` deadline text -> date · `backup.py` snapshots/restore ·
`exports.py` CSV/Excel/Word · `logic.py` KPIs/filters/data health · `richtext.py` sanitiser · `config.py` the only file that differs between the two trackers · `tests/` automated tests.
