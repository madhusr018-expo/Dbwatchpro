"""app/services.py

PURPOSE:
    "Outside world" helpers. Part 1 sends notifications (a Microsoft Teams message and an optional
    email) when an alert is raised or an RCA (Root Cause Analysis) report is finished. Part 2 turns
    a saved RCA report from the database into a PDF or Word (.docx) file on disk.

WHERE IT FITS:
    Backend service layer. The user sees the effects as Teams/email messages, the "Send test
    notification" button in Settings > Notifications, and the PDF/DOCX files exported from the
    RCA Reports screen.

IMPORTS (our files):
    app.config (config, setup_logger) - Teams webhook URL, SMTP email settings, reports folder
        path, and the logger.
    app.database (lazy import inside _load_report) - get_session, RcaReport, DbConnection to read a report.

IMPORTS (packages):
    json            - converts the JSON text columns of an RCA report into Python lists.
    smtplib         - sends email through an SMTP server.
    os              - makes the reports folder and joins file paths.
    email.mime.*    - builds the email message (MIMEText = body, MIMEMultipart = whole message).
    typing.Optional - type hint meaning "this value, or None".
    datetime        - time stamp used in generated report file names.
    requests (lazy) - sends the HTTP POST to the Teams webhook.
    reportlab (lazy) - builds the PDF.
    python-docx (lazy, `docx`) - builds the Word document.

USED BY:
    app/agents.py (send_alert_notification), app/ai.py (send_rca_notification),
    ui/rca_panel.py (build_pdf, build_docx, send_rca_notification),
    ui/settings_panel.py (send_test_notification).

TOUCHES:
    Network: POST to config.TEAMS_WEBHOOK_URL; SMTP server config.SMTP_HOST:SMTP_PORT.
    Database (read only): tables rca_reports and db_connections.
    Disk: writes RCA_Report_<id>_<timestamp>.pdf / .docx into config.REPORTS_PATH.
    Settings used: TEAMS_WEBHOOK_URL, SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS, SMTP_SENDER,
    SMTP_ALERT_TO, REPORTS_PATH (all from app/config.py, editable in Settings).

IF YOU WANT TO CHANGE ...:
    - Wording/layout of the Teams card: edit the `card` dictionaries in the send_* functions.
    - Colours per severity: edit SEVERITY_COLORS.
    - PDF look (fonts, colours, tables): edit build_pdf(); Word look: build_docx().
    - Add another report section: add it to _load_report() (data) and to both builders.
"""
# json: read the JSON text stored in the RCA report columns.
import json
# smtplib: talk to the email (SMTP) server in _send_email().
import smtplib
# os: create the reports folder and build file paths.
import os
# Email building blocks: MIMEText = the plain-text body, MIMEMultipart = the full message envelope.
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
# Optional[X] = "X or None" (type hint only).
from typing import Optional
# datetime: used to put the current date/time in report file names.
from datetime import datetime
# config = app settings object; setup_logger = creates a named logger that writes to the log file.
from app.config import config, setup_logger


# ============================================================================
# SECTION: formerly app/notifications/notifier.py
# ============================================================================
# WHAT THIS SECTION IS: sending alert / RCA / test messages to Microsoft Teams and by email.

# Logger for this file; messages such as "Teams webhook error" go to the app log.
logger = setup_logger(__name__)

# Hex colours (no '#') for the coloured stripe on the Teams card, chosen by alert severity.
# Read by send_alert_notification().
SEVERITY_COLORS = {
    "Critical": "FF0000",
    "High":     "FF6600",
    "Warning":  "FFA500",
    "Info":     "0078D4"
}


# ── Teams ────────────────────────────────────────────────────

