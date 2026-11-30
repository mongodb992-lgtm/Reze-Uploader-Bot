"""
fancy.py  -  THE "BOXES + SMALL CAPS" LOOK  (new file)

Every message the controller bot sends to YOU (your private chat + the log channel) gets the new look:

    ┃ 🎛 Cᴏɴᴛʀᴏʟ Cᴇɴᴛᴇʀ                    <- title box
    ┃ ◈ Qᴜᴇᴜᴇ: 3                          <- details box: one "◈ Key: value" row per line
    ┃ ◈ Eɴɢɪɴᴇ: Running
    ┃ Tᴀᴘ ᴀ ʙᴜᴛᴛᴏɴ ʙᴇʟᴏᴡ ᴛᴏ ᴏᴘᴇɴ ɪᴛ!          <- italic hint line (last line of the box)
    [ buttons ]

HOW
---
install(bot_app, ...) wraps the send / edit methods of the controller bot ONCE (instance level). The text on its way
out is restyled:

  * lowercase letters   -> Unicode small caps  (capitals stay capitals:  "Episode Selector" -> "Eᴘɪꜱᴏᴅᴇ Sᴇʟᴇᴄᴛᴏʀ")
  * "╭ ├ ╰" rows         -> "◈" rows;  ━━━ separator lines are dropped (the boxes are the separators now)
  * 𝐌𝐚𝐭𝐡-𝐛𝐨𝐥𝐝 headings    -> the same look  ("𝐒𝐘𝐒𝐓𝐄𝐌" -> "Sʏꜱᴛᴇᴍ")

NEVER touched:  HTML tags  •  <code>/<pre> text  •  links  •  @usernames  •  /commands  •  {placeholders}
                •  file names  •  720p / 5s / 10MB   and everything sent to CHANNELS (posts, captions, progress bars):
only your private chat and the log channel are restyled.
Whatever goes wrong in here, the ORIGINAL text is sent unchanged (fail-open).

Switch it off:  Settings -> Panel & Look -> New Design   (or the env variable FANCY_UI=false).
"""
import contextvars
import copy
import functools
import html
import inspect
import re
from contextlib import contextmanager

__all__ = ["restyle", "smallcaps", "raw", "plain", "md_to_html", "md_box", "install", "uninstall", "SMALL_CAPS"]

# =============================================================================
# 1. THE ALPHABET
# =============================================================================
SMALL_CAPS = {
    "a": "ᴀ", "b": "ʙ", "c": "ᴄ", "d": "ᴅ", "e": "ᴇ", "f": "ꜰ", "g": "ɢ",
    "h": "ʜ", "i": "ɪ", "j": "ᴊ", "k": "ᴋ", "l": "ʟ", "m": "ᴍ", "n": "ɴ",
    "o": "ᴏ", "p": "ᴘ", "q": "ǫ", "r": "ʀ", "s": "ꜱ", "t": "ᴛ", "u": "ᴜ",
    "v": "ᴠ", "w": "ᴡ", "x": "x", "y": "ʏ", "z": "ᴢ",    # (Unicode has no small-cap x)
}
_SMALL_TABLE = str.maketrans(SMALL_CAPS)


def _math_table() -> dict:
    """Maps the "fancy" mathematical letters (bold, italic, sans, mono ...) of the old headings back to plain a-z / A-Z / 0-9."""
    table = {}
    for block in range(13):                                    # 13 alphabets of 52 letters: U+1D400 .. U+1D6A3
        start = 0x1D400 + 52 * block
        for i in range(26):
            table[start + i] = chr(65 + i)
            table[start + 26 + i] = chr(97 + i)
    for start in (0x1D7CE, 0x1D7D8, 0x1D7E2, 0x1D7EC, 0x1D7F6):  # bold / double-struck / sans / sans bold / mono digits
        for i in range(10):
            table[start + i] = str(i)
    return table


_MATH_TABLE = _math_table()
_MATH_RUN = re.compile("[" + chr(0x1D400) + "-" + chr(0x1D7FF) + "]+")


