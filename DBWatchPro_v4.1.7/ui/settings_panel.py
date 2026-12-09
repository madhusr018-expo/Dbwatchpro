"""
ui/settings_panel.py  --  the "Settings" screen (3 tabs: AI Configuration, Notifications, Appearance).

PURPOSE:
    Lets the user choose which AI provider the app talks to (and test it), set and test the
    Microsoft Teams webhook address used for alert notifications, and change how the app looks
    (light/dark theme and the text size). Changes to theme and font size are applied to the
    whole app by rebuilding the main window after saving.

WHERE IT FITS:
    UI layer. One of the sidebar screens ("Settings", needs the "manage_settings" permission).
    The main window creates it through the PANEL_MAP table in ui/app_window.py.

IMPORTS (our files):
    app.fonts    - F() gives scaled font sizes; PRESETS / get_scale / set_scale / preset_label_for_scale
                   handle the font-size choice.
    app.config   - `config` (colors, theme helpers, Teams webhook setting, small DB-backed settings) and
                   run_db_write (saves a setting to the database in the background).
    app.ai       - (lazy, inside functions) get_ai_manager() and BACKENDS: which AI provider is active,
                   its test, and which providers are configured.
    app.services - (lazy) send_test_notification() sends a test card to Teams.

IMPORTS (packages):
    threading        - runs the slow "Test" calls (AI / Teams) in the background so the window does not freeze.
    customtkinter (ctk) - the GUI toolkit (frames, labels, buttons, tab view, entry boxes).

USED BY:
    ui/app_window.py (PANEL_MAP entry "Settings" -> "ui.settings_panel:SettingsPanel").

TOUCHES:
    WRITES app_config settings: "ai_backend" (via the AI manager), "teams_webhook_url",
           "ui_theme" (via config.set_theme), "ui_font_scale" (via fonts.set_scale).
    Network: "Test Connection" calls the active AI provider; "Test" (Teams) posts a card to the webhook.
    No tables other than app_config are touched directly by this file.

IF YOU WANT TO CHANGE ...:
    - add a new tab: write a _build_xxx_tab(self, parent) method and add it to the _tab_builders
      dictionary in SettingsPanel._build.
    - add a new font-size choice: edit PRESETS in app/fonts.py (the buttons are created from it).
    - add a new theme: see Config._THEMES and Config.THEME_LABELS in app/config.py.
    - the AI backend list comes from BACKENDS in app/ai.py.
"""
# Standard library: background threads for the Test buttons.
import threading
# The GUI toolkit; every widget below (ctk.CTkFrame, CTkLabel, CTkButton...) comes from here.
import customtkinter as ctk
# Font helper module: fonts.F(size, weight) builds scaled fonts; also holds the font-size presets.
from app import fonts
# config = colors/settings object; run_db_write = save a setting to the DB without blocking the UI.
from app.config import config, run_db_write