def send_alert_notification(alert, db_name: str, repeat_count: int = None):
    # WHAT: tells people about an alert: posts a Teams "MessageCard" and also sends an email.
    # INPUTS: alert - an Alert row object (see app/database.py; uses severity, title, category,
    #         message, created_at); db_name - name of the monitored database;
    #         repeat_count - how many times this same alert has fired (>1 = recurring).
    # RETURNS: nothing.
    # AFFECTS: network only (Teams webhook, SMTP email). Nothing is written to the database.
    # CALLED BY: the agents in app/agents.py when they create or re-raise an alert.
    # NOTE (observed, not changed): if no Teams webhook URL is configured the function returns
    #      at once, so NO email is sent either, even when SMTP is fully configured.
    if not config.TEAMS_WEBHOOK_URL:
        return
    # Pick the stripe colour for this severity (grey if the severity is unknown).
    color = SEVERITY_COLORS.get(alert.severity, "808080")
    # bool(...) -> True only when repeat_count is a number greater than 1.
    is_repeat = bool(repeat_count and repeat_count > 1)
    # Card heading text; adds "(×N occurrences)" for repeated alerts.
    title_prefix = f"🚨 [{alert.severity}] (×{repeat_count} occurrences) " if is_repeat else f"🚨 [{alert.severity}] "
    # The Teams message is a dictionary that Teams understands as a "MessageCard" (sent as JSON).
    card = {
        "@type": "MessageCard",
        "@context": "http://schema.org/extensions",
        "themeColor": color,
        "summary": f"DBWatch Alert: {alert.title}",
        "sections": [{
            "activityTitle": f"{title_prefix}{alert.title}",
            "activitySubtitle": f"Database: {db_name}"
                                 + (" — still active, recurring" if is_repeat else ""),
            # "facts" = the small name/value table shown in the card.
            "facts": [
                {"name": "Category", "value": alert.category},
                {"name": "Severity", "value": alert.severity},
                # [:300] keeps only the first 300 characters so the card stays short.
                {"name": "Message",  "value": alert.message[:300]},
                {"name": "Occurrences", "value": str(repeat_count or 1)},
                {"name": "Time",     "value": str(alert.created_at)},
            ],
            "markdown": True
        }]
    }
    # Send the card to Teams.
    _post_teams(card)
    # Build the email subject, e.g. "[DBWatch Critical] (x3) Title".
    subject = f"[DBWatch {alert.severity}] " + (f"(x{repeat_count}) " if is_repeat else "") + alert.title
    # Send the same information as a plain-text email (skipped inside _send_email if SMTP not set up).
    _send_email(
        subject=subject,
        body=f"Database: {db_name}\nCategory: {alert.category}\n"
             f"Occurrences: {repeat_count or 1}\nMessage: {alert.message}"
    )


def send_rca_notification(report_id: int, db_name: str, alert_type: str, report: dict):
    # WHAT: announces a finished RCA report in Teams and by email (short summary only).
    # INPUTS: report_id - id of the row in rca_reports; db_name - monitored database name;
    #         alert_type - text of the alert that triggered it; report - dict with keys
    #         "confidence_score", "root_cause", "resolution_steps".
    # RETURNS: nothing. AFFECTS: network only (Teams + SMTP).
    # CALLED BY: app/ai.py (RCA orchestrator after finishing) and ui/rca_panel.py (manual send).
    # NOTE (observed, not changed): like send_alert_notification, returns early (no email either)
    #      when no Teams webhook is configured.
    if not config.TEAMS_WEBHOOK_URL:
        return
    confidence = report.get("confidence_score", 0)
    # Keep only the first 300 characters of the root cause for the notification.
    root_cause = report.get("root_cause", "")[:300]
    card = {
        "@type": "MessageCard",
        "@context": "http://schema.org/extensions",
        "themeColor": "0078D4",
        "summary": f"DBWatch RCA Report: {db_name}",
        "sections": [{
            "activityTitle": f"🔍 RCA Report Generated — {db_name}",
            "activitySubtitle": f"Alert: {alert_type}",
            "facts": [
                {"name": "Report ID",      "value": str(report_id)},
                {"name": "Root Cause",     "value": root_cause},
                {"name": "Confidence",     "value": f"{confidence}%"},
                # len(...) counts how many resolution steps the report has.
                {"name": "Resolution Steps","value": str(len(report.get("resolution_steps", []))) + " steps"},
            ],
            "markdown": True
        }]
    }
    _post_teams(card)
    _send_email(
        subject=f"[DBWatch RCA] {db_name} — {alert_type}",
        body=f"RCA Report #{report_id}\nDatabase: {db_name}\n"
             f"Root Cause: {root_cause}\nConfidence: {confidence}%"
    )


