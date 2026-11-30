"""
Tests of the NEW DESIGN  (boxes + small-caps text, see fancy.py).

  fancy.py        the alphabet, what is never restyled, rows / separators, raw(), md_box(), the send/edit wrapper
  ui.py           title box + italic hint line on every panel, boxed replies, the limit is never exceeded
  pro_commands    the "New Design" switch, previews of channel posts stay exact copies
  worker.py       alerts go out as boxes (and fall back to the old text when Telegram refuses the boxes)
  commands.py     joining a channel can no longer freeze a command for the whole FloodWait

Run:   python -m unittest discover -s tests -v        (or:  python -m pytest tests -q)
"""
import asyncio
import copy
import html
import inspect
import os
import re
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fake_telegram as ft  # noqa: E402,F401  (installs the pyrogram stand-in if needed, adds the project root to sys.path)

import commands  # noqa: E402
import fancy  # noqa: E402
import pro_commands  # noqa: E402
import ui  # noqa: E402
from config import Config  # noqa: E402
from database import db  # noqa: E402
from pyrogram.enums import ParseMode  # noqa: E402
from pyrogram.errors import FloodWait, UserAlreadyParticipant  # noqa: E402
from pyrogram.types import InlineKeyboardMarkup, InputMediaPhoto  # noqa: E402
from worker import AutomationWorker  # noqa: E402

ALPHABET = "abcdefghijklmnopqrstuvwxyz"
ALPHABET_SMALL_CAPS = "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡxʏᴢ"
TAGS = re.compile(r"<[^>]+>")
BOX = "<blockquote>{}</blockquote>"


def sc(text):
    """Reference conversion: lowercase letters -> small caps, everything else as it is."""
    return "".join(fancy.SMALL_CAPS.get(ch, ch) for ch in text)


def utf16(text):
    return len(text.encode("utf-16-le")) // 2


# =============================================================================
# 1. THE ALPHABET
# =============================================================================
class Alphabet(unittest.TestCase):
    def test_the_alphabet_is_pinned(self):
        self.assertEqual(fancy.restyle(ALPHABET), ALPHABET_SMALL_CAPS)

    def test_capitals_stay_capitals_lowercase_becomes_small_caps(self):
        self.assertEqual(fancy.restyle("Episode Selector"), "Eᴘɪꜱᴏᴅᴇ Sᴇʟᴇᴄᴛᴏʀ")
        self.assertEqual(fancy.restyle("CONTROL CENTER"), "CONTROL CENTER")

    def test_the_hint_line_of_the_model_design(self):
        self.assertEqual(fancy.restyle("Tap an episode button below to download it!"),
                         "Tᴀᴘ ᴀɴ ᴇᴘɪꜱᴏᴅᴇ ʙᴜᴛᴛᴏɴ ʙᴇʟᴏᴡ ᴛᴏ ᴅᴏᴡɴʟᴏᴀᴅ ɪᴛ!")

    def test_digits_punctuation_emoji_and_hindi_are_unchanged(self):
        for text in ("12:30 - 100% ?!", "🎬 ⚡ ✅", "मेरा बॉट चालू है", "…—•"):
            with self.subTest(text=text):
                self.assertEqual(fancy.restyle(text), text)
        self.assertEqual(fancy.restyle("100% (ok)"), "100% (" + sc("ok") + ")")

    def test_x_has_no_small_cap_in_unicode_and_stays(self):
        self.assertEqual(fancy.restyle("xylophone"), "xʏʟᴏᴘʜᴏɴᴇ")

    def test_old_math_headings_get_the_same_look(self):
        cases = {
            "𝐅𝐋𝐘𝐓𝐎𝐍 𝐏𝐑𝐎 𝐀𝐔𝐓𝐎𝐌𝐀𝐓𝐈𝐎𝐍": "Fʟʏᴛᴏɴ Pʀᴏ Aᴜᴛᴏᴍᴀᴛɪᴏɴ",
            "𝐂𝐨𝐧𝐭𝐫𝐨𝐥 𝐂𝐞𝐧𝐭𝐞𝐫": "Cᴏɴᴛʀᴏʟ Cᴇɴᴛᴇʀ",
            "𝘐𝘵𝘢𝘭𝘪𝘤 𝙼𝚘𝚗𝚘": "Iᴛᴀʟɪᴄ Mᴏɴᴏ",
            "<b>𝐒𝐘𝐒𝐓𝐄𝐌</b> ok": "<b>Sʏꜱᴛᴇᴍ</b> " + sc("ok"),
        }
        for src, want in cases.items():
            with self.subTest(src=src):
                self.assertEqual(fancy.restyle(src), want)

    def test_math_digits_become_plain_digits(self):
        self.assertEqual(fancy.restyle("𝟏𝟐𝟑 𝐄𝐏𝟎𝟏"), "123 Eᴘ01")

    def test_empty_and_non_text_values_pass_through(self):
        self.assertEqual(fancy.restyle(""), "")
        self.assertIsNone(fancy.restyle(None))
        self.assertEqual(fancy.restyle(5), 5)

    def test_the_text_never_gets_longer_for_telegram(self):
        """Entity offsets are counted in UTF-16 units: a restyled text must never be longer than the original."""
        corpus = ["Episode Selector 𝐁𝐎𝐋𝐃", "╭ a: b\n├ c: d\n╰ e: f", "━━━━━━━━\nTitle\n━━━━━━━━", "<b>x</b> 𝐅𝐋𝐘𝐓𝐎𝐍 y",
                  "𝘐𝘵𝘢𝘭𝘪𝘤 𝙼𝚘𝚗𝚘 𝟏𝟐𝟑", "plain ascii text only"]
        for text in corpus:
            with self.subTest(text=text):
                self.assertLessEqual(utf16(fancy.restyle(text)), utf16(text))

    def test_restyling_twice_changes_nothing(self):
        corpus = ["Episode Selector", "<b>𝐅𝐋𝐘𝐓𝐎𝐍</b> in <code>Code Here</code>", "╭ a: b\n├ c: d\n╰ e: f",
                  "━━━━━━━━\nTitle\n━━━━━━━━\nbody", "see https://t.me/X and @User and /start {title}", "720p 10MB Episode.mkv"]
        for text in corpus:
            once = fancy.restyle(text)
            with self.subTest(text=text):
                self.assertEqual(fancy.restyle(once), once)


