"""
ui/audit_log_panel.py  --  the "Audit Log" screen.

PURPOSE:
    Shows the audit trail: a list of who did what and when (logins, alerts, databases added or deleted,
    blocked queries, RCA runs ...). The user can filter by action and category, search by user or
    details text, look at one entry in detail, and permanently delete entries (one, the ticked ones,
    or everything currently visible). Every delete is itself recorded in the log first.

WHERE IT FITS:
    UI layer. One of the sidebar screens ("Audit Log", needs the "view_audit_log" permission).
    The main window creates it through the PANEL_MAP table in ui/app_window.py.

IMPORTS (our files):
    app.fonts    - F() gives scaled font sizes so text follows the user's font-size setting.
    app.config   - `config` (colors); run_db_write (lazy import; runs the delete on the database-writer thread).
    app.database - get_session() opens a database session; AuditEvent is the table model (lazy import).
    app.security - (lazy) get_current_user() = who is logged in; log_action() = write an audit entry.

IMPORTS (packages):
    threading           - loads the entries in a background thread so the window does not freeze.
    customtkinter (ctk) - the GUI toolkit (frames, labels, buttons, option menus, pop-up windows).

USED BY:
    ui/app_window.py (PANEL_MAP entry "Audit Log" -> "ui.audit_log_panel:AuditLogPanel").
    (ConfirmDialog below is private to this file; ui/alert_panel.py has its own separate ConfirmDialog.)

TOUCHES:
    READS table audit_events (model AuditEvent): newest 500 rows matching the filters, plus a total count.
    WRITES table audit_events: DELETES the chosen rows; log_action() also ADDS one "AUDIT_LOG_CLEARED" row.
    No files, network or environment variables.

IF YOU WANT TO CHANGE ...:
    - the action / category drop-down choices: edit ACTION_FILTERS / CATEGORY_FILTERS below.
    - how many entries are loaded: change `.limit(500)` in AuditLogPanel._fetch (and the text in _render).
    - the columns: edit the `headers` list in _build AND the matching labels in _render (keep the widths equal).
    - what the category/severity of an action is: see infer_category / infer_severity in app/database.py.
"""
# Standard library: background thread used to read the database without freezing the screen.
import threading
# The GUI toolkit; every widget below (ctk.CTkFrame, CTkLabel, CTkButton...) comes from here.
import customtkinter as ctk
# Font helper: fonts.F(size, weight) returns a font scaled to the user's size setting.
from app import fonts
# config = colors/settings object (BG_COLOR, CARD_COLOR, ...).
from app.config import config
# get_session() opens a short-lived database session (used with `with`).
from app.database import get_session


# ============================================================================
# SECTION: formerly ui/panels/audit_log_panel.py
# ============================================================================
# This section holds the whole Audit Log screen: the filter lists, AuditLogPanel and ConfirmDialog.

# ACTION_FILTERS: choices of the "Action" drop-down. "All" = no filter; the others must equal the
#   `action` text stored in audit_events exactly. Read by AuditLogPanel._build (drop-down) and _fetch (filter).
# NOTE (observed, not changed): "PROJECT_CREATED" is listed although the Projects feature was removed;
#   it simply never matches anything now. Other action names that exist in the table are not listed here.
ACTION_FILTERS = ["All", "LOGIN_SUCCESS", "LOGIN_FAILED", "ALERT_CREATED",
                   "ALERT_AUTO_CLEARED", "QUERY_BLOCKED", "RCA_STARTED",
                   "RCA_COMPLETED", "PROJECT_CREATED", "DATABASE_CREATED",
                   "DATABASE_DELETED", "AUDIT_LOG_CLEARED"]
# CATEGORY_FILTERS: choices of the "Category" drop-down; must equal the `category` text stored in
#   audit_events (filled by infer_category in app/database.py). Read by _build and _fetch.
CATEGORY_FILTERS = ["All", "Authentication", "Project", "Database", "Agent",
                     "Alert", "Query Safety", "AI / RCA", "User Management",
                     "Settings", "Audit", "Scheduling", "Health Checks",
                     "Reports", "System"]


