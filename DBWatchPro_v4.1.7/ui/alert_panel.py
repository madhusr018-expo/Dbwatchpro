"""
ui/alert_panel.py  --  the "Alerts" screen (Alert Dashboard).

PURPOSE:
    Lists the alerts raised by the monitoring agents (newest first, max 200). The user can filter by
    severity, status and database type, search by text, acknowledge an alert, clear alerts (one,
    selected, or everything visible), copy an alert's text to the clipboard, start an AI Root Cause
    Analysis (RCA) for an alert, and jump to the finished RCA report. Repeated occurrences of the same
    issue are shown as one row with a counter (xN).

WHERE IT FITS:
    UI layer. One of the sidebar screens ("Alerts"). The main window creates it through the PANEL_MAP
    table in ui/app_window.py. The file also holds two small pop-up windows used only here:
    RCAProgressDialog (live log of an RCA run) and ConfirmDialog (confirm before clearing).

IMPORTS (our files):
    app.fonts    - F() gives scaled font sizes so text follows the user's font-size setting.
    app.config   - `config` (colors + small key/value settings stored in the DB); lazily also
                   run_db_write (fire-and-forget DB writes in a background thread) and setup_logger.
    app.database - get_session() opens a database session; Alert and DbConnection are the table models
                   (imported lazily inside functions).
    app.security - (lazy) get_current_user() tells us who is logged in, for "acknowledged by"/"cleared by".
    app.ai       - (lazy) get_rca_orchestrator() returns the object that runs the AI root cause analysis.

IMPORTS (packages):
    threading          - runs DB reads and the RCA run in background threads so the window does not freeze.
    customtkinter (ctk)- the GUI toolkit (frames, labels, buttons, option menus, scrollable list, pop-ups).
    pyperclip          - (lazy, in _copy_alert) copies text to the system clipboard.
    datetime           - (lazy, in the write helpers) datetime.utcnow() timestamps for acknowledge/clear.

USED BY:
    ui/app_window.py (PANEL_MAP entry "Alerts" -> "ui.alert_panel:AlertPanel").
    (ui/audit_log_panel.py has its OWN separate ConfirmDialog class; it does not import this one.)

TOUCHES:
    READS table alerts (model Alert) and db_connections (model DbConnection, for the database name/type).
    WRITES table alerts: status, acknowledged_by, acknowledged_at (Acknowledge / un-acknowledge);
          status="Cleared", resolved_at, cleared_by (Clear).
    WRITES the app_config setting "view_rca_report_id" (via config.set_in_db) so the RCA Reports
          screen opens the right report.
    Network: RCAProgressDialog runs the RCA orchestrator, which calls the AI provider and queries the
          monitored database (see app/ai.py).
    Clipboard: _copy_alert.

IF YOU WANT TO CHANGE ...:
    - the columns: edit the `headers` list in AlertPanel._build AND the matching label widths in _render.
    - filter choices (severity/status/db type): edit the lists in the `for label, var, opts` loop in _build,
      and the filtering in _fetch.
    - how many alerts are loaded: change `.limit(200)` in _fetch.
    - the per-row buttons: edit the "Actions" block at the end of _render.
    - severity / status colors: edit `sev_colors` / `status_colors` in _render.
"""
# Standard library: background threads for the DB read and the RCA run.
import threading
# The GUI toolkit; every widget below (ctk.CTkFrame, CTkLabel, CTkButton...) comes from here.
import customtkinter as ctk
# Font helper: fonts.F(size, weight) returns a font scaled to the user's size setting.
from app import fonts
# config = the colors/settings object (config.CARD_COLOR, config.TEXT_PRIMARY, ...).
from app.config import config
# get_session() opens a short-lived database session (used with `with`).
from app.database import get_session