# =============================================================================
# 2. WHAT IS NEVER RESTYLED
# =============================================================================
class Protected(unittest.TestCase):
    CASES = [
        ("<b>bold text</b>", "<b>" + sc("bold text") + "</b>"),
        ('<a href="https://Example.com/AbC?x=Y">click here</a>', '<a href="https://Example.com/AbC?x=Y">' + sc("click here") + "</a>"),
        ("<blockquote expandable>quote here</blockquote>", "<blockquote expandable>" + sc("quote here") + "</blockquote>"),
        ("<code>keep this</code> but change this", "<code>keep this</code> " + sc("but change this")),
        ("<pre>multi\nline code</pre> after", "<pre>multi\nline code</pre> " + sc("after")),
        ('<pre language="python">x = 1</pre>', '<pre language="python">x = 1</pre>'),
        ("`inline code` text", "`inline code` " + sc("text")),
        ("```\nblock code\n``` then", "```\nblock code\n``` " + sc("then")),
        ("see https://t.me/MyChannel/12 now", sc("see ") + "https://t.me/MyChannel/12 " + sc("now")),
        ("open t.me/MyChannel now", sc("open ") + "t.me/MyChannel " + sc("now")),
        ("ping @SomeUser please", sc("ping ") + "@SomeUser " + sc("please")),
        ("use /start or /add_anime now", sc("use ") + "/start " + sc("or ") + "/add_anime " + sc("now")),
        ("path /app/data/db.json ok", sc("path ") + "/app/data/db.json " + sc("ok")),
        ("{title} and {ep}", "{title} " + sc("and ") + "{ep}"),
        ("file Episode.mkv here", sc("file ") + "Episode.mkv " + sc("here")),
        ("quality 720p size 10MB took 5s", sc("quality ") + "720p " + sc("size ") + "10MB " + sc("took ") + "5s"),
        ("fish &amp; chips &lt;3", sc("fish ") + "&amp; " + sc("chips ") + "&lt;3"),
        ("[link text](https://x.y/Z) end", "[" + sc("link text") + "](https://x.y/Z) " + sc("end")),
        ("and/or w/o", sc("and/or w/o")),
    ]

    def test_each_kind_of_protected_text(self):
        for src, want in self.CASES:
            with self.subTest(src=src):
                self.assertEqual(fancy.restyle(src), want)

    def test_the_html_structure_is_never_changed(self):
        """Every tag (with its attributes), every code/pre content and every entity comes out exactly as it went in."""
        pieces = []
        for name, build in sorted(vars(pro_commands).items()):
            if not (name.startswith("p_") and callable(build)) or inspect.iscoroutinefunction(build):
                continue
            if any(p.default is p.empty for p in inspect.signature(build).parameters.values()):
                continue
            _banner, text, _markup = build()
            pieces.append((name, text if isinstance(text, str) else "\n".join(text)))
        self.assertGreaterEqual(len(pieces), 15, "the panel builders were not found")
        for name, html_text in pieces:
            out = fancy.restyle(html_text)
            with self.subTest(panel=name):
                self.assertEqual(TAGS.findall(out), TAGS.findall(html_text))
                self.assertEqual(re.findall(r"<code>.*?</code>", out, re.S), re.findall(r"<code>.*?</code>", html_text, re.S))
                self.assertEqual(re.findall(r"&\w+;", out), re.findall(r"&\w+;", html_text))
                self.assertEqual(re.sub(r"\s", "", TAGS.sub("", out)).count("╭"), 0)
        self.assertTrue(any("◈" in fancy.restyle(t) for _n, t in pieces), "no panel has rows?")

    def test_a_template_with_placeholders_keeps_them_working(self):
        template = "<b>{title}</b> - Episode {ep} [{quality}] by {tag}"
        out = fancy.restyle(template)
        self.assertEqual(sorted(re.findall(r"\{\w+\}", out)), sorted(re.findall(r"\{\w+\}", template)))
        self.assertEqual(out.format(title="T", ep="1", quality="720p", tag="@X").count("{"), 0)


# =============================================================================
# 3. ROWS AND SEPARATORS
# =============================================================================
class RowsAndSeparators(unittest.TestCase):
    def test_rows_become_diamonds(self):
        self.assertEqual(fancy.restyle("╭ A: b\n├ C: d\n╰ E: f"), "◈ A: ʙ\n◈ C: ᴅ\n◈ E: ꜰ")

    def test_rows_right_after_a_box_tag(self):
        self.assertEqual(fancy.restyle("<blockquote>╭ Key: v\n╰ K2: v2</blockquote>"),
                         "<blockquote>◈ Kᴇʏ: ᴠ\n◈ K2: ᴠ2</blockquote>")

    def test_a_row_marker_needs_a_space_and_the_start_of_a_line(self):
        self.assertEqual(fancy.restyle("a ╭ b"), "ᴀ ╭ ʙ")
        self.assertEqual(fancy.restyle("╭x"), "╭x")

    def test_separator_lines_disappear(self):
        for bar in ("━━━━━━━━", "────────", "════════", "▬▬▬▬▬▬▬▬"):
            with self.subTest(bar=bar):
                self.assertEqual(fancy.restyle(f"Title\n{bar}\nRow"), "Tɪᴛʟᴇ\nRᴏᴡ")
                self.assertEqual(fancy.restyle(f"{bar}\nTitle\n{bar}"), "Tɪᴛʟᴇ\n")

    def test_a_short_line_is_not_a_separator(self):
        self.assertEqual(fancy.restyle("a\n━━\nb"), "ᴀ\n━━\nʙ")

    def test_a_separator_between_two_boxes_leaves_one_line_break(self):
        text = "<blockquote>a</blockquote>\n━━━━━━━━\n<blockquote>b</blockquote>"
        self.assertEqual(fancy.restyle(text), "<blockquote>ᴀ</blockquote>\n<blockquote>ʙ</blockquote>")

    def test_a_bar_inside_a_tag_or_a_code_block_is_kept(self):
        for text in ("<b>━━━━━━━━</b>\nhello", "<pre>━━━━━━━━\nx</pre>", "<code>━━━━━━━━</code>"):
            with self.subTest(text=text):
                self.assertIn("━━━━━━━━", fancy.restyle(text))

    def test_box_drawing_inside_a_row_line_is_kept(self):
        self.assertEqual(fancy.restyle("╭───────────────────"), "╭───────────────────")


