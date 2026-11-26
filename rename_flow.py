"""
rename_flow.py  -  the "button flow" brain for external Rename Bots.
Pure Python: NO Telegram / pyrogram imports, so every rule in here is unit-tested without a network.

Why this file exists
--------------------
Some public rename bots (for example "4gb Rename Bot") do not rename from one command.  They run a small
conversation made of inline buttons:

    userbot : <video>
    bot     : "File ready ... Choose what to do next."          [Rename] [Advanced] [Cancel]
    userbot : (taps Rename)
    bot     : "Send the new filename ..."                       (a prompt, often a force-reply)
    userbot : Episode 1
    bot     : "Ready to process ... Choose the output format:"  [Document] [Video] [Cancel]
    userbot : (taps Document or Video  ->  chosen with /rename_mode)
    bot     : <the renamed file>

The userbot has to play the "userbot" lines on its own.  This module decides, for every message the rename bot
sends or edits, what the userbot must do next (tap a button / send the new name / start over).

Design rules
------------
* Cards are recognised by their BUTTONS (Rename / Document / Video / Try Again), never by guessing from words in
  the file name - an anime called "Send Name" or "Force of Will" must not confuse the bot.
* Every step is CLAIMED the moment it is chosen, before anything is awaited.  Telegram delivers edits and
  concurrent updates, so the same card can reach us twice - a claimed step is never produced twice.
* Messages older than the video we uploaded (message id <= base_msg_id) belong to a previous episode and are ignored.
* Nothing here raises on odd input: unknown cards simply produce no step.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence, Set, Tuple

# Shown in the start-up message and in every "rename failed" alert, so it is always clear WHICH code is running
# (a bot that was not redeployed shows no build line at all).
RENAME_FLOW_BUILD = "rename-flow 2026-11-26.1"

# =============================================================================
# 1. OUTPUT MODE  (what the userbot taps on "Choose the output format")
# =============================================================================
OUTPUT_VIDEO = "video"
OUTPUT_DOCUMENT = "document"
OUTPUT_MODES = (OUTPUT_VIDEO, OUTPUT_DOCUMENT)
DEFAULT_OUTPUT_MODE = OUTPUT_VIDEO

# small-caps letters ("ʀᴇɴᴀᴍᴇ") are popular in bot menus: map them back to plain a-z
_SMALL_CAPS = str.maketrans({
    "ᴀ": "a", "ʙ": "b", "ᴄ": "c", "ᴅ": "d", "ᴇ": "e", "ꜰ": "f", "ɢ": "g",
    "ʜ": "h", "ɪ": "i", "ᴊ": "j", "ᴋ": "k", "ʟ": "l", "ᴍ": "m", "ɴ": "n",
    "ᴏ": "o", "ᴘ": "p", "ǫ": "q", "ʀ": "r", "ꜱ": "s", "ᴛ": "t", "ᴜ": "u",
    "ᴠ": "v", "ᴡ": "w", "ʏ": "y", "ᴢ": "z",
})
_APOSTROPHES = "'’ʼ`´"


def _squash(text) -> str:
    """
    lower-case, 'Time's' -> 'times', every emoji / symbol / punctuation mark -> one space, spaces collapsed.
    Stylised letters (bold / fancy unicode / small caps) become plain a-z.  Letters of every script are kept.
    """
    out = []
    for ch in unicodedata.normalize("NFKC", str(text if text is not None else "")).lower().translate(_SMALL_CAPS):
        if ch in _APOSTROPHES:
            continue
        out.append(ch if unicodedata.category(ch)[0] in "LNM" else " ")
    return " ".join("".join(out).split())


_MODE_ALIASES = {
    _squash(k): v for k, v in {
        "video": OUTPUT_VIDEO, "videos": OUTPUT_VIDEO, "vid": OUTPUT_VIDEO, "v": OUTPUT_VIDEO,
        "stream": OUTPUT_VIDEO, "streamable": OUTPUT_VIDEO, "वीडियो": OUTPUT_VIDEO, "विडियो": OUTPUT_VIDEO,
        "document": OUTPUT_DOCUMENT, "documents": OUTPUT_DOCUMENT, "doc": OUTPUT_DOCUMENT,
        "docs": OUTPUT_DOCUMENT, "d": OUTPUT_DOCUMENT, "file": OUTPUT_DOCUMENT, "files": OUTPUT_DOCUMENT,
        "डॉक्यूमेंट": OUTPUT_DOCUMENT, "डॉक्यूमेंट्स": OUTPUT_DOCUMENT, "डॉक्यूमेन्ट": OUTPUT_DOCUMENT,
        "डॉक": OUTPUT_DOCUMENT,
    }.items()
}


def parse_output_mode(value) -> Optional[str]:
    """'Video' / 'vid' / 'वीडियो' -> 'video'   'Document' / 'doc' / 'file' -> 'document'   anything else -> None."""
    return _MODE_ALIASES.get(_squash(value))


def normalize_output_mode(value, default: str = DEFAULT_OUTPUT_MODE) -> str:
    """Like parse_output_mode but never None: unknown / empty values fall back to `default`."""
    return parse_output_mode(value) or default


# =============================================================================
# 2. BUTTONS  (what a button label means)
# =============================================================================
ROLE_RENAME = "rename"
ROLE_DOCUMENT = "document"
ROLE_VIDEO = "video"
ROLE_RETRY = "retry"
ROLE_CANCEL = "cancel"

_CANCEL_WORDS = frozenset({"cancel", "close", "abort", "stop", "exit", "dismiss", "discard", "back", "skip"})
_DOC_WORDS = frozenset({"document", "documents", "doc", "docs"})
_VIDEO_WORDS = frozenset({"video", "videos", "vid", "vids", "stream", "streamable"})
_DOC_EXACT = frozenset({"file", "files", "as file", "send as file", "original file"})
_VIDEO_EXACT = frozenset({"media", "as media", "send as media"})

_RETRY_RE = re.compile(r"\b(?:try|start|send|do it) again\b")
_RENAME_PHRASE_RE = re.compile(r"\b(?:new|change|edit|custom|set|enter) (?:file ?)?name\b")


def label_role(label) -> str:
    """
    What does a button label mean for the rename flow?
    -> 'cancel' | 'retry' | 'rename' | 'document' | 'video' | ''  ('' = not a button we ever tap).

        'Rename' / '📋 Rename' / 'ʀᴇɴᴀᴍᴇ' -> rename      'Auto Rename'   -> ''   (a different feature)
        'Document' / '📄 As Document'     -> document    '🎬 Video'      -> video
        '⊗ Cancel' / 'Advanced'           -> cancel / ''
    """
    norm = _squash(label)
    if not norm:
        return ""
    words = set(norm.split())
    if words & _CANCEL_WORDS:
        return ROLE_CANCEL
    if "retry" in words or "restart" in words or _RETRY_RE.search(norm):
        return ROLE_RETRY
    if "rename" in words or "renaming" in words or _RENAME_PHRASE_RE.search(norm):
        return "" if ("auto" in words or "autorename" in words) else ROLE_RENAME
    is_doc = bool(words & _DOC_WORDS) or norm in _DOC_EXACT
    is_video = bool(words & _VIDEO_WORDS) or norm in _VIDEO_EXACT
    if is_doc and not is_video:
        return ROLE_DOCUMENT
    if is_video and not is_doc:
        return ROLE_VIDEO
    return ""


@dataclass(frozen=True)
class Btn:
    """One inline button, reduced to what the engine needs."""
    text: str
    data: object = None          # callback_data (str or bytes); None for url / switch-inline buttons
    url: str = ""

    @property
    def clickable(self) -> bool:
        return self.data not in (None, "", b"")

    @property
    def role(self) -> str:
        return label_role(self.text)


def flow_buttons(reply_markup) -> List[Btn]:
    """pyrogram InlineKeyboardMarkup (or anything shaped like it) -> flat list of Btn.  Reply keyboards -> []."""
    rows = getattr(reply_markup, "inline_keyboard", None)
    if not rows:
        return []
    out: List[Btn] = []
    for row in rows:
        for b in row or []:
            out.append(Btn(
                text=str(getattr(b, "text", "") or ""),
                data=getattr(b, "callback_data", None),
                url=str(getattr(b, "url", "") or ""),
            ))
    return out


def is_force_reply(reply_markup) -> bool:
    """True when the bot sent its question with Telegram's 'force reply' markup (a certain sign of a prompt)."""
    return type(reply_markup).__name__ == "ForceReply"


