"""
ui/schedule_panel.py

PURPOSE:
    Builds the "Schedules" screen ("Agent Scheduling"). For every active monitored database it shows
    one row where you can set how often (in minutes) the monitoring agent polls that database, turn
    scheduling on/off, press "Save" to store the settings, or press "Run Now" to trigger an immediate check.

WHERE IT FITS:
    UI layer. Shown when you click "Schedules" in the left sidebar. It talks to the storage layer
    (SQLite tables) and to the agent manager in app/agents.py, which actually does the monitoring.

IMPORTS (our files):
    app.fonts      - F() scales font sizes to the user's font-size setting.
    app.config     - `config` (colours/settings), run_in_thread (background work + UI callback).
                     (run_db_write is imported but not used in this file.)
    app.database   - get_session() plus the DbConnection and Schedule table models (the models are
                     imported lazily inside functions).
    app.agents     - restart_agent() and stop_agent() (imported lazily inside functions) to apply
                     a schedule change or trigger an immediate run.

IMPORTS (packages):
    customtkinter (ctk) - widget library for frames, labels, buttons, entries, switches.

USED BY:
    ui/app_window.py (PANEL_MAP: "Schedules" -> "ui.schedule_panel:SchedulePanel", loaded via importlib).

TOUCHES:
    READS  table db_connections (is_active=True rows: id, name, db_type) and table schedules
           (interval_minutes, is_enabled).
    WRITES table schedules (creates or updates the row for a database) and
           db_connections.monitoring_interval_minutes (kept in sync with the schedule).
    Starts/stops monitoring agent threads (in memory) through app.agents; those agents then connect to
    the monitored databases themselves. No files, no environment variables.

IF YOU WANT TO CHANGE ...
    - Default interval for a database with no schedule yet: change the `5` in the _fetch functions
      (and the default in app/agents.py start_agent, which falls back to 5 too).
    - To add a column to the table: add it to the header list in _build and a widget in _render.
    - To add validation (e.g. minimum 1 minute): edit _save, right after the int(...) conversion.
    - What "Run Now" does is entirely restart_agent() in app/agents.py.
"""
# WHAT: widget library (frames, labels, buttons, entries, switches) used for everything on this screen.
import customtkinter as ctk
# WHAT: fonts.F(size) gives a font sized to the user's font-size setting.
from app import fonts
# WHAT: config = colours/settings; run_in_thread = run slow work in a background thread then call back on the UI thread.
# NOTE (observed, not changed): run_db_write is imported but never used in this file.
from app.config import config, run_in_thread, run_db_write
# WHAT: get_session() opens a short-lived database session (used in `with` blocks).
from app.database import get_session