# =============================================================================
# 4. raw() AND plain()
# =============================================================================
class RawAndPlain(unittest.TestCase):
    def test_raw_text_is_exact_and_the_marks_are_removed(self):
        src = "Preview: " + fancy.raw("<b>Keep Me</b> exactly ╭ like this") + " and the rest"
        out = fancy.restyle(src)
        self.assertEqual(out, "Pʀᴇᴠɪᴇᴡ: <b>Keep Me</b> exactly ╭ like this " + sc("and the rest"))
        self.assertNotIn(fancy.RAW_START, out)
        self.assertNotIn(fancy.RAW_END, out)

    def test_raw_never_nests(self):
        self.assertEqual(fancy.raw(fancy.raw("x")), fancy.raw("x"))
        self.assertEqual(fancy.restyle(fancy.raw(fancy.raw("Keep"))), "Keep")

    def test_without_styling_only_the_marks_go(self):
        src = "Plain " + fancy.raw("<b>Raw</b>") + " text"
        self.assertEqual(fancy.restyle(src, apply=False), "Plain <b>Raw</b> text")

    def test_the_marks_are_private_use_characters_nobody_types(self):
        self.assertEqual((ord(fancy.RAW_START), ord(fancy.RAW_END)), (0xE000, 0xE001))


# =============================================================================
# 5. MARKDOWN ALERTS -> BOXES
# =============================================================================
class MarkdownBoxes(unittest.TestCase):
    def test_markdown_subset_becomes_html(self):
        self.assertEqual(fancy.md_to_html("**b** __i__ `c` [t](https://u.v/x)"),
                         '<b>b</b> <i>i</i> <code>c</code> <a href="https://u.v/x">t</a>')

    def test_special_characters_are_escaped_everywhere(self):
        self.assertEqual(fancy.md_to_html("a < b & c > d"), "a &lt; b &amp; c &gt; d")
        self.assertEqual(fancy.md_to_html("`a<b&c`"), "<code>a&lt;b&amp;c</code>")
        self.assertEqual(fancy.md_to_html("`**not bold**`"), "<code>**not bold**</code>")

    def test_an_alert_becomes_a_title_box_and_detail_boxes(self):
        text = ("📥 **NEW EPISODE**\n━━━━━━━━━━━━\n╭ 🎬 **Anime:** `Frieren`\n╰ 📺 **Episode:** 5\n\n"
                "Done & dusted")
        self.assertEqual(
            fancy.md_box(text),
            "<blockquote>📥 <b>NEW EPISODE</b></blockquote>\n"
            "<blockquote>╭ 🎬 <b>Anime:</b> <code>Frieren</code>\n╰ 📺 <b>Episode:</b> 5</blockquote>\n"
            "<blockquote>Done &amp; dusted</blockquote>")

    def test_empty_text_gives_nothing(self):
        self.assertEqual(fancy.md_box(""), "")
        self.assertEqual(fancy.md_box(None), "")
        self.assertEqual(fancy.md_box("━━━━━━━━\n━━━━━━━━"), "")

    def test_the_boxes_are_valid_telegram_html_after_restyling(self):
        out = fancy.restyle(fancy.md_box("⚠️ **MongoDB down**\n\n╭ 🗄 **Cluster:** `main`\n╰ ⏱ **Since:** 5 min"))
        self.assertEqual(out.count("<blockquote>"), out.count("</blockquote>"))
        self.assertEqual(out.count("<b>"), out.count("</b>"))
        self.assertIn("◈ 🗄", out)
        self.assertIn("<code>main</code>", out)


# =============================================================================
# 6. THE WRAPPER  (install / uninstall)
# =============================================================================
class RecordingClient:
    """A stand-in for the pyrogram Client that records what would go to Telegram."""

    def __init__(self):
        self.calls = []

    def _rec(self, method, **kw):
        self.calls.append((method, kw))
        return "result-of-" + method

    async def send_message(self, chat_id, text, parse_mode=None, reply_markup=None, **kw):
        return self._rec("send_message", chat_id=chat_id, text=text, parse_mode=parse_mode)

    async def edit_message_text(self, chat_id, message_id, text, parse_mode=None, reply_markup=None, **kw):
        return self._rec("edit_message_text", chat_id=chat_id, text=text)

    async def send_photo(self, chat_id, photo, caption=None, parse_mode=None, reply_markup=None):
        return self._rec("send_photo", chat_id=chat_id, caption=caption)

    async def send_video(self, chat_id, video, caption=None, parse_mode=None, **kw):
        return self._rec("send_video", chat_id=chat_id, caption=caption)

    async def send_document(self, chat_id, document, caption=None, parse_mode=None, **kw):
        return self._rec("send_document", chat_id=chat_id, caption=caption)

    async def send_animation(self, chat_id, animation, caption=None, **kw):
        return self._rec("send_animation", chat_id=chat_id, caption=caption)

    async def send_audio(self, chat_id, audio, caption=None, **kw):
        return self._rec("send_audio", chat_id=chat_id, caption=caption)

    async def send_voice(self, chat_id, voice, caption=None, **kw):
        return self._rec("send_voice", chat_id=chat_id, caption=caption)

    async def edit_message_caption(self, chat_id, message_id, caption, parse_mode=None, reply_markup=None):
        return self._rec("edit_message_caption", chat_id=chat_id, caption=caption)

    async def copy_message(self, chat_id, from_chat_id, message_id, caption=None, **kw):
        return self._rec("copy_message", chat_id=chat_id, caption=caption)

    async def edit_message_media(self, chat_id, message_id, media, reply_markup=None):
        return self._rec("edit_message_media", chat_id=chat_id, media=media)

    async def send_media_group(self, chat_id, media):
        return self._rec("send_media_group", chat_id=chat_id, media=media)

    async def answer_callback_query(self, callback_query_id, text=None, show_alert=False, **kw):
        return self._rec("answer_callback_query", text=text, show_alert=show_alert)

    async def delete_messages(self, chat_id, message_ids):
        return self._rec("delete_messages", chat_id=chat_id)