def send_test_notification() -> tuple:
    # WHAT: sends a harmless green "test" card to Teams so the user can check their webhook works.
    # INPUTS: none. RETURNS: a tuple (success: bool, message: str) shown to the user.
    # AFFECTS: one Teams POST; no email, no database.
    # CALLED BY: the "test notification" button in ui/settings_panel.py (Notifications tab).
    try:
        card = {
            "@type": "MessageCard",
            "@context": "http://schema.org/extensions",
            "themeColor": "00B050",
            "summary": "DBWatch Pro — Test Notification",
            "sections": [{"activityTitle": "✅ DBWatch Pro test notification — connection successful!"}]
        }
        success = _post_teams(card)
        if success:
            return True, "Teams notification sent successfully."
        return False, "Teams webhook not configured or request failed."
    except Exception as e:
        return False, str(e)


def _post_teams(card: dict) -> bool:
    # WHAT: does the actual HTTP POST of a card dictionary to the Teams webhook URL.
    # INPUTS: card - the MessageCard dict. RETURNS: True if Teams accepted it (HTTP 200/202), else False.
    # AFFECTS: network call (waits at most 10 seconds); problems are written to the log, not raised.
    # CALLED BY: send_alert_notification, send_rca_notification, send_test_notification.
    if not config.TEAMS_WEBHOOK_URL:
        return False
    try:
        # Lazy import: the `requests` package is only loaded when a message is really sent.
        import requests
        # json=card converts the dict to JSON text for the request body.
        r = requests.post(
            config.TEAMS_WEBHOOK_URL,
            json=card,
            timeout=10,
            headers={"Content-Type": "application/json"}
        )
        # Anything other than 200/202 means Teams refused it; log the first 200 chars of the reply.
        if r.status_code not in (200, 202):
            logger.warning(f"Teams webhook returned {r.status_code}: {r.text[:200]}")
            return False
        return True
    except Exception as e:
        logger.error(f"Teams webhook error: {e}")
        return False


def _send_email(subject: str, body: str):
    # WHAT: sends a plain-text email using the SMTP settings from Settings > Notifications.
    # INPUTS: subject - email subject line; body - plain text body.
    # RETURNS: nothing. Silently does nothing unless host, user, password and recipient are ALL set.
    # AFFECTS: network (SMTP connection, 10 s timeout). Failures are only logged as warnings.
    # CALLED BY: send_alert_notification and send_rca_notification.
    # all([...]) is True only if every setting is non-empty.
    if not all([config.SMTP_HOST, config.SMTP_USER, config.SMTP_PASS, config.SMTP_ALERT_TO]):
        return
    try:
        # Build the email: headers (From / To / Subject) and then the text body.
        msg = MIMEMultipart()
        msg["From"] = config.SMTP_SENDER
        msg["To"] = config.SMTP_ALERT_TO
        msg["Subject"] = subject
        msg.attach(MIMEText(body, "plain"))
        # `with` closes the SMTP connection automatically when finished.
        with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=10) as server:
            # Say hello, switch to an encrypted (TLS) channel, log in, then send.
            server.ehlo()
            server.starttls()
            server.login(config.SMTP_USER, config.SMTP_PASS)
            # SMTP_ALERT_TO may hold several comma-separated addresses; split(",") makes a list.
            server.sendmail(config.SMTP_SENDER, config.SMTP_ALERT_TO.split(","), msg.as_string())
    except Exception as e:
        logger.warning(f"Email send failed: {e}")


# ============================================================================
# SECTION: formerly app/reports/report_builder.py
# ============================================================================
# WHAT THIS SECTION IS: builds downloadable RCA report files (PDF and Word) from the database.
# Flow: build_pdf()/build_docx() -> _load_report() reads the data -> file saved in REPORTS_PATH.