# ============================================================================
# SECTION: formerly ui/panels/alert_panel.py
# ============================================================================
# This section holds the whole Alerts screen: AlertPanel, RCAProgressDialog and ConfirmDialog.
# WHAT: the Alert Dashboard screen. A frame the main window places in its content area.
# Layout: toolbar (title, Refresh, Clear buttons), filter bar, stat strip (counts), column headers,
#         scrollable list with one row per alert.
# Main methods: _build, _load/_fetch/_render (get data and draw rows), _debounced_load (search typing),
# _acknowledge, _run_rca, _view_rca, _copy_alert, selection helpers (_toggle_row, _toggle_select_all,
# _update_clear_selected_btn), clear helpers (_confirm_clear_one/_selected/_all, _clear_alerts).
class AlertPanel(ctk.CTkFrame):
    # WHAT: sets up the frame, creates the "selected rows" memory, builds widgets and loads the alerts.
    # INPUTS: parent = the container widget supplied by the main window.
    # CALLED BY: ui/app_window.py when the user clicks "Alerts" in the sidebar.
    def __init__(self, parent):
        super().__init__(parent, fg_color=config.BG_COLOR, corner_radius=0)
        # Set of alert ids whose checkbox is ticked (used by "Clear Selected").
        self._selected_ids = set()
        # The list of alert dictionaries currently shown (filled by _render).
        self._current_data = []
        self._build()
        self._load()

    # WHAT: builds the static layout: toolbar, filter bar, stat strip, header row, empty scroll area.
    # CALLED BY: __init__ only. The alert rows are added later by _render.
    def _build(self):
        # Short alias so the code below reads C.CARD_COLOR instead of config.CARD_COLOR.
        C = config
        # Toolbar
        # Strip across the top, 50 px high. pack_propagate(False) stops it resizing to fit its children.
        tb = ctk.CTkFrame(self, fg_color=C.CARD_COLOR, height=50, corner_radius=0)
        tb.pack(fill="x")
        tb.pack_propagate(False)
        ctk.CTkLabel(tb, text="Alert Dashboard",
                     font=fonts.F(15, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(side="left", padx=16)
        # Refresh button: re-reads the alerts (calls self._load). side="right" packs from the right
        # edge, so the first button packed is the right-most one.
        ctk.CTkButton(tb, text="🔄 Refresh", width=90, height=32,
                      fg_color=C.INPUT_COLOR, hover_color=C.BORDER_COLOR,
                      font=fonts.F(11),
                      command=self._load).pack(side="right", padx=12)
        # "Clear All (Visible)" button: asks for confirmation, then clears every open alert in the current view.
        ctk.CTkButton(tb, text="🗑️ Clear All (Visible)", width=160, height=32,
                      fg_color=C.INPUT_COLOR, hover_color=C.CRITICAL_RED,
                      font=fonts.F(10),
                      command=self._confirm_clear_all).pack(side="right", padx=4)
        # "Clear Selected (n)" button: kept in self so _update_clear_selected_btn can change its text and
        # enable/disable it. Starts disabled because nothing is ticked yet.
        self.clear_selected_btn = ctk.CTkButton(
            tb, text="🗑️ Clear Selected (0)", width=150, height=32,
            fg_color=C.INPUT_COLOR, hover_color=C.CRITICAL_RED,
            font=fonts.F(10), state="disabled",
            command=self._confirm_clear_selected)
        self.clear_selected_btn.pack(side="right", padx=4)

        # Filters
        # Second strip: drop-down filters plus a search box.
        flt = ctk.CTkFrame(self, fg_color=C.INPUT_COLOR, height=50, corner_radius=0)
        flt.pack(fill="x")
        flt.pack_propagate(False)

        # StringVars hold the current drop-down choices; reading them with .get() gives the selected text.
        # Default view = all severities, only "Active" alerts, all database types.
        self.sev_var = ctk.StringVar(value="All")
        self.status_var = ctk.StringVar(value="Active")
        self.type_var = ctk.StringVar(value="All")

        # Build the three drop-downs in a loop: (label text, variable, list of choices).
        for label, var, opts in [
            ("Severity:", self.sev_var, ["All", "Critical", "High", "Warning", "Info"]),
            ("Status:", self.status_var, ["All", "Active", "Acknowledged", "Cleared"]),
            ("DB Type:", self.type_var, ["All", "oracle", "mssql", "mongodb"]),
        ]:
            ctk.CTkLabel(flt, text=label, font=fonts.F(11),
                         text_color=C.TEXT_SECONDARY).pack(side="left", padx=(12, 2), pady=10)
            # Picking a new value calls self._load() (the `_` argument is the chosen value, which we ignore).
            ctk.CTkOptionMenu(flt, variable=var, values=opts, width=110, height=30,
                               fg_color=C.CARD_COLOR, button_color=C.BORDER_COLOR,
                               command=lambda _: self._load()).pack(side="left", padx=4)

        # Search box. search_var holds the typed text; _search_after_id remembers the pending timer
        # (see _debounced_load). trace_add("write", ...) runs the lambda on every keystroke.
        self.search_var = ctk.StringVar()
        self._search_after_id = None
        self.search_var.trace_add("write", lambda *_: self._debounced_load())
        ctk.CTkEntry(flt, textvariable=self.search_var,
                     placeholder_text="Search alerts...", height=30, width=200,
                     fg_color=C.CARD_COLOR, border_color=C.BORDER_COLOR,
                     text_color=C.TEXT_PRIMARY).pack(side="right", padx=12)

        # Stat strip
        # Third strip: one text line "Total / Critical / High / Warning", filled by _render.
        self.stat_strip = ctk.CTkFrame(self, fg_color=C.CARD_COLOR, height=44, corner_radius=0)
        self.stat_strip.pack(fill="x")
        self.stat_label = ctk.CTkLabel(self.stat_strip, text="",
                                        font=fonts.F(11),
                                        text_color=C.TEXT_SECONDARY)
        self.stat_label.pack(side="left", padx=16, pady=10)

        # Headers
        # Column-title strip. First a "select all" checkbox, then one label per column.
        headers = ctk.CTkFrame(self, fg_color=C.INPUT_COLOR, height=36, corner_radius=0)
        headers.pack(fill="x")
        headers.pack_propagate(False)
        self.select_all_var = ctk.BooleanVar(value=False)
        # Ticking it calls _toggle_select_all (selects / deselects every visible alert).
        ctk.CTkCheckBox(headers, text="", variable=self.select_all_var, width=20,
                         command=self._toggle_select_all,
                         fg_color=C.PRIMARY_RED, hover_color=C.PRIMARY_RED_HOVER).pack(
            side="left", padx=(10, 0))
        # (title, pixel width) pairs. The widths must match the labels drawn per row in _render.
        for col, w in [("Severity", 80), ("Database", 130), ("Category", 110),
                        ("Title", 210), ("Count", 55), ("Last Seen", 95),
                        ("Status", 75), ("Actions", 170)]:
            ctk.CTkLabel(headers, text=col, font=fonts.F(10, "bold"),
                         text_color=C.TEXT_SECONDARY, width=w, anchor="w").pack(
                side="left", padx=6)

        # Scroll
        # Scrollable area where _render adds one row per alert.
        self.scroll = ctk.CTkScrollableFrame(self, fg_color="transparent")
        self.scroll.pack(fill="both", expand=True, padx=0, pady=0)

    # WHAT: waits for the user to pause typing before reloading (called on every keystroke in the search box).
    # AFFECTS: schedules self._load 350 ms in the future; any earlier pending reload is cancelled.
    # CALLED BY: the search_var trace set up in _build.
    def _debounced_load(self):
        # Perf fix: typing used to fire a full DB query + full widget
        # teardown/rebuild on every keystroke, which is what made panels
        # feel like they were "hanging" while searching. Now we wait for a
        # short pause in typing before doing the (expensive) rebuild.
        # If a reload is already waiting, cancel it (after_cancel) so only the LAST keystroke counts.
        if self._search_after_id is not None:
            try:
                self.after_cancel(self._search_after_id)
            except Exception:
                pass
        # self.after(350, f) = "call f in 350 milliseconds"; remember its id so it can be cancelled.
        self._search_after_id = self.after(350, self._load)

    # WHAT: starts a background thread running self._fetch so the window does not freeze.
    # `daemon=True` means the thread will not keep the program alive when the app closes.
    # CALLED BY: __init__, the Refresh button, filter drop-downs, _debounced_load, and after acknowledge/clear.
    def _load(self):
        threading.Thread(target=self._fetch, daemon=True).start()

    # WHAT: runs in a BACKGROUND thread. Reads alerts from the local database using the current filters,
    #       builds a list of plain dictionaries (one per alert), counts severities, then asks the UI
    #       thread to draw them.
    # READS: table alerts (model Alert) and, for each alert, table db_connections (model DbConnection)
    #        to get the database name and type.
    # AFFECTS: nothing is written. Schedules self._render(...) on the UI thread when done.
    #          On error it only writes to the log file (the screen is left unchanged).
    # CALLED BY: self._load().
    def _fetch(self):
        try:
            # Lazy imports (inside the function) keep screen start-up fast and avoid circular imports.
            from app.database import Alert
            from app.database import DbConnection

            # Read the current filter choices. These are read here (in the thread) from the Tk variables.
            sev = self.sev_var.get()
            status = self.status_var.get()
            db_type = self.type_var.get()
            # Search text in lower case so the match ignores capitals.
            search = self.search_var.get().lower()

            # Open a short-lived database session; it closes automatically when the `with` block ends.
            with get_session() as session:
                # Start a query on the alerts table; severity/status filters are applied in SQL.
                q = session.query(Alert)
                if sev != "All":
                    q = q.filter_by(severity=sev)
                if status != "All":
                    q = q.filter_by(status=status)

                # Newest first, at most 200 rows, then run the query (.all()).
                alerts = q.order_by(Alert.created_at.desc()).limit(200).all()
                data = []
                for a in alerts:
                    # Look up the database this alert belongs to (one small query per alert).
                    db = session.query(DbConnection).filter_by(id=a.db_connection_id).first()
                    db_name = db.name if db else "Unknown"
                    db_t = db.db_type if db else ""
                    # The db-type and search filters are applied here in Python (skip = `continue`).
                    # NOTE (observed, not changed): because these filters run after .limit(200), only the
                    #   latest 200 matching severity/status are searched, not the full history.
                    if db_type != "All" and db_t != db_type:
                        continue
                    if search and search not in a.title.lower() and search not in db_name.lower():
                        continue
                    # "Last seen" = when the issue last re-occurred, or when it was first created.
                    last_seen = a.last_occurred_at or a.created_at
                    # Copy just the needed values into a plain dict so it stays usable after the session closes.
                    data.append({
                        "id": a.id, "severity": a.severity, "db_name": db_name,
                        "category": a.category, "title": a.title, "message": a.message,
                        "status": a.status, "db_id": a.db_connection_id,
                        "rca_report_id": a.rca_report_id,
                        "time": a.created_at.strftime("%m/%d %H:%M") if a.created_at else "",
                        "last_seen": last_seen.strftime("%m/%d %H:%M") if last_seen else "",
                        "occurrence_count": a.occurrence_count or 1,
                        "cleared_by": a.cleared_by,
                        "db_type": db_t
                    })

                # Count how many of the shown alerts are Critical / High / Warning for the stat strip.
                critical = sum(1 for d in data if d["severity"] == "Critical")
                high = sum(1 for d in data if d["severity"] == "High")
                warning = sum(1 for d in data if d["severity"] == "Warning")

            # Widgets may only be touched from the UI thread, so hand the drawing back with self.after(0, ...).
            self.after(0, lambda: self._render(data, critical, high, warning))
        except Exception as e:
            # Bug fix (v4.1.3): same silent-failure pattern fixed on the
            # Dashboard and Databases panels.
            # Write the problem (with traceback) to the application log instead of failing silently.
            from app.config import setup_logger
            setup_logger(__name__).error(f"Alert panel fetch failed: {e}", exc_info=True)

    # WHAT: runs on the UI thread. Updates the stat line and rebuilds every alert row.
    # INPUTS: data = list of alert dicts from _fetch; critical/high/warning = counts for the stat line.
    # AFFECTS: only what is shown on screen, plus self._current_data and self._selected_ids (pruned).
    # CALLED BY: self._fetch (via self.after) and self._toggle_select_all.
    def _render(self, data, critical, high, warning):
        C = config
        # Update the "Total / Critical / High / Warning" text.
        self.stat_label.configure(
            text=f"Total: {len(data)}  ●  Critical: {critical}  ●  High: {high}  ●  Warning: {warning}")

        # Remember what is on screen (Clear All and Select All use this list).
        self._current_data = data
        # Selection shouldn't carry over ids that scrolled out of the
        # current filter/result set.
        # `&=` keeps only the ids that are still visible (set intersection).
        visible_ids = {a["id"] for a in data}
        self._selected_ids &= visible_ids
        self._update_clear_selected_btn()

        # Remove every old row widget (winfo_children() lists the widgets inside the scroll area).
        for w in self.scroll.winfo_children():
            w.destroy()

        # Nothing matched the filters: show a message and stop.
        if not data:
            ctk.CTkLabel(self.scroll, text="No alerts match the current filters.",
                         font=fonts.F(12), text_color=C.TEXT_SECONDARY).pack(pady=40)
            return

        # Color lookups: severity -> text color, status -> text color.
        sev_colors = {"Critical": C.CRITICAL_RED, "High": "#FF6600",
                      "Warning": C.WARNING_ORANGE, "Info": C.INFO_BLUE}
        status_colors = {"Acknowledged": C.SUCCESS_GREEN, "Active": C.WARNING_ORANGE,
                          "Cleared": C.TEXT_SECONDARY}

        # One loop pass = one alert row on screen.
        for alert in data:
            color = sev_colors.get(alert["severity"], C.TEXT_SECONDARY)
            # Row card, fixed 48 px high (pack_propagate(False) keeps that height).
            row = ctk.CTkFrame(self.scroll, fg_color=C.CARD_COLOR, corner_radius=6, height=48)
            row.pack(fill="x", pady=2, padx=4)
            row.pack_propagate(False)

            # Select checkbox -- feeds "Clear Selected"
            # BooleanVar = the tick state; starts ticked if this alert id is already in the selected set.
            # Lambda default-argument trick (`lambda i=alert["id"], v=cb_var:`): freezes THIS row's values
            # into the button; otherwise every checkbox would use the last row's values.
            cb_var = ctk.BooleanVar(value=alert["id"] in self._selected_ids)
            ctk.CTkCheckBox(row, text="", variable=cb_var, width=20,
                             fg_color=C.PRIMARY_RED, hover_color=C.PRIMARY_RED_HOVER,
                             command=lambda i=alert["id"], v=cb_var: self._toggle_row(i, v)).pack(
                side="left", padx=(10, 0))

            # Severity
            # Column: severity with a dot, colored by severity.
            ctk.CTkLabel(row, text=f"● {alert['severity']}",
                         font=fonts.F(10, "bold"),
                         text_color=color, width=80).pack(side="left", padx=6)
            # DB name
            # Column: database-type icon + name (cut to 15 characters).
            icon = {"oracle": "🔶", "mssql": "🔷", "mongodb": "🍃"}.get(alert["db_type"], "🗄️")
            ctk.CTkLabel(row, text=f"{icon} {alert['db_name'][:15]}",
                         font=fonts.F(10),
                         text_color=C.TEXT_PRIMARY, width=130, anchor="w").pack(side="left")
            # Column: category (cut to 15 characters).
            ctk.CTkLabel(row, text=alert["category"][:15],
                         font=fonts.F(10),
                         text_color=C.TEXT_SECONDARY, width=110, anchor="w").pack(side="left")
            # Column: alert title (cut to 30 characters).
            ctk.CTkLabel(row, text=alert["title"][:30],
                         font=fonts.F(10),
                         text_color=C.TEXT_PRIMARY, width=210, anchor="w").pack(side="left")

            # Occurrence count badge -- this is the fix for "same alert
            # showing multiple times": recurring triggers of the same
            # issue collapse into one row with a growing xN counter
            # instead of a new row every cycle.
            # Column: "xN" in orange when it happened more than once, otherwise a dash.
            occ = alert.get("occurrence_count", 1)
            if occ > 1:
                ctk.CTkLabel(row, text=f"×{occ}",
                             font=fonts.F(10, "bold"),
                             text_color=C.WARNING_ORANGE, width=55).pack(side="left")
            else:
                ctk.CTkLabel(row, text="—",
                             font=fonts.F(10),
                             text_color=C.TEXT_SECONDARY, width=55).pack(side="left")

            # Column: time the alert was last seen.
            ctk.CTkLabel(row, text=alert.get("last_seen", alert["time"]),
                         font=fonts.F(9),
                         text_color=C.TEXT_SECONDARY, width=95).pack(side="left")

            # Column: status text. "Cleared ✓" means it was cleared by a person (cleared_by is filled).
            status_text = alert["status"]
            if status_text == "Cleared" and alert.get("cleared_by"):
                status_text = "Cleared ✓"
            status_color = status_colors.get(alert["status"], C.TEXT_SECONDARY)
            status_lbl = ctk.CTkLabel(row, text=status_text,
                         font=fonts.F(9),
                         text_color=status_color, width=75)
            status_lbl.pack(side="left")

            # Actions
            # Bug fix (v4.1.3): with 5 fixed-width columns plus 5 full-text
            # buttons, the row simply ran out of horizontal space on
            # typical window widths -- since this frame is packed last
            # (side="right"), whatever didn't fit got silently clipped off
            # the right edge, which happened to be Acknowledge/Clear. Now
            # compact icon buttons (so everything actually fits) with
            # Ack/Clear packed first (safest position if space is ever
            # tight again on a very narrow window).
            # Small frame on the right edge of the row holding the icon buttons.
            actions = ctk.CTkFrame(row, fg_color="transparent")
            actions.pack(side="right", padx=6)

            # Cleared alerts get no Acknowledge/Clear buttons.
            if alert["status"] != "Cleared":
                if alert["status"] == "Active":
                    # Green tick button: acknowledge this alert (self._acknowledge(id, True)).
                    ctk.CTkButton(actions, text="✓", width=30, height=28,
                                  fg_color=C.SUCCESS_GREEN, hover_color="#16A34A",
                                  font=fonts.F(12, "bold"),
                                  command=lambda i=alert["id"]: self._acknowledge(i, True)).pack(
                        side="left", padx=2)
                else:
                    # Already acknowledged: undo button sets it back to Active (self._acknowledge(id, False)).
                    ctk.CTkButton(actions, text="↺", width=30, height=28,
                                  fg_color=C.INPUT_COLOR, hover_color=C.BORDER_COLOR,
                                  font=fonts.F(12),
                                  command=lambda i=alert["id"]: self._acknowledge(i, False)).pack(
                        side="left", padx=2)

                # Bin button: ask for confirmation, then clear just this alert.
                ctk.CTkButton(actions, text="🗑️", width=30, height=28,
                              fg_color=C.INPUT_COLOR, hover_color=C.CRITICAL_RED,
                              font=fonts.F(11),
                              command=lambda i=alert["id"], t=alert["title"]: self._confirm_clear_one(i, t)).pack(
                    side="left", padx=2)

            # "RCA" button: opens the RCA progress pop-up and starts the AI analysis for this alert.
            ctk.CTkButton(actions, text="🔍 RCA", width=62, height=28,
                          fg_color=C.PRIMARY_RED, hover_color=C.PRIMARY_RED_HOVER,
                          font=fonts.F(9, "bold"),
                          command=lambda a=alert: self._run_rca(a)).pack(side="left", padx=2)

            # Report button: only shown if an RCA report is already linked to this alert.
            # Opens the RCA Reports screen on that report.
            if alert.get("rca_report_id"):
                ctk.CTkButton(actions, text="📄", width=30, height=28,
                              fg_color=C.INFO_BLUE, hover_color="#2563EB",
                              font=fonts.F(11),
                              command=lambda rid=alert["rca_report_id"]: self._view_rca(rid)).pack(
                    side="left", padx=2)

            # Copy button: puts the alert text on the clipboard.
            ctk.CTkButton(actions, text="📋", width=30, height=28,
                          fg_color=C.INPUT_COLOR, hover_color=C.BORDER_COLOR,
                          font=fonts.F(11),
                          command=lambda a=alert: self._copy_alert(a)).pack(side="left", padx=2)

    # WHAT: copies a readable summary of one alert (severity, title, database, category, time(s), message)
    #       to the clipboard.
    # INPUTS: alert = one dict from the list built by _fetch.
    # AFFECTS: the system clipboard only. Errors (e.g. no clipboard available) are silently ignored.
    # CALLED BY: the clipboard button on a row.
    def _copy_alert(self, alert: dict):
        # Lazy import: pyperclip is only needed when this button is used.
        import pyperclip
        # Show first/last time if it occurred more than once, otherwise just the single time.
        occ = alert.get("occurrence_count", 1)
        occ_line = (f"Occurrences: {occ} (first: {alert['time']}, last: {alert.get('last_seen', alert['time'])})\n"
                    if occ > 1 else f"Time: {alert['time']}\n")
        # Build the multi-line text that will be copied.
        text = (f"[{alert['severity']}] {alert['title']}\n"
                f"Database: {alert['db_name']}\nCategory: {alert['category']}\n"
                f"{occ_line}Message: {alert['message']}")
        try:
            pyperclip.copy(text)
        except Exception:
            pass

    # WHAT: acknowledges an alert (or un-acknowledges it) and reloads the list.
    # INPUTS: alert_id = id in the alerts table; ack = True to acknowledge, False to set back to Active.
    # WRITES: table alerts for that row: status ("Acknowledged"/"Active"), acknowledged_by (username or
    #         None), acknowledged_at (UTC time or None). The write runs in a background thread
    #         (run_db_write) so the window does not freeze.
    # CALLED BY: the tick / undo button on a row.
    def _acknowledge(self, alert_id: int, ack: bool):
        # Lazy imports (inside the function) keep start-up fast and avoid circular imports.
        from app.security import get_current_user
        from app.config import run_db_write
        # Who is logged in right now (dict with "username") or None if nobody.
        user = get_current_user()
        username = user["username"] if user else None
        # Inner function holding the actual database write; run_db_write runs it in a background thread.
        def _write():
            from datetime import datetime
            from app.database import Alert
            with get_session() as session:
                # Find the one alert row by its id.
                alert = session.query(Alert).filter_by(id=alert_id).first()
                if alert:
                    alert.status = "Acknowledged" if ack else "Active"
                    alert.acknowledged_by = username if ack else None
                    alert.acknowledged_at = datetime.utcnow() if ack else None
                    # commit() saves the changes permanently.
                    session.commit()
        run_db_write(_write)
        # Reload after 300 ms, giving the background write a moment to finish first.
        self.after(300, self._load)

    # WHAT: opens the RCA progress pop-up, which runs the AI Root Cause Analysis for this alert.
    # INPUTS: alert = one dict from _fetch.
    # CALLED BY: the "RCA" button on a row.
    def _run_rca(self, alert: dict):
        RCAProgressDialog(self, alert)

    # WHAT: switches the main window to the "RCA Reports" screen and tells it which report to open.
    # INPUTS: report_id = id in the rca_reports table.
    # WRITES: the app_config setting "view_rca_report_id" (the RCA Reports screen reads it on open).
    # CALLED BY: the report (document) button on a row, shown only when the alert has an rca_report_id.
    def _view_rca(self, report_id: int):
        # winfo_toplevel() = the main application window that contains this panel.
        parent = self.winfo_toplevel()
        # Only continue if that window has a navigate_to method (AppWindow in ui/app_window.py does).
        if hasattr(parent, 'navigate_to'):
            from app.config import config as cfg
            cfg.set_in_db("view_rca_report_id", str(report_id))
            parent.navigate_to("RCA Reports")

    # ── Selection ─────────────────────────────────────────────────
    # Helpers for the row checkboxes and the "Clear Selected (n)" button.

    # WHAT: adds/removes one alert id from the selected set when its checkbox is ticked/unticked.
    # INPUTS: alert_id = the row's alert id; var = that row's BooleanVar (True when ticked).
    # CALLED BY: each row's checkbox.
    def _toggle_row(self, alert_id: int, var):
        if var.get():
            self._selected_ids.add(alert_id)
        else:
            self._selected_ids.discard(alert_id)
        self._update_clear_selected_btn()

    # WHAT: selects (or deselects) ALL alerts currently shown, then redraws so the checkboxes match.
    # CALLED BY: the checkbox in the header row.
    def _toggle_select_all(self):
        if self.select_all_var.get():
            self._selected_ids = {a["id"] for a in self._current_data}
        else:
            self._selected_ids = set()
        self._update_clear_selected_btn()
        # Re-draw the rows (with freshly counted severities) so each checkbox shows the new state.
        self._render(self._current_data,
                     sum(1 for d in self._current_data if d["severity"] == "Critical"),
                     sum(1 for d in self._current_data if d["severity"] == "High"),
                     sum(1 for d in self._current_data if d["severity"] == "Warning"))

    # WHAT: updates the toolbar button text to "Clear Selected (n)" and enables it only if n > 0.
    # CALLED BY: _render, _toggle_row, _toggle_select_all.
    def _update_clear_selected_btn(self):
        n = len(self._selected_ids)
        self.clear_selected_btn.configure(
            text=f"🗑️ Clear Selected ({n})",
            state="normal" if n > 0 else "disabled")

    # ── Clear (manual, "once the issue is fixed") ──────────────────
    # "Clearing" only sets an alert's status to "Cleared" (the row is kept in the table, not deleted).
    # Each _confirm_* method shows a ConfirmDialog first; on OK it calls _clear_alerts.

    # WHAT: asks "Clear this alert?" for a single alert.
    # INPUTS: alert_id, title (title shown in the message, cut to 70 chars).
    # CALLED BY: the bin button on a row.
    def _confirm_clear_one(self, alert_id: int, title: str):
        ConfirmDialog(self, f"Clear this alert?\n\n\"{title[:70]}\"",
                     on_confirm=lambda: self._clear_alerts([alert_id]))

    # WHAT: asks to clear all ticked alerts. Does nothing if none are ticked.
    # CALLED BY: the "Clear Selected (n)" toolbar button.
    def _confirm_clear_selected(self):
        ids = list(self._selected_ids)
        if not ids:
            return
        ConfirmDialog(self, f"Clear {len(ids)} selected alert(s)?",
                     on_confirm=lambda: self._clear_alerts(ids))

    # WHAT: asks to clear every not-yet-cleared alert in the current view (only what the filters show).
    # CALLED BY: the "Clear All (Visible)" toolbar button.
    def _confirm_clear_all(self):
        # Ids of shown alerts that are not already Cleared.
        ids = [a["id"] for a in self._current_data if a["status"] != "Cleared"]
        if not ids:
            # Nothing to clear: show an info-only pop-up (OK button, no action).
            ConfirmDialog(self, "No open alerts to clear in the current view.",
                         on_confirm=None, ok_only=True)
            return
        ConfirmDialog(
            self,
            f"Clear all {len(ids)} alert(s) currently visible with these filters?\n\n"
            "This clears what you see on screen right now, not the whole "
            "history — adjust the filters first if you meant something narrower.",
            on_confirm=lambda: self._clear_alerts(ids))

    # WHAT: marks the given alerts as Cleared and reloads the list.
    # INPUTS: alert_ids = list of ids in the alerts table.
    # WRITES: table alerts for each id (skipping ones already Cleared): status="Cleared",
    #         resolved_at=now (UTC), cleared_by=the logged-in username (or "Unknown user").
    #         The write runs in a background thread (run_db_write).
    # CALLED BY: ConfirmDialog's OK ("Clear") button via the on_confirm callbacks above.
    def _clear_alerts(self, alert_ids: list):
        from app.security import get_current_user
        from app.config import run_db_write
        user = get_current_user()
        username = user["username"] if user else "Unknown user"

        # Inner function holding the database write; run_db_write runs it in a background thread.
        def _write():
            from datetime import datetime
            from app.database import Alert
            with get_session() as session:
                for aid in alert_ids:
                    alert = session.query(Alert).filter_by(id=aid).first()
                    if alert and alert.status != "Cleared":
                        alert.status = "Cleared"
                        alert.resolved_at = datetime.utcnow()
                        alert.cleared_by = username
                # One commit saves all the changes together.
                session.commit()

        run_db_write(_write)
        # Remove the cleared ids from the selection, then reload after 300 ms (lets the write finish).
        self._selected_ids -= set(alert_ids)
        self.after(300, self._load)


# WHAT: pop-up window that runs the AI Root Cause Analysis for ONE alert and shows a live text log.
# Main methods: _build (layout), _log (append a line), _start (background thread that runs the RCA).
# CALLED BY: AlertPanel._run_rca (the "RCA" button).
# AFFECTS: the RCA orchestrator (app/ai.py) creates a new report in the rca_reports table and links it to
#          the alert; this window only displays progress.
class RCAProgressDialog(ctk.CTkToplevel):
    # INPUTS: parent = the AlertPanel; alert = the alert dict (needs db_name, title, db_id, id, category,
    #         message, severity).
    def __init__(self, parent, alert: dict):
        super().__init__(parent)
        self.alert = alert
        self.title("Running RCA Analysis...")
        self.geometry("500x380")
        self.configure(fg_color=config.CARD_COLOR)
        # grab_set() makes the pop-up "modal": the main window ignores clicks until it is closed.
        self.grab_set()
        self._build()
        # Start the analysis immediately when the window opens.
        self._start()

    # WHAT: builds the pop-up layout: heading, alert description, divider, log text box, Close button.
    # CALLED BY: __init__.
    def _build(self):
        C = config
        ctk.CTkLabel(self, text="🔍 AI Root Cause Analysis",
                     font=fonts.F(15, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(pady=(16, 4))
        # "database name — alert title" (title cut to 50 chars).
        ctk.CTkLabel(self, text=f"{self.alert['db_name']} — {self.alert['title'][:50]}",
                     font=fonts.F(11),
                     text_color=C.TEXT_SECONDARY, wraplength=440).pack()

        # Thin 1-pixel divider line.
        ctk.CTkFrame(self, height=1, fg_color=C.BORDER_COLOR).pack(fill="x", pady=12)

        # Read-only log box (monospaced font); _log temporarily unlocks it to add lines.
        self.log = ctk.CTkTextbox(self, height=220, font=fonts.F(10, family="Courier"),
                                   fg_color=C.BG_COLOR, text_color=C.TEXT_PRIMARY)
        self.log.pack(fill="x", padx=16)
        self.log.configure(state="disabled")

        # Close button: disabled while the analysis runs; _start enables it when finished or failed.
        # NOTE (observed, not changed): after success its text becomes "Close & View Report", but it still
        #   only closes the window (command=self.destroy); the report id is stored in self._report_id
        #   and nothing reads it, so it does not actually open the report.
        self.btn = ctk.CTkButton(self, text="Close", state="disabled",
                                  fg_color=C.PRIMARY_RED, hover_color=C.PRIMARY_RED_HOVER,
                                  command=self.destroy)
        self.btn.pack(pady=12)

    # WHAT: appends one line of text to the log box and scrolls to the bottom.
    # INPUTS: msg = the text to add.
    # CALLED BY: _start (always through self.after so it runs on the UI thread).
    def _log(self, msg: str):
        # The box is normally read-only: unlock, insert, scroll to the end, lock again.
        self.log.configure(state="normal")
        self.log.insert("end", f"{msg}\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    # WHAT: starts the RCA in a BACKGROUND thread and reports progress into the log box.
    # AFFECTS: orch.run(...) does the real work: calls the AI provider, may run queries on the monitored
    #          database, and saves a report row in rca_reports linked to this alert.
    # CALLED BY: __init__.
    def _start(self):
        # Inner function that runs in the background thread.
        def _run():
            try:
                # Lazy import: the AI module is heavy, so load it only when RCA is actually requested.
                from app.ai import get_rca_orchestrator
                orch = get_rca_orchestrator()
                # run(...) blocks until the analysis is finished and returns the new report's id.
                # progress_callback is called with text messages while it works; each one is passed to
                # self._log through self.after(0, ...) so the text box is updated on the UI thread.
                report_id = orch.run(
                    db_connection_id=self.alert["db_id"],
                    alert_id=self.alert["id"],
                    alert_type=self.alert["category"],
                    alert_data={
                        "title": self.alert["title"],
                        "message": self.alert["message"],
                        "severity": self.alert["severity"],
                    },
                    progress_callback=lambda msg: self.after(0, lambda m=msg: self._log(m))
                )
                # Success: log the report id, enable the button, and remember the id on the window.
                self.after(0, lambda: self._log(f"\n✅ RCA Complete! Report ID: {report_id}"))
                self.after(0, lambda: self.btn.configure(state="normal", text="Close & View Report"))
                self.after(0, lambda rid=report_id: setattr(self, '_report_id', rid))
            except Exception as e:
                # Failure: show the error in the log and let the user close the window.
                self.after(0, lambda: self._log(f"\n❌ RCA Failed: {e}"))
                self.after(0, lambda: self.btn.configure(state="normal"))

        threading.Thread(target=_run, daemon=True).start()


class ConfirmDialog(ctk.CTkToplevel):
    # WHAT (summary): a small modal "Are you sure?" pop-up with Cancel / Clear buttons (or a single OK
    #   button when ok_only=True). It runs the on_confirm function only if the user clicks "Clear".
    # CALLED BY: AlertPanel._confirm_clear_one / _confirm_clear_selected / _confirm_clear_all.
    """Small confirmation popup used by the Clear (single/selected/all)
    actions -- clearing is easy to undo mentally (it's just a status flag)
    but there's no "undo" button in the UI, so a quick confirm avoids
    fat-fingered mass-clears."""
    # INPUTS: parent = the AlertPanel; message = text shown; on_confirm = function (no arguments) to call
    #   when the user confirms (None allowed); ok_only = True shows just an "OK" button (info message).
    def __init__(self, parent, message: str, on_confirm=None, ok_only: bool = False):
        super().__init__(parent)
        self.on_confirm = on_confirm
        self.title("Confirm")
        self.geometry("420x180")
        self.configure(fg_color=config.CARD_COLOR)
        # Modal: blocks the main window until closed; resizable(False, False) fixes the window size.
        self.grab_set()
        self.resizable(False, False)

        # The message text (wraps at 380 px, left aligned).
        ctk.CTkLabel(self, text=message, font=fonts.F(11),
                     text_color=config.TEXT_PRIMARY, wraplength=380,
                     justify="left").pack(expand=True, padx=20, pady=(20, 10))

        # Row that holds the button(s).
        btn_row = ctk.CTkFrame(self, fg_color="transparent")
        btn_row.pack(pady=(0, 16))

        if ok_only:
            # Info-only mode: one OK button that just closes the window.
            ctk.CTkButton(btn_row, text="OK", width=100,
                          fg_color=config.PRIMARY_RED, hover_color=config.PRIMARY_RED_HOVER,
                          command=self.destroy).pack()
        else:
            # Cancel closes without doing anything; Clear calls self._confirm.
            ctk.CTkButton(btn_row, text="Cancel", width=100,
                          fg_color=config.INPUT_COLOR, hover_color=config.BORDER_COLOR,
                          command=self.destroy).pack(side="left", padx=6)
            ctk.CTkButton(btn_row, text="🗑️ Clear", width=100,
                          fg_color=config.CRITICAL_RED, hover_color="#AA0000",
                          command=self._confirm).pack(side="left", padx=6)

    # WHAT: runs the on_confirm callback (if one was given), then closes the pop-up.
    # CALLED BY: the "Clear" button.
    def _confirm(self):
        if self.on_confirm:
            self.on_confirm()
        self.destroy()