class Wrapper(unittest.IsolatedAsyncioTestCase):
    LOG_CHANNEL = -1001111111111

    def setUp(self):
        self.state = {"on": True}
        self.client = RecordingClient()
        fancy.install(self.client, enabled=lambda: self.state["on"], extra_chats=lambda: [self.LOG_CHANNEL, None])
        self.addCleanup(fancy.uninstall, self.client)

    def last(self, key):
        return self.client.calls[-1][1][key]

    async def test_a_private_chat_is_restyled_with_positional_and_keyword_arguments(self):
        await self.client.send_message(5, "hello there")
        self.assertEqual(self.last("text"), sc("hello there"))
        await self.client.send_message(chat_id=5, text="Hello again", parse_mode=ParseMode.HTML)
        self.assertEqual(self.last("text"), "Hᴇʟʟᴏ ᴀɢᴀɪɴ")
        self.assertEqual(self.last("parse_mode"), ParseMode.HTML)

    async def test_channels_and_groups_are_never_restyled(self):
        for chat in (-1002222222222, -4455, "@some_channel", "-1002222222222"):
            with self.subTest(chat=chat):
                await self.client.send_message(chat, "new episode out now")
                self.assertEqual(self.last("text"), "new episode out now")

    async def test_the_log_channel_is_restyled(self):
        await self.client.send_message(self.LOG_CHANNEL, "upload done")
        self.assertEqual(self.last("text"), sc("upload done"))

    async def test_me_and_numeric_strings_are_private_chats(self):
        for chat in ("me", "123456", 123456):
            with self.subTest(chat=chat):
                await self.client.send_message(chat, "ok")
                self.assertEqual(self.last("text"), sc("ok"))

    async def test_every_text_and_caption_method(self):
        calls = [
            ("send_message", dict(chat_id=1, text="some text")),
            ("edit_message_text", dict(chat_id=1, message_id=2, text="some text")),
            ("send_photo", dict(chat_id=1, photo="p", caption="some text")),
            ("send_video", dict(chat_id=1, video="v", caption="some text")),
            ("send_document", dict(chat_id=1, document="d", caption="some text")),
            ("send_animation", dict(chat_id=1, animation="a", caption="some text")),
            ("send_audio", dict(chat_id=1, audio="a", caption="some text")),
            ("send_voice", dict(chat_id=1, voice="v", caption="some text")),
            ("edit_message_caption", dict(chat_id=1, message_id=2, caption="some text")),
            ("copy_message", dict(chat_id=1, from_chat_id=2, message_id=3, caption="some text")),
        ]
        self.assertEqual({name for name, _kw in calls}, set(fancy._TEXT_METHODS))
        for name, kwargs in calls:
            with self.subTest(method=name):
                result = await getattr(self.client, name)(**kwargs)
                self.assertEqual(result, "result-of-" + name)
                field = fancy._TEXT_METHODS[name]
                self.assertEqual(self.last(field), sc("some text"))

    async def test_text_that_comes_with_its_own_entities_is_left_alone(self):
        class Entities(RecordingClient):
            async def send_message(self, chat_id, text, entities=None, **kw):
                return self._rec("send_message", chat_id=chat_id, text=text)

            async def send_photo(self, chat_id, photo, caption=None, caption_entities=None, **kw):
                return self._rec("send_photo", chat_id=chat_id, caption=caption)

        client = Entities()
        fancy.install(client)
        self.addCleanup(fancy.uninstall, client)
        await client.send_message(5, "offsets matter ━━━", entities=["entity"])
        self.assertEqual(client.calls[-1][1]["text"], "offsets matter ━━━")
        await client.send_photo(5, "p", caption="offsets matter", caption_entities=["entity"])
        self.assertEqual(client.calls[-1][1]["caption"], "offsets matter")
        await client.send_message(5, "no entities here", entities=None)
        self.assertEqual(client.calls[-1][1]["text"], sc("no entities here"))

    async def test_a_missing_caption_stays_missing(self):
        await self.client.send_photo(1, "p")
        self.assertIsNone(self.last("caption"))
        await self.client.copy_message(1, 2, 3)
        self.assertIsNone(self.last("caption"))

    async def test_media_captions_are_restyled_on_a_copy(self):
        media = InputMediaPhoto("file", caption="some caption")
        await self.client.edit_message_media(1, 2, media)
        sent = self.last("media")
        self.assertEqual(sent.caption, sc("some caption"))
        self.assertEqual(media.caption, "some caption", "the caller's own object must not change (a retry would restyle twice)")
        group = [InputMediaPhoto("a", caption="first one"), InputMediaPhoto("b")]
        await self.client.send_media_group(1, group)
        sent = self.last("media")
        self.assertEqual([getattr(m, "caption", None) for m in sent], [sc("first one"), None])
        self.assertEqual(group[0].caption, "first one")

    async def test_media_captions_of_a_channel_stay(self):
        await self.client.edit_message_media(-100123, 2, InputMediaPhoto("file", caption="channel caption"))
        self.assertEqual(self.last("media").caption, "channel caption")

    async def test_button_toasts_are_restyled(self):
        await self.client.answer_callback_query("1", text="saved ok", show_alert=True)
        self.assertEqual(self.last("text"), sc("saved ok"))
        self.assertTrue(self.last("show_alert"))
        await self.client.answer_callback_query("1")
        self.assertIsNone(self.last("text"))
        await self.client.answer_callback_query("1", text="")
        self.assertEqual(self.last("text"), "")

    async def test_switched_off_nothing_changes_but_the_raw_marks_are_removed(self):
        self.state["on"] = False
        await self.client.send_message(5, "hello " + fancy.raw("<b>Keep</b>"))
        self.assertEqual(self.last("text"), "hello <b>Keep</b>")
        await self.client.answer_callback_query("1", text="saved ok")
        self.assertEqual(self.last("text"), "saved ok")

    async def test_the_switch_is_read_at_every_call(self):
        await self.client.send_message(5, "one")
        self.state["on"] = False
        await self.client.send_message(5, "two")
        self.state["on"] = True
        await self.client.send_message(5, "three")
        self.assertEqual([c[1]["text"] for c in self.client.calls], [sc("one"), "two", sc("three")])

    async def test_raw_text_reaches_every_chat_exactly(self):
        for chat in (5, -1002222222222):
            await self.client.send_message(chat, fancy.raw("<b>Exact ╭ Copy</b>"))
            self.assertEqual(self.last("text"), "<b>Exact ╭ Copy</b>")

    async def test_plain_context_switches_the_restyling_off_for_that_block_only(self):
        with fancy.plain():
            await self.client.send_message(5, "inside")
            await self.client.answer_callback_query("1", text="inside")
        await self.client.send_message(5, "outside")
        self.assertEqual([c[1].get("text") for c in self.client.calls], ["inside", "inside", sc("outside")])

    async def test_if_restyling_fails_the_original_text_is_sent(self):
        with mock.patch.object(fancy, "restyle", side_effect=RuntimeError("boom")), mock.patch("builtins.print") as shown:
            result = await self.client.send_message(5, "original text")
        self.assertEqual(result, "result-of-send_message")
        self.assertEqual(self.last("text"), "original text")
        self.assertTrue(any("Fancy Warning" in str(c) for c in shown.call_args_list))

    async def test_errors_of_telegram_reach_the_caller_untouched(self):
        async def failing(chat_id, text, **kw):
            raise FloodWait(value=7)

        client = SimpleNamespace(send_message=failing)
        fancy.install(client)
        with self.assertRaises(FloodWait):
            await client.send_message(5, "x")
        # bad arguments are the original method's business, not the wrapper's
        with mock.patch("builtins.print"):
            with self.assertRaises(TypeError):
                await self.client.send_message(5)

    async def test_methods_that_carry_no_text_are_not_wrapped(self):
        self.assertNotIn("delete_messages", self.client.__dict__)
        await self.client.delete_messages(5, 1)
        self.assertEqual(self.client.calls[-1][0], "delete_messages")

    async def test_install_twice_wraps_once_and_uninstall_restores(self):
        fancy.install(self.client, enabled=lambda: True)          # second call: ignored
        await self.client.send_message(5, "abc")
        self.assertEqual(len(self.client.calls), 1)
        self.assertEqual(self.last("text"), sc("abc"))
        self.assertEqual(self.client.send_message.__name__, "send_message")
        fancy.uninstall(self.client)
        self.assertNotIn("send_message", self.client.__dict__)
        await self.client.send_message(5, "abc")
        self.assertEqual(self.last("text"), "abc")
        fancy.uninstall(self.client)                                # twice is fine


