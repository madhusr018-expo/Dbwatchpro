"""app/config.py

PURPOSE:
    The app's "settings and small tools" file. It holds (1) the Config class: app name/version,
    security limits, file paths, AI/Teams/SMTP settings read from environment variables (.env),
    the UI colours and the dark/light themes, plus a cached reader/writer for the `app_config`
    database table; (2) setup_logger(), which makes log files; (3) encrypt_password /
    decrypt_password for stored database passwords; (4) run_in_thread / run_db_write helpers that
    run slow work in the background so the window does not freeze.

WHERE IT FITS:
    Foundation layer. Almost every other file imports it. The user sees its effects in the
    colours/theme (Settings -> Appearance), the login limits, and the AI/notification defaults
    shown in Settings.

IMPORTS (our files):
    None at the top of the file. (Lazily, inside functions, it imports app.database for
    get_session and AppConfig - done late to avoid a circular import, because app/database.py
    itself imports this file.)

IMPORTS (packages):
    os                       - read environment variables, build file paths, create folders.
    logging                  - Python's standard logging system (setup_logger).
    threading                - start background threads (run_in_thread, run_db_write).
    pathlib.Path             - to work out the project folder (BASE_DIR).
    logging.handlers.RotatingFileHandler - log file that rolls over at 10 MB.
    typing (Callable, Any, Optional) - only type hints, no effect at run time.
    cryptography.fernet      - (lazy import in _get_fernet) symmetric encryption for passwords.
    customtkinter            - (lazy import in apply_theme) to switch light/dark mode.
    datetime                 - (lazy import in set_in_db) timestamp for updated_at.

USED BY:
    config / Config: main.py, app/database.py, app/fonts.py, app/security.py, app/connectors.py,
    app/services.py, app/agents.py, app/ai.py and the ui/*.py files (colours: C.BG_COLOR etc).
    setup_logger: main.py, app/security.py, app/connectors.py, app/services.py, app/agents.py,
    app/ai.py, ui/alert_panel.py, ui/database_panel.py.
    encrypt_password: ui/database_panel.py. decrypt_password: ui/database_panel.py, app/connectors.py.
    run_in_thread / run_db_write: most ui/*_panel.py files (see grep).

TOUCHES:
    READS environment variables (DBWATCH_*, AZURE_*, *_API_KEY, SMTP_*, ...), normally filled by
    main.py's load_dotenv() from the .env file BEFORE this file is imported.
    READS/WRITES table app_config (via get_from_db / set_in_db): e.g. keys "ui_theme".
    WRITES log files in LOG_PATH (dbwatch.log). Creates the folders for the DB, logs and reports.
    No network calls here.

IF YOU WANT TO CHANGE ...:
    - a default setting or add a new one: add a line in class Config reading os.getenv("NAME", default),
      and put NAME=value in .env. Remember the value is read once, when the app starts.
    - theme colours: edit the "dark"/"light" dictionaries in Config._THEMES (and the matching
      defaults just above them); add a new theme by adding a dictionary and a THEME_LABELS entry.
    - where the database/logs/reports are stored: edit DB_PATH / LOG_PATH / REPORTS_PATH.
    - the app version shown in the title bar: edit APP_VERSION.
"""
# os: environment variables and folder/file paths.
import os
# logging: Python's built-in logging system, used by setup_logger().
import logging
# threading: lets us run slow work in a background thread (run_in_thread, run_db_write).
import threading
# Path: used once, to find the project's root folder (BASE_DIR).
from pathlib import Path
# RotatingFileHandler: a log file that starts a new file when it reaches a size limit.
from logging.handlers import RotatingFileHandler
# Type hints only (they document the kind of values; they do not change behaviour).
# NOTE (observed, not changed): `Any` is imported but not used in this file.
from typing import Callable, Any, Optional