def _math_word(match) -> str:
    """One heading word written in mathematical letters -> 'Sʏꜱᴛᴇᴍ' (first letter a capital, the rest small caps)."""
    out, seen_letter = [], False
    for ch in match.group().translate(_MATH_TABLE):
        if ch.isalpha():
            out.append(SMALL_CAPS.get(ch.lower(), ch) if seen_letter else ch.upper())
            seen_letter = True
        else:
            out.append(ch)
    return "".join(out)


# =============================================================================
# 2. WHAT MUST NEVER BE RESTYLED
# =============================================================================
RAW_START, RAW_END = chr(0xE000), chr(0xE001)   # private-use marks around text that must stay exactly as it is (see raw())
_FILE_EXT = ("mkv|mp4|avi|webm|mov|m4v|zip|rar|7z|json|py|txt|srt|ass|vtt|png|jpe?g|webp|gif|pdf|md|env|log|"
             "com|net|org|io|app|dev")

_PROTECT = re.compile("|".join((
    "(?P<raw>" + RAW_START + ".*?" + RAW_END + ")",                          # raw("...")
    r"(?P<code><(?P<ctag>pre|code)\b[^>]*>.*?</(?P=ctag)>)",                  # <code>..</code> / <pre>..</pre>
    r"(?P<mdcode>```.*?```|`[^`\n]*`)",                                       # markdown code
    r"(?P<tag></?[A-Za-z][^>]*>)",                                            # every other HTML tag
    r"(?P<ent>&(?:#\d+|#[xX][0-9A-Fa-f]+|[A-Za-z]\w*);)",                     # &amp; &#39;
    r"(?P<mdlink>\]\([^)\s]*\))",                                             # the (url) of a markdown link
    r"(?P<url>(?:https?://|www\.|t\.me/|tg://)[^\s<>\"']+)",                  # links
    r"(?P<mention>@\w+)",                                                     # @username
    r"(?P<cmd>(?<![\w/])/[A-Za-z_][\w./\-]*)",                                # /command  and  /app/data/paths
    r"(?P<ph>\{[^{}\n]*\})",                                                  # {title} {ep} ...
    r"(?P<file>[\w\-\[\]()]+(?:\.[\w\-\[\]()]+)*\.(?:" + _FILE_EXT + r")\b)",  # Episode 01.mkv
    r"(?P<unit>\b\d+(?:\.\d+)?[A-Za-z]{1,3}\b)",                              # 720p 5s 10MB 4k
)), re.S | re.I)

_SEPARATOR = re.compile(r"(?m)^[ \t]*[━─═▬]{3,}[ \t]*(?:\n|$)")             # ━━━━━━━━ lines
_ROW = re.compile(r"(?m)^[╭├╰] ")                                            # "╭ Key: value" rows
_PLAIN_OFF = contextvars.ContextVar("fancy_plain_off", default=False)


def _map(segment: str, first: bool = True, last: bool = True) -> str:
    """first / last: the segment starts / ends the whole text (otherwise a protected token - a tag - touches that edge)."""
    pad_l, pad_r = ("" if first else "\x00"), ("" if last else "\x00")
    segment = _SEPARATOR.sub("", pad_l + segment + pad_r)           # a "line" next to a tag is not a whole line: kept
    segment = segment[len(pad_l):len(segment) - len(pad_r)]
    segment = _ROW.sub("◈ ", segment)
    return _MATH_RUN.sub(_math_word, segment).translate(_SMALL_TABLE)


def restyle(text: str, apply: bool = True) -> str:
    """
    The whole transformation (HTML-, Markdown- and plain-text safe). apply=False only removes the raw() marks.
    Idempotent: restyling an already restyled text changes nothing.
    """
    if not text or not isinstance(text, str):
        return text
    out, pos = [], 0
    for m in _PROTECT.finditer(text):
        if m.start() > pos:
            part = text[pos:m.start()]
            out.append(_map(part, first=(pos == 0), last=False) if apply else part)
        token = m.group()
        out.append(token[1:-1] if token.startswith(RAW_START) else token)
        pos = m.end()
    tail = text[pos:]
    if tail:
        out.append(_map(tail, first=(pos == 0), last=True) if apply else tail)
    return "".join(out)


