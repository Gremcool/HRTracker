"""Project settings. Everything that differs between the two trackers lives here."""
from datetime import date

APP_NAME = 'RMS HR Audit Action Plan Tracker'
HEADER_TITLE = 'RMS - ACTION PLAN ON INTERNAL AUDIT RECOMMENDATIONS: HUMAN RESOURCE MANAGEMENT (FY 2025-2026)'
SUBTITLE = "Track, edit and monitor audit recommendations. Every change is saved automatically and recorded in the activity log."
REPORT_TITLE = "Action Plan to Implement Internal Auditor's Recommendations - Human Resource Management Report, FY ended 30 June 2026"
EXPORT_PREFIX = 'RMS_HR_Audit_Tracker'
DEFAULT_DB_NAME = 'hr_audit_tracker.db'          # override with the DATABASE_PATH environment variable
SEED_DOCX = 'seed/HR_Management_Action_Plan.docx'              # loaded automatically the first time the app starts with an empty database
SECTION_LABEL = "Section"

# Used to turn text like "end of August" or "Q1" into dates (RMS financial year = 1 July - 30 June)
REFERENCE_DATE = date(2026, 7, 1)
FY_START = date(2026, 7, 1)

STATUSES = ["Pending", "In Progress", "Completed", "Not Implemented", "Beyond Management Control", "Not Applicable"]
CLOSED_STATUSES = {"Completed", "Not Applicable", "Beyond Management Control"}   # never counted as overdue
STATUS_COLOURS = {   # background, text
    "Completed": ("#28a745", "white"), "In Progress": ("#ffc107", "black"),
    "Pending": ("#6c757d", "white"), "Not Implemented": ("#dc3545", "white"),
    "Beyond Management Control": ("#17a2b8", "white"), "Not Applicable": ("#adb5bd", "black"),
}

FIELD_LABELS = {
    "ref": "Ref", "section": "Section", "issue": "Issue Title/Findings", "recommendations": "Recommendations",
    "corrective": "Way forward / Corrective Action", "deadline": "Deadline for Implementation",
    "due_date": "Due Date", "responsible": "Responsible Person", "status": "Status", "comments": "Progress / Comments",
}