# ============================================================================
# SECTION: formerly app/core/config.py
# This section defines the Config class (all settings, colours, themes and the
# app_config table helpers) and creates the one shared object `config = Config()`.
# ============================================================================
class Config:
    # WHAT: one place for every setting. Other files use the shared instance `config`
    #       (created below the class), e.g. config.APP_NAME or config.BG_COLOR.
    # MAIN METHODS: get_theme_name, apply_theme, set_theme, get_db_url, get_from_db, set_in_db.
    # NOTE: values written as os.getenv(...) are read ONCE when this file is first imported,
    #       so changing .env requires restarting the app.
    # Name and version shown in window titles and the startup log.
    APP_NAME = "DBWatch Pro"
    APP_VERSION = "4.1.7"
    # Project root folder: this file is app/config.py, so two folders up.
    BASE_DIR = Path(__file__).parent.parent

    # Security
    # SECRET_KEY: signing secret for login sessions. Set DBWATCH_SECRET_KEY in .env for real use.
    # NOTE (observed, not changed): the built-in fallback is a public placeholder string.
    SECRET_KEY: str = os.getenv("DBWATCH_SECRET_KEY", "change-this-secret-key-32chars!!")
    # ENCRYPTION_KEY: Fernet key used to encrypt saved database passwords (see _get_fernet below).
    ENCRYPTION_KEY: str = os.getenv("DBWATCH_ENCRYPTION_KEY", "")
    # How many hours a login stays valid (read by app/security.py when creating a session).
    SESSION_TIMEOUT_HOURS: int = int(os.getenv("DBWATCH_SESSION_TIMEOUT_HOURS", "8"))
    # Wrong-password tries allowed before the account is locked.
    MAX_LOGIN_ATTEMPTS: int = int(os.getenv("DBWATCH_MAX_LOGIN_ATTEMPTS", "5"))
    # How long (minutes) a locked account stays locked.
    LOCKOUT_MINUTES: int = int(os.getenv("DBWATCH_LOCKOUT_MINUTES", "15"))

    # Admin seed
    # Username/password of the first administrator account created by seed_admin_user() on first start.
    ADMIN_USER: str = os.getenv("DBWATCH_ADMIN_USER", "admin")
    ADMIN_PASS: str = os.getenv("DBWATCH_ADMIN_PASS", "ChangeMe123!")

    # Logging
    # LOG_PATH: folder for log files. Uses %APPDATA% on Windows; on other systems falls back to the home folder.
    LOG_PATH: str = os.path.join(
        os.environ.get("APPDATA", os.path.expanduser("~")), "DBWatchPro", "logs"
    )
    # LOG_LEVEL: INFO, DEBUG, WARNING ... (read by setup_logger).
    LOG_LEVEL: str = os.getenv("DBWATCH_LOG_LEVEL", "INFO")

    # SQLite DB path (hidden from user — just a file)
    # This is the local file that holds ALL app tables (see app/database.py).
    DB_PATH: str = os.path.join(
        os.environ.get("APPDATA", os.path.expanduser("~")), "DBWatchPro", "dbwatch.db"
    )

    # Reports output path
    # Folder where generated PDF/DOCX reports are saved (used by app/services.py).
    REPORTS_PATH: str = os.path.join(
        os.environ.get("APPDATA", os.path.expanduser("~")), "DBWatchPro", "reports"
    )

    # Azure AI Foundry (PRIMARY)
    # Endpoint URL, model deployment name and API key for the main AI provider (used by app/ai.py).
    AZURE_FOUNDRY_ENDPOINT: str = os.getenv(
        "AZURE_FOUNDRY_ENDPOINT",
        "https://ai-foundry-hub-hackathon.services.ai.azure.com/openai/v1"
    )
    AZURE_FOUNDRY_DEPLOYMENT: str = os.getenv("AZURE_FOUNDRY_DEPLOYMENT", "gpt-chat-latest")
    AZURE_FOUNDRY_API_KEY: str = os.getenv("AZURE_FOUNDRY_API_KEY", "")

    # Online AI
    # API keys for optional cloud AI providers. Empty string = not configured. Used by app/ai.py.
    OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "")
    ANTHROPIC_API_KEY: str = os.getenv("ANTHROPIC_API_KEY", "")
    GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "")
    GROQ_API_KEY: str = os.getenv("GROQ_API_KEY", "")
    OPENROUTER_API_KEY: str = os.getenv("OPENROUTER_API_KEY", "")

    # Offline AI
    # Addresses/model of AI servers running on this computer (Ollama / LM Studio). Used by app/ai.py.
    OLLAMA_URL: str = os.getenv("OLLAMA_URL", "http://localhost:11434")
    OLLAMA_MODEL: str = os.getenv("OLLAMA_MODEL", "llama3")
    LM_STUDIO_URL: str = os.getenv("LM_STUDIO_URL", "http://localhost:1234")

    # Teams
    # Microsoft Teams incoming-webhook URL for alert messages (app/services.py). Empty = off.
    TEAMS_WEBHOOK_URL: str = os.getenv("TEAMS_WEBHOOK_URL", "")

    # SMTP
    # Email server settings for alert emails (app/services.py): server, port, login, sender, recipient.
    SMTP_HOST: str = os.getenv("SMTP_HOST", "")
    SMTP_PORT: int = int(os.getenv("SMTP_PORT", "587"))
    SMTP_USER: str = os.getenv("SMTP_USER", "")
    SMTP_PASS: str = os.getenv("SMTP_PASS", "")
    SMTP_SENDER: str = os.getenv("SMTP_SENDER", "dbwatch@yourcompany.com")
    SMTP_ALERT_TO: str = os.getenv("SMTP_ALERT_TO", "")

    # Agent defaults
    # DEFAULT_AGENT_INTERVAL_MINUTES: default minutes between monitoring checks.
    # MAX_METRIC_HISTORY_DAYS: how many days of metric snapshots to keep.
    DEFAULT_AGENT_INTERVAL_MINUTES: int = int(os.getenv("DEFAULT_AGENT_INTERVAL_MINUTES", "5"))
    MAX_METRIC_HISTORY_DAYS: int = int(os.getenv("MAX_METRIC_HISTORY_DAYS", "90"))

    # UI Colors — DigiKey-style dark enterprise (default/dark theme values;
    # these get overridden per-instance by apply_theme() below, which is
    # what makes runtime theme switching work without touching every
    # panel file -- they all just read config.BG_COLOR etc at build time)
    # Meaning: BG = window background, CARD = panels/cards, INPUT = text boxes,
    # BORDER = outlines, PRIMARY_RED(+HOVER) = brand buttons, TEXT_* = text colours,
    # SUCCESS/WARNING/CRITICAL/INFO/PURPLE = status colours, ACCENT = highlight.
    # PRIMARY_RED_HOVER and ACCENT are NOT part of the themes, so they never change.
    BG_COLOR = "#1B1B22"
    CARD_COLOR = "#16161A"
    INPUT_COLOR = "#1E1E24"
    BORDER_COLOR = "#2A2A32"
    PRIMARY_RED = "#CC0000"
    PRIMARY_RED_HOVER = "#AA0000"
    TEXT_PRIMARY = "#E4E4E8"
    TEXT_SECONDARY = "#8080A0"
    SUCCESS_GREEN = "#22C55E"
    WARNING_ORANGE = "#F97316"
    CRITICAL_RED = "#EF4444"
    INFO_BLUE = "#3B82F6"
    PURPLE = "#A855F7"
    ACCENT = "#CC0000"

    # v4.1.3: two selectable themes. Brand accent (PRIMARY_RED) stays
    # constant across both for identity; backgrounds/text/status colors
    # flip, with status colors darkened slightly in Light mode since the
    # brighter dark-mode shades are too low-contrast against a white card.
    # _THEMES: colour dictionaries per theme name. apply_theme() copies the chosen one onto `config`.
    #          The special key "ctk_mode" is not a colour; it tells CustomTkinter "dark" or "light".
    _THEMES = {
        "dark": {
            "BG_COLOR": "#0D0D0F", "CARD_COLOR": "#16161A", "INPUT_COLOR": "#1E1E24",
            "BORDER_COLOR": "#2A2A32", "TEXT_PRIMARY": "#E4E4E8", "TEXT_SECONDARY": "#8080A0",
            "SUCCESS_GREEN": "#22C55E", "WARNING_ORANGE": "#F97316",
            "CRITICAL_RED": "#EF4444", "INFO_BLUE": "#3B82F6", "PURPLE": "#A855F7",
            "ctk_mode": "dark",
        },
        "light": {
            "BG_COLOR": "#F5F5F7", "CARD_COLOR": "#FFFFFF", "INPUT_COLOR": "#EDEDF0",
            "BORDER_COLOR": "#DEDEE3", "TEXT_PRIMARY": "#1A1A1F", "TEXT_SECONDARY": "#5F5F6B",
            "SUCCESS_GREEN": "#16A34A", "WARNING_ORANGE": "#EA580C",
            "CRITICAL_RED": "#DC2626", "INFO_BLUE": "#2563EB", "PURPLE": "#9333EA",
            "ctk_mode": "light",
        },
    }
    # Text shown in the Settings -> Appearance theme picker (read by ui/settings_panel.py).
    THEME_LABELS = {
        "dark": "🌙 Dark (black screen, white font)",
        "light": "☀️ Light (light screen, black font)",
    }

    def get_theme_name(self) -> str:
        # WHAT: returns the saved theme name ("dark" or "light").
        # READS: table app_config, key "ui_theme" (via get_from_db). Defaults to "dark".
        # CALLED BY: apply_theme() and ui/settings_panel.py.
        name = self.get_from_db("ui_theme", "dark")
        return name if name in self._THEMES else "dark"

    def apply_theme(self, name: str = None) -> None:
        """Apply a theme's colors onto this Config instance and switch
        CustomTkinter's own global appearance mode to match (so built-in
        widget parts we didn't explicitly color -- dropdown popups,
        scrollbars, checkboxes -- switch too, not just our own labels)."""
        # INPUTS: name - "dark"/"light"; None means "use the saved theme".
        # AFFECTS: sets colour attributes (BG_COLOR, ...) on this instance. Screens that are
        #          already drawn keep their old colours until they are rebuilt.
        # CALLED BY: main.py at start-up, and set_theme() below.
        # Use the saved theme when no name is given.
        if name is None:
            name = self.get_theme_name()
        # Unknown name -> fall back to dark.
        if name not in self._THEMES:
            name = "dark"
        palette = self._THEMES[name]
        # setattr(self, "BG_COLOR", "#...") puts each colour on this object, hiding the class default.
        for key, val in palette.items():
            if key == "ctk_mode":
                continue
            setattr(self, key, val)
        # Remember which theme is active (not read anywhere else in the project at the moment).
        self._current_theme = name
        # Tell CustomTkinter to switch its built-in widget colours too. Wrapped in try/except so a
        # missing/failed customtkinter never stops the app.
        try:
            import customtkinter as ctk
            ctk.set_appearance_mode(palette["ctk_mode"])
        except Exception:
            pass

    def set_theme(self, name: str) -> None:
        # WHAT: saves the chosen theme and applies it right away.
        # WRITES: table app_config, key "ui_theme". CALLED BY: ui/settings_panel.py (Appearance tab).
        self.set_in_db("ui_theme", name)
        self.apply_theme(name)

    @classmethod
    def get_db_url(cls) -> str:
        # WHAT: builds the SQLAlchemy address of the local SQLite file, e.g. sqlite:////home/me/DBWatchPro/dbwatch.db.
        # AFFECTS: creates the DB folder if it does not exist yet.
        # CALLED BY: app/database.py get_engine().
        os.makedirs(os.path.dirname(cls.DB_PATH), exist_ok=True)
        return f"sqlite:///{cls.DB_PATH}"

    # In-memory cache for app_config so repeated get_from_db calls
    # don't hit SQLite on every keystroke / render cycle.
    # Shared by all callers (class-level). Filled by get_from_db and updated by set_in_db.
    _config_cache: dict = {}

    @classmethod
    def get_from_db(cls, key: str, default=None):
        # WHAT: reads one setting from the `app_config` table (model AppConfig: key, value).
        # INPUTS: key - setting name, default - value to return if it is not saved.
        # RETURNS: the saved text value, or `default` (also if the database is not ready yet).
        # AFFECTS: stores found values in _config_cache. Nothing is written to the database.
        # CALLED BY: get_theme_name, app/fonts.py, ui/settings_panel.py, other settings readers.
        # Answer from memory if we already know this key.
        if key in cls._config_cache:
            return cls._config_cache[key]
        try:
            # Lazy import (inside the function) avoids a circular import: app.database imports this file.
            from app.database import get_session
            from app.database import AppConfig
            # Open a short-lived DB session (auto-commit/close when the `with` block ends).
            with get_session() as session:
                # SELECT ... FROM app_config WHERE key = :key, first match or None.
                row = session.query(AppConfig).filter_by(key=key).first()
                if row:
                    cls._config_cache[key] = row.value
                    return row.value
        except Exception:
            # Any DB problem (e.g. tables not created yet) is ignored; the default is used instead.
            pass
        return default

    @classmethod
    def set_in_db(cls, key: str, value: str) -> None:
        # WHAT: saves one setting into the `app_config` table (insert new row or update existing).
        # INPUTS: key (setting name), value (text).
        # WRITES: table app_config (columns key, value, updated_at). Also updates the memory cache.
        # NOTE (observed, not changed): errors are swallowed silently (except: pass), so a failed
        #       save is not reported; the value then only lives in the cache until the app closes.
        # CALLED BY: set_theme, app/fonts.py set_scale, ui/settings_panel.py.
        cls._config_cache[key] = value   # update cache immediately
        try:
            from app.database import get_session
            from app.database import AppConfig
            from datetime import datetime
            with get_session() as session:
                # Look for an existing row with this key.
                row = session.query(AppConfig).filter_by(key=key).first()
                if row:
                    # Already saved before: update it.
                    row.value = value
                    row.updated_at = datetime.utcnow()
                else:
                    # First time: create a new row.
                    row = AppConfig(key=key, value=value, updated_at=datetime.utcnow())
                    session.add(row)
                session.commit()
        except Exception:
            pass


