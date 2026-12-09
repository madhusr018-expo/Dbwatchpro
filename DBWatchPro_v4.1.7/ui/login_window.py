"""
ui/login_window.py -- the Sign In screen.

PURPOSE:
    Shows a small window asking for username and password. When the details are correct
    it closes itself and tells main.py to open the main window. When wrong, it shows a
    red error message and lets the user try again.

WHERE IT FITS:
    UI layer. This is the very first screen the user sees when starting DBWatch Pro.

IMPORTS (our files):
    app.fonts     -- fonts.F() gives font sizes scaled by the user's preference.
    app.config    -- `config`: colors, APP_NAME, APP_VERSION.
    app.security  -- authenticate() checks the username/password; log_action() writes
                     LOGIN_SUCCESS / LOGIN_FAILED to the audit log.

IMPORTS (packages):
    customtkinter (ctk) -- the window, labels, text boxes and button.

USED BY:
    main.py (creates LoginWindow(on_success=on_login_success)).

TOUCHES:
    Reads the users table (inside authenticate) and writes audit_log rows (inside log_action).
    No network, no files.

IF YOU WANT TO CHANGE ...
    - Window size: geometry("420x480") in __init__.
    - Texts/labels/colors: edit _build.
    - Login rules (lockout, hashing): not here, see authenticate() in app/security.py.
"""
# Window and widget toolkit.
import customtkinter as ctk
# Font helper (size scaling).
from app import fonts
# Colors and app name/version.
from app.config import config
# authenticate(username, password) -> (success, message, user_data); log_action writes audit rows.
from app.security import authenticate, log_action


