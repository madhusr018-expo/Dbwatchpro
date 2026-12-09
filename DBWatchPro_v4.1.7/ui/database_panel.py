"""ui/database_panel.py

PURPOSE:
    The "Databases" screen. It lists every monitored database (Oracle / SQL Server / MongoDB) in a
    table with its type, host, port, project, connection status and agent status, shows three
    summary cards (Total / Connected / Not Connected), lets the user search and filter, and has
    buttons per row to Test the connection, Ask AI, Start/Stop the monitoring agent, Edit, and
    Delete. It also contains the 3-step "Add / Edit Database" wizard window (DBWizard).

WHERE IT FITS:
    UI layer. Opened from the sidebar item "Databases" (registered as "ui.database_panel:DatabasePanel"
    in PANEL_MAP of ui/app_window.py).

IMPORTS (our files):
    app.fonts (fonts)        - fonts.F(size, weight) returns a font scaled by the user's font-size setting.
    app.config (config)      - colours (BG_COLOR, CARD_COLOR ...) and the key/value settings helper
                               (config.set_in_db). Also, lazily: encrypt_password / decrypt_password
                               (password protection), run_in_thread / run_db_write (background helpers),
                               setup_logger.
    app.database             - get_session (open the SQLite DB) and the models DbConnection and Folder.
    app.agents (lazy)        - get_all_agent_states, get_genuine_connection_status, start_agent, stop_agent.
    app.connectors (lazy)    - test_connection: tries to really connect to the monitored database.
    app.security (lazy)      - log_action: writes an entry into the Audit Log.

IMPORTS (packages):
    json                     - converts the extra connection options dict into JSON text for the DB.
    threading                - runs slow work (DB reads, network tests) in background threads so the
                               window never freezes.
    customtkinter (ctk)      - the modern-looking Tkinter widget library (frames, labels, buttons...).

USED BY:
    ui/app_window.py (creates DatabasePanel when the sidebar "Databases" item is clicked).

TOUCHES:
    Tables: db_connections (read, insert, update, soft-delete), folders (read),
            app_config via config.set_in_db (writes key "ai_chat_db_id"), audit_events via log_action.
    Network: monitored databases (Test / wizard Test Connection).
    Agents: starts / stops the background monitoring agent of one database.
    UI: summary cards, search box, type filter, table of rows, wizard pop-up window.

IF YOU WANT TO CHANGE ...:
    - Add or remove a table column: edit the `headers` list in _build() AND the matching labels
      in _db_row() (keep the widths in sync), and add the value in _fetch()'s `data.append`.
    - Add a connection field in the wizard: edit `fields` in DBWizard._step_details(), and read it
      in _test() / _save() (and store it in `extra` -> db_connections.additional_params JSON).
    - Change what "Connected" means: see the connected-count loop in _fetch() and
      get_genuine_connection_status() in app/agents.py.
    - Add a new row button: add a CTkButton in _db_row()'s "Actions" frame and a method for it.
"""
# json: dumps() turns the extra-options dict into text for the additional_params column.
import json
# threading: Thread(...) starts background work so the UI stays responsive.
import threading
# customtkinter: the widget toolkit (CTkFrame, CTkLabel, CTkButton, CTkEntry ...).
import customtkinter as ctk
# fonts: fonts.F(size, "bold") gives a font object that respects the user's font-size setting.
from app import fonts
# config: holds colours (config.CARD_COLOR etc.) and settings used throughout this screen.
from app.config import config
# get_session: `with get_session() as session:` opens a database session (auto commit/close).
from app.database import get_session