# =============================================================================
# 7. PANELS (ui.py)
# =============================================================================
class UiClient:
    """Records the text / caption of everything ui.py sends or edits."""

    def __init__(self):
        self.calls = []
        self.me = SimpleNamespace(id=777)
        self._mid = 100

    def _msg(self, chat_id):
        self._mid += 1
        return SimpleNamespace(id=self._mid, chat=SimpleNamespace(id=chat_id), photo=SimpleNamespace(file_id=f"F{self._mid}"))

    async def send_photo(self, chat_id, photo, caption=None, parse_mode=None, reply_markup=None):
        self.calls.append(("send_photo", caption))
        return self._msg(chat_id)

    async def send_message(self, chat_id, text, reply_markup=None, parse_mode=None, **kw):
        self.calls.append(("send_message", text))
        return self._msg(chat_id)

    async def edit_message_caption(self, chat_id, message_id, caption, parse_mode=None, reply_markup=None):
        self.calls.append(("edit_message_caption", caption))
        return self._msg(chat_id)

    async def edit_message_media(self, chat_id, message_id, media, reply_markup=None):
        self.calls.append(("edit_message_media", media.caption))
        return self._msg(chat_id)

    async def edit_message_text(self, chat_id, message_id, text, parse_mode=None, reply_markup=None, **kw):
        self.calls.append(("edit_message_text", text))
        return self._msg(chat_id)

    async def delete_messages(self, chat_id, ids):
        return True

    @property
    def text(self):
        return self.calls[-1][1]


def panel(blocks=None, banner="home", buttons=True):
    blocks = [ui.bq("<b>Hello</b> world")] if blocks is None else blocks
    return banner, blocks, (ui.board([ui.btn("Go", "p:home", "blue", 1)]) if buttons else None)


class PanelCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._data = copy.deepcopy(db.data)
        self.addCleanup(setattr, db, "data", self._data)
        self.client = UiClient()
        ui._SHOWN.clear()
        patch = mock.patch("builtins.print")
        patch.start()
        self.addCleanup(patch.stop)
        db.data["settings"]["fancy_ui"] = True
        self.pictures("auto")

    def fancy_off(self):
        db.data["settings"]["fancy_ui"] = False

    def pictures(self, mode):
        db.data["settings"]["panel_pic_mode"] = mode
        db.data["settings"]["panel_pic_file_id"] = "CUSTOM-FILE" if mode == "custom" else None