# ============================================================================
# SECTION: formerly ui/login_window.py
# The whole login screen: the LoginWindow class below.
# ============================================================================
class LoginWindow(ctk.CTkToplevel):
    """The login popup window.

    Main methods:
        _build()  draw the logo, username/password boxes, error label and button
        _login()  check the entered details (runs on Sign In click or Enter key)
    """

    def __init__(self, on_success):
        # WHAT: creates the window and gives the username box keyboard focus.
        # INPUTS: on_success = function(user_data) called after a good login
        #         (main.py's on_login_success, which opens the main window).
        # CALLED BY: main.py.
        super().__init__()
        self.on_success = on_success
        self.title(f"{config.APP_NAME} — Login")
        self.geometry("420x480")
        self.resizable(False, False)       # fixed size: user cannot resize
        self.configure(fg_color=config.BG_COLOR)
        self._build()
        self.grab_set()   # modal: all keyboard/mouse input goes to this window
        self.lift()       # bring to front
        # After 100 ms put the text cursor in the username box (after the window is drawn).
        self.after(100, lambda: self.entry_user.focus_set())

    def _build(self):
        # WHAT: creates every widget on the login screen.
        # AFFECTS: screen only.
        # CALLED BY: __init__.
        C = config
        # Logo area
        # Bug fix (v4.1.3): this used to position "DB" and "Watch Pro" with
        # .place(relx=0.35)/.place(relx=0.65) -- fixed percentages of the
        # window's width, completely unrelated to how wide the text
        # actually is. That produced an oddly large, inconsistent gap
        # between them (worse at larger font sizes, since the text grows
        # but the relx split doesn't know that). Packing them naturally
        # side-by-side inside a centered container keeps a small, correct
        # gap at any font size.
        # Top banner frame, fixed 100 px high.
        logo_frame = ctk.CTkFrame(self, fg_color=C.CARD_COLOR, corner_radius=0, height=100)
        logo_frame.pack(fill="x")
        logo_frame.pack_propagate(False)
        # Inner container centered in the banner (place = exact position: middle of parent).
        logo_inner = ctk.CTkFrame(logo_frame, fg_color="transparent")
        logo_inner.place(relx=0.5, rely=0.5, anchor="center")
        # "DB" in red and "Watch Pro" in white, side by side.
        ctk.CTkLabel(logo_inner, text="DB", font=fonts.F(36, "bold"),
                     text_color=C.PRIMARY_RED).pack(side="left")
        ctk.CTkLabel(logo_inner, text="Watch Pro", font=fonts.F(28, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(side="left", padx=(6, 0))

        # Form
        # Frame that holds the heading, input boxes and button.
        form = ctk.CTkFrame(self, fg_color="transparent")
        form.pack(fill="both", expand=True, padx=40, pady=30)

        ctk.CTkLabel(form, text="Sign In", font=fonts.F(22, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(pady=(0, 20))

        # Username label + text box (self.entry_user is read in _login).
        ctk.CTkLabel(form, text="Username", font=fonts.F(12),
                     text_color=C.TEXT_SECONDARY, anchor="w").pack(fill="x")
        self.entry_user = ctk.CTkEntry(form, height=40, placeholder_text="Enter username",
                                        fg_color=C.INPUT_COLOR, border_color=C.BORDER_COLOR,
                                        text_color=C.TEXT_PRIMARY, font=fonts.F(12))
        self.entry_user.pack(fill="x", pady=(2, 12))

        # Password label + text box; show="●" hides typed characters.
        ctk.CTkLabel(form, text="Password", font=fonts.F(12),
                     text_color=C.TEXT_SECONDARY, anchor="w").pack(fill="x")
        self.entry_pass = ctk.CTkEntry(form, height=40, show="●",
                                        placeholder_text="Enter password",
                                        fg_color=C.INPUT_COLOR, border_color=C.BORDER_COLOR,
                                        text_color=C.TEXT_PRIMARY, font=fonts.F(12))
        self.entry_pass.pack(fill="x", pady=(2, 20))
        # Pressing Enter inside the password box does the same as clicking Sign In.
        self.entry_pass.bind("<Return>", lambda e: self._login())

        # Empty red label; _login fills it with an error message when needed.
        self.error_label = ctk.CTkLabel(form, text="", font=fonts.F(11),
                                         text_color=C.CRITICAL_RED, wraplength=320)
        self.error_label.pack(pady=(0, 10))

        # The Sign In button; clicking it runs self._login.
        self.btn_login = ctk.CTkButton(form, text="Sign In", height=44,
                                        fg_color=C.PRIMARY_RED, hover_color=C.PRIMARY_RED_HOVER,
                                        font=fonts.F(13, "bold"),
                                        command=self._login)
        self.btn_login.pack(fill="x")

        # Small version text at the bottom.
        ctk.CTkLabel(form, text=f"{config.APP_NAME} v{config.APP_VERSION}",
                     font=fonts.F(10),
                     text_color=C.TEXT_SECONDARY).pack(pady=(20, 0))

    def _login(self):
        # WHAT: validates the typed username/password and either opens the app or shows an error.
        # READS: users table (via authenticate). WRITES: audit_log (LOGIN_SUCCESS / LOGIN_FAILED).
        # AFFECTS: on success the window closes and on_success(user_data) opens the main window.
        # CALLED BY: Sign In button click, or Enter key in the password box.
        # Read what was typed; strip() removes accidental spaces around the username.
        username = self.entry_user.get().strip()
        password = self.entry_pass.get()
        # Both fields are required.
        if not username or not password:
            self.error_label.configure(text="Please enter username and password.")
            return

        # Disable the button so it cannot be clicked twice; update() redraws immediately.
        self.btn_login.configure(state="disabled", text="Signing in...")
        self.update()

        # authenticate returns (True/False, message text, user info dict or None).
        success, message, user_data = authenticate(username, password)
        if success:
            log_action("LOGIN_SUCCESS", f"user={username}", username=username)
            self.destroy()                  # close the login window
            self.on_success(user_data)      # main.py now opens the main window
        else:
            log_action("LOGIN_FAILED", f"user={username} reason={message}", username=username)
            # Show the reason, re-enable the button and clear the password box.
            self.error_label.configure(text=message)
            self.btn_login.configure(state="normal", text="Sign In")
            self.entry_pass.delete(0, "end")
