"""
ui/rca_panel.py  --  the "RCA Reports" screen.

PURPOSE:
    Shows every Root Cause Analysis (RCA) report the AI has produced. The left side is a list of
    reports (newest first); clicking one shows its full details on the right: root cause, evidence,
    findings, resolution steps, preventive measures and the SQL queries the AI ran. The user can
    also export a report as PDF/DOCX or send it to Microsoft Teams.

WHERE IT FITS:
    UI layer. One of the sidebar screens ("RCA Reports"). The main window creates it through the
    PANEL_MAP table in ui/app_window.py.

IMPORTS (our files):
    app.fonts    - F() gives scaled font sizes so text follows the user's font-size setting.
    app.config   - `config` (colors + small key/value settings stored in the DB), run_in_thread
                   (run slow work off the UI thread), run_db_write (imported, not used in this file).
    app.database - get_session() opens a database session; RcaReport and DbConnection are the table
                   models (imported lazily inside functions).
    app.services - (lazy) build_pdf / build_docx create report files, send_rca_notification posts to Teams.

IMPORTS (packages):
    json               - the report stores lists as JSON text in the DB; json.loads turns them back into lists.
    threading          - starts background threads for export / Teams send so the window does not freeze.
    customtkinter (ctk)- the GUI toolkit (frames, labels, buttons, scrollable areas).

USED BY:
    ui/app_window.py (PANEL_MAP entry "RCA Reports" -> "ui.rca_panel:RCAPanel").
    ui/alert_panel.py sets the setting "view_rca_report_id" so this screen opens a given report.

TOUCHES:
    READS table rca_reports (model RcaReport) and db_connections (model DbConnection, only for the name/type).
    READS/WRITES the app_config setting "view_rca_report_id" (read then cleared) via config.get_from_db/set_in_db.
    Files on disk: build_pdf/build_docx create a PDF/DOCX; the code then opens Windows Explorer on it.
    Network: send_rca_notification posts the report summary to Teams.

IF YOU WANT TO CHANGE ...:
    - the cards in the left list: edit RCAPanel._render_list.
    - which sections appear in the detail view (or their order): edit RCAPanel._render_detail (bottom part).
    - which fields are loaded from the DB: edit the dict built in _load_list._fetch / _load_detail._fetch.
    - how many reports are listed: change `.limit(100)` in _load_list.
"""
# Standard library: reading JSON text columns from the database.
import json
# Standard library: background threads for PDF/DOCX export and Teams sending.
import threading
# The GUI toolkit; every widget below (ctk.CTkFrame, CTkLabel, CTkButton...) comes from here.
import customtkinter as ctk
# Font helper: fonts.F(size, weight) returns a font scaled to the user's size setting.
from app import fonts
# config = colors/settings object; run_in_thread = run a function in the background then call a UI function.
from app.config import config, run_in_thread, run_db_write
# get_session() opens a short-lived database session (used with `with`).
from app.database import get_session


