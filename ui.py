"""
ui.py  -  PICTURE PANELS  (new file)

Every panel of the bot is ONE photo message:

        [  banner picture  ]
        text in blue quote boxes (caption)
        [ coloured buttons ]

This file only knows HOW to show a panel (send / edit / fall back).
WHAT is inside every panel lives in pro_commands.py.

  * The 12 banner pictures live in assets.py (base64). They are uploaded ONCE, afterwards Telegram's file_id is used.
  * Settings -> Panel & Look: pictures Auto (banners) / Custom (your own photo) / Off (plain text).
  * Telegram cannot turn a text message into a photo, so in that case the old message is replaced by a new one.
  * Nothing in here can crash the bot: if a picture fails the panel is shown as plain text.
"""
import asyncio
import hashlib
import html
import inspect
import io
import re
from types import SimpleNamespace

from pyrogram.enums import ParseMode
from pyrogram.errors import FloodWait
from pyrogram.types import InlineKeyboardMarkup, InputMediaPhoto

from buttons import NATIVE_COLORS, make_button
from database import db

try:  # the pictures are optional: without assets.py every panel is plain text
    from assets import BANNERS
except Exception:  # pragma: no cover
    BANNERS = {}

CAPTION_LIMIT = 1000    # Telegram allows 1024 characters in a photo caption (counted after parsing)
TEXT_LIMIT = 3900       # ... and 4096 in a normal message

# Label budgets (display columns) so a button text is never cut by Telegram: buttons per row -> columns
LABEL_BUDGET = {1: 34, 2: 17, 3: 11, 4: 8, 5: 6}


# =============================================================================
# TEXT HELPERS
# =============================================================================
_TAG = re.compile(r"<[^>]+>")


def esc(val) -> str:
    return html.escape(str(val if val is not None else ""))


def bq(text: str) -> str:
    return f"<blockquote>{text}</blockquote>"


def vis_len(markup: str) -> int:
    """Length Telegram counts for a caption: tags removed, entities decoded, UTF-16 units."""
    plain = html.unescape(_TAG.sub("", markup or ""))
    return len(plain.encode("utf-16-le", errors="ignore")) // 2


def fit_blocks(blocks, limit: int) -> str:
    """
    Joins HTML blocks and drops whole blocks from the end until the text fits `limit`.
    (Cutting at block borders keeps the HTML valid.)  `blocks` may also be one string.
    """
    if isinstance(blocks, str):
        return blocks if vis_len(blocks) <= limit else _hard_cut(blocks, limit)
    blocks = [b for b in blocks if b]
    while len(blocks) > 1 and vis_len("\n".join(blocks)) > limit:
        blocks.pop()
    out = "\n".join(blocks)
    return out if vis_len(out) <= limit else _hard_cut(out, limit)


