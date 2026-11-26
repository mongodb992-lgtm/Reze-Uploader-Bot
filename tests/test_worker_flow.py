"""
End-to-end tests of the userbot's rename-bot automation against FAKE rename bots (tests/fake_telegram.py).

What is real here:   worker.py (process_with_rename_fallback, _handle_incoming_message, the button flow glue),
                     rename_flow.py, database.py settings, config.py.
What is faked:       Telegram - the chat, the userbot client and the rename bots.

Run:   python -m unittest discover -s tests -v        (or:  python -m pytest tests -q)
"""
import asyncio
import copy
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fake_telegram as ft  # noqa: E402  (installs the pyrogram stand-in if needed, adds the project root to sys.path)

from pyrogram.enums import ParseMode  # noqa: E402
from pyrogram.errors import FloodWait  # noqa: E402

from config import Config  # noqa: E402
from database import db  # noqa: E402
from rename_flow import Step  # noqa: E402
from worker import AutomationWorker  # noqa: E402

NAME = "[S01E01] Solo Leveling [720p] @Reze_Anime_Hindi.mkv"
SOURCE = "[SubGroup] Solo Leveling - 01 (1080p) [ABCD1234].mkv"


def four(**kwargs):
    """factory for a FourGbBot with options"""
    return lambda chat: ft.FourGbBot(chat, **kwargs)


class FlowCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._db_data = copy.deepcopy(db.data)
        self._cfg = {k: getattr(Config, k) for k in ("REPLY_DELAY", "FLOW_STEP_DELAY", "RENAME_TIMEOUT")}
        Config.REPLY_DELAY = 0
        Config.FLOW_STEP_DELAY = 0
        Config.RENAME_TIMEOUT = 8
        db.data["rename_bots"] = []
        db.data["settings"]["rename_output"] = "video"
        self.worker = AutomationWorker()
        self.worker.user_id = 42
        self.worker.bot_id = 999
        self.chats = []
        self.app = None

    async def asyncTearDown(self):
        db.data = self._db_data
        for key, value in self._cfg.items():
            setattr(Config, key, value)

    # ---- helpers
    def add_bot(self, make_bot, username="fourgb_rename_bot", command="DIRECT", **chat_kwargs):
        chat = ft.FakeChat(make_bot, bot_username=username, chat_id=7000 + len(self.chats) + 1, **chat_kwargs)
        self.chats.append(chat)
        db.data["rename_bots"].append({"username": f"@{username}", "command": command})
        return chat

    def connect(self):
        if self.app is None:
            self.app = ft.FakeUserApp(*self.chats)
            self.worker.user_app = self.app
            for chat in self.chats:
                chat.deliver = self.worker._handle_incoming_message
        return self.app

    def source_message(self, msg_id=5, name=SOURCE):
        msg = ft.FakeMsg(msg_id, -100123, video=ft.media(name, 5_000_000), from_user=SimpleNamespace(id=1, is_bot=False))
        self.connect().register(msg)
        return msg

    async def rename(self, new_name=NAME, diag=None, source_id=5, timeout=25):
        source = self.source_message(source_id)
        result = await asyncio.wait_for(
            self.worker.process_with_rename_fallback(source, new_name, None, "Solo Leveling", diag), timeout
        )
        for chat in self.chats:
            await chat.drain()
        return result

    def assertPerfect(self, chat, expected):
        self.assertEqual(chat.errors, [], "an exception escaped the worker's handler")
        self.assertEqual(chat.bot.violations, [], "the userbot did something a perfect userbot never does")
        self.assertEqual(chat.bot.received, expected)

    def assertVideo(self, result):
        self.assertIsNotNone(result, "no renamed file came back")
        self.assertIsNotNone(result.video)
        self.assertIsNone(result.document)

    def assertDocument(self, result):
        self.assertIsNotNone(result, "no renamed file came back")
        self.assertIsNotNone(result.document)
        self.assertIsNone(result.video)