def _ensure_reports_dir() -> str:
    # WHAT: makes sure the reports folder exists. RETURNS: the folder path (config.REPORTS_PATH).
    # AFFECTS: may create a folder on disk. CALLED BY: build_pdf, build_docx.
    os.makedirs(config.REPORTS_PATH, exist_ok=True)
    return config.REPORTS_PATH


def build_pdf(report_id: int) -> Optional[str]:
    """Generate PDF RCA report. Returns file path.

    WHAT: creates a PDF file with header, confidence score, root cause, evidence, findings,
          resolution steps, preventive measures and the queries the AI ran (up to 20).
    INPUTS: report_id - id in table rca_reports.
    RETURNS: the saved file path, or None if the report id does not exist.
    AFFECTS: reads rca_reports/db_connections; writes a .pdf file in config.REPORTS_PATH.
    CALLED BY: the PDF export button in ui/rca_panel.py.
    """
    # Lazy imports: reportlab is only loaded when someone actually exports a PDF.
    # Page size, text styles, units (cm), colours, and "flowables" (page building blocks).
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.lib import colors
    from reportlab.platypus import (SimpleDocTemplate, Paragraph, Spacer,
                                    Table, TableStyle, HRFlowable, ListFlowable, ListItem)
    from reportlab.lib.enums import TA_CENTER, TA_LEFT

    # Read everything needed for the report from the database (a dict, or None if not found).
    data = _load_report(report_id)
    if not data:
        return None

    # Decide the output file name: RCA_Report_<id>_<date>_<time>.pdf inside the reports folder.
    out_dir = _ensure_reports_dir()
    fname = f"RCA_Report_{report_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
    fpath = os.path.join(out_dir, fname)

    # The document object: A4 paper with 2 cm margins on every side.
    doc = SimpleDocTemplate(fpath, pagesize=A4,
                             leftMargin=2*cm, rightMargin=2*cm,
                             topMargin=2*cm, bottomMargin=2*cm)

    # Text styles used below: title (big red), h1/h2 headings, body text, small grey meta text.
    # Change font sizes/colours here to restyle the PDF.
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle("Title2", parent=styles["Title"],
                                  fontSize=20, textColor=colors.HexColor("#CC0000"),
                                  spaceAfter=6)
    h1 = ParagraphStyle("H1", parent=styles["Heading1"],
                          fontSize=14, textColor=colors.HexColor("#1A1A2E"),
                          spaceBefore=12, spaceAfter=4)
    h2 = ParagraphStyle("H2", parent=styles["Heading2"],
                          fontSize=11, textColor=colors.HexColor("#CC0000"),
                          spaceBefore=8, spaceAfter=4)
    body = ParagraphStyle("Body2", parent=styles["Normal"],
                           fontSize=9, leading=14, spaceAfter=4)
    meta = ParagraphStyle("Meta", parent=styles["Normal"],
                           fontSize=8, textColor=colors.grey, spaceAfter=2)

    # `elements` is the ordered list of things placed on the pages; doc.build(elements) writes them.
    elements = []

    # Header
    # Small product name, big title, a red horizontal line, then a little empty space.
    elements.append(Paragraph("DBWatch Pro", meta))
    elements.append(Paragraph("Root Cause Analysis Report", title_style))
    elements.append(HRFlowable(width="100%", thickness=2, color=colors.HexColor("#CC0000")))
    elements.append(Spacer(1, 0.3*cm))

    # Meta
    # Report id, database name, generation time and which AI backend produced it.
    elements.append(Paragraph(f"<b>Report ID:</b> {report_id}", meta))
    elements.append(Paragraph(f"<b>Database:</b> {data['db_name']}", meta))
    elements.append(Paragraph(f"<b>Generated:</b> {data['generated_at']}", meta))
    elements.append(Paragraph(f"<b>AI Backend:</b> {data['ai_backend']}", meta))
    elements.append(Spacer(1, 0.5*cm))

    # Confidence score
    # color_conf is chosen by score: green >= 80, orange >= 50, red below.
    # NOTE (observed, not changed): color_conf is computed but never used afterwards.
    conf = data.get("confidence_score", 0)
    color_conf = colors.HexColor("#22C55E") if conf >= 80 else (
        colors.HexColor("#F97316") if conf >= 50 else colors.HexColor("#EF4444"))
    # A one-row table: "Confidence Score | NN% | Rounds Completed | N".
    conf_data = [["Confidence Score", f"{conf}%", "Rounds Completed", str(data.get("rounds", 0))]]
    conf_table = Table(conf_data, colWidths=[4*cm, 3*cm, 4*cm, 3*cm])
    # Each tuple is (command, (start_col, start_row), (end_col, end_row), value); -1 = last.
    conf_table.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#0D0D0F")),
        ("TEXTCOLOR", (0,0), (-1,0), colors.white),
        ("FONTSIZE", (0,0), (-1,0), 10),
        ("FONTNAME", (0,0), (-1,0), "Helvetica-Bold"),
        ("BOX", (0,0), (-1,-1), 1, colors.HexColor("#CC0000")),
        ("INNERGRID", (0,0), (-1,-1), 0.5, colors.grey),
        ("ALIGN", (0,0), (-1,-1), "CENTER"),
        ("VALIGN", (0,0), (-1,-1), "MIDDLE"),
        ("PADDING", (0,0), (-1,-1), 8),
    ]))
    elements.append(conf_table)
    elements.append(Spacer(1, 0.5*cm))

    # Root Cause
    # Heading, red line, then the AI's root-cause text.
    elements.append(Paragraph("Root Cause", h1))
    elements.append(HRFlowable(width="100%", thickness=1, color=colors.HexColor("#CC0000")))
    elements.append(Spacer(1, 0.2*cm))
    elements.append(Paragraph(data.get("root_cause", "N/A"), body))
    elements.append(Spacer(1, 0.4*cm))

    # Evidence
    # The four list sections share the helper _add_list_section().
    _add_list_section(elements, "Evidence", data.get("evidence", []), h1, body)

    # Findings
    _add_list_section(elements, "Findings", data.get("findings", []), h1, body)

    # Resolution Steps
    _add_list_section(elements, "Resolution Steps", data.get("resolution_steps", []), h1, body, numbered=True)

    # Preventive Measures
    _add_list_section(elements, "Preventive Measures", data.get("preventive_measures", []), h1, body, numbered=True)

    # Queries Used
    # For each of the first 20 queries: purpose heading, the SQL text (max 500 chars, Courier font),
    # and (if results were saved) a small table of up to 10 rows with values cut to 40 characters.
    elements.append(Paragraph("Queries Executed", h1))
    elements.append(HRFlowable(width="100%", thickness=1, color=colors.HexColor("#CC0000")))
    queries = data.get("queries_used", [])
    # enumerate(..., 1) numbers the queries starting from 1.
    for i, q in enumerate(queries[:20], 1):
        elements.append(Paragraph(f"<b>Query {i}: {q.get('purpose','')}</b>", h2))
        elements.append(Paragraph(f"<font name='Courier' size='7'>{q.get('query','')[:500]}</font>", body))
        rows_data = q.get("rows", [])
        cols_data = q.get("columns", [])
        if cols_data and rows_data:
            # First row = column names, then the data rows converted to short strings.
            tdata = [cols_data] + [[str(v)[:40] for v in r] for r in rows_data[:10]]
            ncols = len(cols_data)
            # Share 17 cm of page width equally between the columns.
            col_w = 17*cm / ncols if ncols else 17*cm
            tbl = Table(tdata, colWidths=[col_w]*ncols)
            tbl.setStyle(TableStyle([
                ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#16161A")),
                ("TEXTCOLOR", (0,0), (-1,0), colors.white),
                ("FONTSIZE", (0,0), (-1,-1), 7),
                ("BOX", (0,0), (-1,-1), 0.5, colors.grey),
                ("INNERGRID", (0,0), (-1,-1), 0.25, colors.HexColor("#2A2A32")),
                ("ALIGN", (0,0), (-1,-1), "LEFT"),
                ("VALIGN", (0,0), (-1,-1), "MIDDLE"),
                ("PADDING", (0,0), (-1,-1), 3),
                ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.HexColor("#F8F8FF")]),
            ]))
            elements.append(tbl)
        elements.append(Spacer(1, 0.3*cm))

    # Lay everything out on pages and write the PDF file to disk.
    doc.build(elements)
    logger.info(f"PDF report saved: {fpath}")
    return fpath