class NewLookOfPanels(PanelCase):
    HEAD = "<blockquote><b>🎛 Control Center</b></blockquote>"
    HINT = "<i>Tap a button below to open a section!</i>"

    async def test_title_box_on_top_and_hint_as_the_last_line_of_the_last_box(self):
        await ui.send(self.client, 1, panel())
        self.assertEqual(self.client.calls[-1][0], "send_photo")
        self.assertEqual(self.client.text, self.HEAD + "\n<blockquote><b>Hello</b> world\n" + self.HINT + "</blockquote>")

    async def test_the_old_look_is_exactly_as_before(self):
        self.fancy_off()
        await ui.send(self.client, 1, panel())
        self.assertEqual(self.client.text, "<blockquote><b>Hello</b> world</blockquote>")

    async def test_text_mode_has_a_title_in_both_looks(self):
        self.pictures("off")
        await ui.send(self.client, 1, panel())
        self.assertEqual(self.client.calls[-1][0], "send_message")
        self.assertTrue(self.client.text.startswith(self.HEAD), self.client.text)
        self.fancy_off()
        await ui.send(self.client, 1, panel())
        self.assertTrue(self.client.text.startswith("<blockquote><b>🎛 CONTROL CENTER</b></blockquote>"), self.client.text)
        self.assertNotIn("<i>", self.client.text)

    async def test_a_custom_photo_has_the_title_in_both_looks(self):
        self.pictures("custom")
        await ui.send(self.client, 1, panel())
        self.assertTrue(self.client.text.startswith(self.HEAD), self.client.text)
        self.fancy_off()
        await ui.send(self.client, 1, panel())
        self.assertTrue(self.client.text.startswith("<blockquote><b>🎛 CONTROL CENTER</b></blockquote>"), self.client.text)

    async def test_no_hint_when_there_is_no_button(self):
        await ui.send(self.client, 1, panel(buttons=False))
        self.assertNotIn("<i>", self.client.text)
        self.assertTrue(self.client.text.startswith(self.HEAD))

    async def test_a_panel_without_a_title_gets_neither_title_nor_hint(self):
        await ui.send(self.client, 1, panel(banner="no-such-banner"))
        self.assertEqual(self.client.text, "<blockquote><b>Hello</b> world</blockquote>")

    async def test_the_hint_goes_into_the_last_of_several_boxes(self):
        await ui.send(self.client, 1, panel([ui.bq("first"), ui.bq("second")]))
        self.assertIn("<blockquote>first</blockquote>\n<blockquote>second\n" + self.HINT + "</blockquote>", self.client.text)

    async def test_a_last_block_that_is_not_a_box_gets_the_hint_on_a_new_line(self):
        await ui.send(self.client, 1, panel(["<b>just text</b>"]))
        self.assertTrue(self.client.text.endswith("<b>just text</b>\n" + self.HINT), self.client.text)

    async def test_every_panel_has_a_hint(self):
        self.assertEqual(set(ui.HINTS), set(ui.TITLES))
        for banner in ui.TITLES:
            with self.subTest(banner=banner):
                await ui.send(self.client, 1, panel(banner=banner))
                self.assertIn("<i>" + html.escape(ui.HINTS[banner]) + "</i>", self.client.text)

    async def test_title_and_hint_are_never_the_part_that_gets_cut(self):
        for mode, limit in (("auto", ui.CAPTION_LIMIT), ("off", ui.TEXT_LIMIT)):
            self.pictures(mode)
            blocks = [ui.bq(f"block {i} " + "x" * 150) for i in range(30)]
            await ui.send(self.client, 1, panel(blocks))
            text = self.client.text
            with self.subTest(mode=mode):
                self.assertLessEqual(ui.vis_len(text), limit)
                self.assertTrue(text.startswith(self.HEAD))
                self.assertTrue(text.endswith(self.HINT + "</blockquote>"), text[-120:])
                self.assertIn("block 0 ", text)
                self.assertNotIn("block 29 ", text)

    async def test_editing_a_panel_uses_the_same_composition(self):
        msg = ui.msg_ref(1, 10, photo=True)
        await ui.edit(self.client, msg, panel())
        self.assertIn(self.client.calls[-1][0], ("edit_message_caption", "edit_message_media"))
        self.assertEqual(self.client.text, self.HEAD + "\n<blockquote><b>Hello</b> world\n" + self.HINT + "</blockquote>")
        self.pictures("off")
        await ui.edit(self.client, ui.msg_ref(1, 11, photo=False), panel())
        self.assertEqual(self.client.calls[-1][0], "edit_message_text")
        self.assertTrue(self.client.text.startswith(self.HEAD))

    async def test_title_blocks_are_title_case_only_in_the_new_look(self):
        self.assertEqual(ui.title_block("settings"), "<blockquote><b>⚙️ Settings</b></blockquote>")
        self.assertEqual(ui.title_block("leech"), "<blockquote><b>⚡ Leech &amp; Rename</b></blockquote>")
        self.fancy_off()
        self.assertEqual(ui.title_block("settings"), "<blockquote><b>⚙️ SETTINGS</b></blockquote>")
        self.assertEqual(ui.title_block("nope"), "")

    async def test_the_real_panels_fit_with_title_and_hint(self):
        """Every real panel, with the new title box and hint line, still fits the caption limit without losing a box."""
        for name, build in sorted(vars(pro_commands).items()):
            if not (name.startswith("p_") and callable(build)) or inspect.iscoroutinefunction(build):
                continue
            if any(p.default is p.empty for p in inspect.signature(build).parameters.values()):
                continue
            banner, blocks, markup = build()
            with self.subTest(panel=name):
                self.pictures("auto")
                await ui.send(self.client, 1, (banner, blocks, markup))
                text = self.client.text
                self.assertLessEqual(ui.vis_len(text), ui.CAPTION_LIMIT)
                self.assertEqual(text.count("<blockquote>"), text.count("</blockquote>"))
                if ui.TITLES.get(banner):
                    self.assertIn("<i>" + html.escape(ui.HINTS[banner]) + "</i>", text)


class BoxedReplies(PanelCase):
    def message(self):
        sent = []

        async def reply_text(text, reply_markup=None, parse_mode=None, **kw):
            sent.append(text)
            return SimpleNamespace(id=1, chat=SimpleNamespace(id=1))

        return SimpleNamespace(reply_text=reply_text, chat=SimpleNamespace(id=1)), sent

    async def test_a_plain_reply_is_put_in_a_box(self):
        message, sent = self.message()
        await ui.reply(message, "✅ <b>Saved</b>\nIt works.")
        self.assertEqual(sent, ["<blockquote>✅ <b>Saved</b>\nIt works.</blockquote>"])

    async def test_replies_that_already_have_boxes_or_code_blocks_stay(self):
        for text in (ui.bq("✅ <b>Saved</b>"), "<b>x</b>\n<pre>code</pre>", ui.bq("a") + "\n" + ui.bq("b")):
            message, sent = self.message()
            await ui.reply(message, text)
            with self.subTest(text=text):
                self.assertEqual(sent, [text])

    async def test_a_preview_of_a_channel_post_is_never_boxed_or_changed(self):
        message, sent = self.message()
        await ui.reply(message, fancy.raw("<b>Anime</b> channel post without a box"))
        self.assertEqual(sent, [fancy.raw("<b>Anime</b> channel post without a box")])    # the wrapper removes the marks later

    async def test_the_old_look_replies_as_before(self):
        self.fancy_off()
        message, sent = self.message()
        await ui.reply(message, "✅ <b>Saved</b>")
        self.assertEqual(sent, ["✅ <b>Saved</b>"])


