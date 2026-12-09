"""
ui/app_window.py -- the MAIN WINDOW of DBWatch Pro (sidebar + top bar + panel area).

PURPOSE:
    Builds the window the user sees after logging in. It has a left-hand sidebar with
    one button per screen, a thin top bar showing the current screen title, and a big
    content area where the chosen screen ("panel") is loaded. Clicking a sidebar button
    swaps the panel shown in the content area.

WHERE IT FITS:
    UI layer. This is the "shell" around every screen (Databases, Alerts, RCA Reports,
    AI DBA Chat, Agents, Health Checks, Schedules, Users & Roles, Audit Log, Settings).
    The individual screens live in their own ui/*_panel.py files.

IMPORTS (our files):
    app.fonts        -- fonts.F(size, weight) gives a font that respects the user's font-size setting.
    app.config       -- `config` object: colors, app name and version.
    app.security     -- get_current_user() (who is logged in) and permission helpers used to
                        hide sidebar items the user's role may not open. Also (imported inside
                        functions) _get_user_permissions, invalidate_session, log_action.
    app.agents       -- start_all_enabled_agents (imported inside _start_agents) to start
                        background monitoring agents after the window opens.
    ui.*_panel       -- the panels named in PANEL_MAP are loaded by name at runtime (lazily).

IMPORTS (packages):
    customtkinter (ctk) -- modern-looking Tkinter widgets (frames, buttons, labels, the main window).
    importlib / threading / traceback / sys / os -- standard library, imported inside the
                        functions that need them (see comments there).

USED BY:
    main.py (on_login_success creates AppWindow(user_data)).
    Panels call parent.navigate_to(...) (alert_panel, database_panel) and settings_panel
    calls app.rebuild_ui(...).

TOUCHES:
    Reads the logged-in user's permissions (local SQLite via app.security).
    Writes an audit-log row on LOGOUT (via log_action -> table audit_log).
    Starts background threads (agents). Restarts the whole program on logout.
    No network calls of its own.

IF YOU WANT TO CHANGE ...
    - Add a new screen: create ui/<name>_panel.py with a panel class, add an entry to
      PANEL_MAP (label -> "module:ClassName") AND a row to NAV_ITEMS (icon, label, permission).
    - Rename a sidebar label: change it in BOTH NAV_ITEMS and PANEL_MAP (they must match).
    - Change window size: see geometry()/minsize() in AppWindow.__init__.
    - Change which screen opens first: edit AppWindow._default_panel.
"""
# Main GUI toolkit; every widget below is a ctk.* object.
import customtkinter as ctk
# fonts.F(size, weight) -> font scaled by the user's font-size preference.
from app import fonts
# Shared settings object: colors (C.CARD_COLOR etc.), APP_NAME, APP_VERSION.
from app.config import config
# get_current_user -> dict like {"username":..., "role":...}; has_permission is imported
# but not used in this file (NOTE: observed, not changed).
from app.security import get_current_user, has_permission


# ============================================================================
# SECTION: formerly ui/sidebar.py
# This section defines the left-hand navigation bar: the list of menu items
# (NAV_ITEMS) and the Sidebar widget that draws them.
# ============================================================================
# NAV_ITEMS: the sidebar menu, in display order.
# Each tuple is (icon, label shown on the button, permission name required to see it).
# READ BY: Sidebar._build. The label must match a key in PANEL_MAP below.
# Users whose role lacks the permission don't see the item (ADMINISTRATOR sees all).
NAV_ITEMS = [
    ("🗄️", "Databases",        "manage_databases"),
    ("🔔", "Alerts",           "view_alerts"),
    ("🔍", "RCA Reports",      "view_rca"),
    ("🤖", "AI DBA Chat",      "use_ai_chat"),
    ("⚙️", "Agents",           "manage_agents"),
    ("✅", "Health Checks",    "manage_health_checks"),
    ("🕐", "Schedules",        "manage_scheduling"),
    ("👥", "Users & Roles",    "manage_users"),
    ("🧾", "Audit Log",        "view_audit_log"),
    ("⚙️", "Settings",         "manage_settings"),
]


