"""
ui/agent_panel.py  --  the "Agents" screen (Agent Dashboard).

PURPOSE:
    Shows one row per monitored database with the state of its monitoring "agent" (the background
    worker that polls that database): Running / Stopped / Failed / Connecting, when it last ran, when it
    runs next, and a simple health score. The user can Start, Stop or Restart a single agent, or
    Start All / Stop All, and can open a small window with the agent's recent error messages.
    The list refreshes itself every 15 seconds.

WHERE IT FITS:
    UI layer. One of the sidebar screens ("Agents"). The main window creates it through the PANEL_MAP
    table in ui/app_window.py. The real work (polling databases) is done by app/agents.py; this file
    only displays the state and sends start/stop commands.

IMPORTS (our files):
    app.fonts    - F() gives scaled font sizes so text follows the user's font-size setting.
    app.config   - `config`: the colors/theme object used for every widget color.
    app.database - get_session() opens a database session; DbConnection is the table model for the
                   monitored databases (imported lazily inside functions).
    app.agents   - (lazy) start_agent / stop_agent / restart_agent control agents;
                   get_all_agent_states returns the live state of every agent;
                   get_agent_state is imported in _fetch but not used there.

IMPORTS (packages):
    threading          - runs slow work (reading the DB, starting agents) in background threads so the window
                         does not freeze.
    customtkinter (ctk)- the GUI toolkit (frames, labels, buttons, scrollable list, pop-up window).

USED BY:
    ui/app_window.py (PANEL_MAP entry "Agents" -> "ui.agent_panel:AgentPanel").

TOUCHES:
    READS table db_connections (model DbConnection): id, name, db_type of every active database.
    READS the in-memory agent states from app.agents (not a table; status, last_run, next_run, error_log,
    last_poll_ok).
    WRITES nothing to the local database. Start/Stop/Restart change the running agents (which poll the
    monitored Oracle/MSSQL/MongoDB databases over the network).
    UI: toolbar buttons, header row, one row per database, an error-log pop-up window.

IF YOU WANT TO CHANGE ...:
    - the columns shown: edit the header list in _build AND the matching label widths in _render
      (they must use the same widths or the columns will not line up).
    - how the Health Score is calculated: edit the `score` block in _render.
    - how often the screen refreshes: change the 15000 (milliseconds) in _auto_refresh.
    - the colors for each status: edit the `status_colors` dict in _render.
"""
# Standard library: background threads so slow calls do not freeze the window.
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
# SECTION: formerly ui/panels/agent_panel.py
# ============================================================================
# This section holds the whole Agents screen (one class, AgentPanel).
# WHAT: the Agent Dashboard screen. A frame the main window places in its content area.
# Layout: toolbar (title + Start All / Stop All / Refresh), header row, scrollable list of database rows.
# Main methods: _build, _load/_fetch/_render (get data and draw rows), _start/_stop/_restart,
# _start_all/_stop_all, _show_errors (pop-up), _auto_refresh (15-second timer).
class AgentPanel(ctk.CTkFrame):
    # WHAT: sets up the frame, builds the widgets, loads the data once and starts the auto-refresh timer.
    # INPUTS: parent = the container widget supplied by the main window.
    # CALLED BY: ui/app_window.py when the user clicks "Agents" in the sidebar.
    # NOTE (observed, not changed): _load() is called here AND again immediately by _auto_refresh(),
    #   so the data is fetched twice when the screen first opens. Harmless, just a duplicate read.
    def __init__(self, parent):
        # Create the frame itself with the app background color and square corners.
        super().__init__(parent, fg_color=config.BG_COLOR, corner_radius=0)
        # Create all the widgets, then fetch data, then start the repeating refresh timer.
        self._build()
        self._load()
        self._auto_refresh()

    # WHAT: builds the static layout: toolbar with buttons, column header row, and an empty scrollable list.
    # CALLED BY: __init__ only. The rows themselves are added later by _render.
    def _build(self):
        # Short alias so the code below reads C.CARD_COLOR instead of config.CARD_COLOR.
        C = config
        # Toolbar strip across the top, 50 px high.
        tb = ctk.CTkFrame(self, fg_color=C.CARD_COLOR, height=50, corner_radius=0)
        tb.pack(fill="x")
        # pack_propagate(False) stops the frame from shrinking/growing to fit its children, so it stays 50 px high.
        tb.pack_propagate(False)
        # Screen title on the left of the toolbar.
        ctk.CTkLabel(tb, text="Agent Dashboard",
                     font=fonts.F(15, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(side="left", padx=16)
        # "Start All" button (green): clicking it calls self._start_all. side="right" packs buttons from
        # the right edge, so the first one packed ends up furthest right.
        ctk.CTkButton(tb, text="▶ Start All", width=90, height=32,
                      fg_color=C.SUCCESS_GREEN, hover_color="#16A34A",
                      font=fonts.F(10),
                      command=self._start_all).pack(side="right", padx=4)
        # "Stop All" button (orange): clicking it calls self._stop_all.
        ctk.CTkButton(tb, text="⏹ Stop All", width=90, height=32,
                      fg_color=C.WARNING_ORANGE, hover_color="#C2410C",
                      font=fonts.F(10),
                      command=self._stop_all).pack(side="right", padx=4)
        # "Refresh" button: clicking it calls self._load to re-read everything now.
        ctk.CTkButton(tb, text="🔄 Refresh", width=90, height=32,
                      fg_color=C.INPUT_COLOR, hover_color=C.BORDER_COLOR,
                      font=fonts.F(10),
                      command=self._load).pack(side="right", padx=12)

        # Headers
        # Column-title strip under the toolbar.
        hdr = ctk.CTkFrame(self, fg_color=C.INPUT_COLOR, height=36, corner_radius=0)
        hdr.pack(fill="x")
        hdr.pack_propagate(False)
        # One label per column: (title, pixel width). These widths must match the row labels in _render.
        for col, w in [("Database", 200), ("Type", 80), ("Status", 110),
                        ("Last Run", 140), ("Next Run", 140),
                        ("Health Score", 100), ("Actions", 200)]:
            ctk.CTkLabel(hdr, text=col, font=fonts.F(10, "bold"),
                         text_color=C.TEXT_SECONDARY, width=w, anchor="w").pack(
                side="left", padx=6)

        # Scrollable area where _render adds one row per database.
        self.scroll = ctk.CTkScrollableFrame(self, fg_color="transparent")
        self.scroll.pack(fill="both", expand=True)

    # WHAT: starts a background thread that runs self._fetch (so the window does not freeze).
    # `daemon=True` means the thread will not keep the program alive when the app closes.
    # CALLED BY: __init__, the Refresh button, _auto_refresh (every 15 s), and after Start/Stop/Restart.
    def _load(self):
        threading.Thread(target=self._fetch, daemon=True).start()

    # WHAT: runs in a BACKGROUND thread. Reads the list of active databases and the live state of
    #       every agent, then asks the UI thread to draw them.
    # READS: table db_connections (model DbConnection) -> id, name, db_type where is_active=True;
    #        plus in-memory agent states from app.agents.get_all_agent_states().
    # AFFECTS: nothing is written. Schedules self._render(...) on the UI thread when done.
    # CALLED BY: self._load().
    def _fetch(self):
        # Lazy imports (inside the function) keep screen start-up fast and avoid circular imports.
        # NOTE (observed, not changed): get_agent_state is imported but never used in this function.
        from app.database import DbConnection
        from app.agents import get_all_agent_states, get_agent_state

        # Open a short-lived database session; it closes automatically when the `with` block ends.
        with get_session() as session:
            # Query the db_connections table, keeping only rows that are not "deleted" (is_active=True).
            dbs = session.query(DbConnection).filter_by(is_active=True).all()
            # Copy just the needed values into plain tuples so they stay usable after the session closes.
            db_data = [(d.id, d.name, d.db_type) for d in dbs]

        # Dictionary {db_connection_id: {status, last_run, next_run, error_log, last_poll_ok...}}.
        agent_states = get_all_agent_states()
        # Widgets may only be touched from the UI thread, so hand the drawing back with self.after(0, ...).
        # (`0` = as soon as possible; the lambda delays the call until the UI thread picks it up.)
        self.after(0, lambda: self._render(db_data, agent_states))

    # WHAT: runs on the UI thread. Throws away the old rows and draws one new row per database.
    # INPUTS: db_data = list of (id, name, db_type) tuples; agent_states = dict keyed by database id.
    # AFFECTS: only what is shown on screen (rows inside self.scroll). Row buttons call _start/_stop/
    #          _restart/_show_errors.
    # CALLED BY: self._fetch (via self.after).
    def _render(self, db_data, agent_states):
        C = config
        # Remove every old row widget (winfo_children() lists the widgets inside the scroll area).
        for w in self.scroll.winfo_children():
            w.destroy()

        # Text color for each agent status.
        status_colors = {
            "Running":    C.SUCCESS_GREEN,
            "Stopped":    C.TEXT_SECONDARY,
            "Failed":     C.CRITICAL_RED,
            "Connecting": C.WARNING_ORANGE
        }

        # One loop pass = one database row on screen.
        for db_id, db_name, db_type in db_data:
            # Look up this database's agent state; {} (empty) if no agent has ever been started for it.
            state = agent_states.get(db_id, {})
            # Pull out each value, with a friendly default if the agent did not report it.
            status = state.get("status", "Stopped")
            last_run = state.get("last_run", "Never")
            next_run = state.get("next_run", "—")
            errors = state.get("error_log", [])
            last_poll_ok = state.get("last_poll_ok")

            # Health score bug fix (v4.1.3): this used to be driven by
            # len(error_log), which holds the agent's last 10 errors
            # across its *entire lifetime* -- so a database that had a
            # couple of errors hours ago and has been perfectly healthy
            # every cycle since would sit stuck at a permanently lowered
            # score forever. Now it reflects the genuinely current state:
            # what actually happened on the most recent poll cycle.
            # Result: score is 0 (Failed), 50 (latest cycle failed), 100 (latest cycle ok),
            # or None (shown as "N/A") when there is nothing meaningful to show.
            if status == "Failed":
                score = 0
            elif status == "Stopped":
                score = None
            elif status == "Running":
                if last_poll_ok is False:
                    score = 50   # running, but its latest cycle failed
                elif last_poll_ok is True:
                    score = 100
                else:
                    score = None  # first cycle hasn't completed yet
            else:
                score = None

            # Color for the status text; grey if the status is not one of the known names.
            sc = status_colors.get(status, C.TEXT_SECONDARY)

            # Outer card for this row, then an inner fixed-height (48 px) frame that holds the columns.
            row_frame = ctk.CTkFrame(self.scroll, fg_color=C.CARD_COLOR, corner_radius=6)
            row_frame.pack(fill="x", pady=2, padx=4)

            row = ctk.CTkFrame(row_frame, fg_color="transparent", height=48)
            row.pack(fill="x")
            row.pack_propagate(False)

            # Column 1: database-type icon + name (name cut to 22 characters so it fits the column).
            icons = {"oracle": "🔶", "mssql": "🔷", "mongodb": "🍃"}
            ctk.CTkLabel(row, text=f"{icons.get(db_type,'🗄️')} {db_name[:22]}",
                         font=fonts.F(11, "bold"),
                         text_color=C.TEXT_PRIMARY, width=200, anchor="w").pack(
                side="left", padx=10)
            # Column 2: database type in capitals (ORACLE / MSSQL / MONGODB).
            ctk.CTkLabel(row, text=db_type.upper(),
                         font=fonts.F(10), text_color=C.INFO_BLUE,
                         width=80).pack(side="left")
            # Column 3: agent status with a dot, colored by status.
            ctk.CTkLabel(row, text=f"● {status}",
                         font=fonts.F(10), text_color=sc,
                         width=110).pack(side="left")
            # Columns 4 and 5: last / next run time as text, cut to 18 characters.
            ctk.CTkLabel(row, text=str(last_run)[:18],
                         font=fonts.F(9), text_color=C.TEXT_SECONDARY,
                         width=140).pack(side="left")
            ctk.CTkLabel(row, text=str(next_run)[:18],
                         font=fonts.F(9), text_color=C.TEXT_SECONDARY,
                         width=140).pack(side="left")

            # Health score
            # Column 6: green at 80+, orange at 50-79, red below 50; "N/A" when there is no score.
            if score is not None:
                score_color = (C.SUCCESS_GREEN if score >= 80
                               else C.WARNING_ORANGE if score >= 50 else C.CRITICAL_RED)
                ctk.CTkLabel(row, text=f"{score}%",
                             font=fonts.F(11, "bold"),
                             text_color=score_color, width=100).pack(side="left")
            else:
                ctk.CTkLabel(row, text="N/A",
                             font=fonts.F(10), text_color=C.TEXT_SECONDARY,
                             width=100).pack(side="left")

            # Action buttons
            # Column 7: a small frame packed on the right edge holding the buttons for this database.
            acts = ctk.CTkFrame(row, fg_color="transparent")
            acts.pack(side="right", padx=6)

            # Lambda default-argument trick (`lambda i=db_id:`): it freezes THIS row's db_id into the
            # button. Without it, every button would use the id of the last row in the loop.
            # "Start" -> self._start(db_id)
            ctk.CTkButton(acts, text="▶ Start", width=65, height=28,
                          fg_color=C.SUCCESS_GREEN, hover_color="#16A34A",
                          font=fonts.F(10),
                          command=lambda i=db_id: self._start(i)).pack(side="left", padx=2)
            # "Stop" -> self._stop(db_id)
            ctk.CTkButton(acts, text="⏹ Stop", width=65, height=28,
                          fg_color=C.WARNING_ORANGE, hover_color="#C2410C",
                          font=fonts.F(10),
                          command=lambda i=db_id: self._stop(i)).pack(side="left", padx=2)
            # "Restart" -> self._restart(db_id)
            ctk.CTkButton(acts, text="↺ Restart", width=75, height=28,
                          fg_color=C.INPUT_COLOR, hover_color=C.BORDER_COLOR,
                          font=fonts.F(10),
                          command=lambda i=db_id: self._restart(i)).pack(side="left", padx=2)

            # The red "Errors" button only appears when this agent has recorded errors.
            # Clicking it opens the error-log window (self._show_errors) with this row's name and errors.
            if errors:
                ctk.CTkButton(acts, text="📋 Errors", width=70, height=28,
                              fg_color=C.CRITICAL_RED, hover_color="#B91C1C",
                              font=fonts.F(10),
                              command=lambda e=errors, n=db_name: self._show_errors(n, e)).pack(
                    side="left", padx=2)

    # WHAT: starts the monitoring agent for ONE database, without freezing the window.
    # INPUTS: db_id = id of the row in db_connections.
    # AFFECTS: starts a background agent (which then polls that monitored database). The list is
    #          reloaded 1 second later so the new status shows.
    # CALLED BY: the "Start" button on a row.
    def _start(self, db_id):
        # Inner function that runs in the background thread.
        def _r():
            from app.agents import start_agent
            start_agent(db_id)
            # Wait 1000 ms (to give the agent time to change status), then refresh the list.
            self.after(1000, self._load)
        threading.Thread(target=_r, daemon=True).start()

    # WHAT: stops the agent for ONE database.
    # INPUTS: db_id = id of the row in db_connections.
    # AFFECTS: stops the agent; list reloads 0.5 s later.
    # CALLED BY: the "Stop" button on a row.
    # NOTE (observed, not changed): unlike _start/_restart this calls stop_agent directly on the UI
    #   thread (no background thread), so a slow stop could briefly freeze the window.
    def _stop(self, db_id):
        from app.agents import stop_agent
        stop_agent(db_id)
        self.after(500, self._load)

    # WHAT: stops and starts the agent for ONE database (restart_agent does both).
    # INPUTS: db_id = id of the row in db_connections.
    # AFFECTS: restarts the agent in a background thread; list reloads 1 s later.
    # CALLED BY: the "Restart" button on a row.
    def _restart(self, db_id):
        def _r():
            from app.agents import restart_agent
            restart_agent(db_id)
            self.after(1000, self._load)
        threading.Thread(target=_r, daemon=True).start()

    # WHAT: starts the agent for EVERY active database.
    # READS: table db_connections (is_active=True) to get the ids.
    # AFFECTS: starts many agents (background thread); list reloads 1 s later.
    # CALLED BY: the "Start All" toolbar button.
    def _start_all(self):
        def _r():
            from app.database import DbConnection
            from app.agents import start_agent
            # Open a database session, read the active databases, start an agent for each.
            with get_session() as session:
                dbs = session.query(DbConnection).filter_by(is_active=True).all()
                for db in dbs:
                    start_agent(db.id)
            self.after(1000, self._load)
        threading.Thread(target=_r, daemon=True).start()

    # WHAT: stops the agent for EVERY active database.
    # READS: table db_connections (is_active=True) to get the ids.
    # AFFECTS: stops many agents (background thread); list reloads 0.5 s later.
    # CALLED BY: the "Stop All" toolbar button.
    def _stop_all(self):
        def _r():
            from app.database import DbConnection
            from app.agents import stop_agent
            # Collect the ids inside the session, then stop the agents after the session is closed.
            with get_session() as session:
                dbs = session.query(DbConnection).filter_by(is_active=True).all()
                ids = [db.id for db in dbs]
            for db_id in ids:
                stop_agent(db_id)
            self.after(500, self._load)
        # NOTE (observed, not changed): `threading` is already imported at the top of the file; this
        #   second import is redundant but harmless.
        import threading
        threading.Thread(target=_r, daemon=True).start()

    # WHAT: opens a pop-up window listing an agent's recent error messages (read-only text).
    # INPUTS: db_name = name shown in the title; errors = list of error strings from the agent state.
    # AFFECTS: only creates a window; nothing is saved.
    # CALLED BY: the red "Errors" button on a row (see _render).
    def _show_errors(self, db_name: str, errors: list):
        C = config
        # CTkToplevel = a separate pop-up window owned by this screen.
        win = ctk.CTkToplevel(self)
        win.title(f"Error Log — {db_name}")
        win.geometry("600x400")
        win.configure(fg_color=C.CARD_COLOR)
        # grab_set() makes the pop-up "modal": the main window ignores clicks until it is closed.
        win.grab_set()
        ctk.CTkLabel(win, text=f"Last {len(errors)} errors for {db_name}",
                     font=fonts.F(12, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(padx=16, pady=12)
        # Multi-line text box with a monospaced font, red text; fills the window.
        log = ctk.CTkTextbox(win, font=fonts.F(10, family="Courier"),
                              fg_color=C.BG_COLOR, text_color=C.CRITICAL_RED)
        log.pack(fill="both", expand=True, padx=16, pady=(0, 8))
        # Insert each error on its own line at the end of the text box.
        for e in errors:
            log.insert("end", f"{e}\n")
        # Make the text box read-only so the user cannot type in it.
        log.configure(state="disabled")
        ctk.CTkButton(win, text="Close", command=win.destroy).pack(pady=8)

    # WHAT: reloads the data now, then schedules itself to run again in 15 seconds (an endless timer).
    # AFFECTS: triggers _load (DB read + redraw) every 15 s while this screen exists.
    # CALLED BY: __init__ (first call); afterwards it calls itself through self.after.
    def _auto_refresh(self):
        self._load()
        # 15000 milliseconds = 15 seconds. Change this number to refresh more or less often.
        self.after(15000, self._auto_refresh)