def _add_list_section(elements, title, items, h1_style, body_style, numbered=False):
    # WHAT: appends one titled list (heading + red line + bullet or numbered lines) to the PDF.
    # INPUTS: elements - the PDF element list being built (modified in place); title - heading
    #         text; items - list of strings; h1_style/body_style - reportlab styles;
    #         numbered - True = "1. 2. 3.", False = "• " bullets.
    # RETURNS: nothing. If `items` is empty it writes "None.".
    # CALLED BY: build_pdf().
    # NOTE (observed, not changed): Spacer(1, 0.2) / Spacer(1, 0.4) are in points (not cm), so
    #      these gaps are tiny compared with the cm-based gaps elsewhere.
    from reportlab.platypus import Spacer, HRFlowable, Paragraph
    from reportlab.lib import colors
    elements.append(Paragraph(title, h1_style))
    elements.append(HRFlowable(width="100%", thickness=1, color=colors.HexColor("#CC0000")))
    elements.append(Spacer(1, 0.2))
    if not items:
        elements.append(Paragraph("None.", body_style))
    else:
        for i, item in enumerate(items, 1):
            prefix = f"{i}. " if numbered else "• "
            elements.append(Paragraph(f"{prefix}{item}", body_style))
    elements.append(Spacer(1, 0.4))