def _hard_cut(markup: str, limit: int) -> str:
    plain = html.unescape(_TAG.sub("", markup))
    while len(plain.encode("utf-16-le", errors="ignore")) // 2 > limit - 1:
        plain = plain[:-max(1, len(plain) // 20)]
    return esc(plain) + "…"


# The built-in banner pictures carry the panel title. Without them (text mode / your own photo) the title is added as text.
TITLES = {
    "home": "🎛 CONTROL CENTER", "status": "📊 LIVE STATUS", "anime": "🎬 ANIME MANAGER", "post": "📢 MAIN CHANNEL POST",
    "sticker": "✨ STICKER CENTER", "leech": "⚡ LEECH & RENAME", "filters": "🎞 FILTERS & TAGS", "queue": "📋 QUEUE",
    "settings": "⚙️ SETTINGS", "database": "🗄 DATABASE", "tools": "🧰 TOOLS", "help": "📖 HELP CENTER",
}


def titled(banner: str, text):
    """Adds the panel title as the first block (only used when the banner picture is not shown)."""
    title = TITLES.get(banner)
    if not title:
        return text
    head = f"<blockquote><b>{html.escape(title)}</b></blockquote>"
    if isinstance(text, str):
        return head + "\n" + text
    return [head] + [b for b in text if b]


def short(text, n: int = 28) -> str:
    text = str(text or "")
    return text if len(text) <= n else text[: n - 1] + "…"


# =============================================================================
# BUTTON HELPERS  (width budget + colours)
# =============================================================================
def dw(text: str) -> int:
    """Display width in columns: emoji / CJK = 2, combining marks = 0, everything else 1."""
    text = text or ""
    width = 0
    for i, ch in enumerate(text):
        o = ord(ch)
        if o in (0x200D, 0xFE0F, 0xFE0E) or 0x0300 <= o <= 0x036F or 0x1F3FB <= o <= 0x1F3FF:
            continue
        nxt = text[i + 1] if i + 1 < len(text) else ""
        if (
            nxt == "️" or o >= 0x1F000 or 0x2600 <= o <= 0x27BF or 0x2B00 <= o <= 0x2BFF
            or 0x3000 <= o <= 0x9FFF or 0xAC00 <= o <= 0xD7A3 or 0xFF00 <= o <= 0xFF60
            or o in (0x231A, 0x231B, 0x23E9, 0x23EA, 0x23EB, 0x23EC, 0x23F0, 0x23F3)
        ):
            width += 2
        else:
            width += 1
    return width


def fit(label: str, cols: int = 2, color: str = "none") -> str:
    """Shortens a label so it fits a button when `cols` buttons share one row."""
    budget = LABEL_BUDGET.get(cols, 17)
    if color != "none" and not NATIVE_COLORS:
        budget -= 3                      # emoji-colour fallback adds a coloured dot in front
    label = " ".join(str(label).split())
    if dw(label) <= budget:
        return label
    while label and dw(label) > budget - 1:
        label = label[:-1]
    return label.rstrip() + "…"


def btn(label: str, data: str, color: str = "none", cols: int = 2):
    """One callback button. `data` must stay <= 64 bytes (checked by the tests)."""
    return make_button(fit(label, cols, color), color, callback_data=data)


def ubtn(label: str, url: str, color: str = "none", cols: int = 2):
    return make_button(fit(label, cols, color), color, url=url)


def grid(buttons: list, cols: int = 2) -> list:
    """[b1, b2, b3, ...] -> rows with `cols` buttons each."""
    return [buttons[i:i + cols] for i in range(0, len(buttons), cols)]


def board(*rows) -> InlineKeyboardMarkup:
    """InlineKeyboardMarkup from rows; empty rows are dropped."""
    return InlineKeyboardMarkup([list(r) for r in rows if r])


def onoff(flag, on: str = "ON", off: str = "OFF") -> str:
    return f"🟢 {on}" if flag else f"🔴 {off}"


def toggle_btn(label: str, flag: bool, data: str, cols: int = 2):
    """A button whose colour shows the state (green = on, red = off)."""
    return btn(f"{label}: {'ON' if flag else 'OFF'}", data, "green" if flag else "red", cols)


def radio_btn(label: str, selected: bool, data: str, cols: int = 2):
    """One option of a choice group: the selected one is green and its icon becomes a tick."""
    if selected:
        head, _, rest = label.partition(" ")
        label = "✅ " + (rest or head)
    return btn(label, data, "green" if selected else "none", cols)


def home_row(back: str = "p:home", back_label: str = "🔙 Back"):
    """Standard bottom row: Back + Home (just Home when back == home)."""
    if back == "p:home":
        return [btn("🏠 Home", "p:home", "blue", 1)]
    return [btn(back_label, back, "blue", 2), btn("🏠 Home", "p:home", "green", 2)]


# =============================================================================
# SEND / EDIT HELPERS WITHOUT DEPRECATION WARNINGS
# =============================================================================
_NP_CACHE = {}


def nopreview(func) -> dict:
    """kwargs that switch the link preview off - whichever name the installed library uses."""
    name = getattr(func, "__qualname__", None) or repr(func)
    if name in _NP_CACHE:
        return _NP_CACHE[name]
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        params = {}
    extra = {}
    if "link_preview_options" in params:
        try:
            from pyrogram.types import LinkPreviewOptions
            extra = {"link_preview_options": LinkPreviewOptions(is_disabled=True)}
        except Exception:
            extra = {}
    elif "disable_web_page_preview" in params:
        extra = {"disable_web_page_preview": True}
    _NP_CACHE[name] = extra
    return extra


async def reply(message, text: str, markup=None):
    """Plain HTML reply (no link preview)."""
    try:
        return await message.reply_text(
            fit_blocks(text, TEXT_LIMIT), reply_markup=markup, parse_mode=ParseMode.HTML, **nopreview(message.reply_text)
        )
    except Exception as e:
        print(f"[UI Reply Warning] {e}")
        return None


# =============================================================================
# BANNER PICTURES
# =============================================================================
_SHOWN = {}       # (chat_id, message_id) -> picture key that message shows right now
_RAW = {}         # banner name -> decoded jpeg bytes


class _Pic:
    """What goes into send_photo / edit_media: a Telegram file_id (fast) or the raw bytes (first upload)."""

    def __init__(self, key: str, value=None, raw: bytes = None, name: str = "", cache_slot: str = ""):
        self.key, self.value, self.raw, self.name, self.cache_slot = key, value, raw, name, cache_slot

    def media(self):
        if self.value:
            return self.value
        bio = io.BytesIO(self.raw)
        bio.name = f"{self.name or 'panel'}.jpg"
        return bio


def _bot_id(client) -> int:
    try:
        return int(client.me.id)
    except Exception:
        return 0


def pic_mode() -> str:
    """auto | custom | off  (Settings -> Panel & Look)"""
    try:
        return db.get_panel_pic().get("mode", "auto")
    except Exception:
        return "auto"


def _banner_bytes(name: str):
    import base64
    if name in _RAW:
        return _RAW[name]
    text = BANNERS.get(name) or BANNERS.get("home")
    if not text:
        return None
    try:
        _RAW[name] = base64.b64decode(text)
    except Exception:
        return None
    return _RAW[name]


def _pic_for(client, banner: str, fresh: bool = False):
    """
    Chooses the picture of a panel: custom photo > cached banner file_id > banner bytes > None (plain text).
    fresh=True skips every cached file_id (used after Telegram refused one).
    """
    mode = pic_mode()
    if mode == "off":
        return None
    if mode == "custom" and not fresh:
        fid = db.get_panel_pic().get("file_id")
        if fid:
            return _Pic("custom:" + hashlib.md5(str(fid).encode()).hexdigest()[:8], value=fid, name="panel")
    raw = _banner_bytes(banner)
    if not raw:
        return None
    ver = hashlib.md5(raw).hexdigest()[:8]
    slot = f"{banner}:{ver}:{_bot_id(client)}"
    cached = None if fresh else db.get_ui_cache().setdefault("banners", {}).get(slot)
    return _Pic(f"banner:{banner}:{ver}", value=cached, raw=raw, name=banner, cache_slot=slot)


def _learn(msg, pic: _Pic):
    """Remember which picture a message shows and cache the Telegram file_id of an uploaded banner."""
    try:
        _SHOWN[(msg.chat.id, msg.id)] = pic.key
        if len(_SHOWN) > 600:
            for k in list(_SHOWN)[:150]:
                _SHOWN.pop(k, None)
        photo = getattr(msg, "photo", None)
        if photo is not None and pic.cache_slot and not pic.value:
            db.get_ui_cache().setdefault("banners", {})[pic.cache_slot] = photo.file_id
    except Exception:
        pass


def _forget_cached(pic: _Pic):
    if pic and pic.cache_slot:
        try:
            db.get_ui_cache().setdefault("banners", {}).pop(pic.cache_slot, None)
        except Exception:
            pass


# =============================================================================
# SHOW / EDIT / SEND
# =============================================================================
def _markup(markup):
    return markup if isinstance(markup, InlineKeyboardMarkup) or markup is None else InlineKeyboardMarkup(markup)


async def _flood(coro_fn):
    """Runs coro_fn() and retries once after a (short) FloodWait."""
    try:
        return await coro_fn()
    except FloodWait as e:
        await asyncio.sleep(min(int(getattr(e, "value", 3) or 3), 20))
        return await coro_fn()


async def _delete(client, msg):
    try:
        await client.delete_messages(msg.chat.id, msg.id)
    except Exception:
        pass


def _caption(pic, banner, text) -> str:
    """Caption of a photo panel. A custom photo has no title on it, so the title is written into the caption."""
    if pic is not None and str(pic.key).startswith("custom:"):
        text = titled(banner, text)
    return fit_blocks(text, CAPTION_LIMIT)


async def send(client, chat_id, panel):
    """Sends a NEW panel message. Returns the Message (or None)."""
    banner, text, markup = panel
    markup = _markup(markup)
    pic = _pic_for(client, banner)
    tries = 0
    while pic is not None and tries < 2:
        caption = _caption(pic, banner, text)
        cur = pic
        try:
            msg = await _flood(lambda: client.send_photo(
                chat_id, cur.media(), caption=caption, parse_mode=ParseMode.HTML, reply_markup=markup))
            _learn(msg, cur)
            return msg
        except Exception as e:
            tries += 1
            if cur.value:   # a cached / custom file_id was refused -> upload the banner itself
                print(f"[UI Info] saved picture rejected ({e}); uploading the banner again")
                _forget_cached(cur)
                pic = _pic_for(client, banner, fresh=True)
                continue
            print(f"[UI Warning] picture panel failed, using text: {e}")
            break
    try:
        return await _flood(lambda: client.send_message(
            chat_id, fit_blocks(titled(banner, text), TEXT_LIMIT), reply_markup=markup, parse_mode=ParseMode.HTML,
            **nopreview(client.send_message)))
    except Exception as e:
        print(f"[UI Error] panel could not be sent: {e}")
        return None


async def edit(client, msg, panel):
    """
    Turns an existing message into `panel`. Photo -> edited in place (caption / picture).
    Text -> replaced by a new photo message (Telegram cannot add a picture to a text message).
    Returns the resulting Message (or None).
    """
    banner, text, markup = panel
    markup = _markup(markup)
    pic = _pic_for(client, banner)
    is_photo = getattr(msg, "photo", None) is not None

    if pic is None:  # plain text mode
        if not is_photo:
            try:
                return await _flood(lambda: client.edit_message_text(
                    msg.chat.id, msg.id, fit_blocks(titled(banner, text), TEXT_LIMIT), parse_mode=ParseMode.HTML,
                    reply_markup=markup, **nopreview(client.edit_message_text)))
            except Exception as e:
                if "MESSAGE_NOT_MODIFIED" in str(e).upper().replace(" ", "_"):
                    return msg
                print(f"[UI Info] text edit failed, sending a new message: {e}")
        await _delete(client, msg)
        return await send(client, msg.chat.id, panel)

    caption = _caption(pic, banner, text)
    if is_photo:
        try:
            same = _SHOWN.get((msg.chat.id, msg.id)) == pic.key
            if same:
                out = await _flood(lambda: client.edit_message_caption(
                    msg.chat.id, msg.id, caption, parse_mode=ParseMode.HTML, reply_markup=markup))
            else:
                out = await _flood(lambda: client.edit_message_media(
                    msg.chat.id, msg.id,
                    InputMediaPhoto(pic.media(), caption=caption, parse_mode=ParseMode.HTML), reply_markup=markup))
                _learn(out, pic)
            _SHOWN[(msg.chat.id, msg.id)] = pic.key
            return out
        except Exception as e:
            if "MESSAGE_NOT_MODIFIED" in str(e).upper().replace(" ", "_"):
                _SHOWN[(msg.chat.id, msg.id)] = pic.key
                return msg
            print(f"[UI Info] photo edit failed, sending a new panel: {e}")
            if pic.value:
                _forget_cached(pic)
    await _delete(client, msg)
    return await send(client, msg.chat.id, panel)


async def show(client, target, panel):
    """Button tap (CallbackQuery) -> edit that message.  Command (Message) -> send a new panel."""
    if hasattr(target, "reply_text"):
        return await send(client, target.chat.id, panel)
    return await edit(client, target.message, panel)


def msg_ref(chat_id: int, message_id: int, photo: bool = True):
    """A stand-in for a Message we only know the ids of (used to restore a panel after text input)."""
    return SimpleNamespace(chat=SimpleNamespace(id=chat_id), id=message_id, photo=object() if photo else None)