# =============================================================================
# 8. THE SWITCH AND THE PREVIEWS (pro_commands.py, database.py)
# =============================================================================
class Switch(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._data = copy.deepcopy(db.data)
        self._cfg = Config.FANCY_UI
        self.addCleanup(setattr, db, "data", self._data)
        self.addCleanup(setattr, Config, "FANCY_UI", self._cfg)
        patch = mock.patch.object(db, "save_db", new=mock.AsyncMock())
        patch.start()
        self.addCleanup(patch.stop)

    async def test_the_setting_follows_the_env_default_until_you_choose(self):
        db.data["settings"]["fancy_ui"] = None
        Config.FANCY_UI = True
        self.assertTrue(db.get_fancy_ui())
        Config.FANCY_UI = False
        self.assertFalse(db.get_fancy_ui())
        await db.set_fancy_ui(True)
        self.assertTrue(db.get_fancy_ui())
        await db.set_fancy_ui(False)
        Config.FANCY_UI = True
        self.assertFalse(db.get_fancy_ui(), "your choice in the panel wins over the env default")
        await db.set_fancy_ui(None)
        self.assertTrue(db.get_fancy_ui())

    async def test_the_button_flips_the_setting_and_redraws_the_same_panel(self):
        await db.set_fancy_ui(True)
        render = mock.AsyncMock()
        query = SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(id=1), id=5))
        with mock.patch.object(pro_commands, "_render", render):
            toast = await pro_commands.route(None, query, "t:fancy")
            self.assertEqual(toast, "✨ New design OFF")
            self.assertFalse(db.get_fancy_ui())
            toast = await pro_commands.route(None, query, "t:fancy")
            self.assertEqual(toast, "✨ New design ON")
            self.assertTrue(db.get_fancy_ui())
        self.assertEqual(render.await_count, 2)
        self.assertEqual(render.await_args.args[2], "p:st_ui")

    async def test_the_panel_shows_the_state_and_has_the_button(self):
        for state in (True, False):
            await db.set_fancy_ui(state)
            _banner, text, markup = pro_commands.p_st_ui()
            body = "\n".join(text)
            flat = [b for row in markup.inline_keyboard for b in row]
            with self.subTest(state=state):
                self.assertIn(f"<b>New design:</b> <code>{'ON' if state else 'OFF'}</code>", body)
                button = next(b for b in flat if getattr(b, "callback_data", None) == "t:fancy")
                self.assertIn("New Design", button.text)
                self.assertIn("ON" if state else "OFF", button.text)

    async def test_x_preview_sends_an_exact_copy_of_the_channel_post(self):
        reply = mock.AsyncMock()
        query = SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(id=1), id=5), from_user=SimpleNamespace(id=1))
        with mock.patch.object(ui, "reply", reply):
            toast = await pro_commands._action(None, query, ["preview"])
        self.assertIn("Preview", toast)
        text = reply.await_args.args[1]
        self.assertTrue(text.startswith(fancy.RAW_START) and text.endswith(fancy.RAW_END), "the preview must be wrapped in raw()")
        self.assertEqual(fancy.restyle(text), text[1:-1])

    async def test_saved_caption_templates_show_the_preview_as_it_will_look_in_the_channel(self):
        template = "<b>{title}</b> quote box ╭ {episode}"
        for kind, key in (("gpcap", None), ("pcap", 1)):
            db.data["animes"] = {"1": {"title": "Solo Leveling", "season": "S01", "source_id": 1, "target_id": 2}}
            ok, reply = await pro_commands.apply_setting({"kind": kind, "key": key}, template)
            with self.subTest(kind=kind):
                self.assertTrue(ok, reply)
                head, _, preview = reply.partition("<b>Preview:</b>\n")
                self.assertTrue(preview.startswith(fancy.RAW_START) and preview.endswith(fancy.RAW_END), preview)
                self.assertEqual(fancy.restyle(preview), "<b>Solo Leveling</b> quote box ╭ 05")
                self.assertIn(sc("saved"), fancy.restyle(head))


# =============================================================================
# 9. ALERTS OF THE WORKER (worker.py)
# =============================================================================
class RecordingBot:
    def __init__(self, fail_html=None):
        self.sent = []
        self.fail_html = fail_html

    async def send_message(self, chat_id, text, parse_mode=None, **kw):
        if parse_mode == ParseMode.HTML and self.fail_html is not None:
            raise self.fail_html
        self.sent.append((chat_id, text, parse_mode))


class WorkerAlerts(unittest.IsolatedAsyncioTestCase):
    ALERT = "📥 **NEW EPISODE**\n━━━━━━━━\n╭ 🎬 **Anime:** `Frieren`\n╰ 📺 **Episode:** 5"

    async def asyncSetUp(self):
        self._data = copy.deepcopy(db.data)
        self.addCleanup(setattr, db, "data", self._data)
        db.data["settings"]["fancy_ui"] = True
        db.data["settings"]["notify_level"] = "all"
        self.worker = AutomationWorker()
        self.worker._log_targets = lambda: [111, 222]

    async def test_the_alert_goes_out_as_boxes(self):
        self.worker.bot_app = RecordingBot()
        await self.worker._notify_owner(self.ALERT, "info")
        self.assertEqual([c[0] for c in self.worker.bot_app.sent], [111, 222])
        chat, text, mode = self.worker.bot_app.sent[0]
        self.assertEqual(mode, ParseMode.HTML)
        self.assertEqual(text, fancy.md_box(self.ALERT))
        self.assertEqual(text.count("<blockquote>"), 2)

    async def test_the_old_look_sends_the_markdown_text_as_before(self):
        db.data["settings"]["fancy_ui"] = False
        self.worker.bot_app = RecordingBot()
        await self.worker._notify_owner(self.ALERT, "info")
        self.assertEqual([(c, t, m) for c, t, m in self.worker.bot_app.sent],
                         [(111, self.ALERT, ParseMode.MARKDOWN), (222, self.ALERT, ParseMode.MARKDOWN)])

    async def test_when_telegram_refuses_the_boxes_the_old_text_is_sent(self):
        self.worker.bot_app = RecordingBot(fail_html=ValueError("ENTITY_BOUNDS_INVALID"))
        await self.worker._notify_owner(self.ALERT, "info")
        self.assertEqual([(c, t, m) for c, t, m in self.worker.bot_app.sent],
                         [(111, self.ALERT, ParseMode.MARKDOWN), (222, self.ALERT, ParseMode.MARKDOWN)])

    async def test_a_flood_wait_is_not_answered_with_a_second_message(self):
        self.worker.bot_app = RecordingBot(fail_html=FloodWait(value=30))
        await self.worker._notify_owner(self.ALERT, "info")
        self.assertEqual(self.worker.bot_app.sent, [])

    async def test_the_alert_level_still_decides(self):
        db.data["settings"]["notify_level"] = "errors"
        self.worker.bot_app = RecordingBot()
        await self.worker._notify_owner(self.ALERT, "info")
        self.assertEqual(self.worker.bot_app.sent, [])
        await self.worker._notify_owner(self.ALERT, "error")
        self.assertEqual(len(self.worker.bot_app.sent), 2)