def pick_format_button(buttons: Iterable[Btn], mode: str) -> Tuple[Optional[Btn], bool]:
    """
    The Document / Video choice -> (button to tap, used_fallback).
    The button of the wanted `mode` wins; if the card only offers the other type that one is tapped instead
    (used_fallback=True) so the automation never stalls.  (None, False) when the card offers neither.
    """
    want = OUTPUT_DOCUMENT if mode == OUTPUT_DOCUMENT else OUTPUT_VIDEO
    other = OUTPUT_VIDEO if want == OUTPUT_DOCUMENT else OUTPUT_DOCUMENT
    clickable = [b for b in buttons if b.clickable]
    for role, fallback in ((want, False), (other, True)):
        matches = [b for b in clickable if b.role == role]
        if matches:
            plain = [b for b in matches if _squash(b.text) == role]       # "Video" beats "Video (MP4 + subs)"
            return (plain or matches)[0], fallback
    return None, False


def has_flow_buttons(buttons: Iterable[Btn]) -> bool:
    """True when a card carries Rename / Document / Video / Try Again buttons (= one of the flow's own cards)."""
    return any(b.clickable and b.role in (ROLE_RENAME, ROLE_DOCUMENT, ROLE_VIDEO, ROLE_RETRY) for b in buttons)