# =============================================================================
# THE 4gb RENAME BOT FLOW  (File ready -> Rename -> name -> Document / Video)
# =============================================================================
class FourGbFlow(FlowCase):
    async def test_video_mode_taps_rename_sends_name_once_taps_video(self):
        chat = self.add_bot(four())
        result = await self.rename()
        self.assertVideo(result)
        self.assertPerfect(chat, ["video", "tap:rename", f"text:{NAME}", "tap:video"])
        # the name goes out as a REPLY to the bot's prompt, as plain text (no Markdown parsing of _ * [ ])
        prompt = next(m for m in chat.messages.values() if m.text and "Send the new filename" in m.text)
        sent = self.app.sent[0]
        self.assertEqual((sent["text"], sent["reply_to"]), (NAME, prompt.id))
        self.assertEqual(sent["kwargs"].get("parse_mode"), ParseMode.DISABLED)

    async def test_document_mode_taps_document(self):
        db.data["settings"]["rename_output"] = "document"
        chat = self.add_bot(four())
        result = await self.rename()
        self.assertDocument(result)
        self.assertPerfect(chat, ["video", "tap:rename", f"text:{NAME}", "tap:document"])

    async def test_mode_is_read_for_every_file(self):
        chat = self.add_bot(four())
        self.assertVideo(await self.rename(source_id=5))
        db.data["settings"]["rename_output"] = "document"           # /rename_mode document between two episodes
        self.assertDocument(await self.rename(new_name="[S01E02] Solo Leveling [720p] @T.mkv", source_id=6))
        self.assertEqual(chat.bot.received.count("tap:video"), 1)
        self.assertEqual(chat.bot.received.count("tap:document"), 1)
        self.assertEqual(chat.bot.violations, [])

    async def test_bot_that_edits_one_message_and_duplicate_updates(self):
        for mode, check in (("video", self.assertVideo), ("document", self.assertDocument)):
            with self.subTest(mode=mode):
                self.chats.clear()
                self.app = None
                db.data["rename_bots"] = []
                db.data["settings"]["rename_output"] = mode
                chat = self.add_bot(four(edit_style=True), duplicate_events=True)
                result = await self.rename()
                check(result)
                # every update arrived twice, yet each action happened exactly once
                self.assertPerfect(chat, ["video", "tap:rename", f"text:{NAME}", f"tap:{mode}"])

    async def test_slow_callback_answers_and_events_arriving_before_the_answer(self):
        chat = self.add_bot(four(answer_delay=0.25), duplicate_events=True, event_delay=0.01)
        result = await self.rename()
        self.assertVideo(result)
        self.assertPerfect(chat, ["video", "tap:rename", f"text:{NAME}", "tap:video"])

    async def test_a_bot_that_never_answers_button_taps_still_works(self):
        for failure in ("bot_timeout", "asyncio_timeout"):
            with self.subTest(failure=failure):
                self.chats.clear()
                self.app = None
                db.data["rename_bots"] = []
                chat = self.add_bot(four(tap_failure=failure))
                result = await self.rename()
                self.assertVideo(result)
                self.assertPerfect(chat, ["video", "tap:rename", f"text:{NAME}", "tap:video"])

    async def test_fancy_button_fonts(self):
        for labels in ("caps", "bold"):
            with self.subTest(labels=labels):
                self.chats.clear()
                self.app = None
                db.data["rename_bots"] = []
                chat = self.add_bot(four(labels=labels))
                self.assertVideo(await self.rename())
                self.assertPerfect(chat, ["video", "tap:rename", f"text:{NAME}", "tap:video"])

    async def test_prompt_in_any_wording_force_reply_or_not(self):
        cases = (
            ("force-reply, odd words", dict(force_reply=True, prompt_text="नया नाम भेजें 👇")),
            ("force-reply prompt that contains an error-looking word",
             dict(force_reply=True, prompt_text="नया नाम भेजें (limit 60 अक्षर)")),
            ("plain message in Hindi", dict(prompt_text="नया नाम भेजो")),
            ("edit-style prompt", dict(edit_style=True, prompt_text="✏️ Enter the new name for this file")),
        )
        for title, options in cases:
            with self.subTest(title):
                self.chats.clear()
                self.app = None
                db.data["rename_bots"] = []
                chat = self.add_bot(four(**options))
                self.assertVideo(await self.rename())
                self.assertPerfect(chat, ["video", "tap:rename", f"text:{NAME}", "tap:video"])

    async def test_file_name_that_looks_like_a_prompt_is_not_answered_twice(self):
        tricky = "Please Send The New Filename S01E01 [Force Join Now].mkv"
        for edit in (False, True):
            with self.subTest(edit_style=edit):
                self.chats.clear()
                self.app = None
                db.data["rename_bots"] = []
                chat = self.add_bot(four(edit_style=edit), duplicate_events=True)
                self.assertVideo(await self.rename(new_name=tricky))
                self.assertPerfect(chat, ["video", "tap:rename", f"text:{tricky}", "tap:video"])

    async def test_file_ready_card_that_is_the_video_itself_is_not_mistaken_for_the_result(self):
        chat = self.add_bot(four(card_with_media=True))
        result = await self.rename()
        self.assertVideo(result)
        self.assertEqual(result.video.file_name, NAME)                  # the renamed file, not the preview card
        self.assertPerfect(chat, ["video", "tap:rename", f"text:{NAME}", "tap:video"])

    async def test_preview_card_that_is_edited_into_every_stage(self):
        # one FILE message (the preview) carries the whole conversation: it is never mistaken for the result,
        # not even while it says "Processing ..."; the renamed file is the NEW message that follows
        for mode in ("video", "document"):
            with self.subTest(mode=mode):
                self.chats.clear()
                self.app = None
                db.data["rename_bots"] = []
                db.data["settings"]["rename_output"] = mode
                chat = self.add_bot(four(edit_style=True, card_with_media=True), duplicate_events=True)
                result = await self.rename()
                (self.assertVideo if mode == "video" else self.assertDocument)(result)
                self.assertEqual(result.caption, NAME)                       # the renamed file, not the preview
                self.assertPerfect(chat, ["video", "tap:rename", f"text:{NAME}", f"tap:{mode}"])

    async def test_card_that_offers_only_the_other_type_uses_it(self):
        chat = self.add_bot(four(offers=("document",)))                 # mode is video, only Document is offered
        result = await self.rename()
        self.assertDocument(result)
        self.assertPerfect(chat, ["video", "tap:rename", f"text:{NAME}", "tap:document"])

    async def test_time_is_up_then_try_again_then_finishes(self):
        Config.FLOW_STEP_DELAY = 0.3
        chat = self.add_bot(four(window=0.2, window_rounds=1))
        result = await self.rename()
        self.assertVideo(result)
        self.assertEqual(chat.errors, [])
        self.assertEqual(chat.bot.violations, [])
        self.assertEqual(chat.bot.windows_closed, 1)
        self.assertEqual(chat.bot.received.count("tap:retry"), 1)
        self.assertEqual(chat.bot.received.count(f"text:{NAME}"), 1)
        self.assertEqual(chat.bot.received.count("tap:video"), 1)

    async def test_stale_card_from_an_earlier_upload_is_never_tapped(self):
        Config.FLOW_STEP_DELAY = 0.25
        chat = self.add_bot(four())
        task = asyncio.ensure_future(self.rename())
        await asyncio.sleep(0.08)                                       # the flow is running now
        stale = ft.FakeMsg(900, chat.chat_id, text="📁 File ready (old episode)", from_user=chat.bot_user,
                           markup=ft.btn_rows([("✏️ Rename", "rn"), ("❌ Cancel", "cx")]))
        await self.worker._handle_incoming_message(stale)
        result = await task
        self.assertVideo(result)
        self.assertNotIn(900, [t[1] for t in self.app.tap_log])
        self.assertPerfect(chat, ["video", "tap:rename", f"text:{NAME}", "tap:video"])

    def after_each_copy(self, deliver):
        """Right after every file the userbot copies into the bot chat, `deliver(chat_message_sent)` runs - used to let
        an OLD message of that chat arrive at the moment a new episode has just been sent."""
        app = self.connect()
        real_copy = app.copy_message

        async def copy(chat_id, from_chat_id, message_id, **kwargs):
            sent = await real_copy(chat_id, from_chat_id, message_id, **kwargs)
            deliver(sent)
            return sent

        app.copy_message = copy

    async def test_a_late_file_of_an_earlier_episode_is_not_taken_for_this_one(self):
        # the renamed file of episode 1 reaches us AGAIN (a repeated update, or a slow bot that answers a task that
        # already timed out) just after episode 2 went out: it must not be mistaken for episode 2's result
        chat = self.add_bot(four())
        first = await self.rename(new_name="[S01E01] A [720p].mkv", source_id=5)
        self.assertVideo(first)

        self.after_each_copy(lambda sent: chat.spawn(chat._deliver(first)))
        second = await self.rename(new_name="[S01E02] A [720p].mkv", source_id=6)

        self.assertVideo(second)
        self.assertEqual(second.video.file_name, "[S01E02] A [720p].mkv")
        self.assertGreater(second.id, first.id)
        self.assertPerfect(chat, [
            "video", "tap:rename", "text:[S01E01] A [720p].mkv", "tap:video",
            "video", "tap:rename", "text:[S01E02] A [720p].mkv", "tap:video",
        ])

    async def test_an_old_error_message_does_not_send_this_episode_to_the_next_bot(self):
        chat = self.add_bot(four())
        old_error = lambda sent: chat.spawn(chat._deliver(                      # noqa: E731
            ft.FakeMsg(sent.id - 1, chat.chat_id, text="❌ Error: daily limit reached", from_user=chat.bot_user)))
        self.after_each_copy(old_error)
        diag = {}
        result = await self.rename(diag=diag)
        self.assertVideo(result)
        self.assertEqual(diag, {})
        self.assertPerfect(chat, ["video", "tap:rename", f"text:{NAME}", "tap:video"])

    async def test_two_episodes_one_after_another_on_the_same_bot(self):
        chat = self.add_bot(four())
        first = await self.rename(new_name="[S01E01] A [720p].mkv", source_id=5)
        second = await self.rename(new_name="[S01E02] A [720p].mkv", source_id=6)
        self.assertEqual((first.video.file_name, second.video.file_name), ("[S01E01] A [720p].mkv", "[S01E02] A [720p].mkv"))
        self.assertEqual(chat.bot.violations, [])
        self.assertEqual(chat.errors, [])
        self.assertEqual(chat.bot.received.count("tap:rename"), 2)
        self.assertEqual(chat.bot.received.count("tap:video"), 2)

    async def test_two_bots_rename_two_episodes_at_the_same_time(self):
        db.data["settings"]["rename_output"] = "document"
        chat_a = self.add_bot(four(), username="rename_bot_a")
        chat_b = self.add_bot(four(edit_style=True), username="rename_bot_b")
        self.connect()
        src1, src2 = self.source_message(5, "one.mkv"), self.source_message(6, "two.mkv")
        first, second = await asyncio.wait_for(asyncio.gather(
            self.worker.process_with_rename_fallback(src1, "[S01E01] One.mkv", None, "One"),
            self.worker.process_with_rename_fallback(src2, "[S01E02] Two.mkv", None, "Two"),
        ), 25)
        for chat in (chat_a, chat_b):
            await chat.drain()
        self.assertDocument(first)
        self.assertDocument(second)
        self.assertEqual({first.document.file_name, second.document.file_name}, {"[S01E01] One.mkv", "[S01E02] Two.mkv"})
        for chat in (chat_a, chat_b):
            self.assertEqual(chat.bot.violations, [])
            self.assertEqual(chat.errors, [])
            self.assertEqual(chat.bot.received.count("tap:document"), 1)

    async def test_a_network_hiccup_while_tapping_is_retried_once(self):
        chat = self.add_bot(four())
        failed = []

        def hook(chat_id, message_id, data):
            if not failed:
                failed.append(data)
                raise OSError("network is unreachable")

        self.connect().tap_hook = hook
        result = await self.rename()
        self.assertVideo(result)
        self.assertEqual(len(failed), 1)
        self.assertPerfect(chat, ["video", "tap:rename", f"text:{NAME}", "tap:video"])

    async def test_the_name_is_never_sent_twice_after_a_network_error(self):
        app = self.connect()
        calls = []

        async def flaky(chat_id, text, reply_to_message_id=None, **kwargs):
            calls.append((text, reply_to_message_id))
            raise OSError("connection reset by peer")

        app.send_message = flaky
        step = Step("send_name", 5, (5, "prompt"), text=NAME)
        with self.assertRaises(OSError):
            await self.worker._perform_flow_step(ft.FakeMsg(5, 123, text="Send the new filename"), step)
        self.assertEqual(calls, [(NAME, 5)])                              # one attempt, no second send

    async def test_the_name_goes_out_without_a_reply_when_the_prompt_was_deleted(self):
        app = self.connect()
        calls = []

        async def picky(chat_id, text, reply_to_message_id=None, **kwargs):
            calls.append((text, reply_to_message_id))
            if reply_to_message_id is not None:
                raise RuntimeError("REPLY_TO_INVALID")

        app.send_message = picky
        step = Step("send_name", 5, (5, "prompt"), text=NAME)
        await self.worker._perform_flow_step(ft.FakeMsg(5, 123, text="Send the new filename"), step)
        self.assertEqual(calls, [(NAME, 5), (NAME, None)])

    async def test_flood_wait_while_tapping_waits_and_continues(self):
        chat = self.add_bot(four())
        failed = []

        def hook(chat_id, message_id, data):
            if not failed:
                failed.append(data)
                raise FloodWait(0)

        self.connect().tap_hook = hook
        result = await self.rename()
        self.assertVideo(result)
        self.assertPerfect(chat, ["video", "tap:rename", f"text:{NAME}", "tap:video"])