class AuditLogPanel(ctk.CTkFrame):
    # WHAT: the Audit Log screen (a frame the main window places in its content area).
    # MAIN METHODS: _build (toolbar, filters, column headers), _load/_fetch (read audit_events in the
    #   background), _render (draw the rows), _view_entry (detail pop-up), _toggle_* / _update_clear_selected_btn
    #   (tick boxes), _confirm_clear_* / _clear_entries (delete entries).
    def __init__(self, parent):
        # WHAT: creates the frame, sets up the selection state, draws the layout and starts loading data.
        # INPUTS: parent - the main window's content area. CALLED BY: the panel router in ui/app_window.py.
        super().__init__(parent, fg_color=config.BG_COLOR, corner_radius=0)
        # _selected_ids: ids (audit_events.id) of the rows whose tick box is checked.
        self._selected_ids = set()
        # _current_data: the list of row dictionaries currently shown (used by "select all" / "clear all visible").
        self._current_data = []
        self._build()
        self._load()

    def _build(self):
        # WHAT: draws everything except the rows: toolbar (title + buttons), filter bar, statistics line,
        #       column headers and the empty scrollable area where _render puts the rows.
        # AFFECTS: only widgets on screen; no database access here.
        # CALLED BY: __init__.
        C = config
        # Toolbar
        # Top bar: a fixed-height frame across the full width. pack_propagate(False) keeps the height at 50.
        tb = ctk.CTkFrame(self, fg_color=C.CARD_COLOR, height=50, corner_radius=0)
        tb.pack(fill="x")
        tb.pack_propagate(False)
        ctk.CTkLabel(tb, text="Audit Log",
                     font=fonts.F(15, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(side="left", padx=16)
        # Buttons are packed from the right edge, so the first one packed ends up furthest right.
        # "Refresh" -> reload the rows.
        ctk.CTkButton(tb, text="🔄 Refresh", width=90, height=32,
                      fg_color=C.INPUT_COLOR, hover_color=C.BORDER_COLOR,
                      font=fonts.F(11),
                      command=self._load).pack(side="right", padx=12)
        # "Clear All (Visible)" -> ask for confirmation, then delete every row currently on screen.
        ctk.CTkButton(tb, text="🗑️ Clear All (Visible)", width=170, height=32,
                      fg_color=C.INPUT_COLOR, hover_color=C.CRITICAL_RED,
                      font=fonts.F(10),
                      command=self._confirm_clear_all).pack(side="right", padx=4)
        # "Clear Selected (n)" -> kept on self because its text and enabled state change with the ticks.
        # Starts disabled (nothing ticked yet).
        self.clear_selected_btn = ctk.CTkButton(
            tb, text="🗑️ Clear Selected (0)", width=150, height=32,
            fg_color=C.INPUT_COLOR, hover_color=C.CRITICAL_RED,
            font=fonts.F(10), state="disabled",
            command=self._confirm_clear_selected)
        self.clear_selected_btn.pack(side="right", padx=4)

        # Filters
        # Second bar holding the two drop-downs and the search box.
        flt = ctk.CTkFrame(self, fg_color=C.INPUT_COLOR, height=50, corner_radius=0)
        flt.pack(fill="x")
        flt.pack_propagate(False)

        # Action drop-down. StringVar = a text value tied to the widget; .get() returns the selection.
        # command=lambda _: self._load() reloads the list whenever a choice is made (the lambda ignores
        # the selected value it is given, because _load reads the StringVars itself).
        self.action_var = ctk.StringVar(value="All")
        ctk.CTkLabel(flt, text="Action:", font=fonts.F(11),
                     text_color=C.TEXT_SECONDARY).pack(side="left", padx=(12, 2), pady=10)
        ctk.CTkOptionMenu(flt, variable=self.action_var, values=ACTION_FILTERS,
                          width=170, height=30, fg_color=C.CARD_COLOR,
                          button_color=C.BORDER_COLOR,
                          command=lambda _: self._load()).pack(side="left", padx=4)

        # Category drop-down (same idea as the Action one).
        self.category_var = ctk.StringVar(value="All")
        ctk.CTkLabel(flt, text="Category:", font=fonts.F(11),
                     text_color=C.TEXT_SECONDARY).pack(side="left", padx=(12, 2), pady=10)
        ctk.CTkOptionMenu(flt, variable=self.category_var, values=CATEGORY_FILTERS,
                          width=150, height=30, fg_color=C.CARD_COLOR,
                          button_color=C.BORDER_COLOR,
                          command=lambda _: self._load()).pack(side="left", padx=4)

        # Search box. trace_add("write", ...) runs the function every time the text changes (each keystroke).
        # We call _debounced_load so the database is only queried after the user pauses typing.
        # _search_after_id remembers the pending timer so it can be cancelled.
        self.search_var = ctk.StringVar()
        self._search_after_id = None
        self.search_var.trace_add("write", lambda *_: self._debounced_load())
        ctk.CTkEntry(flt, textvariable=self.search_var,
                     placeholder_text="Search user or details...", height=30, width=220,
                     fg_color=C.CARD_COLOR, border_color=C.BORDER_COLOR,
                     text_color=C.TEXT_PRIMARY).pack(side="right", padx=12)

        # Stat strip
        # One line of text ("Showing X of Y total audit entries ...") filled in by _render.
        self.stat_label = ctk.CTkLabel(self, text="", font=fonts.F(11),
                                        text_color=C.TEXT_SECONDARY,
                                        fg_color=C.CARD_COLOR, height=36, anchor="w")
        self.stat_label.pack(fill="x", padx=16, pady=0)

        # Headers
        # Column title bar. It starts with a "select all" tick box.
        headers = ctk.CTkFrame(self, fg_color=C.INPUT_COLOR, height=36, corner_radius=0)
        headers.pack(fill="x")
        headers.pack_propagate(False)
        self.select_all_var = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(headers, text="", variable=self.select_all_var, width=20,
                         command=self._toggle_select_all,
                         fg_color=C.PRIMARY_RED, hover_color=C.PRIMARY_RED_HOVER).pack(
            side="left", padx=(10, 0))
        # One title label per column: (title, width in pixels). These widths must match the row labels in _render.
        for col, w in [("Time", 120), ("User", 110), ("Category", 110),
                        ("Action", 150), ("Sev", 60), ("Details", 300), ("Actions", 90)]:
            ctk.CTkLabel(headers, text=col, font=fonts.F(10, "bold"),
                         text_color=C.TEXT_SECONDARY, width=w, anchor="w").pack(
                side="left", padx=6)

        # The scrollable area that will contain one row per audit entry (filled by _render).
        self.scroll = ctk.CTkScrollableFrame(self, fg_color="transparent")
        self.scroll.pack(fill="both", expand=True, padx=0, pady=0)

    def _debounced_load(self):
        # WHAT: "wait until the user stops typing, then reload". Each keystroke cancels the previous
        #       waiting timer and starts a new 350 ms one; only the last timer actually fires.
        # CALLED BY: the search box's text-change hook set in _build.
        # AFFECTS: schedules self._load; no direct database access.
        if self._search_after_id is not None:
            try:
                # Cancel the earlier timer (it may have already fired, hence the try/except).
                self.after_cancel(self._search_after_id)
            except Exception:
                pass
        # self.after(ms, fn) = run fn on the UI thread after that many milliseconds.
        self._search_after_id = self.after(350, self._load)

    def _load(self):
        # WHAT: starts reading the audit entries in a BACKGROUND thread (so the window stays responsive).
        # CALLED BY: __init__, Refresh button, drop-down changes, _debounced_load, and after a delete.
        # daemon=True: the thread will not keep the program alive when the app is closed.
        threading.Thread(target=self._fetch, daemon=True).start()

    def _fetch(self):
        # WHAT: runs in a BACKGROUND thread. Reads the newest audit rows that match the filters and
        #       turns them into plain dictionaries.
        # READS: table audit_events (model AuditEvent), at most 500 rows, newest first, plus the total row count.
        # AFFECTS: nothing is written. When done it schedules self._render(data, total) on the UI thread.
        # NOTE: the text search is done in Python AFTER loading, so it only searches within those 500 rows.
        # CALLED BY: _load.
        try:
            # Lazy import (inside the function) keeps screen start-up fast and avoids circular imports.
            from app.database import AuditEvent

            # Read the current filter choices. .lower() makes the search case-insensitive.
            action = self.action_var.get()
            category = self.category_var.get()
            search = self.search_var.get().lower()

            # Open a short-lived database session; it closes automatically when the `with` block ends.
            with get_session() as session:
                # Start a query on the audit_events table.
                q = session.query(AuditEvent)
                # filter_by(column=value) adds "WHERE column = value"; skipped when "All" is chosen.
                if action != "All":
                    q = q.filter_by(action=action)
                if category != "All":
                    q = q.filter_by(category=category)
                # Newest first, only 500 rows, run the query now (.all()).
                entries = q.order_by(AuditEvent.created_at.desc()).limit(500).all()

                data = []
                for e in entries:
                    # Text search: skip the row unless the search text appears in the username, details
                    # or action (the `or ""` guards against empty/None values). An empty search matches all.
                    if search and search not in (e.username or "").lower() \
                            and search not in (e.details or "").lower() \
                            and search not in (e.action or "").lower():
                        continue
                    # Copy the needed columns into a plain dict, because the database objects cannot
                    # be used after the session is closed.
                    data.append({
                        "id": e.id, "username": e.username, "action": e.action,
                        "category": e.category, "severity": e.severity,
                        "details": e.details or "",
                        "time": e.created_at.strftime("%Y-%m-%d %H:%M:%S") if e.created_at else "",
                        "ip": e.ip_address or "",
                    })

                # Count ALL rows in the table (ignoring filters) for the "of N total" text.
                total = session.query(AuditEvent).count()

            # Hand the result to the UI thread (widgets may only be changed there). The lambda runs _render.
            self.after(0, lambda: self._render(data, total))
        except Exception:
            # NOTE (observed, not changed): errors are silently ignored, so a failed load leaves the old list.
            pass

    def _render(self, data, total):
        # WHAT: clears the list and draws one row per entry, with a tick box, the columns and
        #       "view" / "delete" buttons.
        # INPUTS: data - list of row dicts from _fetch; total - number of all rows in audit_events.
        # AFFECTS: only widgets on screen; also drops selected ids that are no longer visible.
        # CALLED BY: _fetch (on the UI thread) and _toggle_select_all.
        C = config
        # Update the "Showing X of Y" line.
        self.stat_label.configure(
            text=f"Showing {len(data)} of {total} total audit entries  "
                 f"(most recent 500 loaded; narrow the filters to search further back)")

        # Remember what is shown; keep only selections that are still visible
        # (`&=` keeps the ids found in both sets), then refresh the Clear Selected button.
        self._current_data = data
        visible_ids = {d["id"] for d in data}
        self._selected_ids &= visible_ids
        self._update_clear_selected_btn()

        # Remove the old rows before drawing the new ones.
        for w in self.scroll.winfo_children():
            w.destroy()

        # Nothing matched -> show a message and stop.
        if not data:
            ctk.CTkLabel(self.scroll, text="No audit entries match the current filters.",
                         font=fonts.F(12), text_color=C.TEXT_SECONDARY).pack(pady=40)
            return

        # Colour of the severity text for each severity word stored in the table.
        severity_colors = {
            "Critical": C.CRITICAL_RED, "Warning": C.WARNING_ORANGE, "Info": C.INFO_BLUE,
        }

        # One row (a fixed-height card) per audit entry.
        for entry in data:
            row = ctk.CTkFrame(self.scroll, fg_color=C.CARD_COLOR, corner_radius=6, height=42)
            row.pack(fill="x", pady=2, padx=4)
            row.pack_propagate(False)

            # Tick box, pre-ticked if this id is in the selection. `i=...` and `v=...` in the lambda
            # freeze this row's values (otherwise every box would act on the LAST row of the loop).
            cb_var = ctk.BooleanVar(value=entry["id"] in self._selected_ids)
            ctk.CTkCheckBox(row, text="", variable=cb_var, width=20,
                             fg_color=C.PRIMARY_RED, hover_color=C.PRIMARY_RED_HOVER,
                             command=lambda i=entry["id"], v=cb_var: self._toggle_row(i, v)).pack(
                side="left", padx=(10, 0))

            # The data columns, left to right: time, user, category, action, severity, details.
            # Long texts are cut with [:N] so they fit the fixed column width.
            ctk.CTkLabel(row, text=entry["time"], font=fonts.F(9),
                         text_color=C.TEXT_SECONDARY, width=120, anchor="w").pack(side="left", padx=6)
            ctk.CTkLabel(row, text=entry["username"][:16], font=fonts.F(10, "bold"),
                         text_color=C.TEXT_PRIMARY, width=110, anchor="w").pack(side="left")
            ctk.CTkLabel(row, text=entry["category"][:16], font=fonts.F(9),
                         text_color=C.TEXT_SECONDARY, width=110, anchor="w").pack(side="left")
            ctk.CTkLabel(row, text=entry["action"][:20], font=fonts.F(9),
                         text_color=C.INFO_BLUE, width=150, anchor="w").pack(side="left")
            # Severity with a coloured dot; unknown severity words fall back to the grey text colour.
            sev = entry.get("severity", "Info")
            ctk.CTkLabel(row, text=f"● {sev}", font=fonts.F(9, "bold"),
                         text_color=severity_colors.get(sev, C.TEXT_SECONDARY),
                         width=60, anchor="w").pack(side="left")
            ctk.CTkLabel(row, text=entry["details"][:45], font=fonts.F(9),
                         text_color=C.TEXT_SECONDARY, width=300, anchor="w").pack(side="left")

            # Small frame on the right of the row holding the two action buttons.
            actions = ctk.CTkFrame(row, fg_color="transparent")
            actions.pack(side="right", padx=6)
            # Eye button -> open the detail pop-up for this entry (`e=entry` freezes this row's dict).
            ctk.CTkButton(actions, text="👁", width=30, height=26,
                          fg_color=C.INPUT_COLOR, hover_color=C.BORDER_COLOR,
                          font=fonts.F(11),
                          command=lambda e=entry: self._view_entry(e)).pack(side="left", padx=2)
            # Bin button -> confirm, then delete only this entry.
            ctk.CTkButton(actions, text="🗑️", width=30, height=26,
                          fg_color=C.INPUT_COLOR, hover_color=C.CRITICAL_RED,
                          font=fonts.F(11),
                          command=lambda i=entry["id"]: self._confirm_clear_one(i)).pack(
                side="left", padx=2)

    def _view_entry(self, entry: dict):
        # WHAT: opens a small pop-up window listing all the details of one audit entry (read only).
        # INPUTS: entry - one row dict as built in _fetch.
        # AFFECTS: only a new window; nothing is read from or written to the database.
        # CALLED BY: the eye button on a row (see _render).
        # CTkToplevel = a separate pop-up window. grab_set() makes it modal (the main window is
        # blocked until it is closed).
        win = ctk.CTkToplevel(self)
        win.title("Audit Entry")
        win.geometry("480x320")
        win.configure(fg_color=config.CARD_COLOR)
        win.grab_set()
        C = config
        # One "Label: value" line for each simple field.
        for label, val in [("Time", entry["time"]), ("User", entry["username"]),
                            ("Category", entry.get("category", "")),
                            ("Severity", entry.get("severity", "")),
                            ("Action", entry["action"]), ("IP Address", entry["ip"])]:
            row = ctk.CTkFrame(win, fg_color="transparent")
            row.pack(fill="x", padx=16, pady=(10, 0))
            ctk.CTkLabel(row, text=f"{label}:", font=fonts.F(10, "bold"),
                         text_color=C.TEXT_SECONDARY, width=90, anchor="w").pack(side="left")
            ctk.CTkLabel(row, text=val, font=fonts.F(10),
                         text_color=C.TEXT_PRIMARY, anchor="w").pack(side="left")

        # The (possibly long) details text goes in a text box with a monospace font.
        ctk.CTkLabel(win, text="Details:", font=fonts.F(10, "bold"),
                     text_color=C.TEXT_SECONDARY, anchor="w").pack(
            fill="x", padx=16, pady=(10, 2))
        box = ctk.CTkTextbox(win, font=fonts.F(9, family="Courier"),
                             fg_color=config.BG_COLOR, text_color=C.TEXT_PRIMARY)
        box.pack(fill="both", expand=True, padx=16, pady=(0, 10))
        # "1.0" = line 1, character 0 (the very start). Insert the text, then lock the box so it cannot be edited.
        box.insert("1.0", entry["details"] or "(no details)")
        box.configure(state="disabled")

        # Close button -> destroys (closes) this pop-up.
        ctk.CTkButton(win, text="Close", command=win.destroy).pack(pady=(0, 12))

    # ── Selection ─────────────────────────────────────────────────
    # Methods that manage the tick boxes and the "Clear Selected (n)" button.

    def _toggle_row(self, entry_id: int, var):
        # WHAT: adds/removes one entry id to/from the selection when its tick box is clicked.
        # INPUTS: entry_id - audit_events.id of the row; var - that row's BooleanVar (True = ticked).
        # CALLED BY: a row's tick box (see _render).
        if var.get():
            self._selected_ids.add(entry_id)
        else:
            self._selected_ids.discard(entry_id)
        self._update_clear_selected_btn()

    def _toggle_select_all(self):
        # WHAT: ticks or unticks every currently visible row.
        # AFFECTS: _selected_ids; redraws the rows so their tick boxes match.
        # NOTE (observed, not changed): the redraw passes len(self._current_data) as the "total", so the
        #   "of N total" number in the statistics line briefly shows the visible count instead of the table total.
        # CALLED BY: the tick box in the column header.
        if self.select_all_var.get():
            self._selected_ids = {d["id"] for d in self._current_data}
        else:
            self._selected_ids = set()
        self._update_clear_selected_btn()
        self._render(self._current_data, len(self._current_data))

    def _update_clear_selected_btn(self):
        # WHAT: updates the toolbar button text to "Clear Selected (n)" and enables it only if n > 0.
        # CALLED BY: _render, _toggle_row, _toggle_select_all.
        n = len(self._selected_ids)
        self.clear_selected_btn.configure(
            text=f"🗑️ Clear Selected ({n})",
            state="normal" if n > 0 else "disabled")

    # ── Clear (destructive — logged before it happens) ──────────────
    # Three _confirm_* methods show a ConfirmDialog; if the user presses Delete the dialog calls
    # _clear_entries with the list of ids to remove.

    def _confirm_clear_one(self, entry_id: int):
        # WHAT: asks "delete this entry?"; on Delete calls _clear_entries([entry_id]).
        # CALLED BY: the bin button on a row.
        ConfirmDialog(self, "Permanently delete this audit entry?\n\n"
                     "This cannot be undone.",
                     on_confirm=lambda: self._clear_entries([entry_id]))

    def _confirm_clear_selected(self):
        # WHAT: asks to delete all ticked entries; on Delete calls _clear_entries(ids).
        # CALLED BY: the "Clear Selected (n)" toolbar button.
        ids = list(self._selected_ids)
        # Nothing ticked -> do nothing (the button is normally disabled in that case anyway).
        if not ids:
            return
        # The f-string picks "entry" or "entries" depending on the count.
        ConfirmDialog(self, f"Permanently delete {len(ids)} selected audit entr"
                     f"{'y' if len(ids) == 1 else 'ies'}?\n\nThis cannot be undone.",
                     on_confirm=lambda: self._clear_entries(ids))

    def _confirm_clear_all(self):
        # WHAT: asks to delete every entry currently shown (respects the filters; at most the 500 loaded).
        # CALLED BY: the "Clear All (Visible)" toolbar button.
        ids = [d["id"] for d in self._current_data]
        # Nothing visible -> just show an information dialog with an OK button.
        if not ids:
            ConfirmDialog(self, "No entries to clear in the current view.",
                         on_confirm=None, ok_only=True)
            return
        ConfirmDialog(
            self,
            f"Permanently delete all {len(ids)} audit entries currently visible "
            "with these filters?\n\nThis clears what you see on screen right now "
            "(not the entire history if you have filters/search active) and "
            "cannot be undone.",
            on_confirm=lambda: self._clear_entries(ids))

    def _clear_entries(self, entry_ids: list):
        # WHAT: the real delete. First records an "AUDIT_LOG_CLEARED" entry (who + how many), then
        #       deletes the chosen rows, then reloads the list.
        # INPUTS: entry_ids - list of audit_events.id values to delete.
        # WRITES: table audit_events: one INSERT (the "cleared" entry) and a DELETE of the given ids.
        #         The delete runs on the database-writer thread via run_db_write.
        # CALLED BY: the on_confirm callbacks of the three _confirm_* methods (after the user presses Delete).
        # Lazy imports (inside the function) avoid circular imports and speed up screen start-up.
        from app.security import get_current_user
        from app.config import run_db_write
        from app.security import log_action
        # Who is logged in? get_current_user() returns a dict or None.
        user = get_current_user()
        username = user["username"] if user else "Unknown user"

        # Record the clear itself BEFORE deleting, so there's always a
        # trace that entries were cleared, by whom, and how many --
        # clearing the log can't erase the fact that it was cleared.
        log_action("AUDIT_LOG_CLEARED",
                   f"Cleared {len(entry_ids)} audit entr"
                   f"{'y' if len(entry_ids) == 1 else 'ies'}", username=username)

        def _write():
            # WHAT: the database part of the delete (runs on the writer thread, not the UI thread).
            from app.database import AuditEvent
            with get_session() as session:
                # .in_(list) = "id is one of these"; .delete() issues one DELETE statement.
                # synchronize_session=False skips updating objects held in memory (we hold none).
                session.query(AuditEvent).filter(AuditEvent.id.in_(entry_ids)).delete(
                    synchronize_session=False)
                # Save the deletion permanently.
                session.commit()

        run_db_write(_write)
        # Forget the deleted ids from the selection, then reload after 300 ms to give the
        # background delete time to finish.
        self._selected_ids -= set(entry_ids)
        self.after(300, self._load)


class ConfirmDialog(ctk.CTkToplevel):
    # WHAT: a small modal pop-up asking "are you sure?" with Cancel / Delete buttons
    #       (or a single OK button when ok_only=True, used for information messages).
    # INPUTS: parent - the window it belongs to; message - the text; on_confirm - function to call
    #         when Delete is pressed; ok_only - show only an OK button.
    # CALLED BY: the _confirm_* methods of AuditLogPanel above (this class is private to this file).
    def __init__(self, parent, message: str, on_confirm=None, ok_only: bool = False):
        super().__init__(parent)
        # Keep the callback so _confirm can call it later.
        self.on_confirm = on_confirm
        self.title("Confirm")
        self.geometry("440x190")
        self.configure(fg_color=config.CARD_COLOR)
        # grab_set() = modal: the user must answer before using the main window again.
        self.grab_set()
        # Fixed size (width and height cannot be dragged).
        self.resizable(False, False)

        # The message text, wrapped at 400 pixels.
        ctk.CTkLabel(self, text=message, font=fonts.F(11),
                     text_color=config.TEXT_PRIMARY, wraplength=400,
                     justify="left").pack(expand=True, padx=20, pady=(20, 10))

        btn_row = ctk.CTkFrame(self, fg_color="transparent")
        btn_row.pack(pady=(0, 16))

        if ok_only:
            # Information only: one OK button that just closes the window.
            ctk.CTkButton(btn_row, text="OK", width=100,
                          fg_color=config.PRIMARY_RED, hover_color=config.PRIMARY_RED_HOVER,
                          command=self.destroy).pack()
        else:
            # Cancel -> close without doing anything.
            ctk.CTkButton(btn_row, text="Cancel", width=100,
                          fg_color=config.INPUT_COLOR, hover_color=config.BORDER_COLOR,
                          command=self.destroy).pack(side="left", padx=6)
            # Delete -> run the callback (via _confirm), then close.
            ctk.CTkButton(btn_row, text="🗑️ Delete", width=100,
                          fg_color=config.CRITICAL_RED, hover_color="#AA0000",
                          command=self._confirm).pack(side="left", padx=6)

    def _confirm(self):
        # WHAT: called when Delete is pressed: runs the stored callback (if any), then closes the dialog.
        # CALLED BY: the Delete button created in __init__.
        if self.on_confirm:
            self.on_confirm()
        self.destroy()
