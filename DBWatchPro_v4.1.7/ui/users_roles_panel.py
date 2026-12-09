"""
ui/users_roles_panel.py  --  the "Users & Roles" screen.

PURPOSE:
    Lets an administrator manage who can log in to DBWatch Pro. The screen has three tabs:
    "Users" (list, add, edit, enable/disable users), "Roles & Permissions" (read-only view of
    which permissions each role has) and "Audit Log" (a small read-only list of the last 200
    entries of the old audit_log table). Adding/editing a user happens in a pop-up window
    (UserDialog, defined at the bottom of this file).

WHERE IT FITS:
    UI layer. One of the sidebar screens ("Users & Roles"). The main window creates it through the
    PANEL_MAP table in ui/app_window.py. The bigger, filterable audit screen is a separate file
    (ui/audit_log_panel.py).

IMPORTS (our files):
    app.fonts    - F() gives scaled font sizes so text follows the user's font-size setting.
    app.config   - `config` (colors), run_in_thread (read data in the background, then update the
                   screen), run_db_write (fire-and-forget background database write).
    app.database - get_session() opens a database session; User, Role and AuditLog are the table
                   models (imported lazily inside functions).
    app.security - (lazy, in UserDialog._save) hash_password turns a typed password into a safe hash.

IMPORTS (packages):
    json             - the roles table stores its permission list as JSON text; json.loads turns it into a list.
    customtkinter (ctk) - the GUI toolkit (frames, labels, buttons, tabs, scrollable areas, pop-up windows).
    datetime         - (lazy, in UserDialog._save) timestamp for a newly created user.

USED BY:
    ui/app_window.py (PANEL_MAP entry "Users & Roles" -> "ui.users_roles_panel:UsersRolesPanel").

TOUCHES:
    READS  table users (model User), table roles (model Role), table audit_log (model AuditLog).
    WRITES table users: is_active (Enable/Disable button); username, full_name, email, role_id,
           password_hash (Edit dialog); a whole new row (Add dialog).
    No files, no network, no environment variables.

IF YOU WANT TO CHANGE ...:
    - the user table columns: edit the header list in _build_users_tab AND the row widgets in _render_users
      (keep the pixel widths of both in step so columns line up).
    - the list of permissions shown for each role: edit ALL_PERMS in _render_roles (it is a fixed
      list in this file, not read from the database).
    - the fields in the add/edit user form: edit the `fields` list in UserDialog._build_form and the
      matching reads in UserDialog._save.
    - roles cannot be created/edited here yet; the Roles tab is display only.
"""
# Standard library: turns the JSON text stored in roles.permissions_json into a Python list.
import json
# The GUI toolkit; every widget below (ctk.CTkFrame, CTkLabel, CTkButton...) comes from here.
import customtkinter as ctk
# Font helper: fonts.F(size, weight) returns a font scaled to the user's size setting.
from app import fonts
# config = colors object; run_in_thread = do slow work in the background then call a UI function;
# run_db_write = save something to the database in the background.
from app.config import config, run_in_thread, run_db_write
# get_session() opens a short-lived database session (used with `with`).
from app.database import get_session