# =============================================================================
# OTHER KINDS OF RENAME BOTS
# =============================================================================
class OtherBots(FlowCase):
    async def test_classic_auto_bot_without_buttons(self):
        chat = self.add_bot(lambda c: ft.AutoBot(c))
        result = await self.rename()
        self.assertVideo(result)
        self.assertEqual(chat.bot.received, ["video"])
        self.assertEqual(chat.bot.violations, [])
        self.assertEqual(self.app.sent, [])
        self.assertEqual(self.app.tap_log, [])

    async def test_status_post_with_promo_footer_is_not_a_force_join_wall(self):
        status = "⏳ Processing your file ...\n📢 Join @RenameUpdates for news (size limit 4 GB)"
        chat = self.add_bot(lambda c: ft.AutoBot(c, status_first=status))
        result = await self.rename()
        self.assertVideo(result)
        self.assertEqual(chat.bot.received, ["video"])              # the video was NOT sent a second time
        self.assertEqual(self.app.joined, [])                        # nothing was joined
        self.assertEqual(chat.errors, [])

    async def test_slash_command_bot_name_in_the_command_then_document_or_video(self):
        for mode in ("video", "document"):
            with self.subTest(mode=mode):
                self.chats.clear()
                self.app = None
                db.data["rename_bots"] = []
                db.data["settings"]["rename_output"] = mode
                chat = self.add_bot(lambda c: ft.CommandBot(c), command="/rename")
                result = await self.rename()
                (self.assertVideo if mode == "video" else self.assertDocument)(result)
                # the name travels in the command: Rename is never tapped, the name is never sent a second time
                self.assertPerfect(chat, ["video", f"text:/rename {NAME}", f"tap:{mode}"])

    async def test_slash_command_bot_that_talks_about_filenames_is_not_answered_again(self):
        tip = "ℹ️ Tip: send the new filename together with /rename, for example /rename My Movie.mkv"
        chat = self.add_bot(lambda c: ft.CommandBot(c, info_text=tip), command="/rename")
        result = await self.rename()
        self.assertVideo(result)
        self.assertPerfect(chat, ["video", f"text:/rename {NAME}", "tap:video"])

    async def test_bot_that_refuses_hands_over_to_the_next_bot(self):
        bad = self.add_bot(lambda c: ft.ErrorBot(c), username="limit_bot")
        good = self.add_bot(four(), username="fourgb_rename_bot")
        result = await self.rename()
        self.assertVideo(result)
        self.assertEqual(bad.bot.received, ["video"])
        self.assertPerfect(good, ["video", "tap:rename", f"text:{NAME}", "tap:video"])

    async def test_every_bot_fails_the_trace_says_where_it_stopped(self):
        self.add_bot(lambda c: ft.ErrorBot(c), username="limit_bot")
        diag = {}
        result = await self.rename(diag=diag)
        self.assertIsNone(result)
        self.assertIn("@limit_bot", diag["trace"])
        self.assertIn("daily limit reached", diag["trace"])

    async def test_silent_bot_times_out_and_the_trace_says_what_it_waited_for(self):
        Config.RENAME_TIMEOUT = 0.5
        self.add_bot(lambda c: ft.SilentBot(c), username="dead_bot")
        diag = {}
        result = await self.rename(diag=diag)
        self.assertIsNone(result)
        self.assertIn("@dead_bot", diag["trace"])
        self.assertIn("no step yet", diag["trace"])
        self.assertIn("File ready", diag["trace"])

    async def test_a_bot_that_stops_mid_flow_reports_the_step_it_reached(self):
        Config.RENAME_TIMEOUT = 0.6
        # the bot shows the card but never answers the Rename tap (no prompt) -> flow stops after 'tap Rename'
        chat = self.add_bot(four(), username="half_bot")
        chat.bot.state = "idle"

        async def mute_prompt(msg_id, data):
            chat.bot.received.append(f"tap:{ft.KIND.get(data)}")

        chat.bot.on_tap = mute_prompt
        diag = {}
        result = await self.rename(diag=diag)
        self.assertIsNone(result)
        self.assertIn("tap '✏️ Rename'", diag["trace"])          # the last step it managed to do ...
        self.assertIn("new-name prompt", diag["trace"])           # ... and what it was waiting for

    async def test_force_join_wall_joins_the_channel_and_sends_the_video_again(self):
        chat = self.add_bot(lambda c: ft.ForceJoinBot(c))
        result = await self.rename()
        self.assertVideo(result)
        self.assertTrue(self.app.joined, "the userbot did not join the channel")
        self.assertPerfect(chat, ["video(wall)", "video", "tap:rename", f"text:{NAME}", "tap:video"])