def build_docx(report_id: int) -> Optional[str]:
    """Generate DOCX RCA report. Returns file path.

    WHAT: creates a Word document with the same content as the PDF (title, root cause, evidence,
          findings, resolution steps, preventive measures, up to 20 queries with result tables).
    INPUTS: report_id - id in table rca_reports.
    RETURNS: the saved file path, or None if the report does not exist.
    AFFECTS: reads rca_reports/db_connections; writes a .docx file in config.REPORTS_PATH.
    CALLED BY: the Word export button in ui/rca_panel.py.
    """
    # Lazy imports from python-docx: Document (the file), Pt/RGBColor/Inches (sizes, colours),
    # WD_ALIGN_PARAGRAPH (text alignment).
    from docx import Document
    from docx.shared import Pt, RGBColor, Inches
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    # Load the report data (dict) or stop if the id is unknown.
    data = _load_report(report_id)
    if not data:
        return None

    # Output file name and path (same pattern as the PDF but .docx).
    out_dir = _ensure_reports_dir()
    fname = f"RCA_Report_{report_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.docx"
    fpath = os.path.join(out_dir, fname)

    # Start a new blank Word document.
    doc = Document()
    # Page margins
    # Set all four margins to 1 inch on every section of the document.
    for section in doc.sections:
        section.top_margin = Inches(1)
        section.bottom_margin = Inches(1)
        section.left_margin = Inches(1)
        section.right_margin = Inches(1)

    # Title
    # Level-0 heading = the document title, centred and coloured red.
    title = doc.add_heading("DBWatch Pro — Root Cause Analysis Report", 0)
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    for run in title.runs:
        run.font.color.rgb = RGBColor(0xCC, 0x00, 0x00)

    # Two summary lines: id/database/time, then backend/confidence/rounds.
    doc.add_paragraph(f"Report ID: {report_id}  |  Database: {data['db_name']}  |  Generated: {data['generated_at']}")
    doc.add_paragraph(f"AI Backend: {data['ai_backend']}  |  Confidence: {data.get('confidence_score', 0)}%  |  Rounds: {data.get('rounds', 0)}")

    doc.add_heading("Root Cause", 1)
    doc.add_paragraph(data.get("root_cause", "N/A"))

    # Loop over the four list sections: (heading text, key in the data dict).
    for section_title, key in [
        ("Evidence", "evidence"),
        ("Findings", "findings"),
        ("Resolution Steps", "resolution_steps"),
        ("Preventive Measures", "preventive_measures")
    ]:
        doc.add_heading(section_title, 1)
        items = data.get(key, [])
        if items:
            for item in items:
                # One bullet-point paragraph per item.
                p = doc.add_paragraph(style="List Bullet")
                p.add_run(str(item))
        else:
            doc.add_paragraph("None.")

    # Queries section: for each of the first 20 queries add a heading, the SQL in a small
    # Courier font (max 500 chars) and, if results exist, a table (max 15 rows, values max 80 chars).
    doc.add_heading("Queries Executed", 1)
    for i, q in enumerate(data.get("queries_used", [])[:20], 1):
        doc.add_heading(f"Query {i}: {q.get('purpose','')}", 2)
        code = doc.add_paragraph(q.get("query", "")[:500])
        code.style = doc.styles["Normal"]
        for run in code.runs:
            run.font.name = "Courier New"
            run.font.size = Pt(8)

        cols = q.get("columns", [])
        rows = q.get("rows", [])
        if cols and rows:
            # Table starts with one header row and one column per result column.
            table = doc.add_table(rows=1, cols=len(cols))
            table.style = "Table Grid"
            hdr = table.rows[0].cells
            for j, c in enumerate(cols):
                hdr[j].text = str(c)
            for row in rows[:15]:
                # add_row() appends an empty row; fill its cells with the values.
                cells = table.add_row().cells
                for j, val in enumerate(row):
                    if j < len(cells):
                        cells[j].text = str(val)[:80]

    # Write the .docx file to disk.
    doc.save(fpath)
    logger.info(f"DOCX report saved: {fpath}")
    return fpath