# =============================================================================
# 3. TEXT PATTERNS  (all run on the _squash()-ed text)
# =============================================================================
_PROMPT_PATTERNS = tuple(re.compile(p) for p in (
    # "send the new filename" / "enter new name" / "reply with the new file name" / "please type a name"
    r"\b(?:send|enter|type|give|provide|write|reply|input|submit|share)\b(?:\s+\w+){0,6}?\s+"
    r"(?:(?:new|custom|desired|required|your|a|the)\s+)*(?:file\s*name|filename|name)\b",
    # "what should the new filename be?" / "which name do you want"
    r"\b(?:what|which)\b[^?]{0,40}\b(?:file\s*name|filename|name)\b",
    # "the extension is optional - the original one is kept"
    r"\bextension\b.{0,40}\b(?:optional|not required|not needed)\b",
))
_TIMEOUT_RE = re.compile(
    r"\btimes? up\b|\btime is up\b|\btimed out\b|\btime ?out\b|\bwindow\b.{0,40}\bclosed\b|\bexpired\b"
)
_STATUS_RE = re.compile(r"\b(?:processing|uploading|downloading|please wait|queued|in queue|progress|completed|successfully)\b")
_ERROR_RE = re.compile(
    r"\b(?:error|failed|failure|limit|flood|banned|busy|upgrade|premium|invalid|quota|not allowed|cannot|cant|unable|denied)\b"
)
_JOIN_RE = re.compile(r"\b(?:join|subscribe|update channel|must join|force)\b")

# Progress posts ("Downloading ... 40%") often carry a promo footer ("Join @channel for updates") or a size note
# ("limit 4 GB").  They are neither a force-join wall nor a refusal - unless they say something really bad.
_PROGRESS_RE = re.compile(
    r"\b(?:processing|uploading|downloading|encoding|converting|queued|in queue|in progress|progress)\b"
)
_HARD_ERROR_RE = re.compile(r"\b(?:error|fail(?:ed|ure)?|flood|banned|upgrade|premium|invalid|quota)")


_NAME_WORD_RE = re.compile(r"\b(?:file\s*name|filename|name)\b")


def _asks_for_name(raw, norm: str) -> bool:
    """A SHORT line that ends with ':' or '?' and talks about the name - "New name?" / "Filename:" - is a prompt."""
    if not str(raw or "").strip().endswith((":", "?", "：", "？")):
        return False
    words = norm.split()
    if not 0 < len(words) <= 8 or not _NAME_WORD_RE.search(norm):
        return False
    return not (_STATUS_RE.search(norm) or _ERROR_RE.search(norm) or _JOIN_RE.search(norm))