# =============================================================================
# 10. JOINING A CHANNEL (commands.py)
# =============================================================================
class FakeUser:
    def __init__(self, join=None, chat=None):
        self.join_script = list(join or [])
        self.chat = chat
        self.joins = 0

    def __getattr__(self, name):                       # @user_app.on_message(...) and friends: register nothing
        if name.startswith("on_"):
            return lambda *args, **kwargs: (lambda func: func)
        raise AttributeError(name)

    async def join_chat(self, target):
        self.joins += 1
        err = self.join_script.pop(0) if self.join_script else None
        if err is not None:
            raise err
        return SimpleNamespace(id=-1001, title="Source")

    async def get_chat(self, target):
        if self.chat is None:
            raise ValueError("CHANNEL_PRIVATE")
        return SimpleNamespace(id=-1001, title="Source")


class JoinLimit(unittest.IsolatedAsyncioTestCase):
    def sleeps(self):
        recorded = []

        async def fake_sleep(seconds, *a, **k):
            recorded.append(seconds)

        patcher = mock.patch.object(commands.asyncio, "sleep", fake_sleep)
        patcher.start()
        self.addCleanup(patcher.stop)
        return recorded

    async def test_a_normal_join_just_works(self):
        user = FakeUser()
        chat = await commands.join_chat_limited(user, "@x")
        self.assertEqual(chat.id, -1001)

    async def test_a_short_limit_is_waited_out_once(self):
        slept = self.sleeps()
        user = FakeUser(join=[FloodWait(value=5)])
        chat = await commands.join_chat_limited(user, "@x")
        self.assertEqual((chat.id, slept, user.joins), (-1001, [6], 2))

    async def test_a_long_limit_is_reported_at_once_without_sleeping(self):
        slept = self.sleeps()
        user = FakeUser(join=[FloodWait(value=3600)])
        with self.assertRaises(commands.JoinRateLimited) as ctx:
            await commands.join_chat_limited(user, "@x")
        self.assertEqual((ctx.exception.seconds, slept, user.joins), (3600, [], 1))

    async def test_a_second_limit_after_waiting_is_reported_not_waited_again(self):
        slept = self.sleeps()
        user = FakeUser(join=[FloodWait(value=5), FloodWait(value=40)])
        with self.assertRaises(commands.JoinRateLimited) as ctx:
            await commands.join_chat_limited(user, "@x")
        self.assertEqual((ctx.exception.seconds, slept, user.joins), (40, [6], 2))

    async def test_already_a_member_is_still_signalled_to_the_caller(self):
        user = FakeUser(join=[UserAlreadyParticipant()])
        with self.assertRaises(UserAlreadyParticipant):
            await commands.join_chat_limited(user, "@x")


class BatchWithLimitedJoin(unittest.IsolatedAsyncioTestCase):
    """The /batch command end to end: a rate-limited join must not freeze it."""

    async def asyncSetUp(self):
        class App:
            def __init__(self):
                self.handlers = []

            def __getattr__(self, name):
                if name.startswith("on_"):
                    def factory(flt=None, group=0):
                        def decorate(func):
                            self.handlers.append((name, group, func))
                            return func
                        return decorate
                    return factory
                raise AttributeError(name)

        self.app = App()
        self.slept = []

        async def fake_sleep(seconds, *a, **k):
            self.slept.append(seconds)

        patches = [mock.patch.object(commands, "_spawn", lambda coro: coro.close()),
                   mock.patch.object(commands.asyncio, "sleep", fake_sleep),
                   mock.patch("builtins.print")]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def command(self, user):
        commands.register_all_handlers(self.app, user)
        return next(f for _n, _g, f in self.app.handlers if f.__name__ == "batch_cmd")

    def message(self):
        edits = []

        async def edit_text(text, **kw):
            edits.append(text)

        async def reply_text(text, **kw):
            return SimpleNamespace(edit_text=edit_text)

        msg = SimpleNamespace(text="/batch @SourceChan 100 125", reply_text=reply_text,
                              from_user=SimpleNamespace(id=Config.OWNER_ID or 1))
        return msg, edits

    async def test_a_long_limit_gives_a_clear_answer_and_no_sleep(self):
        handler = self.command(FakeUser(join=[FloodWait(value=7200)], chat=None))
        msg, edits = self.message()
        await asyncio.wait_for(handler(None, msg), 5)
        self.assertEqual(self.slept, [])
        self.assertEqual(len(edits), 1)
        self.assertIn("Source Access Error", edits[0])
        self.assertIn("<code>7200</code>", edits[0])

    async def test_a_long_limit_does_not_matter_when_the_userbot_is_in_the_channel_already(self):
        handler = self.command(FakeUser(join=[FloodWait(value=7200)], chat=True))
        msg, edits = self.message()
        await asyncio.wait_for(handler(None, msg), 5)
        self.assertEqual(self.slept, [])
        self.assertIn("Unregistered Channel", edits[0])           # got past the join: the channel is simply not linked

    async def test_a_short_limit_is_waited_once_and_the_command_goes_on(self):
        handler = self.command(FakeUser(join=[FloodWait(value=4)], chat=None))
        msg, edits = self.message()
        await asyncio.wait_for(handler(None, msg), 5)
        self.assertEqual(self.slept, [5])
        self.assertIn("Unregistered Channel", edits[0])


# =============================================================================
# 11. WIRING
# =============================================================================
class Wiring(unittest.TestCase):
    def source(self, name):
        with open(os.path.join(ft.PROJECT_ROOT, name), encoding="utf-8") as handle:
            return handle.read()

    def test_main_installs_the_new_design_on_the_controller_bot_only(self):
        src = self.source("main.py")
        compile(src, "main.py", "exec")
        self.assertEqual(src.count("fancy.install("), 1)
        self.assertIn("fancy.install(bot_app, enabled=db.get_fancy_ui", src)
        self.assertLess(src.index("bot_app = Client("), src.index("fancy.install("))
        self.assertLess(src.index("fancy.install("), src.index("user_app = Client("))
        self.assertIn("db.get_log_channel()", src[src.index("fancy.install("):src.index("user_app = Client(")])

    def test_the_channel_helpers_of_the_worker_do_not_use_the_boxed_alert_path(self):
        src = self.source("worker.py")
        self.assertEqual(src.count("fancy.md_box("), 1, "only _notify_owner turns text into boxes")

    def test_the_env_default_exists(self):
        self.assertIsInstance(Config.FANCY_UI, bool)


if __name__ == "__main__":
    unittest.main()
