"""app/fonts.py

PURPOSE:
    Global font-size scaling. Every UI file builds its fonts with F(size, weight)
    instead of making a CTkFont directly. F() multiplies the size by the user's
    chosen scale (Small / Medium / Large / Extra Large), so one setting changes
    the text size across the whole app. The chosen scale is saved in the database.

WHERE IT FITS:
    UI helper (between the UI screens and the settings storage). The user picks the
    scale on Settings -> Appearance; every screen then uses F() for its text.

IMPORTS (our files):
    app.config (config) - to read/save the scale in the app_config table
                          via config.get_from_db / config.set_in_db.

IMPORTS (packages):
    customtkinter (ctk) - provides CTkFont, the font object that widgets accept.

USED BY:
    Nearly every file in ui/ does `from app import fonts` and calls fonts.F(...)
    (login_window, app_window, alert_panel, agent_panel, database_panel, rca_panel,
    schedule_panel, health_check_panel, ai_dba_chat_panel, audit_log_panel,
    users_roles_panel, settings_panel). settings_panel also uses get_scale,
    set_scale, PRESETS and preset_label_for_scale.

TOUCHES:
    READS/WRITES: table app_config, key "ui_font_scale" (through app.config).
    Keeps two in-memory caches (the scale and the created fonts). No files/network.

IF YOU WANT TO CHANGE ...:
    - the size choices in Settings: edit PRESETS below.
    - the smallest/largest allowed scale: edit _MIN_SCALE / _MAX_SCALE.
    - the default font family (Arial): change the `family` default in F().
    NOTE: set_scale() alone does not resize screens that are already open; settings_panel
    then calls app.rebuild_ui("Settings") so the screens are rebuilt with the new fonts.
"""
# customtkinter: the UI toolkit; we only need its CTkFont class here.
import customtkinter as ctk
# config: the shared settings object; used to load/save the font scale in the database.
from app.config import config


# ============================================================================
# SECTION: formerly app/core/fonts.py
# This section holds everything: the scale limits, the presets, the two caches
# and the functions that read/save the scale and build scaled fonts.
# ============================================================================
# Name of the row (key) in the app_config table where the scale is saved.
_SCALE_KEY = "ui_font_scale"
# Scale used when nothing is saved yet (1.0 = fonts exactly as written in the code).
_DEFAULT_SCALE = 1.0
# Safety limits: any saved/requested scale is forced into this range.
_MIN_SCALE = 0.8
_MAX_SCALE = 1.6

# Presets shown in the Settings UI
# Each item is (label shown to the user, scale number). Read by settings_panel.py.
PRESETS = [
    ("Small", 0.85),
    ("Medium (Default)", 1.0),
    ("Large", 1.2),
    ("Extra Large", 1.4),
]

# In-memory copy of the scale so we do not query the database for every font.
# None means "not loaded yet".
_scale_cache = None
# Remembers fonts already created, keyed by (family, size, weight), so identical
# fonts are reused instead of rebuilt. Cleared whenever the scale changes.
_font_cache: dict = {}


def get_scale() -> float:
    # WHAT: returns the current font scale (e.g. 1.0 or 1.2).
    # INPUTS: none.  RETURNS: a float between _MIN_SCALE and _MAX_SCALE.
    # READS: table app_config (key "ui_font_scale") the first time only; later calls use the cache.
    # CALLED BY: F() every time a font is built, and settings_panel (to show the current preset).
    # `global` lets this function assign to the module-level variable instead of a local one.
    global _scale_cache
    # Only go to the database if we have not loaded the value yet.
    if _scale_cache is None:
        try:
            # Read the saved text value (falls back to the default if missing), convert to
            # a number, and clamp it between the min and max.
            val = config.get_from_db(_SCALE_KEY, str(_DEFAULT_SCALE))
            _scale_cache = max(_MIN_SCALE, min(_MAX_SCALE, float(val)))
        except Exception:
            # Bad/unreadable value (or database not ready): use the default scale.
            _scale_cache = _DEFAULT_SCALE
    return _scale_cache


def set_scale(scale: float) -> None:
    """Persist a new global font scale and clear the font cache.

    WHAT: saves the user's chosen scale.
    INPUTS: scale - a number such as 1.2 (clamped to the allowed range).
    RETURNS: nothing.
    WRITES: table app_config, key "ui_font_scale" (via config.set_in_db).
    AFFECTS: fonts built AFTER this call use the new size; open screens keep their old fonts
    until the UI is rebuilt (settings_panel does that right after saving).
    CALLED BY: settings_panel.py when the user applies a font-size preset.
    """
    global _scale_cache
    # Force the number into the allowed range.
    scale = max(_MIN_SCALE, min(_MAX_SCALE, float(scale)))
    # Update the in-memory copy right away.
    _scale_cache = scale
    # Old cached fonts have the old size baked in, so throw them away.
    _font_cache.clear()
    # Save to the database (stored as text).
    config.set_in_db(_SCALE_KEY, str(scale))


def preset_label_for_scale(scale: float) -> str:
    # WHAT: finds which preset name (Small/Medium/...) is closest to a scale number.
    # INPUTS: scale (float).  RETURNS: the preset label, e.g. "Large".
    # CALLED BY: settings_panel.py to pre-select the dropdown with the current size.
    # min(..., key=...) picks the preset whose number is the smallest distance from `scale`.
    closest = min(PRESETS, key=lambda p: abs(p[1] - scale))
    return closest[0]


def F(size: int = 11, weight: str = "normal", family: str = "Arial") -> ctk.CTkFont:
    """Return a CTkFont scaled by the user's global font-size preference.

    F(11)            -> normal 11pt, scaled
    F(12, "bold")     -> bold 12pt, scaled
    F(10, family="Courier") -> monospace, scaled

    WHAT: the one function every screen calls to get a font.
    INPUTS: size (base point size), weight ("normal" or "bold"), family (font name).
    RETURNS: a CTkFont object to pass as font=... to a widget.
    AFFECTS: only the in-memory font cache; nothing is written to disk.
    CALLED BY: all ui/*.py files, for labels, buttons, entries, etc.
    """
    # Multiply by the user's scale, round to a whole number, never go below 6pt.
    scaled = max(6, round(size * get_scale()))
    # Cache key: the same family/size/weight always gives the same font object.
    key = (family, scaled, weight)
    cached = _font_cache.get(key)
    # Reuse a font we already made.
    if cached is not None:
        return cached
    # Create a new font. "normal" is CTkFont's default, so only pass weight when it is not normal.
    if weight and weight != "normal":
        f = ctk.CTkFont(family, scaled, weight)
    else:
        f = ctk.CTkFont(family, scaled)
    # Remember it for next time, then return it.
    _font_cache[key] = f
    return f