# =============================================================================
# LEECH BOT CARDS  ("Document or Video?" also appears when leeching)
# =============================================================================
class LeechCards(FlowCase):
    def card(self, msg_id, *buttons, chat_id=555):
        return ft.FakeMsg(msg_id, chat_id, text="Choose upload type", from_user=SimpleNamespace(id=chat_id, is_bot=True),
                          markup=ft.btn_rows(list(buttons)))

    async def test_taps_the_wanted_type_once_per_card(self):
        app = self.connect()
        card = self.card(10, ("Default", "d"), ("🎬 Video", "v"), ("📄 Document", "doc"))
        self.assertTrue(await self.worker._auto_click_with_format_mode(card, ["default", "video"]))
        self.assertFalse(await self.worker._auto_click_with_format_mode(card.snapshot(), ["default", "video"]))   # an edit
        self.assertEqual([t[2] for t in app.tap_log], ["v"])

    async def test_document_mode(self):
        db.data["settings"]["rename_output"] = "document"
        app = self.connect()
        card = self.card(11, ("Default", "d"), ("🎬 Video", "v"), ("📄 Document", "doc"))
        self.assertTrue(await self.worker._auto_click_with_format_mode(card, ["default", "video"]))
        self.assertEqual([t[2] for t in app.tap_log], ["doc"])

    async def test_card_without_a_format_choice_keeps_the_old_keyword_click(self):
        app = self.connect()
        card = self.card(12, ("✅ Default", "d"), ("❌ Cancel", "cx"))
        self.assertTrue(await self.worker._auto_click_with_format_mode(card, ["default", "video"]))
        self.assertEqual([t[2] for t in app.tap_log], ["d"])

    async def test_nothing_is_tapped_when_the_card_has_no_matching_button(self):
        app = self.connect()
        card = self.card(13, ("❌ Cancel", "cx"))
        self.assertFalse(await self.worker._auto_click_with_format_mode(card, ["default", "video"]))
        self.assertEqual(app.tap_log, [])

    async def test_a_tap_that_the_bot_never_answers_counts_as_tapped(self):
        app = self.connect()

        def hook(chat_id, message_id, data):
            raise ft.BotResponseTimeout()

        app.tap_hook = hook
        card = self.card(14, ("🎬 Video", "v"), ("📄 Document", "doc"))
        self.assertTrue(await self.worker._auto_click_with_format_mode(card, ["video"]))
        self.assertEqual(len(app.tap_log), 1)


if __name__ == "__main__":
    unittest.main()