# The ONE shared settings object. Other files do `from app.config import config`.
config = Config()


# ============================================================================
# SECTION: formerly app/core/logger.py
# This section builds loggers that write to a file and to the console.
# ============================================================================
def setup_logger(name: str) -> logging.Logger:
    # WHAT: creates (or returns the existing) logger called `name`, which writes to
    #       LOG_PATH/dbwatch.log (rotating, 10 MB x 5 backups) and to the console.
    # INPUTS: name - usually __name__ of the calling file, shown in each log line.
    # RETURNS: a logging.Logger. Use logger.info(...), logger.error(...) etc.
    # AFFECTS: creates the log folder/file on disk.
    # CALLED BY: main.py and most app/*.py and a few ui files, once at the top of each.
    # Make sure the log folder exists.
    os.makedirs(config.LOG_PATH, exist_ok=True)
    log_file = os.path.join(config.LOG_PATH, "dbwatch.log")

    logger = logging.getLogger(name)
    # Already set up (e.g. file imported twice): do not add duplicate handlers.
    if logger.handlers:
        return logger

    # Convert the text level ("INFO") into logging's number; unknown text -> INFO.
    level = getattr(logging, config.LOG_LEVEL.upper(), logging.INFO)
    logger.setLevel(level)

    # Line layout: time [LEVEL] logger-name: message
    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )

    # File output: rolls over at 10 MB, keeps 5 old files.
    fh = RotatingFileHandler(log_file, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    # Console output (the terminal window the app was started from).
    ch = logging.StreamHandler()
    ch.setFormatter(fmt)
    logger.addHandler(ch)

    return logger


# ============================================================================
# SECTION: formerly app/core/encryption.py
# This section encrypts/decrypts the passwords of monitored databases so they are not
# stored as plain text in the local SQLite file (column db_connections.encrypted_password).
# ============================================================================
# Logger for this file (used for the encryption warnings/errors and the thread helpers below).
logger = setup_logger(__name__)

# Cached Fernet encryptor; None until first needed (see _get_fernet).
_fernet = None


def _get_fernet():
    # WHAT: builds (once) the Fernet object that does the encrypting, using DBWATCH_ENCRYPTION_KEY.
    # RETURNS: a Fernet instance, cached in _fernet.
    # NOTE (observed, not changed): if no key is set, a random one is made each run, so passwords
    #       saved in an earlier run can no longer be decrypted (decrypt_password then returns "").
    # CALLED BY: encrypt_password, decrypt_password.
    global _fernet
    if _fernet is not None:
        return _fernet

    # Lazy import: only load the cryptography package when encryption is actually needed.
    from cryptography.fernet import Fernet

    key = config.ENCRYPTION_KEY.strip()
    if not key:
        # Auto-generate and warn — user should set DBWATCH_ENCRYPTION_KEY in .env
        key = Fernet.generate_key().decode()
        logger.warning(
            "DBWATCH_ENCRYPTION_KEY not set in .env — generated a temporary key. "
            "Encrypted passwords will be lost on restart. Set the key in .env!"
        )
    else:
        key = key.encode() if isinstance(key, str) else key

    _fernet = Fernet(key)
    return _fernet


def encrypt_password(plaintext: str) -> str:
    """Encrypt a DB password for storage."""
    # INPUTS: the plain password. RETURNS: encrypted text ("" if the input is empty).
    # CALLED BY: ui/database_panel.py when saving a database connection.
    if not plaintext:
        return ""
    f = _get_fernet()
    return f.encrypt(plaintext.encode()).decode()


def decrypt_password(ciphertext: str) -> str:
    """Decrypt a stored DB password. Returns empty string on failure."""
    # INPUTS: encrypted text from db_connections.encrypted_password. RETURNS: the plain password.
    # CALLED BY: app/connectors.py (when connecting) and ui/database_panel.py (when editing).
    if not ciphertext:
        return ""
    try:
        f = _get_fernet()
        return f.decrypt(ciphertext.encode()).decode()
    except Exception as e:
        logger.error(f"Failed to decrypt password: {e}")
        return ""


# ============================================================================
# SECTION: formerly app/core/db_thread.py
# This section has two helpers that run work in a background thread so the window never freezes.
# ============================================================================


def run_in_thread(widget, fn: Callable, callback: Callable,
                  error_callback: Optional[Callable] = None):
    """
    Run fn() in a background daemon thread.
    On completion call widget.after(0, callback, result).
    On error call widget.after(0, error_callback, exc) if provided.
    """
    # INPUTS: widget (any UI widget; used only for its .after), fn (slow function, no arguments),
    #         callback (receives fn's result), error_callback (optional, receives the exception).
    # RETURNS: the Thread object. AFFECTS: whatever fn does (usually DB reads).
    # NOTE: UI code must only be touched from the main thread, so results are handed back with
    #       widget.after(0, ...) which schedules the callback on the UI thread.
    # CALLED BY: many ui/*_panel.py files when loading data.
    # _run is the code the new thread executes.
    def _run():
        try:
            result = fn()
            # `lambda r=result:` copies the value now (default-argument trick) so it is not lost later.
            widget.after(0, lambda r=result: callback(r))
        except Exception as e:
            logger.error(f"Background thread error: {e}", exc_info=True)
            if error_callback:
                widget.after(0, lambda exc=e: error_callback(exc))
            else:
                widget.after(0, lambda exc=e: logger.warning(f"Unhandled bg error: {exc}"))

    # daemon=True: the thread will not keep the app open after the window is closed.
    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return t


def run_db_write(fn: Callable) -> None:
    """
    Run a quick DB write (commit) in a background thread.
    No callback needed — fire and forget.
    """
    # INPUTS: fn - a no-argument function that does the write. RETURNS: nothing.
    # AFFECTS: whatever fn writes (DB rows). Errors are only logged, never shown to the user.
    # CALLED BY: ui panels after save/delete/clear actions.
    def _run():
        try:
            fn()
        except Exception as e:
            logger.error(f"DB write error: {e}", exc_info=True)

    threading.Thread(target=_run, daemon=True).start()
