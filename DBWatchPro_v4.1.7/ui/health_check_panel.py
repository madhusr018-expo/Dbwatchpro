"""
ui/health_check_panel.py

PURPOSE:
    Builds the "Health Checks" screen. It lists every health check the monitoring agents can run
    (for example "Blocking sessions" or "Tablespace usage"), split into one tab per database type
    (MSSQL, Oracle, MongoDB). Each check has an on/off switch; flipping it saves the new state
    to the database so the agents know whether to run that check.

WHERE IT FITS:
    UI layer. It is the screen shown when you click "Health Checks" in the left sidebar.

IMPORTS (our files):
    app.fonts        - F() scales font sizes according to the user's font-size setting.
    app.config       - `config` (colors/settings), run_in_thread (background read) and
                       run_db_write (background save).
    app.database     - get_session() (opens a DB session) and the HealthCheckDefinition table model.

IMPORTS (packages):
    customtkinter (ctk) - the modern-looking Tkinter widget library used for all windows/buttons/labels.

USED BY:
    ui/app_window.py (PANEL_MAP: "Health Checks" -> "ui.health_check_panel:HealthCheckPanel"; it is
    loaded dynamically with importlib when the sidebar item is clicked).

TOUCHES:
    READS  table health_check_definitions (model HealthCheckDefinition): id, check_name, description,
           severity, category, is_enabled, filtered by db_type.
    WRITES table health_check_definitions: only the is_enabled column, when a switch is toggled.
    No network calls, no files, no environment variables.

IF YOU WANT TO CHANGE ...
    - To add another database type tab: add its name to the list in HealthCheckPanel._build
      (the tab name is lower-cased to match the db_type column stored in the table).
    - To show another column (e.g. threshold_value): add it to the tuple in _fetch, to the loop
      variables in _render_tab, and create a label for it there.
    - To change severity colours: edit the dictionary that sets `sev_color` in _render_tab.
    - New checks themselves are seeded in app/agents.py (health-check definitions), not here.
"""
# WHAT: the widget library used for every on-screen element in this file.
import customtkinter as ctk
# WHAT: font-size scaling helper; fonts.F(11) gives a font tuple sized to the user's setting.
from app import fonts
# WHAT: config = colors/settings; run_in_thread = do slow work off the UI thread then call back;
#       run_db_write = save something to the DB in the background without waiting.
from app.config import config, run_in_thread, run_db_write
# WHAT: get_session() opens a short-lived database session (used with a `with` block).
from app.database import get_session