# ============================================================================
# SECTION: formerly ui/panels/database_panel.py
# ============================================================================
# WHAT THIS SECTION IS: the whole Databases screen: the DatabasePanel class (list + summary cards +
# row buttons) and below it the DBWizard class (the add/edit pop-up window).
class DatabasePanel(ctk.CTkFrame):
    # WHAT: the Databases screen (a frame that fills the right side of the main window).
    # MAIN METHODS: _build (layout), _load_databases/_fetch (read data in background),
    #   _render/_db_row (draw rows), _test_connection, _toggle_agent, _open_ai_chat,
    #   _delete_db, _edit_db, _open_wizard.
    def __init__(self, parent):
        # WHAT: creates the frame, builds the widgets, then starts loading the data.
        # INPUTS: parent - the container widget supplied by ui/app_window.py.
        # CALLED BY: ui/app_window.py when the user opens "Databases".
        super().__init__(parent, fg_color=config.BG_COLOR, corner_radius=0)
        self._build()
        self._load_databases()

    def _build(self):
        # WHAT: creates all static widgets: toolbar, 3 summary cards, search/filter bar,
        #       scrollable table area and the column header row.
        # AFFECTS: only the screen (no database access). CALLED BY: __init__.
        # `C` is just a short name for the config object (colours live there).
        C = config
        # Toolbar
        # A dark bar at the top; pack(fill="x") stretches it across the width.
        # pack_propagate(False) stops it from shrinking to fit its children (keeps height=50).
        toolbar = ctk.CTkFrame(self, fg_color=C.CARD_COLOR, height=50, corner_radius=0)
        toolbar.pack(fill="x")
        toolbar.pack_propagate(False)
        # Title text on the left side of the toolbar.
        ctk.CTkLabel(toolbar, text="Database Connections",
                     font=fonts.F(15, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(side="left", padx=16)
        # "+ Add Database" button (right side) -> opens the wizard window via _open_wizard.
        ctk.CTkButton(toolbar, text="+ Add Database", height=32,
                      fg_color=C.PRIMARY_RED, hover_color=C.PRIMARY_RED_HOVER,
                      font=fonts.F(11, "bold"),
                      command=self._open_wizard).pack(side="right", padx=12)
        # "Refresh" button -> re-reads the list from the database via _load_databases.
        ctk.CTkButton(toolbar, text="🔄 Refresh", height=32, width=100,
                      fg_color=C.INPUT_COLOR, hover_color=C.BORDER_COLOR,
                      font=fonts.F(11),
                      command=self._load_databases).pack(side="right", padx=4)

        # Summary cards (moved here from the old Dashboard):
        # Total Databases / Connected / Not Connected
        # A transparent row that holds the 3 cards side by side.
        stats_row = ctk.CTkFrame(self, fg_color="transparent")
        stats_row.pack(fill="x", padx=8, pady=(10, 4))
        # self.stat_cards remembers each card by key so _update_stats() can change its number later.
        self.stat_cards = {}
        # Loop over (key, title, icon, number colour) and build one card for each.
        for key, label, icon, color in [
            ("total_dbs",     "Total Databases", "🗄️", C.INFO_BLUE),
            ("connected",     "Connected",       "✅", C.SUCCESS_GREEN),
            ("not_connected", "Not Connected",   "❌", C.CRITICAL_RED),
        ]:
            # "..." is a placeholder number until the background load finishes.
            card = self._stat_card(stats_row, icon, label, "...", color)
            # side="left" + expand=True: cards sit left-to-right and share the width equally.
            card.pack(side="left", fill="x", expand=True, padx=4)
            self.stat_cards[key] = card

        # Filter bar
        filter_bar = ctk.CTkFrame(self, fg_color=C.INPUT_COLOR, height=44, corner_radius=0)
        filter_bar.pack(fill="x")
        filter_bar.pack_propagate(False)
        # search_var is a Tk variable linked to the search box; trace_add("write") calls our
        # function every time the text changes. _search_after_id tracks the pending debounce timer.
        self.search_var = ctk.StringVar()
        self._search_after_id = None
        self.search_var.trace_add("write", lambda *_: self._debounced_load())
        # Search entry: filters rows by database name or host.
        ctk.CTkEntry(filter_bar, textvariable=self.search_var,
                     placeholder_text="🔍 Search databases...",
                     height=32, width=300, fg_color=C.CARD_COLOR,
                     border_color=C.BORDER_COLOR, text_color=C.TEXT_PRIMARY).pack(
            side="left", padx=12, pady=6)
        # Drop-down to filter by database type; choosing a value reloads the list.
        self.type_filter = ctk.CTkOptionMenu(filter_bar, values=["All Types", "oracle", "mssql", "mongodb"],
                                              width=120, height=32, fg_color=C.CARD_COLOR,
                                              button_color=C.BORDER_COLOR,
                                              command=lambda _: self._load_databases())
        self.type_filter.pack(side="left", padx=4)

        # Table area
        # A scrollable frame that holds the header row and all database rows.
        self.scroll = ctk.CTkScrollableFrame(self, fg_color="transparent")
        self.scroll.pack(fill="both", expand=True, padx=12, pady=12)

        # Column headers
        # One header label per column; (title, width in pixels). These widths must match _db_row().
        headers = ctk.CTkFrame(self.scroll, fg_color=C.CARD_COLOR, corner_radius=6)
        headers.pack(fill="x", pady=(0, 4))
        for col, w in [("Name", 200), ("Type", 80), ("Host", 200), ("Port", 60),
                        ("Project", 120), ("Status", 120), ("Agent", 100), ("Actions", 200)]:
            ctk.CTkLabel(headers, text=col, font=fonts.F(10, "bold"),
                         text_color=config.TEXT_SECONDARY, width=w, anchor="w").pack(
                side="left", padx=6, pady=8)

        # Empty container that _render() fills with one row per database.
        self.db_list_frame = ctk.CTkFrame(self.scroll, fg_color="transparent")
        self.db_list_frame.pack(fill="both", expand=True)

    def _stat_card(self, parent, icon, label, value, color):
        """Build one summary card (label on top, big number below).

        INPUTS: parent - frame to put it in; icon/label - heading text; value - first number text;
                color - colour of the big number.
        RETURNS: the card frame (with the number label saved as card._value_label).
        CALLED BY: _build().
        """
        C = config
        card = ctk.CTkFrame(parent, fg_color=C.CARD_COLOR, corner_radius=10)
        # Small heading label, e.g. "✅  Connected".
        ctk.CTkLabel(card, text=f"{icon}  {label}",
                     font=fonts.F(11),
                     text_color=C.TEXT_SECONDARY).pack(anchor="w", padx=14, pady=(12, 2))
        # Big number label (changed later by _update_stats).
        val_label = ctk.CTkLabel(card, text=value,
                                  font=fonts.F(28, "bold"),
                                  text_color=color)
        val_label.pack(anchor="w", padx=14, pady=(0, 12))
        # Attach the number label to the card object so we can find it again.
        card._value_label = val_label
        return card

    def _update_stats(self, total, connected):
        """Show the counts on the three summary cards.

        INPUTS: total - number of active databases; connected - how many are confirmed connected.
        AFFECTS: the 3 cards on screen ("Not Connected" = total - connected).
        CALLED BY: _fetch() via self.after(0, ...) on the UI thread.
        """
        self.stat_cards["total_dbs"]._value_label.configure(text=str(total))
        self.stat_cards["connected"]._value_label.configure(text=str(connected))
        self.stat_cards["not_connected"]._value_label.configure(text=str(total - connected))

    def _debounced_load(self):
        # WHAT: "debounce" = wait until the user stops typing for 350 ms before reloading the list.
        # CALLED BY: the search box (every time its text changes).
        # AFFECTS: schedules _load_databases; cancels any earlier pending reload.
        # Perf fix: previously every keystroke fired an immediate DB query
        # + full table rebuild, which is what made typing in the search box
        # feel like it froze the app. Now we debounce.
        if self._search_after_id is not None:
            try:
                # Cancel the earlier timer so only the latest keystroke triggers a reload.
                self.after_cancel(self._search_after_id)
            except Exception:
                pass
        # self.after(ms, fn) = "call fn on the UI thread after ms milliseconds".
        self._search_after_id = self.after(350, self._load_databases)

    def _load_databases(self):
        # WHAT: starts _fetch in a background thread (daemon=True: the thread will not keep the
        #       app alive on exit) so reading the database never freezes the window.
        # CALLED BY: __init__, Refresh button, type filter, search debounce, and after
        #            Test / Start / Stop / Delete / wizard Save.
        threading.Thread(target=self._fetch, daemon=True).start()

    def _fetch(self):
        # WHAT: runs in a BACKGROUND thread. Reads active databases from the local SQLite table
        #       `db_connections` (honouring the search text and type filter), looks up each
        #       one's folder name, asks the agents module for live status, then draws the result.
        # READS: tables db_connections (DbConnection) and folders (Folder -> "Project" column).
        # AFFECTS: nothing is written. Schedules self._update_stats and self._render on the UI thread.
        # CALLED BY: self._load_databases().
        try:
            # Lazy imports (inside the function) keep start-up fast and avoid circular imports.
            from app.database import DbConnection
            from app.database import Folder
            from app.agents import get_all_agent_states, get_genuine_connection_status

            # Text typed in the search box (lower-case for case-insensitive matching) and the
            # selected type in the drop-down.
            search = self.search_var.get().lower()
            type_f = self.type_filter.get()

            # Open a short-lived database session; it auto-commits/closes when the `with` ends.
            with get_session() as session:
                # SELECT * FROM db_connections WHERE is_active = 1 (soft-deleted rows are hidden).
                q = session.query(DbConnection).filter_by(is_active=True)
                # Add "AND db_type = ..." unless "All Types" is chosen.
                if type_f != "All Types":
                    q = q.filter_by(db_type=type_f)
                # .all() runs the query and returns a list of DbConnection objects.
                dbs = q.all()

                # Fleet-wide counts for the summary cards. These ignore the
                # search box / type filter on purpose (same as the old
                # Dashboard): they always describe ALL active databases.
                all_rows = session.query(DbConnection.id, DbConnection.connection_status).filter_by(
                    is_active=True).all()

                # `data` = plain dictionaries (safe to use after the session closes).
                data = []
                for db in dbs:
                    # Find the folder (project) this database belongs to; "/" means none/root.
                    folder = session.query(Folder).filter_by(id=db.folder_id).first()
                    fname = folder.name if folder else "/"
                    # Apply the search text to name and host; skip non-matching rows.
                    if search and search not in db.name.lower() and search not in db.host.lower():
                        continue
                    data.append({
                        "id": db.id, "name": db.name, "db_type": db.db_type,
                        "host": db.host, "port": db.port,
                        "folder": fname, "status": db.connection_status,
                        "database": db.database_name
                    })

            # Bug fix: "status" above is the raw stored column, which used
            # to only get written when someone clicked "Test" in the
            # wizard. Reconcile with what the agent has actually observed
            # (same mechanism the Projects panel uses) so this list can't
            # show "Not Connected" for a database that's actively being
            # monitored successfully right now.
            # agent_states: dict {db_id: {"status": "Running"/"Failed"/...}} from the agent manager.
            agent_states = get_all_agent_states()
            for db in data:
                # genuine = status text to show; ok = True (connected) / False / None (unknown).
                genuine, ok = get_genuine_connection_status(db["id"], db["status"])
                db["genuine_status"] = genuine
                db["genuine_ok"] = ok

            # Count "Connected" with the same rule the old Dashboard used:
            # a database counts only when its genuine status is confirmed OK.
            total_dbs = len(all_rows)
            connected = 0
            for db_id, stored_status in all_rows:
                # `_` = a value we do not need (the status text).
                _, ok = get_genuine_connection_status(db_id, stored_status)
                if ok is True:
                    connected += 1

            # Tkinter widgets may only be changed from the UI thread, so hand the work over with
            # self.after(0, ...) = "run this on the UI thread as soon as possible".
            self.after(0, lambda: self._update_stats(total_dbs, connected))
            self.after(0, lambda: self._render(data, agent_states))
        except Exception as e:
            # Bug fix (v4.1.3): this used to be a bare `except: pass`,
            # meaning any error here (a bad row, a transient DB hiccup,
            # anything) left the list frozen or blank with zero indication
            # anything went wrong -- and with no Refresh button, the only
            # way to recover was leaving the panel and coming back. Now it
            # logs properly and shows something on screen.
            from app.config import setup_logger
            setup_logger(__name__).error(f"Database panel fetch failed: {e}", exc_info=True)
            self.after(0, lambda: self._render_error(e))

    def _render_error(self, exc):
        # WHAT: replaces the list with a red "Couldn't load databases" message.
        # INPUTS: exc - the exception caught in _fetch. CALLED BY: _fetch (UI thread via after).
        C = config
        # Remove every widget currently in the list area.
        for w in self.db_list_frame.winfo_children():
            w.destroy()
        ctk.CTkLabel(self.db_list_frame,
                     text=f"⚠️ Couldn't load databases: {str(exc)[:150]}\n\nTry 🔄 Refresh above.",
                     font=fonts.F(12), text_color=C.CRITICAL_RED,
                     wraplength=500, justify="left").pack(pady=40)

    def _render(self, data, agent_states):
        # WHAT: clears the list and draws one row per database (or an empty-state message).
        # INPUTS: data - list of dicts from _fetch; agent_states - {db_id: state dict}.
        # CALLED BY: _fetch (UI thread via after).
        C = config
        # Delete the old rows first so rows are not duplicated on refresh.
        for w in self.db_list_frame.winfo_children():
            w.destroy()

        if not data:
            ctk.CTkLabel(self.db_list_frame, text="No databases found. Click '+ Add Database' to get started.",
                         font=fonts.F(12), text_color=C.TEXT_SECONDARY).pack(pady=40)
            return

        for db in data:
            self._db_row(db, agent_states)

    def _db_row(self, db, agent_states):
        # WHAT: draws ONE table row: name, type, host, port, project, status, agent status, and
        #       the action buttons (Test, Ask AI, Start/Stop, Edit, Delete).
        # INPUTS: db - one dict from _fetch; agent_states - {db_id: {"status": ...}}.
        # AFFECTS: screen only. CALLED BY: _render().
        C = config
        # Fixed-height card for the row; pack_propagate(False) keeps the 52 px height.
        row = ctk.CTkFrame(self.db_list_frame, fg_color=C.CARD_COLOR,
                            corner_radius=6, height=52)
        row.pack(fill="x", pady=2)
        row.pack_propagate(False)

        # DB type icon
        # Pick an emoji by database type (default is a generic cabinet icon).
        icons = {"oracle": "🔶", "mssql": "🔷", "mongodb": "🍃"}
        icon = icons.get(db["db_type"], "🗄️")

        # Name column (cut to 22 characters), then type, host (25 chars), port, project (18 chars).
        # width=... must match the header widths in _build(). side="left" places them left to right.
        ctk.CTkLabel(row, text=f"{icon} {db['name'][:22]}",
                     font=fonts.F(11, "bold"),
                     text_color=C.TEXT_PRIMARY, width=200, anchor="w").pack(
            side="left", padx=10)
        ctk.CTkLabel(row, text=db["db_type"].upper(),
                     font=fonts.F(10),
                     text_color=C.INFO_BLUE, width=80).pack(side="left")
        ctk.CTkLabel(row, text=db["host"][:25],
                     font=fonts.F(10),
                     text_color=C.TEXT_SECONDARY, width=200, anchor="w").pack(side="left")
        ctk.CTkLabel(row, text=str(db["port"]),
                     font=fonts.F(10),
                     text_color=C.TEXT_SECONDARY, width=60).pack(side="left")
        ctk.CTkLabel(row, text=db["folder"][:18],
                     font=fonts.F(10),
                     text_color=C.TEXT_SECONDARY, width=120, anchor="w").pack(side="left")

        # Status (reconciled with live agent evidence, not just the
        # possibly-stale stored value)
        # Green = confirmed connected, orange = unknown (None), red = not connected.
        status_color = C.SUCCESS_GREEN if db.get("genuine_ok") is True else (
            C.WARNING_ORANGE if db.get("genuine_ok") is None else C.CRITICAL_RED)
        ctk.CTkLabel(row, text=f"● {db.get('genuine_status', db['status'])[:22]}",
                     font=fonts.F(10),
                     text_color=status_color, width=120).pack(side="left")

        # Agent status
        # Look up this database's agent; if there is none it counts as "Stopped".
        # Green = Running, red = Failed, grey = anything else.
        agent_state = agent_states.get(db["id"], {})
        agent_status = agent_state.get("status", "Stopped")
        agent_color = C.SUCCESS_GREEN if agent_status == "Running" else (
            C.CRITICAL_RED if agent_status == "Failed" else C.TEXT_SECONDARY)
        ctk.CTkLabel(row, text=f"● {agent_status}",
                     font=fonts.F(10),
                     text_color=agent_color, width=100).pack(side="left")

        # Actions
        # Container for the buttons, pinned to the right end of the row.
        actions = ctk.CTkFrame(row, fg_color="transparent")
        actions.pack(side="right", padx=6)

        # Test connection
        # `lambda d=db:` copies the current `db` into the lambda at creation time. Without the
        # `d=db` default, every button would use the LAST row's db (a classic loop pitfall).
        ctk.CTkButton(actions, text="Test", width=50, height=26,
                      fg_color=C.INPUT_COLOR, hover_color=C.BORDER_COLOR,
                      font=fonts.F(10),
                      command=lambda d=db: self._test_connection(d)).pack(
            side="left", padx=2)

        # Ask AI
        # Opens the AI DBA Chat screen with this database pre-selected.
        ctk.CTkButton(actions, text="Ask AI", width=60, height=26,
                      fg_color=C.INFO_BLUE, hover_color="#2563EB",
                      font=fonts.F(10),
                      command=lambda d=db: self._open_ai_chat(d["id"])).pack(
            side="left", padx=2)

        # Start/Stop agent
        # Show "Stop" if the agent is running, otherwise "Start". The second argument of
        # _toggle_agent is True = start, False = stop.
        if agent_status == "Running":
            ctk.CTkButton(actions, text="⏹ Stop", width=65, height=26,
                          fg_color=C.WARNING_ORANGE, hover_color="#C2410C",
                          font=fonts.F(10),
                          command=lambda i=db["id"]: self._toggle_agent(i, False)).pack(
                side="left", padx=2)
        else:
            ctk.CTkButton(actions, text="▶ Start", width=65, height=26,
                          fg_color=C.SUCCESS_GREEN, hover_color="#16A34A",
                          font=fonts.F(10),
                          command=lambda i=db["id"]: self._toggle_agent(i, True)).pack(
                side="left", padx=2)

        # Edit (pencil) button -> opens the wizard filled with this database's values.
        ctk.CTkButton(actions, text="✎", width=32, height=26,
                      fg_color=C.INPUT_COLOR, hover_color=C.BORDER_COLOR,
                      font=fonts.F(11),
                      command=lambda d=db: self._edit_db(d)).pack(side="left", padx=2)
        # Delete (cross) button -> asks the user to type DELETE, then hides the database.
        ctk.CTkButton(actions, text="✕", width=32, height=26,
                      fg_color=C.INPUT_COLOR, hover_color=C.CRITICAL_RED,
                      font=fonts.F(11), text_color=C.CRITICAL_RED,
                      command=lambda d=db: self._delete_db(d["id"])).pack(side="left", padx=2)

    def _test_connection(self, db: dict):
        # WHAT: opens a small pop-up that tries to connect to the chosen monitored database,
        #       shows success/failure, and saves the result into db_connections.connection_status.
        # INPUTS: db - the row dict (needs "id", "db_type", "host", "port", "database").
        # READS: db_connections (password is decrypted). WRITES: db_connections.connection_status
        #        ("CONNECTED" or "NOT CONNECTED"). Network: connects to the monitored database.
        # CALLED BY: the "Test" button in _db_row.
        # A modal pop-up window (grab_set = the user must close it before using the main window).
        win = ctk.CTkToplevel(self)
        win.title("Testing Connection...")
        win.geometry("420x200")
        win.configure(fg_color=config.CARD_COLOR)
        win.grab_set()
        lbl = ctk.CTkLabel(win, text="🔄 Connecting...",
                            font=fonts.F(13), text_color=config.TEXT_PRIMARY)
        lbl.pack(expand=True)

        def _run():
            # Runs in a background thread (started below) so the pop-up stays responsive.
            from app.connectors import test_connection
            from app.config import decrypt_password
            from app.database import DbConnection
            with get_session() as session:
                # Load this database's saved record to get the username and encrypted password.
                dbc = session.query(DbConnection).filter_by(id=db["id"]).first()
                if not dbc:
                    win.after(0, lambda: lbl.configure(text="DB not found.", text_color=config.CRITICAL_RED))
                    return
                # Turn the stored encrypted password back into the real one.
                pw = decrypt_password(dbc.encrypted_password)
                # Extra options (service_name, auth_source ...) as a dict.
                extra = dbc.get_additional_params()
            # NOTE (observed, not changed): `dbc.username` is read below AFTER the `with` block has
            #      committed and closed the session. SQLAlchemy normally expires attributes on
            #      commit, so this line could raise a "DetachedInstanceError" on some setups.
            success, msg = test_connection(db["db_type"], db["host"], db["port"],
                                            db["database"], dbc.username, pw, extra)
            # Update DB status
            # Save the outcome so the list and cards can show it.
            with get_session() as session:
                dbc2 = session.query(DbConnection).filter_by(id=db["id"]).first()
                if dbc2:
                    dbc2.connection_status = "CONNECTED" if success else "NOT CONNECTED"
                    session.commit()

            # Show the result in the pop-up (UI changes must go through win.after(0, ...)).
            color = config.SUCCESS_GREEN if success else config.CRITICAL_RED
            icon = "✅" if success else "❌"
            win.after(0, lambda: lbl.configure(text=f"{icon} {msg}", text_color=color))
            # Refresh the list half a second later so the new status appears.
            self.after(500, self._load_databases)

        # Start the connection test in the background, then add a Close button to the pop-up.
        threading.Thread(target=_run, daemon=True).start()
        ctk.CTkButton(win, text="Close", command=win.destroy).pack(pady=8)

    def _toggle_agent(self, db_id: int, start: bool):
        # WHAT: starts or stops the monitoring agent (background worker) of one database.
        # INPUTS: db_id - id in db_connections; start - True to start, False to stop.
        # AFFECTS: the agent manager in app/agents.py (not directly the DB table); then reloads the list.
        # CALLED BY: the "▶ Start" / "⏹ Stop" buttons in _db_row.
        def _run():
            # Background thread body (agent start/stop can take a moment).
            from app.agents import start_agent, stop_agent
            if start:
                start_agent(db_id)
            else:
                stop_agent(db_id)
            self.after(500, self._load_databases)
        threading.Thread(target=_run, daemon=True).start()

    def _open_ai_chat(self, db_id: int):
        # WHAT: remembers which database to chat about, then switches to the "AI DBA Chat" screen.
        # WRITES: app_config key "ai_chat_db_id" (through config.set_in_db) - the AI chat panel
        #         reads it to pre-select this database.
        # CALLED BY: the "Ask AI" button in _db_row.
        # Store selected db in app config so AI panel can pick it up
        from app.config import config as cfg
        cfg.set_in_db("ai_chat_db_id", str(db_id))
        # Navigate to AI DBA Chat
        # winfo_toplevel() = the main application window; it provides navigate_to() (ui/app_window.py).
        parent = self.winfo_toplevel()
        if hasattr(parent, 'navigate_to'):
            parent.navigate_to("AI DBA Chat")

    def _delete_db(self, db_id: int):
        # WHAT: asks the user to type DELETE, then "removes" the database by setting
        #       db_connections.is_active = False (a soft delete: the row stays in the file but
        #       every screen hides it). Then reloads the list.
        # INPUTS: db_id - id in db_connections. CALLED BY: the "✕" button in _db_row.
        # NOTE (observed, not changed): this does not stop a running agent for that database
        #      and writes no audit log entry.
        # CTkInputDialog = small pop-up with a text box; get_input() waits and returns the text.
        dialog = ctk.CTkInputDialog(text="Type 'DELETE' to confirm removal of this database:",
                                     title="Confirm Delete")
        if dialog.get_input() == "DELETE":
            # run_db_write runs the given function through the app's serialized DB-write helper.
            from app.config import run_db_write
            def _write():
                from app.database import DbConnection
                with get_session() as session:
                    db = session.query(DbConnection).filter_by(id=db_id).first()
                    if db:
                        db.is_active = False
                        session.commit()
            run_db_write(_write)
            self.after(300, self._load_databases)

    def _edit_db(self, db: dict):
        # WHAT: opens the wizard in "edit" mode for this database. CALLED BY: the "✎" button.
        self._open_wizard(edit_db=db)

    def _open_wizard(self, edit_db=None):
        # WHAT: opens the add/edit wizard window. INPUTS: edit_db - a row dict to edit, or None to add new.
        # on_save=self._load_databases makes the list refresh after the wizard saves.
        # CALLED BY: "+ Add Database" button (edit_db=None) and _edit_db.
        DBWizard(self, on_save=self._load_databases, edit_db=edit_db)


class DBWizard(ctk.CTkToplevel):
    """3-step wizard: Type → Folder → Connection Details.

    WHAT: a pop-up window to add a new monitored database (or edit an existing one).
    STEPS: 0 = choose database type, 1 = choose the folder/project, 2 = type host/port/user/password
           (with Test Connection and Save buttons).
    MAIN METHODS: _show_step, _step_type/_step_folder/_step_details, _test, _save, _nav_buttons.
    WRITES (on Save): table db_connections (insert or update); audit log entry "DB_SAVED".
    """
    def __init__(self, parent, on_save, edit_db=None):
        # INPUTS: parent - the DatabasePanel; on_save - function to call after saving (reload list);
        #         edit_db - dict of the database being edited, or None for "add new".
        super().__init__(parent)
        self.on_save = on_save
        self.edit_db = edit_db
        # self.step = current wizard step number; self.data = answers collected so far
        # (keys "db_type", "folder_id").
        self.step = 0
        self.data = {}
        self.title("Add Database" if not edit_db else "Edit Database")
        self.geometry("560x500")
        self.configure(fg_color=config.CARD_COLOR)
        # Make the wizard modal (blocks interaction with the main window until closed).
        self.grab_set()
        self._show_step(0)

    def _show_step(self, step: int):
        # WHAT: clears the window and draws the given step (progress bar, title, step content).
        # INPUTS: step - 0, 1 or 2. CALLED BY: __init__ and the Next/Back buttons.
        # Destroy everything currently in the window before drawing the new step.
        for w in self.winfo_children():
            w.destroy()
        self.step = step
        C = config

        # Progress bar
        # A thin grey track with a red bar inside; width grows 1/3, 2/3, 3/3 of 560 px.
        prog = ctk.CTkFrame(self, fg_color=C.INPUT_COLOR, height=4, corner_radius=0)
        prog.pack(fill="x")
        pct = (step + 1) / 3
        ctk.CTkFrame(prog, fg_color=C.PRIMARY_RED,
                     height=4, width=int(560 * pct), corner_radius=0).pack(side="left")

        steps = ["1. Select Type", "2. Select Folder", "3. Connection Details"]
        ctk.CTkLabel(self, text=steps[step],
                     font=fonts.F(16, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(pady=16)

        # Draw the content of the chosen step.
        if step == 0:
            self._step_type()
        elif step == 1:
            self._step_folder()
        elif step == 2:
            self._step_details()

    def _step_type(self):
        # WHAT: step 1 - radio buttons to choose Oracle, SQL Server or MongoDB.
        # AFFECTS: screen; the choice is read in _next_type. CALLED BY: _show_step(0).
        C = config
        frame = ctk.CTkFrame(self, fg_color="transparent")
        frame.pack(fill="both", expand=True, padx=30)

        ctk.CTkLabel(frame, text="Select database technology:",
                     font=fonts.F(12), text_color=C.TEXT_SECONDARY).pack(pady=8)

        # (label shown, value stored in db_connections.db_type)
        types = [("🔶 Oracle", "oracle"), ("🔷 Microsoft SQL Server", "mssql"),
                 ("🍃 MongoDB", "mongodb")]
        # type_var holds the selected radio value (pre-filled when coming back from a later step).
        self.type_var = ctk.StringVar(value=self.data.get("db_type", ""))

        for label, value in types:
            ctk.CTkRadioButton(frame, text=label, variable=self.type_var, value=value,
                               font=fonts.F(13),
                               text_color=C.TEXT_PRIMARY,
                               fg_color=C.PRIMARY_RED).pack(anchor="w", pady=8)

        # Only a Next button on the first step (no Back).
        self._nav_buttons(back=None, next_fn=lambda: self._next_type())

    def _next_type(self):
        # WHAT: remembers the chosen type and moves to step 2. Does nothing if nothing is selected.
        # CALLED BY: Next button of step 1.
        val = self.type_var.get()
        if not val:
            return
        self.data["db_type"] = val
        self._show_step(1)

    def _step_folder(self):
        # WHAT: step 2 - lists the folders/projects from the `folders` table as radio buttons so
        #       the user picks where this database belongs ("/ (Root)" = none).
        # READS: table folders (Folder), in a background thread via run_in_thread.
        # CALLED BY: _show_step(1).
        C = config
        # folder_var = selected radio value; folder_id_map translates that value -> real folder id.
        self.folder_var = ctk.StringVar(value="")
        self.folder_id_map = {}

        outer = ctk.CTkFrame(self, fg_color="transparent")
        outer.pack(fill="both", expand=True, padx=30)
        ctk.CTkLabel(outer, text="Select parent project:",
                     font=fonts.F(12), text_color=C.TEXT_SECONDARY).pack(pady=8)
        # Temporary "Loading..." label, removed once folders have arrived.
        loading = ctk.CTkLabel(outer, text="⏳ Loading projects...",
                               font=fonts.F(11), text_color=C.TEXT_SECONDARY)
        loading.pack(pady=8)

        frame = ctk.CTkScrollableFrame(outer, fg_color="transparent")
        frame.pack(fill="both", expand=True)

        self._nav_buttons(back=lambda: self._show_step(0),
                          next_fn=lambda: self._next_folder())

        # run_in_thread(widget, work_fn, done_fn): runs work_fn in a background thread and then
        # calls done_fn(result) on the UI thread.
        from app.config import run_in_thread
        def _fetch():
            # Background part: read all folders sorted by path.
            from app.database import Folder
            from app.database import get_session
            with get_session() as session:
                folders = session.query(Folder).order_by(Folder.path).all()
                # Return plain tuples: (id as text, name, path, depth). Depth = number of "/" - 1,
                # used to indent sub-folders.
                return [(str(f.id), f.name, f.path, f.path.count("/") - 1) for f in folders]

        def _done(folders):
            # UI part: remove the loading label and create one radio button per folder.
            loading.destroy()
            # Value "0" = Root = no folder (None).
            self.folder_id_map["0"] = None
            rb = ctk.CTkRadioButton(frame, text="/ (Root)", variable=self.folder_var,
                                     value="0", text_color=C.TEXT_PRIMARY, fg_color=C.PRIMARY_RED)
            rb.pack(anchor="w", pady=4)
            for fid, fname, fpath, depth in folders:
                # Indent with two spaces per depth level.
                indent = "  " * depth
                rb = ctk.CTkRadioButton(frame, text=f"{indent}{fname} ({fpath})",
                                         variable=self.folder_var, value=fid,
                                         text_color=C.TEXT_PRIMARY, fg_color=C.PRIMARY_RED)
                rb.pack(anchor="w", pady=2)
                self.folder_id_map[fid] = int(fid)

        run_in_thread(self, _fetch, _done)

    def _next_folder(self):
        # WHAT: saves the chosen folder id (None if root/nothing selected) and goes to step 3.
        # CALLED BY: Next button of step 2.
        val = self.folder_var.get()
        self.data["folder_id"] = self.folder_id_map.get(val)
        self._show_step(2)

    def _step_details(self):
        # WHAT: step 3 - builds the form (name, host, port, database, username, password and
        #       extra fields for Oracle / MongoDB) plus Back, Test Connection and Save buttons.
        # NOTE (observed, not changed): when editing, Username is not pre-filled (empty) and
        #      is required by _save, so the user must retype it; a blank password keeps the old one.
        # CALLED BY: _show_step(2).
        C = config
        # Database type chosen in step 1 (fallback "mssql").
        db_type = self.data.get("db_type", "mssql")

        frame = ctk.CTkScrollableFrame(self, fg_color="transparent")
        frame.pack(fill="both", expand=True, padx=30)

        # Default (host, port, database name) per type, used to pre-fill the form.
        defaults = {
            "oracle": ("", 1521, ""),
            "mssql": ("", 1433, "master"),
            "mongodb": ("", 27017, "admin")
        }
        def_host, def_port, def_db = defaults.get(db_type, ("", 1433, ""))

        # When editing, existing values come from self.edit_db; otherwise `ed` is empty.
        ed = self.edit_db or {}
        # Each entry: (label, initial text, is_password). Password fields display dots.
        fields = [
            ("Connection Name", ed.get("name", ""), False),
            ("Hostname / IP", ed.get("host", def_host), False),
            ("Port", str(ed.get("port", def_port)), False),
            ("Database / Service Name", ed.get("database", def_db), False),
            ("Username", "", False),
            ("Password", "", True),
        ]
        # Type-specific extra fields (stored in the additional_params JSON).
        if db_type == "oracle":
            fields.append(("Service Name (if different from DB name)", "", False))
        if db_type == "mongodb":
            fields.append(("Auth Source (default: admin)", "admin", False))
            fields.append(("Connection String (optional, overrides above)", "", False))

        # self.entries maps each label -> its text box so _get_entry() can read values later.
        self.entries = {}
        for label, default, is_pw in fields:
            ctk.CTkLabel(frame, text=label, font=fonts.F(11),
                         text_color=C.TEXT_SECONDARY, anchor="w").pack(fill="x", pady=(6, 1))
            e = ctk.CTkEntry(frame, show="●" if is_pw else "",
                              height=36, fg_color=C.INPUT_COLOR,
                              border_color=C.BORDER_COLOR, text_color=C.TEXT_PRIMARY)
            # Put the initial text into the box (position 0 = start).
            e.insert(0, default)
            e.pack(fill="x")
            self.entries[label] = e

        # Message line under the form: shows "Testing...", success or error text.
        self.test_label = ctk.CTkLabel(frame, text="", font=fonts.F(11),
                                        text_color=C.TEXT_SECONDARY, wraplength=450)
        self.test_label.pack(pady=8)

        # Buttons
        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(fill="x", padx=30, pady=12)
        # Back -> step 2; Test Connection -> self._test; Save -> self._save.
        ctk.CTkButton(btn_frame, text="← Back", width=100, height=36,
                      fg_color=C.INPUT_COLOR, hover_color=C.BORDER_COLOR,
                      command=lambda: self._show_step(1)).pack(side="left")
        ctk.CTkButton(btn_frame, text="Test Connection", width=140, height=36,
                      fg_color=C.INFO_BLUE, hover_color="#2563EB",
                      command=self._test).pack(side="left", padx=8)
        ctk.CTkButton(btn_frame, text="Save", width=100, height=36,
                      fg_color=C.PRIMARY_RED, hover_color=C.PRIMARY_RED_HOVER,
                      command=self._save).pack(side="right")

    def _get_entry(self, key_fragment: str) -> str:
        # WHAT: finds a form field whose label CONTAINS key_fragment (case-insensitive) and
        #       returns its text with spaces trimmed. RETURNS "" if no such field.
        # EXAMPLE: _get_entry("Hostname") reads the "Hostname / IP" box.
        # CALLED BY: _test and _save.
        for k, e in self.entries.items():
            if key_fragment.lower() in k.lower():
                return e.get().strip()
        return ""

    def _test(self):
        # WHAT: tries to connect using the values currently typed in the form (nothing is saved).
        # AFFECTS: shows the result in self.test_label; network call to the monitored database
        #          in a background thread.
        # NOTE (observed, not changed): int(self._get_entry("Port")) is outside any try/except,
        #      so non-numeric text in the Port box raises an error in the button handler.
        # CALLED BY: the "Test Connection" button.
        self.test_label.configure(text="🔄 Testing...", text_color=config.TEXT_SECONDARY)
        db_type = self.data["db_type"]
        # Read every field now (on the UI thread) - widgets must not be read from the thread.
        host = self._get_entry("Hostname")
        # `or "1433"` = use 1433 if the box is empty.
        port = int(self._get_entry("Port") or "1433")
        database = self._get_entry("Database")
        username = self._get_entry("Username")
        password = self._get_entry("Password")
        # extra = additional options dict (same logic as _save).
        extra = {}
        if db_type == "oracle":
            sn = self._get_entry("Service Name (if")
            if sn:
                extra["service_name"] = sn
        if db_type == "mongodb":
            auth = self._get_entry("Auth Source")
            conn_str = self._get_entry("Connection String")
            if auth:
                extra["auth_source"] = auth
            if conn_str:
                extra["connection_string"] = conn_str

        def _run():
            # Background thread: do the slow connection attempt, then update the label on the UI thread.
            from app.connectors import test_connection
            success, msg = test_connection(db_type, host, port, database, username, password, extra)
            color = config.SUCCESS_GREEN if success else config.CRITICAL_RED
            icon = "✅" if success else "❌"
            self.after(0, lambda: self.test_label.configure(
                text=f"{icon} {msg}", text_color=color))

        threading.Thread(target=_run, daemon=True).start()

    def _save(self):
        # WHAT: validates the form and saves it: INSERTS a new row into db_connections, or UPDATES
        #       the row being edited. The password is stored encrypted. Then closes the wizard and
        #       refreshes the list.
        # WRITES: table db_connections (name, db_type, host, port, database_name, username,
        #         encrypted_password, folder_id, additional_params, is_active); audit log "DB_SAVED".
        # NOTE (observed, not changed): the audit action "DB_SAVED" does not start with any prefix in
        #      _CATEGORY_PREFIXES (app/database.py), so it is categorised as "System".
        # CALLED BY: the "Save" button.
        from app.config import encrypt_password
        from app.database import DbConnection
        from app.security import log_action

        # Read all form values (trimmed text).
        db_type = self.data["db_type"]
        name = self._get_entry("Connection Name")
        host = self._get_entry("Hostname")
        port_str = self._get_entry("Port")
        database = self._get_entry("Database")
        username = self._get_entry("Username")
        password = self._get_entry("Password")

        # Required: everything except password. all([...]) is False if any value is empty.
        if not all([name, host, port_str, database, username]):
            self.test_label.configure(text="Please fill all required fields.", text_color=config.WARNING_ORANGE)
            return

        # Build the extra options dict (same rules as _test) -> stored as JSON in additional_params.
        extra = {}
        if db_type == "oracle":
            sn = self._get_entry("Service Name (if")
            if sn:
                extra["service_name"] = sn
        if db_type == "mongodb":
            auth = self._get_entry("Auth Source")
            conn_str = self._get_entry("Connection String")
            if auth:
                extra["auth_source"] = auth
            if conn_str:
                extra["connection_string"] = conn_str

        # The port must be a whole number.
        try:
            port = int(port_str)
        except ValueError:
            self.test_label.configure(text="Invalid port number.", text_color=config.CRITICAL_RED)
            return

        from app.config import run_db_write
        # Copy values into local variables so the _write function below can use them.
        edit_db = self.edit_db
        folder_id = self.data.get("folder_id")
        extra_json = json.dumps(extra)

        def _write():
            # Runs through run_db_write (background, serialized DB writes).
            with get_session() as session:
                if edit_db:
                    # EDIT: load the existing row and overwrite its fields.
                    db = session.query(DbConnection).filter_by(id=edit_db["id"]).first()
                    if db:
                        db.name = name; db.host = host; db.port = port
                        db.database_name = database; db.username = username
                        # Only replace the stored password if a new one was typed.
                        if password:
                            db.encrypted_password = encrypt_password(password)
                        db.folder_id = folder_id
                        db.additional_params = extra_json
                else:
                    # ADD: create a new DbConnection row and queue it with session.add().
                    db = DbConnection(
                        name=name, db_type=db_type, host=host, port=port,
                        database_name=database, username=username,
                        encrypted_password=encrypt_password(password),
                        folder_id=folder_id, additional_params=extra_json,
                        is_active=True
                    )
                    session.add(db)
                # Write the change to the file, then record it in the Audit Log.
                session.commit()
                log_action("DB_SAVED", f"name={name} type={db_type} host={host}")

        run_db_write(_write)
        # Refresh the Databases list shortly after, then close the wizard window.
        self.after(200, self.on_save)
        self.destroy()

    def _nav_buttons(self, back, next_fn):
        # WHAT: draws the bottom button row for steps 1 and 2: optional "← Back" and "Next →".
        # INPUTS: back - function for Back (None = no Back button); next_fn - function for Next.
        # CALLED BY: _step_type and _step_folder.
        C = config
        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(fill="x", padx=30, pady=16)
        if back:
            ctk.CTkButton(btn_frame, text="← Back", width=100, height=36,
                          fg_color=C.INPUT_COLOR, hover_color=C.BORDER_COLOR,
                          command=back).pack(side="left")
        ctk.CTkButton(btn_frame, text="Next →", width=100, height=36,
                      fg_color=C.PRIMARY_RED, hover_color=C.PRIMARY_RED_HOVER,
                      command=next_fn).pack(side="right")