def _load_report(report_id: int) -> Optional[dict]:
    # WHAT: reads one RCA report (plus the name of its database) and converts it into a plain
    #       dict that build_pdf/build_docx can use. JSON text columns become Python lists.
    # INPUTS: report_id - id in table rca_reports.
    # RETURNS: dict (keys: db_name, ai_backend, generated_at, root_cause, confidence_score,
    #          rounds, evidence, queries_used, findings, resolution_steps, preventive_measures)
    #          or None when no such report exists.
    # READS: tables rca_reports (RcaReport) and db_connections (DbConnection). Writes nothing.
    # CALLED BY: build_pdf, build_docx.
    # Lazy imports (inside the function) avoid a circular import with app.database.
    from app.database import get_session
    from app.database import RcaReport
    from app.database import DbConnection

    # Short-lived DB session; closed automatically when the `with` block ends.
    with get_session() as session:
        # SELECT ... FROM rca_reports WHERE id = report_id -> first row or None.
        report = session.query(RcaReport).filter_by(id=report_id).first()
        if not report:
            return None
        # Look up the monitored database this report was about (for its display name).
        db = session.query(DbConnection).filter_by(id=report.db_connection_id).first()
        db_name = db.name if db else "Unknown"

        # json.loads turns the stored JSON text back into lists; `or "[]"` guards against empty values.
        return {
            "db_name": db_name,
            "ai_backend": report.ai_backend,
            "generated_at": report.completed_at.strftime("%Y-%m-%d %H:%M:%S") if report.completed_at else "",
            "root_cause": report.root_cause,
            "confidence_score": report.confidence_score,
            "rounds": report.rounds_completed,
            "evidence": json.loads(report.evidence_json or "[]"),
            "queries_used": json.loads(report.queries_used_json or "[]"),
            "findings": json.loads(report.findings_json or "[]"),
            "resolution_steps": json.loads(report.resolution_steps_json or "[]"),
            "preventive_measures": json.loads(report.preventive_measures_json or "[]"),
        }
