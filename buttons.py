"""
Colorful inline-button helper.

Telegram now supports coloured inline buttons (red = "danger", green = "success",
blue = "primary"), but only some Pyrogram forks / versions expose it.  This module
auto-detects what the installed library can do:

  * NATIVE mode  -> real Telegram button colours (style=...)
  * EMOJI mode   -> falls back to a coloured emoji in front of the label (🔴 🟢 🔵)

So the code never crashes on an older library - the buttons just use the emoji fallback.
Force a mode with the BUTTON_STYLE_MODE env var:  auto (default) | native | emoji
"""
import inspect

from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from config import Config

# Accepted colour words (English + Hinglish) -> canonical colour
COLOR_ALIASES = {
    "red": "red", "r": "red", "danger": "red", "lal": "red", "लाल": "red",
    "green": "green", "g": "green", "success": "green", "hara": "green", "हरा": "green",
    "blue": "blue", "b": "blue", "primary": "blue", "neela": "blue", "नीला": "blue",
    "none": "none", "default": "none", "off": "none", "normal": "none", "grey": "none", "gray": "none",
}
COLOR_EMOJI = {"red": "🔴", "green": "🟢", "blue": "🔵", "none": "⚪"}
COLOR_CYCLE = ["red", "green", "blue", "none"]
DEFAULT_POST_COLORS = ["red", "red", "red"]


def normalize_color(value, default: str = "none") -> str:
    """'RED' / 'lal' / 'danger' -> 'red'. Unknown values -> default."""
    return COLOR_ALIASES.get(str(value or "").strip().lower(), default)


def next_color(current: str) -> str:
    """red -> green -> blue -> none -> red ... (used by the Settings panel)."""
    cur = normalize_color(current)
    return COLOR_CYCLE[(COLOR_CYCLE.index(cur) + 1) % len(COLOR_CYCLE)]


def _resolve_native():
    """Returns a function(color) -> style object, or None if the library has no button colours."""
    if (Config.BUTTON_STYLE_MODE or "auto") == "emoji":
        return None
    try:
        params = inspect.signature(InlineKeyboardButton.__init__).parameters
    except (TypeError, ValueError):
        return None
    if "style" not in params:
        return None

    wanted = (("red", "danger"), ("green", "success"), ("blue", "primary"))

    # Variant 1: pyrogram.enums.ButtonStyle (newer pyrofork / PyroTGFork)
    try:
        from pyrogram.enums import ButtonStyle
        table = {}
        for color, key in wanted:
            member = next((m for m in ButtonStyle if m.name.lower() == key), None)
            if member is None:
                raise LookupError(key)
            table[color] = member
        return table.get
    except (ImportError, LookupError, TypeError):
        pass

    # Variant 2: pyrogram.types.KeyboardButtonStyle(bg_danger=True) (pyrogram-mod style forks)
    try:
        from pyrogram.types import KeyboardButtonStyle
        flags = {"red": "bg_danger", "green": "bg_success", "blue": "bg_primary"}
        return lambda color: KeyboardButtonStyle(**{flags[color]: True}) if color in flags else None
    except ImportError:
        return None


_NATIVE = _resolve_native()
NATIVE_COLORS = _NATIVE is not None


def style_mode_label() -> str:
    return "Native Telegram colours ✅" if NATIVE_COLORS else "Emoji colours 🔴🟢🔵 (library has no native colours)"


def make_button(text: str, color: str = "none", **kwargs) -> InlineKeyboardButton:
    """
    Builds an InlineKeyboardButton in the requested colour (red / green / blue / none).
    Pass url=... or callback_data=... as usual.
    """
    color = normalize_color(color)
    if color != "none":
        if _NATIVE is not None:
            try:
                style = _NATIVE(color)
                if style is not None:
                    return InlineKeyboardButton(text=text, style=style, **kwargs)
            except Exception:
                pass  # fall through to the emoji fallback
        return InlineKeyboardButton(text=f"{COLOR_EMOJI[color]} {text}", **kwargs)
    return InlineKeyboardButton(text=text, **kwargs)


def normalize_url(url: str) -> str:
    """'@Channel' / 'Channel' / 'https://...' -> a valid button URL."""
    u = (url or "").strip()
    if u.startswith("@"):
        return f"https://t.me/{u[1:]}"
    if not u.startswith(("http://", "https://", "tg://")):
        return f"https://t.me/{u}"
    return u


def build_main_post_markup(
    watch_text: str, watch_url: str,
    news_text: str, news_url: str,
    backup_text: str, backup_url: str,
    colors: list,
) -> InlineKeyboardMarkup:
    """
    The 3-button keyboard under every Main Channel post:
        [        WATCH & DOWNLOAD        ]
        [   ANIME NEWS   ] [  ALL BACKUP  ]
    Colours come from /set_btn_colors (default: all three RED).
    """
    cols = list(colors or []) + DEFAULT_POST_COLORS
    return InlineKeyboardMarkup([
        [make_button(watch_text, cols[0], url=watch_url)],
        [
            make_button(news_text, cols[1], url=news_url),
            make_button(backup_text, cols[2], url=backup_url),
        ],
    ])
