"""
fake_telegram.py  -  test helpers.  No network, no Telegram account and no pyrogram install are needed.

1. install_pyrogram_stub()   when the real pyrogram is missing, tiny stand-in modules are registered so the bot's
                              own files can be imported.  With the real library installed nothing is replaced.
2. FakeMsg / FakeBtn / FakeMarkup / ForceReply   duck-typed Telegram objects (the bot only reads attributes).
3. FakeChat + FakeUserApp    one private chat "userbot <-> rename bot" and the userbot's client.  Everything the
                              userbot does (send media, send text, tap a button) is handed to the bot's logic, and
                              everything the bot does (send / edit a message) is delivered to the worker's handler
                              as a separate task - the way pyrogram dispatches updates.
4. The rename bots to talk to:
       FourGbBot      "4gb Rename Bot": File ready [Rename] -> "send the new filename" -> [Document] [Video] -> file
       CommandBot     "/rename <name>" bots: the name travels in the command, then [Document] [Video]
       AutoBot        classic bots: video in -> renamed video out (no buttons)
       ErrorBot       refuses the file ("daily limit reached ...")
       SilentBot      never answers
       ForceJoinBot   "you must join @Channel" wall first, then behaves like FourGbBot

The bots are STRICT: a tap on the wrong card, a second name, a tap on Cancel / Advanced ... is written to
bot.violations, so a test can assert that the userbot behaved perfectly.
"""
import asyncio
import copy
import os
import sys
import types
from types import SimpleNamespace

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# =============================================================================
# 1. STAND-IN FOR PYROGRAM (only used when the real library is not installed)
# =============================================================================
class _Filter:
    """filters.command("x") & owner_filter  ->  an object that remembers what it was built from."""

    def __init__(self, name="filter", *args):
        self.name, self.args = name, args

    def __call__(self, *args, **kwargs):
        return _Filter(self.name, *args)

    def __and__(self, other):
        return _Filter("and", self, other)

    __or__ = __and__

    def __invert__(self):
        return _Filter("not", self)

    def leaves(self):
        if self.name in ("and", "not"):
            for part in self.args:
                if isinstance(part, _Filter):
                    yield from part.leaves()
        else:
            yield self

    def has_command(self, command: str) -> bool:
        for leaf in self.leaves():
            if leaf.name == "command" and leaf.args:
                names = leaf.args[0]
                names = [names] if isinstance(names, str) else list(names)
                if command in names:
                    return True
        return False


class _Filters:
    def __getattr__(self, name):
        return _Filter(name)


def install_pyrogram_stub() -> bool:
    """Registers the stand-in modules.  Returns True when the stub was installed (real pyrogram missing)."""
    try:
        import pyrogram  # noqa: F401
        return False
    except ImportError:
        pass

    def make(name, **attrs):
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs)
        sys.modules[name] = mod
        return mod

    class RPCError(Exception):
        pass

    class FloodWait(RPCError):
        def __init__(self, value=0, *args, **kwargs):
            super().__init__(f"FLOOD_WAIT_{value}")
            self.value = value

    class SlowmodeWait(FloodWait):
        pass

    class UserAlreadyParticipant(RPCError):
        pass

    class MessageNotModified(RPCError):
        pass

    class BotResponseTimeout(RPCError):
        pass

    class ParseMode:
        HTML = "html"
        MARKDOWN = "markdown"
        DISABLED = "disabled"

    class InlineKeyboardButton:
        def __init__(self, text, callback_data=None, url=None, **kwargs):
            self.text, self.callback_data, self.url = text, callback_data, url

    class InlineKeyboardMarkup:
        def __init__(self, inline_keyboard):
            self.inline_keyboard = inline_keyboard

    class _Plain:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.__dict__.update(kwargs)

    class InputMediaPhoto(_Plain):
        pass

    class InputMediaDocument(_Plain):
        pass

    class BotCommand:
        def __init__(self, command, description):
            self.command, self.description = command, description

    errors = make(
        "pyrogram.errors", RPCError=RPCError, FloodWait=FloodWait, SlowmodeWait=SlowmodeWait,
        UserAlreadyParticipant=UserAlreadyParticipant, MessageNotModified=MessageNotModified,
        BotResponseTimeout=BotResponseTimeout,
    )
    enums = make("pyrogram.enums", ParseMode=ParseMode)
    types_mod = make(
        "pyrogram.types", InlineKeyboardButton=InlineKeyboardButton, InlineKeyboardMarkup=InlineKeyboardMarkup,
        InputMediaPhoto=InputMediaPhoto, InputMediaDocument=InputMediaDocument, BotCommand=BotCommand,
    )
    make("pyrogram", filters=_Filters(), errors=errors, enums=enums, types=types_mod, __version__="stub")
    return True