# ============================================================================
# SECTION: formerly ui/panels/users_roles_panel.py
# This section holds the whole screen (UsersRolesPanel) and the Add/Edit user pop-up (UserDialog).
# ============================================================================
# WHAT: the Users & Roles screen (a frame the main window places in its content area).
# MAIN METHODS: _build (creates the 3 tabs), _build_users_tab/_load_users/_render_users (user list),
#               _add_user/_edit_user/_toggle_user (user actions), _build_roles_tab/_render_roles
#               (permission matrix), _build_audit_tab (small audit list).
class UsersRolesPanel(ctk.CTkFrame):
    def __init__(self, parent):
        # WHAT: creates the frame itself (dark background, square corners) and builds the tabs.
        # INPUTS: parent - the main window's content area. CALLED BY: ui/app_window.py when the sidebar item is clicked.
        # `super().__init__` runs the normal CTkFrame setup first.
        super().__init__(parent, fg_color=config.BG_COLOR, corner_radius=0)
        self._build()

    def _build(self):
        # WHAT: creates the tab strip (Users / Roles & Permissions / Audit Log) and fills each tab.
        # CALLED BY: __init__. AFFECTS: screen layout only; each _build_*_tab starts its own data load.
        # C is just a short alias for the config object (holds all the colors).
        C = config
        # CTkTabview = a widget with clickable tabs; .add("name") creates a tab and returns its frame.
        tabs = ctk.CTkTabview(self, fg_color=C.CARD_COLOR,
                               segmented_button_fg_color=C.INPUT_COLOR,
                               segmented_button_selected_color=C.PRIMARY_RED)
        # pack(fill="both", expand=True) = stretch the tab area to fill all available space.
        tabs.pack(fill="both", expand=True, padx=12, pady=12)
        # Fill each tab with its own content; each helper receives the empty tab frame.
        self._build_users_tab(tabs.add("Users"))
        self._build_roles_tab(tabs.add("Roles & Permissions"))
        self._build_audit_tab(tabs.add("Audit Log"))

    # ── Users ─────────────────────────────────────────────────

    def _build_users_tab(self, parent):
        # WHAT: builds the "Users" tab: a title + "Add User" button, a column-header strip and an
        #       empty scrollable list that _load_users() then fills.
        # INPUTS: parent - the tab frame. CALLED BY: _build.
        C = config
        # Top bar holding the title (left) and the Add button (right).
        tb = ctk.CTkFrame(parent, fg_color="transparent")
        tb.pack(fill="x", pady=(0, 8))
        # Title text, packed to the left edge of the bar.
        ctk.CTkLabel(tb, text="User Management",
                     font=fonts.F(13, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(side="left")
        # "+ Add User" button, packed to the right edge. Click -> self._add_user opens the empty form.
        ctk.CTkButton(tb, text="+ Add User", width=100, height=32,
                      fg_color=C.PRIMARY_RED, hover_color=C.PRIMARY_RED_HOVER,
                      font=fonts.F(11),
                      command=self._add_user).pack(side="right")

        # Column-header strip. pack_propagate(False) stops it shrinking to fit its labels, so the
        # fixed height=34 is kept.
        hdr = ctk.CTkFrame(parent, fg_color=C.INPUT_COLOR, height=34, corner_radius=4)
        hdr.pack(fill="x")
        hdr.pack_propagate(False)
        # One header label per column; (name, width in pixels). Widths must match the row widgets
        # created in _render_users so the columns line up.
        for col, w in [("Username", 160), ("Full Name", 180), ("Role", 130),
                        ("Status", 90), ("Last Login", 140), ("Actions", 160)]:
            ctk.CTkLabel(hdr, text=col, font=fonts.F(10, "bold"),
                         text_color=C.TEXT_SECONDARY, width=w, anchor="w").pack(side="left", padx=6)

        # Scrollable area that will hold one row per user (rows are added by _render_users).
        self.users_scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        self.users_scroll.pack(fill="both", expand=True)
        # Start loading the users right away.
        self._load_users()

    def _load_users(self):
        # WHAT: shows a "Loading..." label, then reads all users in a BACKGROUND thread and hands
        #       the rows to _render_users on the UI thread.
        # READS: table users (User) and table roles (Role, only to turn role_id into a role name).
        # AFFECTS: nothing is written. CALLED BY: _build_users_tab, and (as the on_save callback)
        #          after UserDialog saves, and after Enable/Disable.
        # NOTE: the "Loading..." label is destroyed later by _render_users (it clears all children).
        ctk.CTkLabel(self.users_scroll, text="⏳ Loading...",
                     font=fonts.F(10),
                     text_color=config.TEXT_SECONDARY).pack(pady=8)

        # _fetch runs in the background thread (so the window never freezes).
        def _fetch():
            # Lazy imports (inside the function) keep screen start-up fast and avoid circular imports.
            from app.database import User
            from app.database import Role
            # Open a short-lived database session; it closes automatically when the `with` block ends.
            with get_session() as session:
                # SELECT * FROM users (all users, including disabled ones).
                users = session.query(User).all()
                # rows = plain dicts, safe to use after the session is closed.
                rows = []
                for u in users:
                    # Look up this user's role row by id (one small query per user) to get its name.
                    role = session.query(Role).filter_by(id=u.role_id).first()
                    # Copy only what the screen needs into a dict. "—" if the role is missing,
                    # "Never" if the user has never logged in.
                    rows.append({
                        "id": u.id, "username": u.username,
                        "full_name": u.full_name or "",
                        "role": role.name if role else "—",
                        "is_active": u.is_active,
                        "last_login": u.last_login.strftime("%m/%d %H:%M") if u.last_login else "Never"
                    })
                return rows

        # Run _fetch in the background; when it returns, call self._render_users(rows) on the UI thread.
        run_in_thread(self, _fetch, self._render_users)

    def _render_users(self, rows):
        # WHAT: draws one row per user inside the scrollable list.
        # INPUTS: rows - list of dicts made by _load_users._fetch.
        # AFFECTS: screen only. CALLED BY: run_in_thread (after the background read finishes).
        C = config
        # Remove everything currently in the list (old rows and the "Loading..." label).
        for w in self.users_scroll.winfo_children():
            w.destroy()

        for u in rows:
            # One card-like row for this user, fixed 44px high.
            row = ctk.CTkFrame(self.users_scroll, fg_color=C.CARD_COLOR,
                               corner_radius=6, height=44)
            row.pack(fill="x", pady=2)
            row.pack_propagate(False)

            # Cells from left to right: username, full name (cut to 22 chars), role, status, last login.
            ctk.CTkLabel(row, text=u["username"], font=fonts.F(11, "bold"),
                         text_color=C.TEXT_PRIMARY, width=160, anchor="w").pack(side="left", padx=10)
            ctk.CTkLabel(row, text=u["full_name"][:22], font=fonts.F(10),
                         text_color=C.TEXT_SECONDARY, width=180, anchor="w").pack(side="left")
            ctk.CTkLabel(row, text=u["role"], font=fonts.F(10),
                         text_color=C.INFO_BLUE, width=130).pack(side="left")
            # Status dot colour: green when the account is active, red when disabled.
            sc = C.SUCCESS_GREEN if u["is_active"] else C.CRITICAL_RED
            ctk.CTkLabel(row, text=f"● {'Active' if u['is_active'] else 'Disabled'}",
                         font=fonts.F(10), text_color=sc, width=90).pack(side="left")
            ctk.CTkLabel(row, text=u["last_login"], font=fonts.F(10),
                         text_color=C.TEXT_SECONDARY, width=140).pack(side="left")

            # Frame at the right edge of the row holding the Edit and Disable/Enable buttons.
            acts = ctk.CTkFrame(row, fg_color="transparent")
            acts.pack(side="right", padx=6)
            # Edit button. `lambda uid=u["id"]:` copies THIS row's id into the lambda now; without
            # that trick every button would use the id of the last row in the loop.
            ctk.CTkButton(acts, text="Edit", width=50, height=28,
                          fg_color=C.INPUT_COLOR, hover_color=C.BORDER_COLOR,
                          font=fonts.F(10),
                          command=lambda uid=u["id"]: self._edit_user(uid)).pack(side="left", padx=2)
            # Button text/colour depends on the current state. Click -> _toggle_user(id, new_state)
            # where new_state is the opposite of the current is_active value (`not a`).
            lbl = "Disable" if u["is_active"] else "Enable"
            ctk.CTkButton(acts, text=lbl, width=60, height=28,
                          fg_color=C.WARNING_ORANGE if u["is_active"] else C.SUCCESS_GREEN,
                          hover_color="#C2410C" if u["is_active"] else "#16A34A",
                          font=fonts.F(10),
                          command=lambda uid=u["id"], a=u["is_active"]: self._toggle_user(uid, not a)
                          ).pack(side="left", padx=2)

    def _add_user(self):
        # WHAT: opens the pop-up form with empty fields to create a new user.
        # CALLED BY: the "+ Add User" button. on_save=self._load_users refreshes the list after saving.
        UserDialog(self, on_save=self._load_users)

    def _edit_user(self, user_id):
        # WHAT: opens the pop-up form pre-filled with an existing user (looked up by user_id).
        # CALLED BY: the "Edit" button on a row.
        UserDialog(self, on_save=self._load_users, user_id=user_id)

    def _toggle_user(self, user_id, active):
        # WHAT: enables or disables a user account (a disabled user cannot log in).
        # INPUTS: user_id - users.id; active - True to enable, False to disable.
        # WRITES: table users, column is_active, for that one row.
        # CALLED BY: the Disable/Enable button on a row.
        # _write runs in a background thread via run_db_write.
        def _write():
            from app.database import User
            with get_session() as session:
                # SELECT the first user whose id matches.
                u = session.query(User).filter_by(id=user_id).first()
                if u:
                    u.is_active = active
                    # commit() saves the change permanently.
                    session.commit()
        run_db_write(_write)
        # Wait 0.3 s (300 ms) so the background write can finish, then reload the list.
        # NOTE (observed, not changed): this is a fixed delay, not a real "write finished" signal.
        self.after(300, self._load_users)

    # ── Roles ─────────────────────────────────────────────────

    def _build_roles_tab(self, parent):
        # WHAT: builds the "Roles & Permissions" tab: shows a loading label, reads all roles in the
        #       background, then replaces the label with the permission matrix (_render_roles).
        # READS: table roles (Role): id, name, description, permissions_json. WRITES: nothing.
        # CALLED BY: _build.
        C = config
        lbl = ctk.CTkLabel(parent, text="⏳ Loading roles...",
                            font=fonts.F(11),
                            text_color=C.TEXT_SECONDARY)
        lbl.pack(pady=20)

        # Background thread: read the roles table.
        def _fetch():
            from app.database import Role
            with get_session() as session:
                roles = session.query(Role).all()
                # Return simple tuples: (id, name, description, list of permission names).
                # permissions_json is text like '["view_alerts", ...]'; "[]" is used if it is empty.
                return [(r.id, r.name, r.description or "",
                         json.loads(r.permissions_json or "[]")) for r in roles]

        # UI thread: runs when _fetch finishes. Remove the loading label and draw the roles.
        def _done(data):
            lbl.destroy()
            self._render_roles(parent, data)

        run_in_thread(self, _fetch, _done)

    def _render_roles(self, parent, data):
        # WHAT: draws one card per role showing every permission with a green tick (role has it)
        #       or a grey cross (role does not have it). Display only - nothing can be edited here.
        # INPUTS: parent - the tab frame; data - list of (id, name, description, permissions) tuples.
        # CALLED BY: _build_roles_tab._done.
        C = config
        # Fixed list of every permission name shown in the grid, in display order.
        # NOTE: to show a newly introduced permission, add its name here (the list is not read from the DB).
        ALL_PERMS = [
            "manage_users", "manage_roles", "manage_databases", "manage_folders",
            "manage_agents", "manage_scheduling", "manage_health_checks",
            "manage_ai_config", "manage_settings", "view_audit_log",
            "run_queries", "use_ai_chat", "run_rca", "view_rca",
            "generate_reports", "view_reports", "view_dashboards",
            "view_alerts", "acknowledge_alerts", "manage_security"
        ]
        # Scrollable container for all role cards.
        scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        for role_id, name, desc, perms in data:
            # One card per role.
            frame = ctk.CTkFrame(scroll, fg_color=C.CARD_COLOR, corner_radius=6)
            frame.pack(fill="x", pady=4, padx=4)
            # Card header: role name (red) and its description beside it.
            hdr = ctk.CTkFrame(frame, fg_color="transparent")
            hdr.pack(fill="x", padx=12, pady=(8, 4))
            ctk.CTkLabel(hdr, text=name, font=fonts.F(12, "bold"),
                         text_color=C.PRIMARY_RED).pack(side="left")
            ctk.CTkLabel(hdr, text=desc, font=fonts.F(10),
                         text_color=C.TEXT_SECONDARY).pack(side="left", padx=8)
            # Permission grid, laid out with grid(): 4 permissions per line.
            pf = ctk.CTkFrame(frame, fg_color="transparent")
            pf.pack(fill="x", padx=12, pady=(0, 8))
            for i, perm in enumerate(ALL_PERMS):
                # True if this role's permission list contains this permission.
                has = perm in perms
                # row = i // 4 (whole-number division) and column = i % 4 (remainder) place item i
                # in a grid 4 columns wide.
                ctk.CTkLabel(pf, text=f"{'✓' if has else '✗'} {perm}",
                             font=fonts.F(9),
                             text_color=C.SUCCESS_GREEN if has else C.TEXT_SECONDARY
                             ).grid(row=i // 4, column=i % 4, sticky="w", padx=8, pady=1)

    # ── Audit Log ─────────────────────────────────────────────

    def _build_audit_tab(self, parent):
        # WHAT: builds the "Audit Log" tab: the 200 newest rows of the OLD `audit_log` table
        #       (time, user, action, first 80 chars of details). Read only.
        # READS: table audit_log (model AuditLog). WRITES: nothing.
        # NOTE (observed, not changed): the dedicated "Audit Log" sidebar screen (ui/audit_log_panel.py)
        #       reads a different table (audit_events / AuditEvent), so the two lists can differ.
        # CALLED BY: _build.
        C = config
        ctk.CTkLabel(parent, text="Recent Audit Log (last 200 entries)",
                     font=fonts.F(12, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(anchor="w", pady=(0, 8))

        # Column-header strip (fixed height, labels with fixed pixel widths).
        hdr = ctk.CTkFrame(parent, fg_color=C.INPUT_COLOR, height=32, corner_radius=4)
        hdr.pack(fill="x")
        hdr.pack_propagate(False)
        for col, w in [("Time", 140), ("User", 120), ("Action", 160), ("Details", 400)]:
            ctk.CTkLabel(hdr, text=col, font=fonts.F(10, "bold"),
                         text_color=C.TEXT_SECONDARY, width=w, anchor="w").pack(side="left", padx=6)

        # Scrollable list area, filled later by _done below.
        self._audit_scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        self._audit_scroll.pack(fill="both", expand=True)
        # Temporary "Loading" text (removed by _done).
        ctk.CTkLabel(self._audit_scroll, text="⏳ Loading audit log...",
                     font=fonts.F(10),
                     text_color=C.TEXT_SECONDARY).pack(pady=10)

        # Background thread: read the newest 200 audit_log rows.
        def _fetch():
            from app.database import AuditLog
            with get_session() as session:
                # ORDER BY created_at DESC (newest first) LIMIT 200.
                logs = session.query(AuditLog).order_by(
                    AuditLog.created_at.desc()).limit(200).all()
                # Return tuples (time text, username, action, details cut to 80 chars).
                return [(
                    l.created_at.strftime("%m/%d %H:%M:%S") if l.created_at else "",
                    l.username, l.action, (l.details or "")[:80]
                ) for l in logs]

        # UI thread: clear the list and draw one thin row per log entry.
        def _done(rows):
            for w in self._audit_scroll.winfo_children():
                w.destroy()
            C = config
            for ts, user, action, detail in rows:
                row = ctk.CTkFrame(self._audit_scroll, fg_color=C.CARD_COLOR,
                                   corner_radius=4, height=30)
                row.pack(fill="x", pady=1)
                row.pack_propagate(False)
                # Cells: time, user, action (blue), details.
                ctk.CTkLabel(row, text=ts, font=fonts.F(9),
                             text_color=C.TEXT_SECONDARY, width=140).pack(side="left", padx=6)
                ctk.CTkLabel(row, text=user, font=fonts.F(9),
                             text_color=C.TEXT_PRIMARY, width=120).pack(side="left")
                ctk.CTkLabel(row, text=action, font=fonts.F(9),
                             text_color=C.INFO_BLUE, width=160).pack(side="left")
                ctk.CTkLabel(row, text=detail, font=fonts.F(9),
                             text_color=C.TEXT_SECONDARY, anchor="w").pack(side="left", padx=4)

        # Start the background read; _done draws the rows when it finishes.
        run_in_thread(self, _fetch, _done)


# WHAT: the pop-up window used for BOTH "Add User" (user_id=None) and "Edit User" (user_id given).
# MAIN METHODS: _load_and_build (read roles + user in background), _build_form (draw fields),
#               _save (validate and write to the users table).
# CALLED BY: UsersRolesPanel._add_user / _edit_user.
class UserDialog(ctk.CTkToplevel):
    def __init__(self, parent, on_save, user_id=None):
        # INPUTS: parent - the panel; on_save - function to call after saving (reloads the user list);
        #         user_id - users.id to edit, or None to create a new user.
        super().__init__(parent)
        self.on_save = on_save
        self.user_id = user_id
        # Window title and size depend on add vs edit.
        self.title("Edit User" if user_id else "Add User")
        self.geometry("440x420")
        self.configure(fg_color=config.CARD_COLOR)
        # grab_set() makes this window modal: the main window ignores clicks until it is closed.
        self.grab_set()
        # Maps role name -> role id (filled by _load_and_build); used by the Role drop-down.
        self._role_map = {}
        # Load data in background then build form
        self._load_and_build()

    def _load_and_build(self):
        # WHAT: reads all roles (for the drop-down) and, when editing, the user's current values,
        #       in a background thread; then builds the form on the UI thread.
        # READS: tables roles and users. WRITES: nothing. CALLED BY: __init__.
        def _fetch():
            from app.database import Role
            from app.database import User
            with get_session() as session:
                # Dict comprehension: {"ADMIN": 1, "VIEWER": 3, ...} (name -> id).
                roles = {r.name: r.id for r in session.query(Role).all()}
                udata = {}
                if self.user_id:
                    u = session.query(User).filter_by(id=self.user_id).first()
                    if u:
                        udata = {"username": u.username, "full_name": u.full_name or "",
                                 "email": u.email or "", "role_id": u.role_id}
                return roles, udata

        # UI thread: unpack (roles, user data), remember the roles, then draw the form.
        def _done(result):
            self._role_map, udata = result
            self._build_form(udata)

        run_in_thread(self, _fetch, _done)

    def _build_form(self, user_data):
        # WHAT: draws the four text fields, the Role drop-down and the Save button.
        # INPUTS: user_data - dict of current values when editing, or {} when adding.
        # CALLED BY: _load_and_build._done.
        C = config
        frame = ctk.CTkFrame(self, fg_color="transparent")
        frame.pack(fill="both", expand=True, padx=24, pady=16)

        # (label, starting text, is it a password box?) for each text field.
        fields = [
            ("Username", user_data.get("username", ""), False),
            ("Full Name", user_data.get("full_name", ""), False),
            ("Email", user_data.get("email", ""), False),
            ("Password (leave blank to keep)", "", True),
        ]
        # self.entries maps label -> the entry widget, so _save can read each value by its label.
        self.entries = {}
        for label, default, is_pw in fields:
            ctk.CTkLabel(frame, text=label, font=fonts.F(11),
                         text_color=C.TEXT_SECONDARY, anchor="w").pack(fill="x", pady=(6, 1))
            # Text box; show="●" hides typed characters for the password field.
            e = ctk.CTkEntry(frame, show="●" if is_pw else "",
                             height=34, fg_color=C.INPUT_COLOR,
                             border_color=C.BORDER_COLOR, text_color=C.TEXT_PRIMARY)
            # Put the starting text into the box (position 0 = the beginning).
            e.insert(0, default)
            e.pack(fill="x")
            self.entries[label] = e

        ctk.CTkLabel(frame, text="Role", font=fonts.F(11),
                     text_color=C.TEXT_SECONDARY, anchor="w").pack(fill="x", pady=(6, 1))
        # Pick which role is pre-selected: the user's current role if editing; otherwise the first
        # role in the list (or "VIEWER" if there are no roles). next(...) returns the first match.
        current_role = next((n for n, i in self._role_map.items()
                             if i == user_data.get("role_id")),
                            list(self._role_map.keys())[0] if self._role_map else "VIEWER")
        # StringVar holds the drop-down's current choice; _save reads it with .get().
        self.role_var = ctk.StringVar(value=current_role)
        ctk.CTkOptionMenu(frame, variable=self.role_var,
                          values=list(self._role_map.keys()),
                          fg_color=C.INPUT_COLOR, button_color=C.BORDER_COLOR).pack(fill="x")

        # Save button -> self._save.
        ctk.CTkButton(frame, text="Save", height=38,
                      fg_color=C.PRIMARY_RED, hover_color=C.PRIMARY_RED_HOVER,
                      font=fonts.F(12, "bold"),
                      command=self._save).pack(fill="x", pady=(16, 0))

    def _save(self):
        # WHAT: reads the form, then creates a new user or updates the existing one.
        # WRITES: table users. Edit: username, full_name, email, role_id, and password_hash ONLY if a
        #         new password was typed. Add: a new row (is_active=True, created_at=now in UTC);
        #         a password is required.
        # CALLED BY: the Save button. Then closes the window and asks the panel to reload its list.
        # NOTE (observed, not changed): an empty username, or a new user without a password, makes
        #       the save silently do nothing (no error message), and the window still closes
        #       in the second case.
        # Read each text box (.strip() removes spaces at both ends; password is NOT stripped).
        username = self.entries["Username"].get().strip()
        full_name = self.entries["Full Name"].get().strip()
        email = self.entries["Email"].get().strip()
        password = self.entries["Password (leave blank to keep)"].get()
        # Convert the chosen role name back into its id.
        role_id = self._role_map.get(self.role_var.get())
        # No username -> do nothing (window stays open).
        if not username:
            return

        # _write runs in a background thread via run_db_write.
        def _write():
            from app.database import User
            from app.security import hash_password
            from datetime import datetime
            with get_session() as session:
                if self.user_id:
                    # EDIT: load the existing row and overwrite its fields.
                    u = session.query(User).filter_by(id=self.user_id).first()
                    if u:
                        u.username = username
                        u.full_name = full_name
                        u.email = email
                        u.role_id = role_id
                        # Only change the password if something was typed (blank = keep old one).
                        if password:
                            u.password_hash = hash_password(password)
                else:
                    # ADD: a new user needs a password.
                    if not password:
                        return
                    # Build a new User object; the password is stored only as a hash, never as text.
                    u = User(username=username, full_name=full_name, email=email,
                             password_hash=hash_password(password),
                             role_id=role_id, is_active=True,
                             created_at=datetime.utcnow())
                    # add() queues the new row; commit() below writes it.
                    session.add(u)
                session.commit()

        run_db_write(_write)
        # After 0.3 s ask the panel to reload its user list (gives the write time to finish).
        self.after(300, self.on_save)
        # Close the pop-up window.
        self.destroy()