# ============================================================================
# SECTION: formerly ui/panels/schedule_panel.py
# ============================================================================
# WHAT: the Schedules screen (a frame that fills the main area).
# Main methods:
#     _build()   - draws title, Refresh button, column headers and starts loading the rows.
#     _reload()  - clears the list and loads it again (Refresh button).
#     _render()  - draws one row per database (interval box, enabled switch, Run Now, Save).
#     _run_now() - restarts that database's agent so it polls immediately.
#     _save()    - validates and stores interval/enabled, then applies it to the running agent.
class SchedulePanel(ctk.CTkFrame):
    def __init__(self, parent):
        # WHAT: create the frame inside `parent` (the main panel area) using the app background colour.
        super().__init__(parent, fg_color=config.BG_COLOR, corner_radius=0)
        # Draw the screen contents.
        self._build()

    # WHAT: draws the whole screen and starts the first background load of the schedule rows.
    # CALLED BY: __init__ (once, when the screen opens).
    def _build(self):
        # Short alias so colour lookups are shorter.
        C = config
        # Top bar: title on the left, Refresh button on the right.
        top = ctk.CTkFrame(self, fg_color="transparent")
        top.pack(fill="x", padx=20, pady=(16, 0))
        ctk.CTkLabel(top, text="Agent Scheduling",
                     font=fonts.F(15, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(side="left")
        # Refresh button: clicking it calls self._reload to re-read the schedules from the database.
        ctk.CTkButton(top, text="🔄 Refresh", width=100, height=30,
                      fg_color=C.INPUT_COLOR, hover_color=C.BORDER_COLOR,
                      font=fonts.F(10),
                      command=self._reload).pack(side="right")
        # Help text explaining how Save and Run Now work.
        ctk.CTkLabel(self,
                     text="Configure monitoring intervals per database. Click Save to apply, "
                          "or ▶ Run Now to trigger an immediate poll without waiting for the interval.",
                     font=fonts.F(11),
                     text_color=C.TEXT_SECONDARY).pack(anchor="w", padx=20, pady=(4, 12))

        # Status line (empty at first). _run_now and _save write progress/success/error messages here.
        self.status_label = ctk.CTkLabel(self, text="", font=fonts.F(10),
                                          text_color=C.SUCCESS_GREEN)
        self.status_label.pack(anchor="w", padx=20)

        # Column header bar. pack_propagate(False) keeps the bar at its fixed height.
        hdr = ctk.CTkFrame(self, fg_color=C.INPUT_COLOR, height=36, corner_radius=0)
        hdr.pack(fill="x", padx=12)
        hdr.pack_propagate(False)
        # One bold label per column title; w = label width in pixels.
        for col, w in [("Database", 200), ("Type", 80), ("Interval (min)", 120),
                        ("Enabled", 70), ("Actions", 180)]:
            ctk.CTkLabel(hdr, text=col, font=fonts.F(10, "bold"),
                         text_color=C.TEXT_SECONDARY, width=w, anchor="w").pack(side="left", padx=6)

        # Scrollable area that holds the database rows. _render fills it; _reload empties it.
        self._scroll = ctk.CTkScrollableFrame(self, fg_color="transparent")
        self._scroll.pack(fill="both", expand=True, padx=12, pady=8)

        # Temporary "Loading" label shown until the data arrives.
        ctk.CTkLabel(self._scroll, text="⏳ Loading schedules...",
                     font=fonts.F(11),
                     text_color=C.TEXT_SECONDARY).pack(pady=20)

        # WHAT: runs in a BACKGROUND thread; builds one tuple per active database:
        #       (db id, name, db type, interval minutes, enabled).
        # READS: table db_connections (only is_active=True rows) and table schedules (matched by db_connection_id).
        # NOTE: if a database has no schedule row yet, it shows the defaults 5 minutes / enabled.
        # RETURNS: list of tuples (plain values, because the session closes after the `with` block).
        def _fetch():
            # Lazy imports (inside the function) keep start-up fast and avoid circular imports.
            from app.database import DbConnection
            from app.database import Schedule
            # Open a short-lived DB session; it closes automatically at the end of the `with` block.
            with get_session() as session:
                # SELECT all rows from db_connections where is_active is true (not deleted).
                dbs = session.query(DbConnection).filter_by(is_active=True).all()
                rows = []
                for db in dbs:
                    # Look up this database's schedule row (None if there is not one).
                    sched = session.query(Schedule).filter_by(db_connection_id=db.id).first()
                    rows.append((db.id, db.name, db.db_type,
                                 sched.interval_minutes if sched else 5,
                                 sched.is_enabled if sched else True))
                return rows

        # Run _fetch in a background thread, then call self._render(rows) on the UI thread.
        run_in_thread(self, _fetch, self._render)

    # WHAT: empties the list, shows "Loading" again and re-reads everything from the database.
    # CALLED BY: the Refresh button in _build.
    # AFFECTS: screen only (reads the same tables as _build's _fetch).
    # NOTE (observed, not changed): the _fetch function below is a copy of the one in _build.
    def _reload(self):
        # Destroy every widget currently inside the scroll area (winfo_children() lists its child widgets).
        for w in self._scroll.winfo_children():
            w.destroy()
        ctk.CTkLabel(self._scroll, text="⏳ Loading schedules...",
                     font=fonts.F(11),
                     text_color=config.TEXT_SECONDARY).pack(pady=20)

        # Same background loader as in _build (duplicate copy). See the comment there.
        def _fetch():
            from app.database import DbConnection
            from app.database import Schedule
            with get_session() as session:
                dbs = session.query(DbConnection).filter_by(is_active=True).all()
                rows = []
                for db in dbs:
                    sched = session.query(Schedule).filter_by(db_connection_id=db.id).first()
                    rows.append((db.id, db.name, db.db_type,
                                 sched.interval_minutes if sched else 5,
                                 sched.is_enabled if sched else True))
                return rows

        run_in_thread(self, _fetch, self._render)

    # WHAT: draws one row per database from the fetched data.
    # INPUTS: rows = list of (db_id, db_name, db_type, interval, enabled) tuples.
    # AFFECTS: screen; stores the entry/switch variables so _save can read them later.
    # CALLED BY: run_in_thread when _fetch finishes (from _build and _reload).
    def _render(self, rows: list):
        C = config
        for w in self._scroll.winfo_children():
            w.destroy()

        # Dictionary db_id -> text box variable holding the interval. Read by _save.
        self._interval_vars = {}
        # Dictionary db_id -> switch variable (True/False). Read by _save.
        self._enabled_vars = {}

        # Loop: build one card row for each database.
        for db_id, db_name, db_type, interval, enabled in rows:
            row = ctk.CTkFrame(self._scroll, fg_color=C.CARD_COLOR, corner_radius=6, height=48)
            row.pack(fill="x", pady=2)
            row.pack_propagate(False)

            # Emoji per database type; unknown types get the generic cabinet icon (the .get default).
            icons = {"oracle": "🔶", "mssql": "🔷", "mongodb": "🍃"}
            ctk.CTkLabel(row, text=f"{icons.get(db_type,'🗄️')} {db_name[:24]}",
                         font=fonts.F(11, "bold"),
                         text_color=C.TEXT_PRIMARY, width=220, anchor="w").pack(side="left", padx=10)
            ctk.CTkLabel(row, text=db_type.upper(), font=fonts.F(10),
                         text_color=C.INFO_BLUE, width=80).pack(side="left")

            # StringVar = a text value tied to the entry box; starts at the saved interval.
            iv = ctk.StringVar(value=str(interval))
            self._interval_vars[db_id] = iv
            ctk.CTkEntry(row, textvariable=iv, width=80, height=30,
                         fg_color=C.INPUT_COLOR, border_color=C.BORDER_COLOR,
                         text_color=C.TEXT_PRIMARY).pack(side="left", padx=8)
            ctk.CTkLabel(row, text="min", font=fonts.F(10),
                         text_color=C.TEXT_SECONDARY, width=40).pack(side="left")

            # BooleanVar = the on/off state of the switch; starts at the saved value.
            ev = ctk.BooleanVar(value=enabled)
            self._enabled_vars[db_id] = ev
            # Enabled switch. It does nothing by itself; the value is only saved when Save is clicked.
            ctk.CTkSwitch(row, text="", variable=ev, onvalue=True, offvalue=False,
                          progress_color=C.SUCCESS_GREEN, width=80).pack(side="left", padx=8)

            # Run Now button -> self._run_now(db_id, db_name). `lambda di=db_id, dn=db_name:` is the default-argument trick that freezes this row's values (otherwise every button would use the last row).
            ctk.CTkButton(row, text="▶ Run Now", width=90, height=28,
                          fg_color=config.INFO_BLUE, hover_color="#2563EB",
                          font=fonts.F(9),
                          command=lambda di=db_id, dn=db_name: self._run_now(di, dn)).pack(
                side="right", padx=4)
            # Save button -> self._save(db_id) (same lambda default-argument trick).
            ctk.CTkButton(row, text="💾 Save", width=70, height=28,
                          fg_color=C.PRIMARY_RED, hover_color=C.PRIMARY_RED_HOVER,
                          font=fonts.F(10),
                          command=lambda di=db_id: self._save(di)).pack(side="right", padx=4)

    # WHAT: triggers an immediate poll of one database by restarting its agent.
    # INPUTS: db_id = db_connections.id; db_name = shown in the status message.
    # AFFECTS: stops and starts the agent thread in app/agents.py (the agent runs its check right at start); writes
    #          nothing to the schedules table. Shows progress/result in self.status_label.
    # CALLED BY: the "Run Now" button in _render.
    def _run_now(self, db_id: int, db_name: str):
        """The missing piece: trigger an immediate poll for this database
        right now, instead of waiting for its next scheduled interval.
        Restarting the agent makes it run its check loop immediately on
        start, then resume on the configured interval."""
        self.status_label.configure(text=f"▶ Triggering immediate check for {db_name}...",
                                     text_color=config.INFO_BLUE)

        # Runs in a BACKGROUND thread (restart_agent sleeps about 1 second, which would freeze the window).
        def _trigger():
            # Lazy import of the agent manager function.
            from app.agents import restart_agent
            return restart_agent(db_id)

        # Back on the UI thread: restart_agent returns (success, message); show a green tick or a red cross.
        def _done(result):
            ok, msg = result if isinstance(result, tuple) else (True, "")
            if ok:
                self.status_label.configure(
                    text=f"✓ {db_name}: check triggered -- see Agents or Alerts for results.",
                    text_color=config.SUCCESS_GREEN)
            else:
                self.status_label.configure(text=f"✗ {db_name}: {msg}",
                                             text_color=config.CRITICAL_RED)

        # Start _trigger in a background thread, then call _done(result) on the UI thread.
        run_in_thread(self, _trigger, _done)

    # WHAT: validates the interval typed in the row and saves it, then applies it to the running agent.
    # INPUTS: db_id = db_connections.id of the row whose Save button was clicked.
    # WRITES: table schedules (updates the row or inserts a new one: interval_minutes, is_enabled) and
    #         db_connections.monitoring_interval_minutes.
    # AFFECTS: restarts the agent if enabled, otherwise stops it.
    # CALLED BY: the "Save" button in _render.
    def _save(self, db_id: int):
        try:
            # Convert the typed text to a whole number; non-numbers raise ValueError (caught below).
            interval = int(self._interval_vars[db_id].get())
        except (ValueError, KeyError):
            self.status_label.configure(text="✗ Interval must be a whole number of minutes.",
                                         text_color=config.CRITICAL_RED)
            return
        # Read the switch state (defaults to True if somehow missing).
        enabled = self._enabled_vars.get(db_id, ctk.BooleanVar(value=True)).get()
        # Tell the user saving has started.
        self.status_label.configure(text="💾 Saving...", text_color=config.INFO_BLUE)

        # WHAT: runs in a BACKGROUND thread: saves to the database, then applies the change to the agent.
        # RETURNS: True (the result is passed to _done).
        def _write():
            from app.database import Schedule
            from app.database import DbConnection
            with get_session() as session:
                # Find the existing schedule row for this database (None if it has never been saved).
                sched = session.query(Schedule).filter_by(db_connection_id=db_id).first()
                if sched:
                    sched.interval_minutes = interval
                    sched.is_enabled = enabled
                else:
                    sched = Schedule(db_connection_id=db_id,
                                     interval_minutes=interval, is_enabled=enabled)
                    session.add(sched)
                # Also update the database record itself so start_agent (which reads monitoring_interval_minutes) uses the new interval.
                db = session.query(DbConnection).filter_by(id=db_id).first()
                if db:
                    db.monitoring_interval_minutes = interval
                # commit() makes all the changes above permanent.
                session.commit()

            # Apply immediately: previously this said "changes take effect
            # on agent restart" but never actually restarted anything, so
            # a saved interval silently did nothing until someone happened
            # to restart the agent from the Agents panel.
            # Lazy import of the agent control functions.
            from app.agents import restart_agent, stop_agent
            # Enabled: restart the agent so the new interval takes effect now. Disabled: stop it.
            if enabled:
                restart_agent(db_id)
            else:
                stop_agent(db_id)
            return True

        # Back on the UI thread; the argument (True) is ignored. Shows the success message.
        def _done(_):
            self.status_label.configure(text="✓ Saved and applied.",
                                         text_color=config.SUCCESS_GREEN)

        # Run _write in a background thread, then _done on the UI thread.
        run_in_thread(self, _write, _done)