def is_progress_text(text) -> bool:
    """'⏳ Downloading your file ...' -> True  (a status post: never 'join a channel', never 'this bot refuses')."""
    return bool(_PROGRESS_RE.search(_squash(text)))


def is_hard_error_text(text) -> bool:
    """error / failed / flood / banned / upgrade / premium / invalid / quota - words that mean the bot really refused."""
    return bool(_HARD_ERROR_RE.search(_squash(text)))


def _clip(text, n: int = 160) -> str:
    one_line = " ".join(str(text or "").split())
    return one_line if len(one_line) <= n else one_line[: n - 1] + "…"


# =============================================================================
# 4. THE FLOW
# =============================================================================
@dataclass
class Step:
    """What the userbot has to do next."""
    action: str                      # "click" | "send_name" | "restart"
    msg_id: int
    key: Tuple[int, str]
    role: str = ""                   # click: rename | document | video | retry
    button: Optional[Btn] = None
    text: str = ""                   # send_name: the new file name
    fallback: bool = False           # click: the wanted Document/Video button was missing, the other one is used

    def describe(self) -> str:
        if self.action == "click" and self.button is not None:
            note = " (fallback)" if self.fallback else ""
            return f"tap '{_clip(self.button.text, 24)}'{note}"
        if self.action == "send_name":
            return "send new name"
        return "start over"