STUBBED = install_pyrogram_stub()
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from pyrogram.errors import BotResponseTimeout  # noqa: E402  (real or stub)


# =============================================================================
# 2. TELEGRAM-SHAPED OBJECTS
# =============================================================================
class FakeBtn:
    def __init__(self, text, callback_data=None, url=None):
        self.text, self.callback_data, self.url = text, callback_data, url


class FakeMarkup:
    def __init__(self, rows):
        self.inline_keyboard = rows


class ForceReply:
    """The class NAME is what rename_flow.is_force_reply() looks at (like pyrogram.types.ForceReply)."""
    selective = False


class FakeMsg:
    def __init__(self, id, chat_id, text=None, caption=None, markup=None, video=None, document=None,
                 from_user=None, reply_to=None):
        self.id = id
        self.chat = SimpleNamespace(id=chat_id)
        self.text = text
        self.caption = caption
        self.reply_markup = markup
        self.video = video
        self.document = document
        self.photo = None
        self.from_user = from_user
        self.reply_to_message_id = reply_to
        self.reply_to_message = None
        self.entities = None
        self.caption_entities = None
        self.mentioned = False

    def snapshot(self):
        """What one update looks like: later edits of the stored message never change a snapshot."""
        return copy.copy(self)


def media(name, size=1234):
    return SimpleNamespace(file_name=name, file_size=size, file_id=f"id-{name}")


def btn_rows(*rows):
    return FakeMarkup([[FakeBtn(*b) if isinstance(b, tuple) else b for b in row] for row in rows])


KEEP = object()      # bot_edit(markup=KEEP) = leave the buttons as they are