# ============================================================================
# SECTION: formerly ui/panels/settings_panel.py
# ============================================================================
# This section holds the whole Settings screen: one class, SettingsPanel, with one build method per tab.
class SettingsPanel(ctk.CTkFrame):
    # WHAT: the Settings screen (a frame the main window places in its content area).
    # MAIN METHODS: _build (creates the tab view), _build_ai_tab / _build_notifications_tab /
    #   _build_appearance_tab (one per tab), _save_backend, _test_ai, _save_teams, _test_teams,
    #   _pick_theme, _pick_font_preset, _save_font_scale.
    def __init__(self, parent):
        # WHAT: creates the frame (background colour from the theme) and builds the tabs.
        # INPUTS: parent - the main window's content area. CALLED BY: the panel router in ui/app_window.py.
        super().__init__(parent, fg_color=config.BG_COLOR, corner_radius=0)
        self._build()

    def _build(self):
        # WHAT: creates the tab bar (AI Configuration / Notifications / Appearance) and the empty tab pages.
        #       Only the first tab's contents are built now; the others are built when first clicked.
        # AFFECTS: only widgets on screen; nothing is read or written in the database here.
        # CALLED BY: __init__.
        C = config
        # Perf fix (v4.1.3): every tab used to be fully built (all widgets
        # constructed, including a full recursive filesystem walk for the
        # Architecture tab) the instant this panel loaded -- regardless of
        # which tab you actually wanted to look at. Since panels are
        # destroyed and rebuilt from scratch on every navigation in this
        # app, that meant visiting Settings paid the full cost of *all
        # seven tabs* every single time, even for a 5-second visit to
        # change one AI setting. Tabs now build lazily the first time you
        # actually click them, and only once per visit (cached).
        # NOTE: the Architecture tab mentioned above (and the other removed tabs) no longer exists;
        #       only 3 tabs remain, but the lazy-building idea is still used.
        # _tab_frames: tab name -> the empty page (frame) created for it.
        self._tab_frames = {}
        # _tabs_built: names of tabs whose contents have already been built (so we build each only once).
        self._tabs_built = set()
        # _tab_builders: tab name -> the method that fills that tab. The ORDER here is the order of the tabs.
        self._tab_builders = {
            "AI Configuration": self._build_ai_tab,
            "Notifications": self._build_notifications_tab,
            "Appearance": self._build_appearance_tab,
        }
        # CTkTabview = a row of tab buttons with a page below. `command` runs every time the user switches tab.
        tabs = ctk.CTkTabview(self, fg_color=C.CARD_COLOR,
                               segmented_button_fg_color=C.INPUT_COLOR,
                               segmented_button_selected_color=C.PRIMARY_RED,
                               command=self._on_tab_change)
        # fill/expand = stretch to use all the free space; padx/pady = empty margin around it.
        tabs.pack(fill="both", expand=True, padx=12, pady=12)
        self._tabs = tabs
        # Create one empty page per tab name and remember it in _tab_frames.
        for name in self._tab_builders:
            self._tab_frames[name] = tabs.add(name)
        # Build only the tab that's actually visible first.
        # next(iter(dict)) = the first key of the dictionary, i.e. "AI Configuration".
        self._build_tab_if_needed(next(iter(self._tab_builders)))

    def _on_tab_change(self):
        # WHAT: runs when the user clicks another tab; builds that tab if it was never shown before.
        # CALLED BY: the CTkTabview `command=` hook set in _build.
        self._build_tab_if_needed(self._tabs.get())

    def _build_tab_if_needed(self, name: str):
        # WHAT: fills a tab's page with widgets the first time only.
        # INPUTS: name - the tab title, e.g. "Notifications".
        # AFFECTS: creates widgets in self._tab_frames[name]; marks the tab as built.
        # CALLED BY: _build (first tab) and _on_tab_change (later tabs).
        # Already built earlier -> nothing to do.
        if name in self._tabs_built:
            return
        self._tabs_built.add(name)
        # Look up the build method for this tab and call it with the tab's empty page.
        builder = self._tab_builders.get(name)
        if builder:
            builder(self._tab_frames[name])

    # ── AI Config ─────────────────────────────────────────────
    # Everything below down to "Notifications" belongs to the "AI Configuration" tab.

    def _build_ai_tab(self, parent):
        # WHAT: builds the AI Configuration tab: a dropdown to pick the AI provider, an info box with
        #       Azure fields, Save / Test buttons and a list showing every provider's status.
        # INPUTS: parent - this tab's empty page.
        # READS: the AI manager (app/ai.py) for the current backend name and each provider's status;
        #        config.AZURE_FOUNDRY_ENDPOINT / _DEPLOYMENT as the starting text of the Azure fields.
        # CALLED BY: _build_tab_if_needed when the tab is first shown.
        C = config
        # A scrollable area so the content can be scrolled if the window is small.
        scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        # Tab heading.
        ctk.CTkLabel(scroll, text="AI Backend Configuration",
                     font=fonts.F(14, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(anchor="w", pady=(0, 12))

        # Lazy import (inside the function) keeps start-up fast and avoids circular imports.
        # mgr = the single AI manager object that knows which provider is active.
        from app.ai import get_ai_manager, BACKENDS
        mgr = get_ai_manager()

        # Dropdown to choose the active provider.
        ctk.CTkLabel(scroll, text="Active AI Backend:",
                     font=fonts.F(11), text_color=C.TEXT_SECONDARY).pack(anchor="w")
        # StringVar = a text value tied to the dropdown; self.backend_var.get() returns the selection.
        # It starts at the provider that is currently active.
        self.backend_var = ctk.StringVar(value=mgr.get_backend_name())
        ctk.CTkOptionMenu(scroll, variable=self.backend_var, values=BACKENDS,
                          width=200, height=36, fg_color=C.INPUT_COLOR,
                          button_color=C.BORDER_COLOR).pack(anchor="w", pady=(2, 12))

        # Box with the Azure fields: (label, starting text, is it a password field?).
        # NOTE (observed, not changed): these three entry boxes are only displayed; nothing reads what
        #   the user types into them, and "Save Backend" below does not save them. Endpoint/deployment/key
        #   come from config (.env / app_config), not from this screen.
        self._setting_section(scroll, "Azure AI Foundry (Primary)",
                               [("Endpoint", config.AZURE_FOUNDRY_ENDPOINT, False),
                                ("Deployment Name", config.AZURE_FOUNDRY_DEPLOYMENT, False),
                                ("API Key (leave blank to use az login)", "", True)])

        # Small status line that the Save / Test buttons fill in (e.g. "Backend set to: azure").
        self.ai_test_label = ctk.CTkLabel(scroll, text="",
                                          font=fonts.F(11),
                                          text_color=C.TEXT_SECONDARY)
        self.ai_test_label.pack(anchor="w", pady=4)

        # Row holding the two buttons side by side.
        btn_row = ctk.CTkFrame(scroll, fg_color="transparent")
        btn_row.pack(anchor="w", pady=8)
        # "Save Backend" -> _save_backend ; side="left" puts the button at the left edge of the row.
        ctk.CTkButton(btn_row, text="💾 Save Backend", width=140, height=36,
                      fg_color=C.PRIMARY_RED, hover_color=C.PRIMARY_RED_HOVER,
                      command=self._save_backend).pack(side="left", padx=4)
        # "Test Connection" -> _test_ai
        ctk.CTkButton(btn_row, text="🔌 Test Connection", width=150, height=36,
                      fg_color=C.INFO_BLUE, hover_color="#2563EB",
                      command=self._test_ai).pack(side="left", padx=4)

        # Heading for the status list.
        ctk.CTkLabel(scroll, text="All AI Backends",
                     font=fonts.F(12, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(anchor="w", pady=(16, 6))
        # One row per provider. get_all_status() returns dicts like {"name", "configured", "active"}.
        for s in mgr.get_all_status():
            row = ctk.CTkFrame(scroll, fg_color=C.CARD_COLOR, corner_radius=6, height=38)
            row.pack(fill="x", pady=2)
            # pack_propagate(False) keeps the row at the fixed height given above.
            row.pack_propagate(False)
            # Provider name in capitals on the left.
            ctk.CTkLabel(row, text=s["name"].upper(), font=fonts.F(11, "bold"),
                         text_color=C.TEXT_PRIMARY, width=100).pack(side="left", padx=10)
            # Green tick if the provider has its key/settings, grey cross otherwise.
            cfg_color = C.SUCCESS_GREEN if s["configured"] else C.TEXT_SECONDARY
            ctk.CTkLabel(row, text="✓ Configured" if s["configured"] else "✗ Not configured",
                         font=fonts.F(10), text_color=cfg_color, width=140).pack(side="left")
            # Red "ACTIVE" marker, right-aligned, on the provider currently in use.
            if s["active"]:
                ctk.CTkLabel(row, text="● ACTIVE", font=fonts.F(10),
                             text_color=C.PRIMARY_RED).pack(side="right", padx=12)

    def _setting_section(self, parent, title, fields):
        # WHAT: draws a rounded box with a title and a label + text-entry pair for each field.
        # INPUTS: parent - where to draw; title - box heading; fields - list of
        #         (label text, starting text, is_password) tuples.
        # AFFECTS: only widgets on screen. The entry boxes are local variables and are not kept, so
        #          their contents cannot be read later (see the NOTE in _build_ai_tab).
        # CALLED BY: _build_ai_tab.
        C = config
        frame = ctk.CTkFrame(parent, fg_color=C.INPUT_COLOR, corner_radius=6)
        frame.pack(fill="x", pady=(0, 10))
        ctk.CTkLabel(frame, text=title, font=fonts.F(11, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(anchor="w", padx=12, pady=(8, 4))
        # Loop over the field tuples, unpacking each into three names.
        for label, default, is_pw in fields:
            ctk.CTkLabel(frame, text=label, font=fonts.F(10),
                         text_color=C.TEXT_SECONDARY).pack(anchor="w", padx=12)
            # show="●" hides typed characters (used for passwords); show="" shows them normally.
            e = ctk.CTkEntry(frame, show="●" if is_pw else "",
                             height=32, fg_color=C.CARD_COLOR, border_color=C.BORDER_COLOR,
                             text_color=C.TEXT_PRIMARY)
            # Pre-fill normal fields; password fields always start empty.
            if not is_pw:
                e.insert(0, default)
            e.pack(fill="x", padx=12, pady=(1, 6))

    def _save_backend(self):
        # WHAT: makes the provider chosen in the dropdown the active one.
        # WRITES: app_config setting "ai_backend" (done inside AIManager.set_backend in app/ai.py).
        # AFFECTS: later AI chat / RCA calls use the new provider; shows a green confirmation line.
        # CALLED BY: the "Save Backend" button.
        from app.ai import get_ai_manager
        get_ai_manager().set_backend(self.backend_var.get())
        self.ai_test_label.configure(
            text=f"✓ Backend set to: {self.backend_var.get()}",
            text_color=config.SUCCESS_GREEN)

    def _test_ai(self):
        # WHAT: checks that the active AI provider answers. The test runs in a BACKGROUND thread
        #       (it can take seconds) and the result is shown in the status line.
        # AFFECTS: network call to the AI provider; nothing is saved.
        # CALLED BY: the "Test Connection" button.
        # Show "Testing..." straight away.
        self.ai_test_label.configure(text="🔄 Testing...", text_color=config.TEXT_SECONDARY)
        def _run():
            # Runs in the background thread. test_connection() returns (ok: bool, message: str).
            from app.ai import get_ai_manager
            success, msg = get_ai_manager().test_connection()
            color = config.SUCCESS_GREEN if success else config.CRITICAL_RED
            # Tkinter widgets may only be changed from the UI thread, so self.after(0, ...) asks the
            # UI thread to apply the result as soon as it is free.
            self.after(0, lambda: self.ai_test_label.configure(
                text=f"{'✅' if success else '❌'} {msg}", text_color=color))
        # daemon=True: the thread will not keep the program alive when the app is closed.
        threading.Thread(target=_run, daemon=True).start()

    # ── Notifications ─────────────────────────────────────────
    # Everything below down to "Appearance" belongs to the "Notifications" tab (Microsoft Teams webhook).

    def _build_notifications_tab(self, parent):
        # WHAT: builds the Notifications tab: one box with the Teams webhook URL entry plus Save and Test buttons.
        # INPUTS: parent - this tab's empty page.
        # READS: config.TEAMS_WEBHOOK_URL as the starting text of the entry box.
        # CALLED BY: _build_tab_if_needed when the tab is first shown.
        C = config
        scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        ctk.CTkLabel(scroll, text="Notification Configuration",
                     font=fonts.F(14, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(anchor="w", pady=(0, 12))

        # Rounded box that holds the Teams settings.
        teams_frame = ctk.CTkFrame(scroll, fg_color=C.INPUT_COLOR, corner_radius=6)
        teams_frame.pack(fill="x", pady=(0, 12))
        ctk.CTkLabel(teams_frame, text="Microsoft Teams Webhook",
                     font=fonts.F(12, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(anchor="w", padx=12, pady=(8, 4))
        ctk.CTkLabel(teams_frame, text="Webhook URL:", font=fonts.F(10),
                     text_color=C.TEXT_SECONDARY).pack(anchor="w", padx=12)
        # Text box for the webhook URL; kept on self so _save_teams can read it. Pre-filled with the saved URL.
        self.teams_entry = ctk.CTkEntry(teams_frame, height=34, fg_color=C.CARD_COLOR,
                                        border_color=C.BORDER_COLOR, text_color=C.TEXT_PRIMARY)
        self.teams_entry.insert(0, config.TEAMS_WEBHOOK_URL)
        self.teams_entry.pack(fill="x", padx=12, pady=4)
        # Status line filled in by Save / Test ("Saved", "Testing...", result message).
        self.teams_test_lbl = ctk.CTkLabel(teams_frame, text="",
                                           font=fonts.F(10),
                                           text_color=C.TEXT_SECONDARY)
        self.teams_test_lbl.pack(anchor="w", padx=12)
        # Row with the two buttons.
        btn_r = ctk.CTkFrame(teams_frame, fg_color="transparent")
        btn_r.pack(anchor="w", padx=12, pady=(4, 10))
        # "Save" -> _save_teams
        ctk.CTkButton(btn_r, text="Save", width=80, height=30,
                      fg_color=C.PRIMARY_RED, hover_color=C.PRIMARY_RED_HOVER,
                      command=self._save_teams).pack(side="left", padx=4)
        # "Test" -> _test_teams
        ctk.CTkButton(btn_r, text="Test", width=80, height=30,
                      fg_color=C.INFO_BLUE, hover_color="#2563EB",
                      command=self._test_teams).pack(side="left", padx=4)

    def _save_teams(self):
        # WHAT: stores the webhook URL typed in the box.
        # WRITES: config.TEAMS_WEBHOOK_URL (in memory, effective immediately) and the app_config
        #         setting "teams_webhook_url" (saved to the database in the background by run_db_write).
        # AFFECTS: later Teams notifications (alerts, RCA reports) post to this URL.
        # CALLED BY: the "Save" button on the Notifications tab.
        # .get() reads the text in the box; .strip() removes spaces at both ends.
        config.TEAMS_WEBHOOK_URL = self.teams_entry.get().strip()
        # lambda = a tiny unnamed function; run_db_write runs it on the database-writer thread.
        run_db_write(lambda: config.set_in_db("teams_webhook_url", config.TEAMS_WEBHOOK_URL))
        self.teams_test_lbl.configure(text="✓ Saved", text_color=config.SUCCESS_GREEN)

    def _test_teams(self):
        # WHAT: sends a test card to the saved webhook, in a BACKGROUND thread, and shows the outcome.
        # AFFECTS: one network POST to Teams; nothing is saved.
        # NOTE: send_test_notification() uses the SAVED setting, so click "Save" first if you just edited the URL.
        # CALLED BY: the "Test" button on the Notifications tab.
        self.teams_test_lbl.configure(text="🔄 Testing...", text_color=config.TEXT_SECONDARY)
        def _r():
            # Background thread. Returns (success: bool, message: str).
            from app.services import send_test_notification
            success, msg = send_test_notification()
            color = config.SUCCESS_GREEN if success else config.CRITICAL_RED
            # Hand the result back to the UI thread (widgets may only be changed there).
            self.after(0, lambda: self.teams_test_lbl.configure(text=msg, text_color=color))
        threading.Thread(target=_r, daemon=True).start()


    # ── Appearance (font size) ───────────────────────────────────
    # Everything below belongs to the "Appearance" tab: theme (dark/light) and font size.

    def _build_appearance_tab(self, parent):
        # WHAT: builds the Appearance tab: a Theme card (one button per theme), a Font Size card
        #       (one button per preset + a live preview line) and a "Save & Apply Font Size" button.
        # INPUTS: parent - this tab's empty page.
        # READS: config.get_theme_name() (current theme), config.THEME_LABELS (button texts),
        #        fonts.get_scale() / fonts.PRESETS (current size and the choices).
        # CALLED BY: _build_tab_if_needed when the tab is first shown.
        C = config
        scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        ctk.CTkLabel(scroll, text="Appearance",
                     font=fonts.F(14, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(anchor="w", pady=(0, 4))
        # Explanation text; wraplength = wrap to a new line after this many pixels.
        ctk.CTkLabel(scroll,
                     text="Controls text size and color theme across the whole "
                          "application (sidebar, tables, dashboards, dialogs).",
                     font=fonts.F(10), text_color=C.TEXT_SECONDARY,
                     wraplength=560, justify="left").pack(anchor="w", pady=(0, 16))

        # ── Theme (v4.1.3) ──────────────────────────────────────────
        # Theme card: rounded box holding the theme buttons.
        theme_card = ctk.CTkFrame(scroll, fg_color=C.CARD_COLOR, corner_radius=8)
        theme_card.pack(fill="x", pady=4)

        ctk.CTkLabel(theme_card, text="Theme", font=fonts.F(12, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(anchor="w", padx=16, pady=(14, 6))
        ctk.CTkLabel(theme_card,
                     text="Two options, like Microsoft Teams: a dark screen with "
                          "white text, or a light screen with black text.",
                     font=fonts.F(9), text_color=C.TEXT_SECONDARY,
                     wraplength=520, justify="left").pack(anchor="w", padx=16, pady=(0, 8))

        # theme_var remembers which theme is currently selected ("dark" or "light").
        self.theme_var = ctk.StringVar(value=C.get_theme_name())
        theme_btn_row = ctk.CTkFrame(theme_card, fg_color="transparent")
        theme_btn_row.pack(anchor="w", padx=16, pady=4)

        # _theme_buttons: theme key -> its button, so _pick_theme can recolour them.
        self._theme_buttons = {}
        # One button per theme. The selected theme's button is red, the others use the input colour.
        for key, label in C.THEME_LABELS.items():
            b = ctk.CTkButton(
                theme_btn_row, text=label, width=260, height=38,
                fg_color=C.PRIMARY_RED if key == self.theme_var.get() else C.INPUT_COLOR,
                hover_color=C.PRIMARY_RED_HOVER,
                font=fonts.F(11, "bold"),
                # `k=key` freezes this loop's value of key inside the lambda; without it every
                # button would use the LAST key of the loop.
                command=lambda k=key: self._pick_theme(k))
            b.pack(side="left", padx=4)
            self._theme_buttons[key] = b

        # Green confirmation line shown after a theme is picked.
        self.theme_status_label = ctk.CTkLabel(theme_card, text="", font=fonts.F(9),
                                                text_color=C.SUCCESS_GREEN)
        self.theme_status_label.pack(anchor="w", padx=16, pady=(10, 16))

        # Font size card.
        card = ctk.CTkFrame(scroll, fg_color=C.CARD_COLOR, corner_radius=8)
        card.pack(fill="x", pady=4)

        ctk.CTkLabel(card, text="Font Size", font=fonts.F(12, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(anchor="w", padx=16, pady=(14, 6))

        # Find which preset name ("Small", "Medium (Default)", ...) matches the saved scale number.
        current_scale = fonts.get_scale()
        self.font_scale_var = ctk.StringVar(
            value=fonts.preset_label_for_scale(current_scale))

        btn_row = ctk.CTkFrame(card, fg_color="transparent")
        btn_row.pack(anchor="w", padx=16, pady=4)

        # _font_preset_buttons: preset label -> its button, so _pick_font_preset can recolour them.
        self._font_preset_buttons = {}
        # One button per preset; fonts.PRESETS is a list of (label, scale) pairs.
        for label, scale in fonts.PRESETS:
            b = ctk.CTkButton(
                btn_row, text=label, width=150, height=34,
                fg_color=C.PRIMARY_RED if label == self.font_scale_var.get() else C.INPUT_COLOR,
                hover_color=C.PRIMARY_RED_HOVER,
                font=fonts.F(10, "bold"),
                # `l=label` freezes the loop value (same trick as `k=key` above).
                command=lambda l=label: self._pick_font_preset(l))
            b.pack(side="left", padx=4)
            self._font_preset_buttons[label] = b

        # Live preview so the person can see the effect before saving
        # A thin 1-pixel-high frame acts as a horizontal divider line.
        ctk.CTkFrame(card, height=1, fg_color=C.BORDER_COLOR).pack(fill="x", padx=16, pady=(14, 10))
        ctk.CTkLabel(card, text="Preview", font=fonts.F(9),
                     text_color=C.TEXT_SECONDARY).pack(anchor="w", padx=16)
        # Sample text whose font size changes when a preset button is clicked (see _pick_font_preset).
        self.font_preview = ctk.CTkLabel(
            card, text="DBWatch Pro — Oracle DB01 is CONNECTED (12 active alerts)",
            font=fonts.F(11), text_color=C.TEXT_PRIMARY)
        self.font_preview.pack(anchor="w", padx=16, pady=(2, 16))

        # Status line shown after saving the font size.
        self.font_status_label = ctk.CTkLabel(scroll, text="", font=fonts.F(10),
                                               text_color=C.SUCCESS_GREEN)
        self.font_status_label.pack(anchor="w", pady=(10, 0))

        # "Save & Apply Font Size" -> _save_font_scale
        ctk.CTkButton(scroll, text="💾 Save & Apply Font Size", height=38, width=220,
                      fg_color=C.PRIMARY_RED, hover_color=C.PRIMARY_RED_HOVER,
                      font=fonts.F(11, "bold"),
                      command=self._save_font_scale).pack(anchor="w", pady=(16, 0))

    def _pick_theme(self, key: str):
        # WHAT: switches the colour theme immediately (no extra Save button needed).
        # INPUTS: key - the theme name, e.g. "dark" or "light".
        # WRITES: app_config setting "ui_theme" (inside config.set_theme), and updates the colours on `config`.
        # AFFECTS: the whole app: after 0.4 s the main window is rebuilt and re-opens the Settings screen
        #          so every widget picks up the new colours.
        # CALLED BY: a theme button on the Appearance tab.
        C = config
        self.theme_var.set(key)
        # Recolour the buttons: the chosen one red, the rest neutral.
        for k, b in self._theme_buttons.items():
            b.configure(fg_color=C.PRIMARY_RED if k == key else C.INPUT_COLOR)
        # Save and apply the theme.
        C.set_theme(key)
        self.theme_status_label.configure(
            text=f"✓ Theme set to '{C.THEME_LABELS[key]}'. Applying across the app…")
        # winfo_toplevel() = the main application window that contains this panel.
        app = self.winfo_toplevel()
        # If the window has a rebuild_ui method (AppWindow does), ask it to redraw after 400 ms
        # so the confirmation text is visible for a moment.
        if hasattr(app, "rebuild_ui"):
            self.after(400, lambda: app.rebuild_ui("Settings"))

    def _pick_font_preset(self, label: str):
        # WHAT: marks a font-size preset as selected and shows it in the preview line. It does NOT save
        #       anything yet - the user must click "Save & Apply Font Size".
        # INPUTS: label - the preset name, e.g. "Large".
        # AFFECTS: only this tab's buttons and the preview label.
        # CALLED BY: a font preset button on the Appearance tab.
        C = config
        self.font_scale_var.set(label)
        # Recolour the buttons: the chosen one red, the rest neutral.
        for l, b in self._font_preset_buttons.items():
            b.configure(fg_color=C.PRIMARY_RED if l == label else C.INPUT_COLOR)
        # Update the preview immediately using a temporary font at the
        # target scale, without touching the persisted global scale yet.
        # dict(list of pairs) turns the PRESETS list into {label: scale}; look up the chosen scale.
        scale = dict(fonts.PRESETS)[label]
        # Base preview size is 11 points times the scale, never smaller than 6.
        size = max(6, round(11 * scale))
        # Imported again under a different name just to build a plain CTkFont (same package as `ctk`).
        import customtkinter as _ctk
        self.font_preview.configure(font=_ctk.CTkFont("Arial", size))

    def _save_font_scale(self):
        # WHAT: saves the selected font-size preset and applies it to the whole app.
        # WRITES: app_config setting "ui_font_scale" (inside fonts.set_scale).
        # AFFECTS: after 0.4 s the main window is rebuilt and re-opens Settings so all text uses the new size.
        # CALLED BY: the "Save & Apply Font Size" button.
        label = self.font_scale_var.get()
        # Convert the preset name to its scale number (e.g. "Large" -> 1.2).
        scale = dict(fonts.PRESETS)[label]
        fonts.set_scale(scale)
        self.font_status_label.configure(
            text=f"✓ Font size set to '{label}'. Applying across the app…")
        # Same rebuild trick as in _pick_theme.
        app = self.winfo_toplevel()
        if hasattr(app, "rebuild_ui"):
            self.after(400, lambda: app.rebuild_ui("Settings"))