class Sidebar(ctk.CTkFrame):
    """The left navigation bar (220 px wide).

    Main methods:
        _build()      draw logo, menu buttons, user name and logout button
        _navigate()   highlight the clicked button and tell the main window to switch panel
        _logout()     record the logout and restart the program
        set_active()  select a menu item from code (used for the default screen)
    """

    def __init__(self, parent, on_navigate):
        # WHAT: creates the sidebar frame and remembers the callback to run on clicks.
        # INPUTS: parent = the window to place it in; on_navigate = function(label) to call
        #         when a menu button is clicked (AppWindow._navigate).
        # CALLED BY: AppWindow._build.
        C = config
        # Call the parent class (CTkFrame) constructor to create the actual frame.
        super().__init__(parent, width=220, fg_color=C.CARD_COLOR,
                         corner_radius=0)
        # Stop the frame from shrinking/growing to fit its children, keeping width=220.
        self.pack_propagate(False)
        self.on_navigate = on_navigate
        # Label of the currently highlighted menu item (None until one is chosen).
        self._active = None
        # Dict label -> button widget, filled in _build (only items the user may see).
        self._buttons = {}
        self._build()

    def _build(self):
        # WHAT: creates all widgets inside the sidebar (logo, menu buttons, user info, logout).
        # AFFECTS: screen only. Reads the user's permissions from the local database once.
        # CALLED BY: __init__.
        C = config
        # Logo
        # A dark strip at the top holding the app name.
        logo = ctk.CTkFrame(self, fg_color=C.BG_COLOR, height=60, corner_radius=0)
        logo.pack(fill="x")          # fill="x" = stretch across the full width
        logo.pack_propagate(False)   # keep the fixed height of 60
        # Text label "DBWatch Pro"; side="left" places it at the left edge of the strip.
        ctk.CTkLabel(logo, text="DBWatch Pro",
                     font=fonts.F(16, "bold"),
                     text_color=C.PRIMARY_RED).pack(side="left", padx=16, pady=16)

        # Separator
        # A 1-pixel high line used as a divider.
        ctk.CTkFrame(self, height=1, fg_color=C.BORDER_COLOR).pack(fill="x")

        # Nav items
        # A scrollable area so the menu still works if the window is short.
        nav_frame = ctk.CTkScrollableFrame(self, fg_color="transparent",
                                            scrollbar_button_color=C.BORDER_COLOR)
        nav_frame.pack(fill="both", expand=True, pady=8)

        # Who is logged in (dict with "username" and "role", or None).
        user = get_current_user()
        # Load all permissions once (single DB read) rather than one query per nav item
        # Lazy import (inside the function) avoids a circular import at start-up.
        from app.security import _get_user_permissions
        user_perms = _get_user_permissions()
        # Create one button per menu item the user is allowed to see.
        for icon, label, perm in NAV_ITEMS:
            # Skip items whose permission the user lacks, unless they are an ADMINISTRATOR.
            if perm not in user_perms and user and user.get("role") != "ADMINISTRATOR":
                continue
            btn = ctk.CTkButton(
                nav_frame,
                text=f"  {icon}  {label}",
                anchor="w",                   # left-align the text inside the button
                height=40,
                fg_color="transparent",       # transparent until it becomes the active item
                text_color=C.TEXT_SECONDARY,
                hover_color=C.INPUT_COLOR,
                font=fonts.F(12),
                corner_radius=6,
                # `l=label` is the "default argument trick": it freezes the current label for
                # this button. Without it every button would use the LAST label of the loop.
                command=lambda l=label: self._navigate(l)
            )
            btn.pack(fill="x", padx=8, pady=1)
            # Remember the button so _navigate can recolor it later.
            self._buttons[label] = btn

        # Bottom: user info + logout
        ctk.CTkFrame(self, height=1, fg_color=C.BORDER_COLOR).pack(fill="x")
        bottom = ctk.CTkFrame(self, fg_color="transparent", height=70)
        bottom.pack(fill="x")
        bottom.pack_propagate(False)

        # Text such as "admin  [ADMINISTRATOR]"; "Unknown" if nobody is logged in.
        user_info = f"{user['username']}  [{user['role']}]" if user else "Unknown"
        ctk.CTkLabel(bottom, text=user_info, font=fonts.F(10),
                     text_color=C.TEXT_SECONDARY, wraplength=180).pack(side="left", padx=12)
        # Power-icon button on the right; clicking it runs self._logout.
        ctk.CTkButton(bottom, text="⏻", width=32, height=32,
                      fg_color=C.INPUT_COLOR, hover_color=C.CRITICAL_RED,
                      text_color=C.TEXT_PRIMARY, font=fonts.F(14),
                      command=self._logout, corner_radius=6).pack(side="right", padx=8)

    def _navigate(self, label: str):
        # WHAT: highlights the clicked menu button (red) and un-highlights the previous one,
        #       then asks the main window to show the matching panel.
        # INPUTS: label = menu text, e.g. "Alerts".
        # AFFECTS: button colors; triggers AppWindow._navigate(label).
        # CALLED BY: a menu button click, or set_active().
        C = config
        # Reset the previously active button to its normal look.
        if self._active and self._active in self._buttons:
            self._buttons[self._active].configure(
                fg_color="transparent", text_color=C.TEXT_SECONDARY)
        self._active = label
        # Paint the new active button red with white text.
        if label in self._buttons:
            self._buttons[label].configure(
                fg_color=C.PRIMARY_RED, text_color="white")
        # Tell the main window to swap panels.
        self.on_navigate(label)

    def _logout(self):
        # WHAT: logs the user out and restarts the whole application (shows login again).
        # WRITES: audit_log row with action "LOGOUT" (via log_action). Clears the session.
        # CALLED BY: the power-icon button at the bottom of the sidebar.
        # Lazy imports so security code loads only when needed.
        from app.security import invalidate_session, get_current_user
        from app.security import log_action
        user = get_current_user()
        if user:
            log_action("LOGOUT", f"user={user['username']}", username=user["username"])
        # Forget the login session.
        invalidate_session()
        # Restart app
        # sys.executable = the Python program; sys.argv = how the app was started.
        # os.execl REPLACES the running process with a fresh copy (so nothing after it runs).
        import sys, os
        os.execl(sys.executable, sys.executable, *sys.argv)

    def set_active(self, label: str):
        # WHAT: selects a menu item from code, as if the user had clicked it.
        # CALLED BY: AppWindow (default screen, navigate_to, rebuild_ui).
        self._navigate(label)