# =============================================================================
# 3. THE CHAT AND THE USERBOT'S CLIENT
# =============================================================================
class FakeChat:
    """One private chat between the userbot and ONE rename bot."""

    def __init__(self, make_bot, bot_username="fourgb_rename_bot", chat_id=7001, user_id=42,
                 duplicate_events=False, event_delay=0.0):
        self.chat_id = chat_id
        self.bot_user = SimpleNamespace(id=chat_id, is_bot=True, username=bot_username)
        self.user = SimpleNamespace(id=user_id, is_bot=False, username="my_userbot")
        self.duplicate_events = duplicate_events     # Telegram sometimes delivers an update twice
        self.event_delay = event_delay
        self.deliver = None                          # async callable(message): the worker's handler
        self.app = None
        self.messages = {}
        self.actions = []                            # what the USERBOT did: ("media", id) ("text", t, reply) ("tap", id, data)
        self.errors = []                             # exceptions that escaped the worker's handler
        self._next_id = 1000
        self._tasks = set()
        self.bot = make_bot(self)

    # ---- plumbing
    def new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def spawn(self, coro):
        async def runner():
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception as exc:                  # a crash inside a handler must show up in the test
                self.errors.append(f"{type(exc).__name__}: {exc}")

        task = asyncio.get_running_loop().create_task(runner())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self, timeout=5.0):
        """Wait until every update that is still being handled has finished."""
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            pending = [t for t in self._tasks if not t.done()]
            if not pending or asyncio.get_running_loop().time() > deadline:
                return
            await asyncio.wait(pending, timeout=0.2)

    async def _deliver(self, snapshot, delay=0.0):
        if delay:
            await asyncio.sleep(delay)
        if self.deliver is not None:
            await self.deliver(snapshot)

    def _push(self, message):
        self.spawn(self._deliver(message.snapshot(), self.event_delay))
        if self.duplicate_events:
            self.spawn(self._deliver(message.snapshot(), self.event_delay + 0.02))

    # ---- what the BOT does
    async def bot_send(self, text=None, markup=None, video=None, document=None, caption=None, reply_to=None):
        msg = FakeMsg(self.new_id(), self.chat_id, text=text, caption=caption, markup=markup, video=video,
                      document=document, from_user=self.bot_user, reply_to=reply_to)
        self.messages[msg.id] = msg
        self._push(msg)
        return msg

    async def bot_edit(self, msg_id, text=KEEP, markup=KEEP):
        msg = self.messages[msg_id]
        if text is not KEEP:
            if msg.video or msg.document:             # a file message keeps its words in the caption
                msg.caption = text
            else:
                msg.text = text
        if markup is not KEEP:
            msg.reply_markup = markup
        self._push(msg)
        return msg

    # ---- what the USERBOT does
    def user_sends_media(self, source):
        msg = FakeMsg(self.new_id(), self.chat_id, video=source.video, document=source.document,
                      caption=source.caption, from_user=self.user)
        self.messages[msg.id] = msg
        self.actions.append(("media", msg.id))
        self.spawn(self.bot.on_media(msg.snapshot()))
        return msg.snapshot()

    def user_sends_text(self, text, reply_to=None):
        msg = FakeMsg(self.new_id(), self.chat_id, text=text, from_user=self.user, reply_to=reply_to)
        self.messages[msg.id] = msg
        self.actions.append(("text", text, reply_to))
        self.spawn(self.bot.on_text(text, reply_to))
        return msg.snapshot()

    async def user_taps(self, msg_id, data):
        self.actions.append(("tap", msg_id, data))
        await self.bot.on_tap(msg_id, data)           # the bot receives the tap at once ...
        failure = getattr(self.bot, "tap_failure", None)
        if failure == "bot_timeout":                  # ... but never answers it: Telegram reports BOT_RESPONSE_TIMEOUT
            raise BotResponseTimeout()
        if failure == "asyncio_timeout":
            raise asyncio.TimeoutError()
        return SimpleNamespace(message="")


class FakeUserApp:
    """The userbot's pyrogram client (only the calls the worker makes)."""

    def __init__(self, *chats):
        self.chats = {c.bot_user.username.lower(): c for c in chats}
        self.by_id = {c.chat_id: c for c in chats}
        self.known = {}                 # (chat_id, message_id) -> message  (what copy_message can copy)
        self.joined = []
        self.sent = []                  # every send_message call: dict(chat_id, text, reply_to, kwargs)
        self.tap_log = []               # every request_callback_answer call: (chat_id, message_id, callback_data)
        self.tap_hook = None            # optional callable(chat_id, message_id, data) that may raise
        for chat in chats:
            chat.app = self

    def register(self, message):
        self.known[(message.chat.id, message.id)] = message

    async def get_chat(self, ref):
        key = str(ref).lstrip("@").lower()
        if key in self.chats:
            return SimpleNamespace(id=self.chats[key].chat_id)
        raise ValueError(f"PEER_ID_INVALID: {ref}")

    async def copy_message(self, chat_id, from_chat_id, message_id, **kwargs):
        chat = self.by_id[chat_id]
        return chat.user_sends_media(self.known[(from_chat_id, message_id)])

    async def forward_messages(self, chat_id, from_chat_id, message_ids, **kwargs):
        return await self.copy_message(chat_id, from_chat_id, message_ids)

    async def send_message(self, chat_id, text, reply_to_message_id=None, **kwargs):
        self.sent.append({"chat_id": chat_id, "text": text, "reply_to": reply_to_message_id, "kwargs": kwargs})
        chat = self.by_id.get(chat_id)
        if chat is None:
            return SimpleNamespace(id=0)
        return chat.user_sends_text(text, reply_to_message_id)

    async def request_callback_answer(self, chat_id, message_id, callback_data, timeout=10, **kwargs):
        self.tap_log.append((chat_id, message_id, callback_data))
        if self.tap_hook is not None:
            self.tap_hook(chat_id, message_id, callback_data)
        chat = self.by_id.get(chat_id)
        if chat is None:
            return SimpleNamespace(message="")
        return await chat.user_taps(message_id, callback_data)

    async def join_chat(self, ref):
        self.joined.append(ref)