# ============================================================================
# SECTION: formerly ui/panels/health_check_panel.py
# This whole file is that one screen: a tabbed list of health checks with on/off switches.
# ============================================================================
class HealthCheckPanel(ctk.CTkFrame):
    """
    The Health Checks screen (a frame that fills the main area of the window).
    Main methods:
        _build()              - draws the title and the three database-type tabs.
        _build_tab_loading()  - shows "Loading..." and fetches the checks for one tab in the background.
        _render_tab()         - draws one row (name, description, severity, switch) per check.
        _toggle()             - saves a switch change to the database.
    """

    def __init__(self, parent):
        # WHAT: create the frame inside `parent` (the main panel area) using the app background colour.
        super().__init__(parent, fg_color=config.BG_COLOR, corner_radius=0)
        # Draw the screen contents.
        self._build()

    def _build(self):
        # WHAT: draws the page title and the tab bar (MSSQL / Oracle / MongoDB).
        # CALLED BY: __init__ (once, when the screen opens).
        C = config   # short alias so colour lookups are shorter
        # Title label at the top-left; pack(anchor="w") = stick to the left edge.
        ctk.CTkLabel(self, text="Health Check Configuration",
                     font=fonts.F(15, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(anchor="w", padx=20, pady=16)

        # Tab container; each tab will hold the checks for one database type.
        self.tabs = ctk.CTkTabview(self, fg_color=C.CARD_COLOR,
                                    segmented_button_fg_color=C.INPUT_COLOR,
                                    segmented_button_selected_color=C.PRIMARY_RED)
        # fill="both", expand=True = stretch to use all remaining space.
        self.tabs.pack(fill="both", expand=True, padx=12, pady=8)

        # One tab per supported database type. To add a type, add its name to this list.
        for db_type in ["MSSQL", "Oracle", "MongoDB"]:
            # self.tabs.add(...) creates the tab and returns its inner frame.
            tab = self.tabs.add(db_type)
            # The database stores db_type in lower case ("mssql"), so we pass db_type.lower().
            self._build_tab_loading(tab, db_type.lower())

    def _build_tab_loading(self, parent, db_type: str):
        # WHAT: shows a "Loading..." label in the tab, reads that database type's checks in a
        #       background thread, then replaces the label with the real list.
        # INPUTS: parent = the tab frame; db_type = lower-case type ("mssql", "oracle", "mongodb").
        # READS: table health_check_definitions (see _fetch below).
        # AFFECTS: only the screen; nothing is written.
        # CALLED BY: self._build (once per tab).
        C = config
        # Temporary label so the tab is not blank while data loads.
        lbl = ctk.CTkLabel(parent, text="⏳ Loading...",
                            font=fonts.F(11),
                            text_color=C.TEXT_SECONDARY)
        lbl.pack(pady=20)

        def _fetch():
            # WHAT: runs in a BACKGROUND thread so the window does not freeze.
            # READS: table health_check_definitions (model HealthCheckDefinition), only rows whose
            #        db_type equals this tab's type.
            # RETURNS: a list of plain tuples (not ORM objects, because the session closes at the end
            #          of the `with` block and ORM objects could not be used afterwards).
            # Lazy import (inside the function) keeps start-up fast and avoids circular imports.
            from app.database import HealthCheckDefinition
            # Open a short-lived DB session; it closes automatically when the `with` block ends.
            with get_session() as session:
                # SELECT * FROM health_check_definitions WHERE db_type = <this tab's type>
                checks = session.query(HealthCheckDefinition).filter_by(db_type=db_type).all()
                # Copy only the columns we need into tuples.
                return [(c.id, c.check_name, c.description,
                         c.severity, c.category, c.is_enabled) for c in checks]

        def _done(data):
            # WHAT: runs back on the UI thread once _fetch finishes; removes the "Loading..." label
            #       and draws the rows. INPUTS: data = the list returned by _fetch.
            lbl.destroy()
            self._render_tab(parent, db_type, data)

        # Start _fetch in a background thread; when it finishes, widget.after(0, ...) calls _done
        # on the UI thread (Tkinter widgets must only be touched from the UI thread).
        run_in_thread(self, _fetch, _done)

    def _render_tab(self, parent, db_type: str, data: list):
        # WHAT: draws one row per health check inside a scrollable area in the tab.
        # INPUTS: parent = tab frame; db_type = type name (used in the "no checks" message);
        #         data = list of (id, name, description, severity, category, is_enabled) tuples.
        # AFFECTS: screen only. Each row's switch calls self._toggle when clicked.
        # CALLED BY: _done (inside _build_tab_loading).
        C = config
        # Scrollable container so long lists can be scrolled with the mouse wheel.
        scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        # If the table has no rows for this type, show a message and stop.
        if not data:
            ctk.CTkLabel(scroll, text=f"No health checks defined for {db_type}.",
                         text_color=C.TEXT_SECONDARY,
                         font=fonts.F(11)).pack(pady=20)
            return

        # Loop over each check and unpack the tuple into named variables.
        for chk_id, name, desc, severity, category, is_enabled in data:
            # A "card" row for this check.
            row = ctk.CTkFrame(scroll, fg_color=C.CARD_COLOR, corner_radius=6)
            row.pack(fill="x", pady=2, padx=4)

            # Left side holds the text; the switch goes on the right.
            left = ctk.CTkFrame(row, fg_color="transparent")
            left.pack(side="left", fill="x", expand=True, padx=10, pady=8)

            # Check name (bold) and its description underneath.
            ctk.CTkLabel(left, text=name, font=fonts.F(11, "bold"),
                         text_color=C.TEXT_PRIMARY).pack(anchor="w")
            ctk.CTkLabel(left, text=desc, font=fonts.F(9),
                         text_color=C.TEXT_SECONDARY).pack(anchor="w")

            # Pick a colour for the severity line: Critical = red, High = orange, Warning = amber,
            # anything else = grey (the .get default).
            sev_color = {"Critical": C.CRITICAL_RED, "High": "#FF6600",
                         "Warning": C.WARNING_ORANGE}.get(severity, C.TEXT_SECONDARY)
            ctk.CTkLabel(left, text=f"Severity: {severity}  |  Category: {category}",
                         font=fonts.F(9), text_color=sev_color).pack(anchor="w")

            # BooleanVar holds the switch state (True/False) and starts at the saved is_enabled value.
            var = ctk.BooleanVar(value=is_enabled)
            # The on/off switch. When clicked it calls self._toggle(check id, new state).
            # `lambda i=chk_id, v=var:` is the "default-argument trick": it freezes THIS row's id and
            # variable, otherwise every switch would act on the last row of the loop.
            ctk.CTkSwitch(row, text="", variable=var,
                          onvalue=True, offvalue=False,
                          progress_color=C.SUCCESS_GREEN,
                          command=lambda i=chk_id, v=var: self._toggle(i, v.get())
                          ).pack(side="right", padx=12)

    def _toggle(self, check_id: int, enabled: bool):
        # WHAT: saves a switch change (enabled / disabled) for one health check.
        # INPUTS: check_id = id of the row in health_check_definitions; enabled = True/False.
        # WRITES: table health_check_definitions, column is_enabled, for that one row.
        # AFFECTS: agents that read this table can then run or skip the check.
        # CALLED BY: the CTkSwitch `command` in _render_tab.
        def _write():
            # Runs in a background thread (see run_db_write below).
            from app.database import HealthCheckDefinition
            with get_session() as session:
                # Find the row with this id (first() returns None if it does not exist).
                chk = session.query(HealthCheckDefinition).filter_by(id=check_id).first()
                if chk:
                    chk.is_enabled = enabled
                    # commit() makes the change permanent in the database.
                    session.commit()
        # Fire-and-forget: do the write in a background thread; errors are only logged.
        run_db_write(_write)