def smallcaps(text: str) -> str:
    """'Control Center' -> 'Cᴏɴᴛʀᴏʟ Cᴇɴᴛᴇʀ'.  (Use .lower() first for an all-small-caps heading.)"""
    return restyle(text)


def raw(text: str) -> str:
    """Marks text that must reach Telegram EXACTLY as it is (e.g. the preview of a channel post)."""
    return f"{RAW_START}{str(text).replace(RAW_START, '').replace(RAW_END, '')}{RAW_END}"


@contextmanager
def plain():
    """Inside this block nothing is restyled (a faithful preview of a channel post must look like the real post)."""
    token = _PLAIN_OFF.set(True)
    try:
        yield
    finally:
        _PLAIN_OFF.reset(token)


# =============================================================================
# 3. MARKDOWN ALERTS -> BOXES   (worker notifications are written in Markdown)
# =============================================================================
_MD_CODE = re.compile(r"(`[^`\n]*`)")
_MD_BOLD = re.compile(r"\*\*(.+?)\*\*", re.S)
_MD_ITALIC = re.compile(r"__(.+?)__", re.S)
_MD_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")
_SEPARATOR_LINE = re.compile(r"^[ \t]*[━─═▬]{3,}[ \t]*$")


def md_to_html(text: str) -> str:
    """The Markdown subset the bot uses (**bold**, __italic__, `code`, [text](url)) -> Telegram HTML."""
    out = []
    for part in _MD_CODE.split(text or ""):
        if len(part) >= 2 and part.startswith("`") and part.endswith("`"):
            out.append(f"<code>{html.escape(part[1:-1], quote=False)}</code>")
            continue
        seg = html.escape(part, quote=False)
        seg = _MD_LINK.sub(lambda m: f'<a href="{m.group(2)}">{m.group(1)}</a>', seg)
        seg = _MD_BOLD.sub(r"<b>\1</b>", seg)
        seg = _MD_ITALIC.sub(r"<i>\1</i>", seg)
        out.append(seg)
    return "".join(out)


def md_box(text: str) -> str:
    """
    '📥 **NEW EPISODE**\\n━━━━\\n╭ 🎬 **Anime:** `X`\\n╰ ...'  ->  HTML:  header box + details box
    (a blank line starts a new box). Separator lines are dropped. The result is meant for ParseMode.HTML.
    """
    lines = [ln.rstrip() for ln in (text or "").strip().splitlines()]
    lines = [ln for ln in lines if not _SEPARATOR_LINE.match(ln)]
    if not lines:
        return ""
    boxes = [f"<blockquote>{md_to_html(lines[0])}</blockquote>"]
    paragraph = []
    for line in lines[1:] + [""]:
        if line.strip():
            paragraph.append(md_to_html(line))
        elif paragraph:
            boxes.append("<blockquote>" + "\n".join(paragraph) + "</blockquote>")
            paragraph = []
    return "\n".join(boxes)


# =============================================================================
# 4. THE WRAPPER  (one install on the controller bot restyles everything it sends to you)
# =============================================================================
# method -> name of the argument that carries the text
_TEXT_METHODS = {
    "send_message": "text", "edit_message_text": "text",
    "send_photo": "caption", "send_video": "caption", "send_document": "caption", "send_animation": "caption",
    "send_audio": "caption", "send_voice": "caption", "edit_message_caption": "caption", "copy_message": "caption",
}


def _chat_wants_style(chat_id, extra_chats) -> bool:
    """Your private chat (positive id) and the log channel - never a channel / group that only gets posts."""
    if isinstance(chat_id, str):
        if chat_id.lower() in ("me", "self"):
            return True
        if not chat_id.lstrip("-").isdigit():
            return False                                   # "@channel_username"
        chat_id = int(chat_id)
    if isinstance(chat_id, int):
        return chat_id > 0 or chat_id in {c for c in (extra_chats() or ()) if c}
    return False


def _styled(enabled, extra_chats, chat_id) -> bool:
    return bool(enabled()) and not _PLAIN_OFF.get() and _chat_wants_style(chat_id, extra_chats)