# =============================================================================
# 4. THE RENAME BOTS
# =============================================================================
LABELS = {
    "plain": dict(rename="✏️ Rename", advanced="⚙️ Advanced", cancel="❌ Cancel",
                  document="📄 Document", video="🎬 Video", retry="🔄 Try Again"),
    "caps": dict(rename="ʀᴇɴᴀᴍᴇ", advanced="ᴀᴅᴠᴀɴᴄᴇᴅ", cancel="ᴄᴀɴᴄᴇʟ",
                 document="ᴅᴏᴄᴜᴍᴇɴᴛ", video="ᴠɪᴅᴇᴏ", retry="ᴛʀʏ ᴀɢᴀɪɴ"),
    "bold": dict(rename="𝗥𝗲𝗻𝗮𝗺𝗲", advanced="𝗔𝗱𝘃𝗮𝗻𝗰𝗲𝗱", cancel="𝗖𝗮𝗻𝗰𝗲𝗹",
                 document="𝗗𝗼𝗰𝘂𝗺𝗲𝗻𝘁", video="𝗩𝗶𝗱𝗲𝗼", retry="𝗧𝗿𝘆 𝗔𝗴𝗮𝗶𝗻"),
}
DATA = {"rename": "rn", "advanced": "adv", "cancel": "cx", "document": "doc", "video": "vid", "retry": "retry"}
KIND = {v: k for k, v in DATA.items()}


class BotBase:
    tap_failure = None          # None | "bot_timeout" | "asyncio_timeout"

    def __init__(self, chat):
        self.chat = chat
        self.received = []      # what the userbot did, as the bot saw it, in order
        self.violations = []    # things a perfect userbot never does

    async def on_media(self, msg):
        pass

    async def on_text(self, text, reply_to):
        pass

    async def on_tap(self, msg_id, data):
        pass