# ============================================================================
# SECTION: formerly ui/panels/rca_panel.py
# ============================================================================
# WHAT: the whole RCA Reports screen (a frame that the main window places in its content area).
# Layout: left column = list of reports, right area = detail of the selected report.
# Main methods: _build, _show_empty_detail, _load_list/_render_list, _load_detail/_render_detail,
# _section/_list_section/_queries_section/_result_table (draw parts of the detail),
# _download (PDF/DOCX), _send_teams, _show_msg (popup).
class RCAPanel(ctk.CTkFrame):
    # WHAT: sets up the frame, remembers which report is selected, builds the widgets and loads the list.
    # INPUTS: parent = the container widget supplied by the main window.
    # CALLED BY: ui/app_window.py when the user clicks "RCA Reports" in the sidebar.
    def __init__(self, parent):
        super().__init__(parent, fg_color=config.BG_COLOR, corner_radius=0)
        # id of the report currently shown on the right (None = nothing selected). Used by the export/Teams buttons.
        self._selected_report_id = None
        # Create all widgets, then fetch the list of reports from the database.
        self._build()
        self._load_list()

    # WHAT: builds the static layout: left list panel (title, Refresh button, scrollable list) and the right detail area.
    # CALLED BY: __init__ only.
    def _build(self):
        C = config
        # Container holding the left list and right detail side by side.
        self.paned = ctk.CTkFrame(self, fg_color="transparent")
        self.paned.pack(fill="both", expand=True)

        # Left column: fixed 340 px wide, card colour.
        left = ctk.CTkFrame(self.paned, fg_color=C.CARD_COLOR, width=340, corner_radius=0)
        left.pack(side="left", fill="y")
        # pack_propagate(False) stops the frame from shrinking/growing to fit its children, so the width stays 340.
        left.pack_propagate(False)

        # Heading label at the top of the left column.
        ctk.CTkLabel(left, text="RCA Reports",
                     font=fonts.F(14, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(anchor="w", padx=12, pady=(12, 6))
        # Refresh button: clicking it calls self._load_list to re-read reports from the DB.
        ctk.CTkButton(left, text="🔄 Refresh", height=30, width=100,
                      fg_color=C.INPUT_COLOR, hover_color=C.BORDER_COLOR,
                      font=fonts.F(10),
                      command=self._load_list).pack(anchor="w", padx=12, pady=(0, 8))
        # Thin 1-pixel divider line.
        ctk.CTkFrame(left, height=1, fg_color=C.BORDER_COLOR).pack(fill="x")

        # Scrollable area where one card per report is added by _render_list.
        self.list_scroll = ctk.CTkScrollableFrame(left, fg_color="transparent")
        self.list_scroll.pack(fill="both", expand=True)

        # Right area where the selected report is drawn (starts with the 'select a report' hint).
        self.detail = ctk.CTkFrame(self.paned, fg_color=C.BG_COLOR, corner_radius=0)
        self.detail.pack(side="left", fill="both", expand=True)
        self._show_empty_detail()

    # WHAT: clears the right-hand area and shows the hint "Select a report to view details".
    # CALLED BY: _build (start-up) and _load_detail when the report could not be found.
    def _show_empty_detail(self):
        # Destroy every widget currently inside the detail area (winfo_children() lists them).
        for w in self.detail.winfo_children():
            w.destroy()
        # Single hint label centred in the detail area.
        ctk.CTkLabel(self.detail, text="← Select a report to view details",
                     font=fonts.F(13),
                     text_color=config.TEXT_SECONDARY).pack(expand=True)

    # WHAT: reloads the list of reports. The DB read runs in a background thread; the cards are drawn on the UI thread.
    # READS: table rca_reports (newest 100, by created_at) and db_connections (to show the database name).
    # AFFECTS: nothing is written. Finishes by calling self._render_list(data).
    # CALLED BY: __init__, and the Refresh button.
    def _load_list(self):
        # Inner function that runs in the BACKGROUND thread (so the window never freezes).
        def _fetch():
            # Lazy imports (inside the function) keep start-up fast and avoid circular imports.
            from app.database import RcaReport
            from app.database import DbConnection
            # Open a short-lived DB session; it closes automatically when the `with` block ends.
            with get_session() as session:
                # Query table rca_reports, newest first, at most 100 rows.
                reports = session.query(RcaReport).order_by(
                    RcaReport.created_at.desc()).limit(100).all()
                # Plain dicts are built inside the session because ORM objects cannot be used after the session closes.
                data = []
                for r in reports:
                    # Look up the monitored database (table db_connections) this report belongs to, for its display name.
                    db = session.query(DbConnection).filter_by(id=r.db_connection_id).first()
                    # Only the short fields needed for a list card; root_cause is cut to 60 characters.
                    data.append({
                        "id": r.id,
                        "db_name": db.name if db else "Unknown",
                        "status": r.status,
                        "confidence": r.confidence_score,
                        "root_cause": (r.root_cause or "")[:60],
                        "created": r.created_at.strftime("%m/%d %H:%M") if r.created_at else "",
                        "ai_backend": r.ai_backend
                    })
            # The returned list is handed to the callback below.
            return data

        # run_in_thread runs _fetch in the background, then calls self._render_list(result) on the UI thread.
        run_in_thread(self, _fetch, self._render_list)

    # WHAT: draws one clickable card per report in the left list (or a 'No RCA reports yet.' message).
    # INPUTS: data = list of dicts made by _load_list._fetch.
    # AFFECTS: screen only. Clicking a card calls self._load_detail(report id).
    # CALLED BY: run_in_thread callback from _load_list.
    def _render_list(self, data):
        C = config
        # Remove old cards first so a refresh does not duplicate them.
        for w in self.list_scroll.winfo_children():
            w.destroy()

        # Empty list: show a message and stop.
        if not data:
            ctk.CTkLabel(self.list_scroll, text="No RCA reports yet.",
                         font=fonts.F(11),
                         text_color=C.TEXT_SECONDARY).pack(pady=20)
            return

        # Loop: one card per report.
        for r in data:
            card = ctk.CTkFrame(self.list_scroll, fg_color=C.INPUT_COLOR,
                                corner_radius=6, cursor="hand2")
            card.pack(fill="x", pady=3, padx=4)

            # Pick a colour for the status text (green/orange/red); unknown statuses get the secondary text colour.
            status_color = {"Completed": C.SUCCESS_GREEN, "Running": C.WARNING_ORANGE,
                            "Failed": C.CRITICAL_RED}.get(r["status"], C.TEXT_SECONDARY)

            # Top row of the card: '#id  database name' on the left, status on the right.
            top = ctk.CTkFrame(card, fg_color="transparent")
            top.pack(fill="x", padx=8, pady=(6, 2))
            ctk.CTkLabel(top, text=f"#{r['id']}  {r['db_name'][:22]}",
                         font=fonts.F(11, "bold"),
                         text_color=C.TEXT_PRIMARY).pack(side="left")
            ctk.CTkLabel(top, text=f"● {r['status']}",
                         font=fonts.F(10),
                         text_color=status_color).pack(side="right")

            # Short preview of the root cause (or 'Pending...' while the AI is still working).
            ctk.CTkLabel(card, text=r["root_cause"] or "Pending...",
                         font=fonts.F(9), text_color=C.TEXT_SECONDARY,
                         wraplength=290, anchor="w").pack(anchor="w", padx=8)

            # Bottom row: created time on the left, confidence on the right (only if there is a score).
            bot = ctk.CTkFrame(card, fg_color="transparent")
            bot.pack(fill="x", padx=8, pady=(2, 6))
            ctk.CTkLabel(bot, text=r["created"],
                         font=fonts.F(9), text_color=C.TEXT_SECONDARY).pack(side="left")
            if r["confidence"]:
                # Confidence 80 or more = green, otherwise orange.
                conf_color = C.SUCCESS_GREEN if r["confidence"] >= 80 else C.WARNING_ORANGE
                ctk.CTkLabel(bot, text=f"Confidence: {r['confidence']:.0f}%",
                             font=fonts.F(9), text_color=conf_color).pack(side="right")

            # Make the card and all its labels clickable. `lambda e, rid=r["id"]:` stores THIS report's id as a default
            # argument; without that trick every card would open the last report in the loop.
            for w in [card] + list(card.winfo_children()):
                w.bind("<Button-1>", lambda e, rid=r["id"]: self._load_detail(rid))

        # Auto-open from navigation context
        # Auto-open from navigation context
        # If another screen (Alerts) saved "view_rca_report_id" in the app_config table, open that report once,
        # then clear the setting so it does not reopen next time. Errors are ignored on purpose.
        try:
            rid = config.get_from_db("view_rca_report_id")
            if rid:
                config.set_in_db("view_rca_report_id", "")
                self._load_detail(int(rid))
        except Exception:
            pass

    # WHAT: shows one report in the right-hand area. First shows 'Loading...', then fetches in the background.
    # INPUTS: report_id = primary key of a row in rca_reports.
    # READS: rca_reports and db_connections. The JSON text columns (evidence, queries, findings, resolution steps,
    # preventive measures) are converted to Python lists with json.loads.
    # CALLED BY: clicking a card in _render_list, or auto-open at the end of _render_list.
    def _load_detail(self, report_id: int):
        # Remember the selection (the PDF/DOCX/Teams buttons use it).
        self._selected_report_id = report_id
        # Wipe the old detail view.
        for w in self.detail.winfo_children():
            w.destroy()
        C = config
        # Temporary 'Loading...' label.
        ctk.CTkLabel(self.detail, text="⏳ Loading report...",
                     font=fonts.F(12),
                     text_color=C.TEXT_SECONDARY).pack(expand=True)

        # Runs in a BACKGROUND thread; returns a dict (or None if the report does not exist).
        def _fetch():
            from app.database import RcaReport
            from app.database import DbConnection
            with get_session() as session:
                r = session.query(RcaReport).filter_by(id=report_id).first()
                if not r:
                    # Report not found (maybe deleted): return None.
                    return None
                db = session.query(DbConnection).filter_by(id=r.db_connection_id).first()
                return {
                    "id": r.id, "db_name": db.name if db else "Unknown",
                    "db_type": db.db_type if db else "",
                    "status": r.status, "confidence": r.confidence_score,
                    "root_cause": r.root_cause or "",
                    # `x or '[]'` means: if the column is empty/NULL use an empty JSON list, so json.loads never fails.
                    "evidence": json.loads(r.evidence_json or "[]"),
                    "queries_used": json.loads(r.queries_used_json or "[]"),
                    "findings": json.loads(r.findings_json or "[]"),
                    "resolution_steps": json.loads(r.resolution_steps_json or "[]"),
                    "preventive_measures": json.loads(r.preventive_measures_json or "[]"),
                    "rounds": r.rounds_completed, "ai_backend": r.ai_backend,
                    "created": r.created_at.strftime("%Y-%m-%d %H:%M:%S") if r.created_at else "",
                    "completed": r.completed_at.strftime("%Y-%m-%d %H:%M:%S") if r.completed_at else ""
                }

        # On success draw the report (_render_detail); if None, show the empty hint again.
        run_in_thread(self, _fetch, lambda d: self._render_detail(d) if d else self._show_empty_detail())

    # WHAT: draws the full report: title bar with PDF/DOCX/Teams buttons, meta row, confidence, and the sections.
    # INPUTS: data = dict returned by _load_detail._fetch.
    # AFFECTS: screen only. Buttons call self._download("pdf"/"docx") and self._send_teams.
    # CALLED BY: run_in_thread callback from _load_detail.
    def _render_detail(self, data: dict):
        C = config
        # Clear the 'Loading...' label.
        for w in self.detail.winfo_children():
            w.destroy()

        # Top bar with the report title, status and export buttons.
        top = ctk.CTkFrame(self.detail, fg_color=C.CARD_COLOR, height=54, corner_radius=0)
        top.pack(fill="x")
        top.pack_propagate(False)

        # Status colour (same mapping as in the list).
        status_color = {"Completed": C.SUCCESS_GREEN, "Running": C.WARNING_ORANGE,
                        "Failed": C.CRITICAL_RED}.get(data["status"], C.TEXT_SECONDARY)
        ctk.CTkLabel(top, text=f"RCA #{data['id']} — {data['db_name']}",
                     font=fonts.F(14, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(side="left", padx=16)
        ctk.CTkLabel(top, text=f"● {data['status']}",
                     font=fonts.F(11),
                     text_color=status_color).pack(side="left", padx=8)

        # Holder frame for the three buttons on the right side of the bar.
        dl_frame = ctk.CTkFrame(top, fg_color="transparent")
        dl_frame.pack(side="right", padx=12)
        # PDF button -> self._download('pdf') (lambda delays the call until click).
        ctk.CTkButton(dl_frame, text="⬇ PDF", width=70, height=32,
                      fg_color=C.PRIMARY_RED, hover_color=C.PRIMARY_RED_HOVER,
                      font=fonts.F(10),
                      command=lambda: self._download("pdf")).pack(side="left", padx=2)
        # DOCX button -> self._download('docx').
        ctk.CTkButton(dl_frame, text="⬇ DOCX", width=75, height=32,
                      fg_color=C.INFO_BLUE, hover_color="#2563EB",
                      font=fonts.F(10),
                      command=lambda: self._download("docx")).pack(side="left", padx=2)
        # Teams button -> self._send_teams (posts the report to Microsoft Teams).
        ctk.CTkButton(dl_frame, text="📤 Teams", width=75, height=32,
                      fg_color=C.INPUT_COLOR, hover_color=C.BORDER_COLOR,
                      font=fonts.F(10),
                      command=self._send_teams).pack(side="left", padx=2)

        # Scrollable body that holds all the sections.
        scroll = ctk.CTkScrollableFrame(self.detail, fg_color="transparent")
        scroll.pack(fill="both", expand=True, padx=16, pady=12)

        # Meta row
        # Small row showing AI backend, number of rounds, start time and completion time.
        meta = ctk.CTkFrame(scroll, fg_color=C.CARD_COLOR, corner_radius=6)
        meta.pack(fill="x", pady=(0, 12))
        meta_inner = ctk.CTkFrame(meta, fg_color="transparent")
        meta_inner.pack(fill="x", padx=12, pady=8)
        for label, val in [("AI Backend", data["ai_backend"]), ("Rounds", str(data["rounds"])),
                            ("Started", data["created"]), ("Completed", data["completed"])]:
            f = ctk.CTkFrame(meta_inner, fg_color="transparent")
            f.pack(side="left", padx=16)
            ctk.CTkLabel(f, text=label, font=fonts.F(9),
                         text_color=C.TEXT_SECONDARY).pack()
            ctk.CTkLabel(f, text=val, font=fonts.F(11, "bold"),
                         text_color=C.TEXT_PRIMARY).pack()

        # Confidence banner: green >= 80, orange >= 50, otherwise red. Hidden when there is no score.
        if data["confidence"]:
            conf_color = (C.SUCCESS_GREEN if data["confidence"] >= 80
                          else C.WARNING_ORANGE if data["confidence"] >= 50 else C.CRITICAL_RED)
            cf = ctk.CTkFrame(scroll, fg_color=C.CARD_COLOR, corner_radius=6)
            cf.pack(fill="x", pady=(0, 12))
            ctk.CTkLabel(cf, text=f"Confidence Score: {data['confidence']:.0f}%",
                         font=fonts.F(15, "bold"),
                         text_color=conf_color).pack(padx=12, pady=10)

        # Sections, in display order. Empty lists are skipped by _list_section. Reorder/remove these lines to change the view.
        self._section(scroll, "🔍 Root Cause", data["root_cause"] or "Analysis pending...")
        self._list_section(scroll, "📋 Evidence", data["evidence"])
        self._list_section(scroll, "🔎 Findings", data["findings"])
        self._list_section(scroll, "🔧 Resolution Steps", data["resolution_steps"], numbered=True)
        self._list_section(scroll, "🛡️ Preventive Measures", data["preventive_measures"], numbered=True)
        # The executed SQL queries are only shown when the AI actually ran some.
        if data["queries_used"]:
            self._queries_section(scroll, data["queries_used"])

    # WHAT: draws one titled card containing a block of text (used for the Root Cause).
    # INPUTS: parent = widget to draw in; title = heading text; content = body text.
    # CALLED BY: _render_detail.
    def _section(self, parent, title, content):
        C = config
        frame = ctk.CTkFrame(parent, fg_color=C.CARD_COLOR, corner_radius=6)
        frame.pack(fill="x", pady=(0, 10))
        ctk.CTkLabel(frame, text=title, font=fonts.F(12, "bold"),
                     text_color=C.PRIMARY_RED).pack(anchor="w", padx=12, pady=(8, 4))
        ctk.CTkFrame(frame, height=1, fg_color=C.BORDER_COLOR).pack(fill="x", padx=12)
        ctk.CTkLabel(frame, text=content, font=fonts.F(11),
                     text_color=C.TEXT_PRIMARY, wraplength=700,
                     anchor="w", justify="left").pack(anchor="w", padx=12, pady=(6, 10))

    # WHAT: draws a titled card with a bullet list (or numbered list when numbered=True). Does nothing for an empty list.
    # INPUTS: parent, title, items = list of strings, numbered = use '1.' instead of bullets.
    # CALLED BY: _render_detail.
    def _list_section(self, parent, title, items, numbered=False):
        C = config
        if not items:
            return
        frame = ctk.CTkFrame(parent, fg_color=C.CARD_COLOR, corner_radius=6)
        frame.pack(fill="x", pady=(0, 10))
        ctk.CTkLabel(frame, text=title, font=fonts.F(12, "bold"),
                     text_color=C.PRIMARY_RED).pack(anchor="w", padx=12, pady=(8, 4))
        ctk.CTkFrame(frame, height=1, fg_color=C.BORDER_COLOR).pack(fill="x", padx=12)
        # enumerate(items, 1) gives (1, first item), (2, second item)... counting from 1.
        for i, item in enumerate(items, 1):
            prefix = f"{i}. " if numbered else "• "
            ctk.CTkLabel(frame, text=f"{prefix}{item}", font=fonts.F(11),
                         text_color=C.TEXT_PRIMARY, wraplength=680,
                         anchor="w", justify="left").pack(anchor="w", padx=16, pady=2)
        # Empty label used only as bottom spacing.
        ctk.CTkLabel(frame, text="").pack(pady=2)

    # WHAT: draws the 'Queries Executed' card: for each query the purpose, row count, SQL text and a small result table.
    # INPUTS: parent; queries = list of dicts (purpose, row_count, error, query, columns, rows) saved by the AI run.
    # CALLED BY: _render_detail (only when queries exist).
    def _queries_section(self, parent, queries):
        C = config
        frame = ctk.CTkFrame(parent, fg_color=C.CARD_COLOR, corner_radius=6)
        frame.pack(fill="x", pady=(0, 10))
        ctk.CTkLabel(frame, text="🗃️ Queries Executed",
                     font=fonts.F(12, "bold"),
                     text_color=C.PRIMARY_RED).pack(anchor="w", padx=12, pady=(8, 4))
        ctk.CTkFrame(frame, height=1, fg_color=C.BORDER_COLOR).pack(fill="x", padx=12)

        # Only the first 20 queries are shown.
        for i, q in enumerate(queries[:20], 1):
            qf = ctk.CTkFrame(frame, fg_color=C.INPUT_COLOR, corner_radius=4)
            qf.pack(fill="x", padx=12, pady=4)

            hdr = ctk.CTkFrame(qf, fg_color="transparent")
            hdr.pack(fill="x", padx=8, pady=(6, 2))
            ctk.CTkLabel(hdr, text=f"Query {i}: {q.get('purpose','')[:60]}",
                         font=fonts.F(10, "bold"),
                         text_color=C.TEXT_PRIMARY).pack(side="left")
            ctk.CTkLabel(hdr, text=f"{q.get('row_count', 0)} rows",
                         font=fonts.F(9),
                         text_color=C.TEXT_SECONDARY).pack(side="right")

            # If the query failed show the error in red, otherwise show the SQL and its results.
            if q.get("error"):
                ctk.CTkLabel(qf, text=f"❌ {q['error']}",
                             font=fonts.F(9),
                             text_color=C.CRITICAL_RED).pack(anchor="w", padx=8, pady=2)
            else:
                # Read-only textbox with the first 400 characters of the SQL (Courier = fixed-width font).
                sql_box = ctk.CTkTextbox(qf, height=48, font=fonts.F(9, family="Courier"),
                                         fg_color=C.BG_COLOR, text_color=C.TEXT_SECONDARY)
                sql_box.pack(fill="x", padx=8, pady=(0, 4))
                sql_box.insert("1.0", q.get("query", "")[:400])
                # Make the textbox read-only after inserting the text.
                sql_box.configure(state="disabled")

                cols = q.get("columns", [])
                rows = q.get("rows", [])
                # Show a result table only if there are columns and rows; at most 10 rows.
                if cols and rows:
                    self._result_table(qf, cols, rows[:10])

        ctk.CTkLabel(frame, text="").pack(pady=2)

    # WHAT: draws a small grid (header row + data rows) for one query result.
    # INPUTS: parent; columns = list of column names; rows = list of row lists.
    # CALLED BY: _queries_section.
    def _result_table(self, parent, columns, rows):
        C = config
        tbl = ctk.CTkFrame(parent, fg_color=C.BG_COLOR, corner_radius=4)
        tbl.pack(fill="x", padx=8, pady=(0, 6))
        # Width of each column: 700 px shared between the columns, but never below 60 or above 160.
        col_w = max(60, min(160, 700 // max(len(columns), 1)))
        hdr = ctk.CTkFrame(tbl, fg_color=C.BORDER_COLOR)
        hdr.pack(fill="x")
        for col in columns:
            ctk.CTkLabel(hdr, text=str(col)[:20], font=fonts.F(9, "bold"),
                         text_color=C.TEXT_SECONDARY, width=col_w).pack(side="left", padx=4, pady=4)
        # Alternating row colours (zebra stripes) make rows easier to read. Values are cut to 30 characters.
        for j, row in enumerate(rows):
            bg = C.INPUT_COLOR if j % 2 == 0 else C.CARD_COLOR
            rf = ctk.CTkFrame(tbl, fg_color=bg, height=26)
            rf.pack(fill="x")
            rf.pack_propagate(False)
            for val in row:
                ctk.CTkLabel(rf, text=str(val)[:30], font=fonts.F(9),
                             text_color=C.TEXT_PRIMARY, width=col_w).pack(side="left", padx=4, pady=3)

    # WHAT: creates the PDF or DOCX file for the selected report and opens its folder in Windows Explorer.
    # INPUTS: fmt = "pdf" or "docx".
    # AFFECTS: writes a file to disk (done by app/services.py build_pdf/build_docx); starts an Explorer process;
    # shows a popup with the saved path or the error.
    # NOTE (observed, not changed): subprocess.Popen(["explorer", "/select,", path]) only works on Windows.
    # CALLED BY: the PDF / DOCX buttons in _render_detail.
    def _download(self, fmt):
        # Nothing selected: do nothing.
        if not self._selected_report_id:
            return
        # Inner function run in a background thread so a slow export does not freeze the window.
        def _run():
            try:
                from app.services import build_pdf, build_docx
                path = build_pdf(self._selected_report_id) if fmt == "pdf" else build_docx(self._selected_report_id)
                if path:
                    # subprocess starts another program (here Windows Explorer).
                    import subprocess
                    subprocess.Popen(["explorer", "/select,", path])
                    # self.after(0, ...) hands the popup back to the UI thread (widgets must only be touched from the UI thread).
                    self.after(0, lambda: self._show_msg(f"Report saved:\n{path}"))
            except Exception as e:
                self.after(0, lambda: self._show_msg(f"Export failed: {e}"))
        # Start the background thread; daemon=True means it will not keep the app alive on exit.
        threading.Thread(target=_run, daemon=True).start()

    # WHAT: sends the selected report's root cause, confidence and resolution steps to Microsoft Teams.
    # READS: rca_reports and db_connections. NETWORK: Teams webhook via send_rca_notification (app/services.py).
    # AFFECTS: shows a popup saying it worked or failed.
    # CALLED BY: the Teams button in _render_detail.
    def _send_teams(self):
        if not self._selected_report_id:
            return
        # Runs in a background thread so the network call does not freeze the window.
        def _run():
            try:
                from app.database import RcaReport
                from app.database import DbConnection
                from app.services import send_rca_notification
                with get_session() as session:
                    r = session.query(RcaReport).filter_by(id=self._selected_report_id).first()
                    db = session.query(DbConnection).filter_by(id=r.db_connection_id).first()
                    # Build the small report dict that the notification function expects.
                    rd = {"root_cause": r.root_cause, "confidence_score": r.confidence_score,
                          "resolution_steps": json.loads(r.resolution_steps_json or "[]")}
                    # Alert type text is fixed as 'Manual Send' to show the user triggered it.
                    send_rca_notification(r.id, db.name if db else "Unknown", "Manual Send", rd)
                self.after(0, lambda: self._show_msg("Sent to Teams successfully."))
            except Exception as e:
                self.after(0, lambda: self._show_msg(f"Teams send failed: {e}"))
        threading.Thread(target=_run, daemon=True).start()

    # WHAT: shows a small modal popup window with a message and an OK button.
    # INPUTS: msg = text to show.
    # CALLED BY: _download and _send_teams (through self.after).
    def _show_msg(self, msg):
        win = ctk.CTkToplevel(self)
        win.title("Info")
        win.geometry("400x150")
        win.configure(fg_color=config.CARD_COLOR)
        # grab_set() makes the popup modal: the main window ignores clicks until it is closed.
        win.grab_set()
        ctk.CTkLabel(win, text=msg, font=fonts.F(11),
                     text_color=config.TEXT_PRIMARY, wraplength=360).pack(expand=True)
        ctk.CTkButton(win, text="OK", command=win.destroy,
                      fg_color=config.PRIMARY_RED).pack(pady=10)