def _text_handler(field, enabled, extra_chats):
    def handle(sig, args, kwargs):
        bound = sig.bind(*args, **kwargs)
        values = bound.arguments
        text = values.get(field)
        if not isinstance(text, str) or not text:
            return args, kwargs
        # a caller that brings its own entities (offsets into THIS text) must keep its text as it is
        own_entities = any(values.get(key) for key in ("entities", "caption_entities"))
        new = restyle(text, apply=_styled(enabled, extra_chats, values.get("chat_id")) and not own_entities)
        if new == text:
            return args, kwargs
        values[field] = new
        return bound.args, bound.kwargs
    return handle


def _media_handler(enabled, extra_chats):
    """edit_message_media(media=InputMedia...) and send_media_group(media=[...]): the captions live inside the media objects."""
    def handle(sig, args, kwargs):
        bound = sig.bind(*args, **kwargs)
        values = bound.arguments
        style = _styled(enabled, extra_chats, values.get("chat_id"))

        def convert(item):
            caption = getattr(item, "caption", None)
            if not isinstance(caption, str) or not caption:
                return item
            try:
                new = restyle(caption, apply=style)
                if new == caption:
                    return item
                clone = copy.copy(item)                    # never touch the caller's object (a retry would restyle twice)
                clone.caption = new
                return clone
            except Exception:
                return item

        media = values.get("media")
        if isinstance(media, (list, tuple)):
            values["media"] = [convert(item) for item in media]
        elif media is not None:
            values["media"] = convert(media)
        return bound.args, bound.kwargs
    return handle


def _toast_handler(enabled):
    """answer_callback_query(text=...): the small toast / popup that appears after a button tap."""
    def handle(sig, args, kwargs):
        bound = sig.bind(*args, **kwargs)
        values = bound.arguments
        text = values.get("text")
        if not isinstance(text, str) or not text or not enabled() or _PLAIN_OFF.get():
            return args, kwargs
        values["text"] = restyle(text)
        return bound.args, bound.kwargs
    return handle


def _wrap(orig, handler, label):
    try:
        sig = inspect.signature(orig)
    except (TypeError, ValueError):
        return None

    @functools.wraps(orig)
    async def wrapper(*args, **kwargs):
        try:
            args, kwargs = handler(sig, args, kwargs)
        except Exception as e:                              # fail-open: the original text is better than no message
            print(f"[Fancy Warning] {label}: sent unchanged ({type(e).__name__}: {e})")
        return await orig(*args, **kwargs)
    return wrapper


def install(client, enabled=lambda: True, extra_chats=lambda: ()):
    """
    Wraps the send / edit methods of `client` (the controller bot, NOT the userbot - that one talks to other bots).
    enabled()      -> bool: False = everything passes through untouched (the "New Design" switch)
    extra_chats()  -> chat ids besides private chats that get the look (the log channel)
    Safe to call twice. Returns the client.
    """
    if getattr(client, "_fancy_originals", None) is not None:
        return client
    originals = {}

    def patch(name, handler):
        orig = getattr(client, name, None)
        if orig is None or not callable(orig):
            return
        wrapper = _wrap(orig, handler, name)
        if wrapper is None:
            return
        originals[name] = (orig, name in getattr(client, "__dict__", {}))
        setattr(client, name, wrapper)

    for method, field in _TEXT_METHODS.items():
        patch(method, _text_handler(field, enabled, extra_chats))
    patch("edit_message_media", _media_handler(enabled, extra_chats))
    patch("send_media_group", _media_handler(enabled, extra_chats))
    patch("answer_callback_query", _toast_handler(enabled))
    client._fancy_originals = originals
    return client


def uninstall(client):
    """Puts the original methods back (used by the tests)."""
    originals = getattr(client, "_fancy_originals", None)
    if originals is None:
        return client
    for name, (orig, was_instance_attr) in originals.items():
        if was_instance_attr:
            setattr(client, name, orig)
        else:
            try:
                delattr(client, name)
            except AttributeError:
                pass
    client._fancy_originals = None
    return client