class FourGbBot(BotBase):
    """
    Modelled on '4gb Rename Bot'.
        File ready [Rename] [Advanced] [Cancel]  ->  "Send the new filename"  ->  "Choose the output format"
        [Document] [Video] [Cancel]  ->  "Processing ..."  ->  the renamed file as a document or a video.
    edit_style=True   every stage edits the SAME message (instead of sending a new one)
    force_reply=True  the name prompt is sent with Telegram's force-reply markup (and no words a parser could use)
    window=0.3        the "60 second window": Time's Up + [Try Again] after 0.3 s without progress
    window_rounds=1   ... but only the first round is that short
    tap_failure       the bot never answers button taps (BOT_RESPONSE_TIMEOUT)
    """

    def __init__(self, chat, *, edit_style=False, force_reply=False, window=None, window_rounds=None,
                 answer_delay=0.0, offers=("document", "video"), labels="plain", process_delay=0.01,
                 tap_failure=None, prompt_text="✏️ Send the new filename (the extension is optional).",
                 card_with_media=False):
        super().__init__(chat)
        self.card_with_media = card_with_media     # the "File ready" card is the video itself (a preview) + buttons
        self.edit_style, self.force_reply = edit_style, force_reply
        self.window, self.window_rounds = window, window_rounds
        self.answer_delay, self.offers, self.labels = answer_delay, tuple(offers), labels
        self.process_delay, self.tap_failure, self.prompt_text = process_delay, tap_failure, prompt_text
        self.state = "idle"             # idle | card | awaiting_name | awaiting_format | processing | expired | done
        self.card_id = None
        self.orig_name = ""
        self.new_name = None
        self.choice = None
        self.ignored = []               # taps that arrived on an expired card (harmless)
        self.windows_closed = 0
        self._timer = None

    # ---- helpers
    def lab(self, key):
        return LABELS[self.labels][key]

    def b(self, key):
        return FakeBtn(self.lab(key), DATA[key])

    async def _show(self, text, rows=None, markup=None):
        """Shows a card: edits the one message (edit_style) or sends a new message."""
        if markup is None and rows is not None:
            markup = FakeMarkup(rows)
        if self.edit_style and self.card_id:
            await self.chat.bot_edit(self.card_id, text=text, markup=markup)
        else:
            msg = await self.chat.bot_send(text=text, markup=markup)
            self.card_id = msg.id
        self._arm_window()

    def _arm_window(self):
        if self._timer:
            self._timer.cancel()
            self._timer = None
        if self.window is None:
            return
        loop = asyncio.get_running_loop()
        self._timer = loop.call_later(self.window, lambda: self.chat.spawn(self._expire()))

    async def _expire(self):
        if self.state not in ("card", "awaiting_name", "awaiting_format"):
            return
        self.state = "expired"
        self.windows_closed += 1
        if self.window_rounds is not None and self.windows_closed >= self.window_rounds:
            self.window = None
        await self._show_time_up()

    async def _show_time_up(self):
        self._timer = None
        text = "⏰ Time's Up!\n\nThe 60 second window has closed. Tap Try Again to start over."
        if self.edit_style and self.card_id:
            await self.chat.bot_edit(self.card_id, text=text, markup=FakeMarkup([[self.b("retry")]]))
        else:
            msg = await self.chat.bot_send(text=text, markup=FakeMarkup([[self.b("retry")]]))
            self.card_id = msg.id

    async def _file_card(self):
        text = f"📁 File ready\n\n{self.orig_name}\n\nChoose what to do next."
        rows = [[self.b("rename"), self.b("advanced")], [self.b("cancel")]]
        if self.card_with_media:
            msg = await self.chat.bot_send(video=media(self.orig_name), caption=text, markup=FakeMarkup(rows))
            self.card_id = msg.id
            self._arm_window()
            return
        await self._show(text, rows)

    # ---- the bot's behaviour
    async def on_media(self, msg):
        self.received.append("video")
        if self.state in ("card", "awaiting_name", "awaiting_format", "processing"):
            self.violations.append(f"a video arrived while the bot was in state {self.state}")
        item = msg.video or msg.document
        self.orig_name = getattr(item, "file_name", "") or "file"
        self.state, self.new_name, self.card_id = "card", None, None
        await self._file_card()

    async def on_tap(self, msg_id, data):
        kind = KIND.get(data, "unknown")
        self.received.append(f"tap:{kind}")
        if kind in ("advanced", "cancel", "unknown"):
            self.violations.append(f"the userbot tapped {kind}")
        elif self.state == "expired" and kind != "retry":
            self.ignored.append(kind)                      # an old card: Telegram would just say "expired"
        elif kind == "rename":
            if self.state != "card" or msg_id != self.card_id:
                self.violations.append(f"Rename tapped in state {self.state} (card {msg_id}, current {self.card_id})")
            else:
                self.state = "awaiting_name"
                if self.force_reply and not self.edit_style:
                    msg = await self.chat.bot_send(text=self.prompt_text, markup=ForceReply())
                    self.card_id = msg.id
                    self._arm_window()
                else:
                    await self._show(self.prompt_text, [[self.b("cancel")]])
        elif kind in ("document", "video"):
            if self.state != "awaiting_format" or msg_id != self.card_id:
                self.violations.append(f"{kind} tapped in state {self.state} (card {msg_id}, current {self.card_id})")
            else:
                self.state, self.choice = "processing", kind
                if self._timer:
                    self._timer.cancel()
                    self._timer = None
                await self._process()
        elif kind == "retry":
            if self.state != "expired" or msg_id != self.card_id:
                self.violations.append(f"Try Again tapped in state {self.state}")
            else:
                self.state = "card"
                await self._file_card()
        if self.answer_delay:
            await asyncio.sleep(self.answer_delay)

    async def on_text(self, text, reply_to):
        self.received.append(f"text:{text}")
        if self.state != "awaiting_name":
            self.violations.append(f"text {text!r} while the bot was in state {self.state}")
            return
        self.new_name, self.state = text, "awaiting_format"
        rows = [[self.b(k) for k in self.offers], [self.b("cancel")]]
        await self._show(f"📄 {text}\n\nChoose the output format:", rows)

    async def _process(self):
        if self.edit_style:
            await self.chat.bot_edit(self.card_id, text="⏳ Processing your file ...", markup=None)
        else:
            await self.chat.bot_send(text="⏳ Processing your file ...")
        await asyncio.sleep(self.process_delay)
        item = media(self.new_name or self.orig_name)
        kwargs = {"video": item} if self.choice == "video" else {"document": item}
        await self.chat.bot_send(caption=self.new_name, **kwargs)
        self.state = "done"