class RenameFlow:
    """
    State of ONE rename attempt (one video sent to one rename bot).  Feed it every message the bot sends or
    edits with observe(); do what the returned Step says; call release(step) if doing it failed.

    name_sent=True  -> the new name is delivered another way (a "/rename <name>" reply), so the flow never taps
                       Rename and never answers a name prompt - it only taps the Document / Video choice.
    """

    def __init__(
        self,
        new_filename: str,
        output_mode: str = DEFAULT_OUTPUT_MODE,
        name_sent: bool = False,
        base_msg_id: Optional[int] = None,
        max_steps: int = 14,
        max_retries: int = 2,
    ):
        self.new_filename = new_filename
        self.output_mode = normalize_output_mode(output_mode)
        self.base_msg_id = base_msg_id
        self.max_steps = max_steps
        self.max_retries = max_retries

        self.command_mode = bool(name_sent)
        self.name_sent = bool(name_sent)
        self.awaiting_prompt = False        # we tapped Rename, so the bot's next text message is the name prompt
        self.handled: Set[Tuple[int, str]] = set()
        self.steps = 0
        self.retries = 0
        self.format_taps = 0
        self.trace: List[str] = []
        self.last_text = ""

    # ------------------------------------------------------------------ public API
    def observe(self, msg_id: int, text: str, buttons: Sequence[Btn] = (), force_reply: bool = False) -> Optional[Step]:
        """One message from the rename bot (new or edited) -> the next Step, or None when nothing is to be done."""
        self.last_text = _clip(text)
        if self.base_msg_id and msg_id and msg_id <= self.base_msg_id:
            return None                                  # belongs to an earlier upload
        if self.steps >= self.max_steps:
            return None                                  # something loops: stop clicking, let the timeout decide

        norm = _squash(text)
        clickable = [b for b in buttons if b.clickable]
        rename_btn = next((b for b in clickable if b.role == ROLE_RENAME), None)
        retry_btn = next((b for b in clickable if b.role == ROLE_RETRY), None)
        format_btn, fallback = pick_format_button(clickable, self.output_mode)
        rename_first = rename_btn is not None and not self.name_sent

        # 1) "Choose the output format"  ->  Document / Video (a card that ALSO offers Rename is renamed first)
        if format_btn is not None and not rename_first:
            return self._claim(Step("click", msg_id, (msg_id, "format"), format_btn.role, format_btn, fallback=fallback))

        # 2) "File ready - choose what to do next"  ->  Rename
        if rename_first:
            return self._claim(Step("click", msg_id, (msg_id, "rename"), ROLE_RENAME, rename_btn))

        # 3) "Time's Up - the 60 second window has closed"  ->  Try Again (or start over)
        if format_btn is None and rename_btn is None and _TIMEOUT_RE.search(norm):
            return self._on_timeout(msg_id, retry_btn)

        # 4) "Send the new filename"  ->  the new name
        if not self.name_sent and self._is_prompt(norm, force_reply, text):
            return self._claim(Step("send_name", msg_id, (msg_id, "prompt"), text=self.new_filename))
        return None

    def release(self, step: Step) -> None:
        """Doing `step` failed: forget the claim so the same message can be answered again (edit / retry)."""
        if step.key in self.handled:
            self.handled.discard(step.key)
            self.steps = max(0, self.steps - 1)
        if step.action == "send_name":
            self.name_sent = self.command_mode
        elif step.role == ROLE_RENAME:
            self.awaiting_prompt = False
        elif step.role in (ROLE_DOCUMENT, ROLE_VIDEO):
            self.format_taps = max(0, self.format_taps - 1)
        self.trace.append(step.describe() + " FAILED")

    def media_is_card(self, buttons: Sequence[Btn], msg_id: Optional[int] = None) -> bool:
        """
        Is this FILE message the bot's menu card (some bots echo the file as a preview and hang the buttons under
        it) rather than the finished file?
          1. an edit of a card we already answered is still that card (the preview turning into the name prompt,
             the format question, "Processing ...");
          2. once the format is chosen, every other file from the bot is the result;
          3. before that: a file that still asks Document / Video - or offers Rename while the name is not sent - is a card.
        """
        if msg_id is not None and any(key[0] == msg_id for key in self.handled):
            return True
        if self.format_taps > 0:
            return False
        roles = {b.role for b in buttons if b.clickable}
        if roles & {ROLE_DOCUMENT, ROLE_VIDEO}:
            return True
        return ROLE_RENAME in roles and not self.name_sent

    def waiting_for(self) -> str:
        """Human readable: what the flow is waiting for right now (shown in logs / failure alerts)."""
        if self.awaiting_prompt and not self.name_sent:
            return "the new-name prompt"
        if not self.name_sent and not self.command_mode:
            return "the 'File ready' card with a Rename button"
        if self.format_taps == 0:
            return "the Document / Video card"
        return "the renamed file"

    def progress_text(self) -> str:
        done = " > ".join(self.trace) if self.trace else "no step yet"
        return f"{done} | waiting for {self.waiting_for()} | last bot message: \"{self.last_text}\""

    # ------------------------------------------------------------------ internals
    def _claim(self, step: Step) -> Optional[Step]:
        if step.key in self.handled:
            return None
        self.handled.add(step.key)
        self.steps += 1
        self.trace.append(step.describe())
        if step.action == "send_name":
            self.name_sent = True
            self.awaiting_prompt = False
        elif step.role == ROLE_RENAME:
            self.awaiting_prompt = True
        elif step.role in (ROLE_DOCUMENT, ROLE_VIDEO):
            self.format_taps += 1
        return step

    def _on_timeout(self, msg_id: int, retry_btn: Optional[Btn]) -> Optional[Step]:
        key = (msg_id, "timeout")
        if key in self.handled:
            return None
        if retry_btn is not None and self.retries < self.max_retries:
            self.retries += 1
            self.handled = {key}                         # a fresh round: every card may be answered again
            self.name_sent = self.command_mode
            self.awaiting_prompt = False
            self.format_taps = 0
            self.steps += 1
            step = Step("click", msg_id, key, ROLE_RETRY, retry_btn)
            self.trace.append(step.describe())
            return step
        self.handled.add(key)
        self.steps += 1
        step = Step("restart", msg_id, key)
        self.trace.append(step.describe())
        return step

    def _is_prompt(self, norm: str, force_reply: bool, raw: str = "") -> bool:
        if force_reply:
            return True
        if any(p.search(norm) for p in _PROMPT_PATTERNS):
            return True
        if _asks_for_name(raw, norm):
            return True
        # we just tapped Rename: the next ordinary text message is the prompt, whatever its wording / language
        return bool(
            self.awaiting_prompt and norm
            and not (_STATUS_RE.search(norm) or _ERROR_RE.search(norm) or _JOIN_RE.search(norm))
        )