# ============================================================================
# SECTION: formerly ui/app_window.py
# This section holds PANEL_MAP (which screen belongs to which menu label) and the
# AppWindow class (the main window itself).
# ============================================================================
# PANEL_MAP: menu label -> "python.module.path:ClassName" of the panel to show.
# READ BY: AppWindow._load_panel, which imports the module only when first needed
# (lazy loading = faster start-up). Add new screens here and in NAV_ITEMS.
PANEL_MAP = {
    "Databases":     "ui.database_panel:DatabasePanel",
    "Alerts":        "ui.alert_panel:AlertPanel",
    "RCA Reports":   "ui.rca_panel:RCAPanel",
    "AI DBA Chat":   "ui.ai_dba_chat_panel:AIDBAchatPanel",
    "Agents":        "ui.agent_panel:AgentPanel",
    "Health Checks": "ui.health_check_panel:HealthCheckPanel",
    "Schedules":     "ui.schedule_panel:SchedulePanel",
    "Users & Roles": "ui.users_roles_panel:UsersRolesPanel",
    "Audit Log":     "ui.audit_log_panel:AuditLogPanel",
    "Settings":      "ui.settings_panel:SettingsPanel",
}


class AppWindow(ctk.CTk):
    """The main application window (1400x820, minimum 1100x700).

    Main methods:
        _build / _build_topbar  create sidebar, top bar and panel area
        _navigate / _load_panel switch the visible screen
        _default_panel          decide the first screen
        navigate_to             let panels switch screens
        rebuild_ui              redraw sidebar/top bar after a font or theme change
        _start_agents           start monitoring agents in the background
    """

    def __init__(self, user_data: dict):
        # WHAT: creates the main window and schedules the first screen and the agents.
        # INPUTS: user_data = dict with at least "username" and "role" (from login).
        # CALLED BY: main.py after a successful login.
        # Create the real window (CTk constructor).
        super().__init__()
        self.user_data = user_data
        C = config
        # Window title bar text, e.g. "DBWatch Pro v4.x — admin [ADMINISTRATOR]".
        self.title(f"{C.APP_NAME} v{C.APP_VERSION} — {user_data['username']} [{user_data['role']}]")
        self.geometry("1400x820")      # starting size in pixels
        self.minsize(1100, 700)        # user cannot shrink the window below this
        self.configure(fg_color=C.BG_COLOR)
        # The panel (or loading placeholder) currently shown, and an unused cache dict.
        # NOTE (observed, not changed): _panel_cache is never used anywhere.
        self._current_panel = None
        self._panel_cache = {}
        self._build()
        # Default panel: "Databases" (the old Dashboard was merged into it).
        # If this user's role cannot see Databases in the sidebar, open the
        # first item they CAN see instead.
        # self.after(ms, fn) = "run fn once after ms milliseconds" without freezing the UI.
        # The lambda delays the call so the window is fully drawn first.
        self.after(100, lambda: self.sidebar.set_active(self._default_panel()))
        # Start agents in background
        self.after(2000, self._start_agents)

    def _build(self):
        # WHAT: creates sidebar (left), top bar and empty panel area (right).
        # CALLED BY: __init__ and rebuild_ui.
        self.sidebar = Sidebar(self, on_navigate=self._navigate)
        self.sidebar.pack(side="left", fill="y")   # glued to the left, full height

        # Main content area
        # Everything right of the sidebar lives in this frame.
        self.content = ctk.CTkFrame(self, fg_color=config.BG_COLOR, corner_radius=0)
        self.content.pack(side="left", fill="both", expand=True)

        # Top bar
        self._build_topbar()

        # Panel area
        # Empty frame where the chosen screen is placed by _load_panel.
        self.panel_area = ctk.CTkFrame(self.content, fg_color=config.BG_COLOR, corner_radius=0)
        self.panel_area.pack(fill="both", expand=True)

    def _build_topbar(self):
        # WHAT: draws the 50 px bar above the panels: screen title (left), status text (right).
        # NOTE: "System Ready" is a fixed text; it is not updated from real system state.
        # CALLED BY: _build.
        C = config
        topbar = ctk.CTkFrame(self.content, fg_color=C.CARD_COLOR,
                               height=50, corner_radius=0)
        topbar.pack(fill="x")
        topbar.pack_propagate(False)

        # Title label; its text is changed in _navigate when you switch screens.
        self.topbar_title = ctk.CTkLabel(topbar, text="Databases",
                                          font=fonts.F(16, "bold"),
                                          text_color=C.TEXT_PRIMARY)
        self.topbar_title.pack(side="left", padx=20)

        # Status indicator
        self.status_label = ctk.CTkLabel(topbar, text="● System Ready",
                                          font=fonts.F(11),
                                          text_color=C.SUCCESS_GREEN)
        self.status_label.pack(side="right", padx=20)

        # 1-pixel divider line under the top bar.
        ctk.CTkFrame(self.content, height=1, fg_color=C.BORDER_COLOR).pack(fill="x")

    def _navigate(self, label: str):
        # WHAT: switches to another screen: sets the title, removes the old panel and shows a
        #       "Loading..." placeholder, then loads the real panel a moment later.
        # INPUTS: label = menu label (key of PANEL_MAP).
        # AFFECTS: screen only.
        # CALLED BY: Sidebar._navigate (via the on_navigate callback).
        self.topbar_title.configure(text=label)

        # Remove current panel
        if self._current_panel:
            try:
                # pack_forget hides it; destroy frees it (stops its timers/widgets).
                self._current_panel.pack_forget()
                self._current_panel.destroy()
            except Exception:
                pass   # ignore errors if it was already gone
            self._current_panel = None

        # Unknown label: nothing to show.
        if label not in PANEL_MAP:
            return

        # Show instant loading placeholder so UI never appears frozen
        C = config
        placeholder = ctk.CTkFrame(self.panel_area, fg_color=C.BG_COLOR)
        placeholder.pack(fill="both", expand=True)
        ctk.CTkLabel(placeholder, text=f"⏳  Loading {label}...",
                     font=fonts.F(13),
                     text_color=C.TEXT_SECONDARY).pack(expand=True)
        self._current_panel = placeholder
        self.update_idletasks()   # flush so placeholder appears immediately

        # Load actual panel on next event-loop tick (keeps UI responsive)
        # Lambda passes label/placeholder to _load_panel after 10 ms.
        self.after(10, lambda: self._load_panel(label, placeholder))

    def _load_panel(self, label: str, placeholder):
        # WHAT: imports the panel's module, creates the panel and shows it in place of the
        #       placeholder. If anything fails, shows a red error message instead.
        # INPUTS: label = menu label; placeholder = the "Loading..." frame to replace.
        # AFFECTS: screen. The panel's own code may read/write the database.
        # CALLED BY: self.after(...) in _navigate.
        # If user navigated away before we got here, skip
        # (a newer click has put a different widget in _current_panel).
        if self._current_panel is not placeholder:
            return
        # PANEL_MAP value looks like "ui.alert_panel:AlertPanel": split into file path and class name.
        module_path, class_name = PANEL_MAP[label].split(":")
        try:
            import importlib
            # Import the module by its text name, then fetch the class from it by name.
            module = importlib.import_module(module_path)
            PanelClass = getattr(module, class_name)
            # Remove the placeholder, then create the real panel inside the panel area.
            placeholder.pack_forget()
            placeholder.destroy()
            panel = PanelClass(self.panel_area)
            panel.pack(fill="both", expand=True)
            self._current_panel = panel
        except Exception as e:
            # Panel failed to load: clean up the placeholder and show the error text.
            try:
                placeholder.pack_forget()
                placeholder.destroy()
            except Exception:
                pass
            err = ctk.CTkLabel(self.panel_area,
                               text=f"Failed to load panel '{label}': {e}",
                               text_color=config.CRITICAL_RED,
                               font=fonts.F(12))
            err.pack(pady=40)
            self._current_panel = err
            # Also print the full error trace to the console for debugging.
            import traceback
            traceback.print_exc()

    def _default_panel(self) -> str:
        """Panel to open first: Databases, or the first sidebar item this user can see."""
        # WHAT: picks the first screen. RETURNS: a menu label string.
        # CALLED BY: __init__ and rebuild_ui.
        # self.sidebar._buttons only contains items this user is allowed to see.
        buttons = self.sidebar._buttons
        if "Databases" in buttons or not buttons:
            return "Databases"
        # next(iter(dict)) = the first key of the dict.
        return next(iter(buttons))

    def navigate_to(self, panel_name: str, **kwargs):
        """Navigate programmatically from any panel."""
        # INPUTS: panel_name = menu label. **kwargs is accepted but ignored.
        # CALLED BY: alert_panel and database_panel (e.g. jump to "RCA Reports" / "AI DBA Chat").
        self.sidebar.set_active(panel_name)

    def rebuild_ui(self, keep_panel: str = None):
        """Rebuild sidebar + topbar so a changed font-size preference
        (or theme) applies instantly, without needing an app restart.
        Called from Settings -> Appearance after Save."""
        # INPUTS: keep_panel = label to re-open afterwards (Settings passes "Settings").
        # AFFECTS: destroys and recreates the sidebar, top bar and panel area.
        # Work out which screen to return to.
        active = keep_panel or self.sidebar._active or self._default_panel()
        try:
            self.sidebar.pack_forget()
            self.sidebar.destroy()
        except Exception:
            pass
        try:
            self.content.pack_forget()
            self.content.destroy()
        except Exception:
            pass
        self._current_panel = None
        # Build everything again using the new fonts/colors.
        self._build()
        self.after(50, lambda: self.sidebar.set_active(active))

    def _start_agents(self):
        # WHAT: starts monitoring agents for every database that has an enabled schedule.
        # AFFECTS: runs app.agents.start_all_enabled_agents in a background thread
        #          (reads table schedules; agents then connect to the monitored databases).
        # CALLED BY: self.after(2000, ...) in __init__ (2 seconds after the window opens).
        try:
            from app.agents import start_all_enabled_agents
            import threading
            # daemon=True: the thread will not stop the program from exiting.
            threading.Thread(target=start_all_enabled_agents, daemon=True).start()
        except Exception as e:
            # Errors are silently ignored here.
            pass