class CommandBot(FourGbBot):
    """'/rename <name>' bots: the userbot replies to the video with the command, then taps Document / Video."""

    def __init__(self, chat, info_text=None, **kwargs):
        super().__init__(chat, **kwargs)
        self.waiting_command = False
        self.info_text = info_text      # an extra info post before the card (may contain prompt-like words)

    async def on_media(self, msg):
        self.received.append("video")
        item = msg.video or msg.document
        self.orig_name = getattr(item, "file_name", "") or "file"
        self.waiting_command = True

    async def on_text(self, text, reply_to):
        self.received.append(f"text:{text}")
        if not (self.waiting_command and text.startswith("/rename ")):
            self.violations.append(f"unexpected text {text!r}")
            return
        self.waiting_command = False
        self.new_name, self.state = text[len("/rename "):], "awaiting_format"
        if self.info_text:
            await self.chat.bot_send(text=self.info_text)
            await asyncio.sleep(0.02)
        rows = [[self.b(k) for k in self.offers], [self.b("cancel")]]
        await self._show(f"📄 {self.new_name}\n\nChoose the output format:", rows)


class AutoBot(BotBase):
    """Classic auto-rename bot: video in -> renamed video out, no buttons at all."""

    def __init__(self, chat, status_first=None):
        super().__init__(chat)
        self.status_first = status_first          # optional status post sent before the file

    async def on_media(self, msg):
        self.received.append("video")
        if self.status_first:
            await self.chat.bot_send(text=self.status_first)
            await asyncio.sleep(0.02)
        item = msg.video or msg.document
        await self.chat.bot_send(video=item, caption="renamed")

    async def on_text(self, text, reply_to):
        self.violations.append(f"unexpected text {text!r}")

    async def on_tap(self, msg_id, data):
        self.violations.append(f"unexpected tap {data!r}")


class ErrorBot(BotBase):
    def __init__(self, chat, message="❌ Error: daily limit reached. Upgrade to premium!"):
        super().__init__(chat)
        self.message = message

    async def on_media(self, msg):
        self.received.append("video")
        await self.chat.bot_send(text=self.message)


class SilentBot(BotBase):
    async def on_media(self, msg):
        self.received.append("video")


class ForceJoinBot(FourGbBot):
    """Shows a 'you must join' wall first; after the userbot joined and sends the video again it works normally."""

    async def on_media(self, msg):
        if not self.chat.app.joined:
            self.received.append("video(wall)")
            await self.chat.bot_send(
                text="⚠️ You must join @UpdatesChannel to use this bot.",
                markup=FakeMarkup([[FakeBtn("📢 Join Channel", url="https://t.me/UpdatesChannel")]]),
            )
            return
        await super().on_media(msg)
