"""
The AUTOMATIC path, start to finish:

    an episode appears in a source channel
      -> enqueue_episode()            (what source_channel_watcher calls)
      -> the per-anime queue loop     (_anime_worker_loop)
      -> _execute_task_pipeline()     (mode rename_only)
      -> process_with_rename_fallback()   -> fake rename bot (File ready -> Rename -> name -> Document / Video)
      -> upload_to_target_channel()   (stubbed: it only records what it was given)

The earlier tests drive just the rename step; this file runs the whole chain the way a live channel post does,
and checks what the owner is TOLD when something goes wrong (the failure alert must name the real reason).

Run:   python -m unittest discover -s tests -v        (or:  python -m pytest tests -q)
"""
import asyncio
import contextlib
import os
import sys
import time
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fake_telegram as ft  # noqa: E402  (installs the pyrogram stand-in if needed, adds the project root to sys.path)

from pyrogram.errors import FloodWait  # noqa: E402

from config import Config  # noqa: E402
from database import db  # noqa: E402
from test_worker_flow import FlowCase, four  # noqa: E402
from worker import AutomationWorker  # noqa: E402

SOURCE_ID = -100555
TARGET_ID = -100999
TITLE = "Solo Leveling"


def post_name(quality="360p", ep="01"):
    return f"[SubGroup] Solo Leveling - {ep} ({quality}) [ABCD1234].mkv"


def final_name(quality="360p", ep="01"):
    return f"[S01E{ep}] Solo Leveling [{quality}] @Reze_Anime_Hindi.mkv"


class AutoCase(FlowCase):
    """A worker whose last steps (upload, posts, stickers, alerts) are recorders; everything before them is real."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self._save = mock.patch.object(db, "save_db", new=mock.AsyncMock())
        self._save.start()
        db.data["animes"] = {
            str(SOURCE_ID): {
                "source_id": SOURCE_ID, "target_id": TARGET_ID, "season": "S01", "mode": "rename_only",
                "title": TITLE, "thumb_msg_id": None, "offset": 0, "qualities": [],
            }
        }
        db.data["completed_eps"] = []
        db.data["resume_queue"] = []
        db.data["settings"]["cooldown"] = 0
        db.data["settings"]["auto_retry"] = 0
        db.data["settings"]["custom_tag"] = "@Reze_Anime_Hindi"

        self.alerts = []                 # (kind, text) of every owner notification
        self.uploads = []                # what the final upload step was given
        w = self.worker
        w.copy_retry_delay = 0           # no real waiting between two tries to hand the file to a bot

        async def notify(text, kind="info"):
            self.alerts.append((kind, text))

        async def no_progress(*args, **kwargs):
            return None

        async def upload(media_msg, target_chat_id, clean_filename, caption_vars, caption_override=None):
            self.uploads.append(SimpleNamespace(media=media_msg, target=target_chat_id, name=clean_filename))
            return SimpleNamespace(id=9000 + len(self.uploads))

        async def main_post(*, anime_cfg, parsed, uploaded_msg):
            return "Synced"

        w._notify_owner = notify
        w._start_channel_progress = no_progress
        w._stop_and_delete_channel_progress = no_progress
        w._check_and_send_sticker_divider = no_progress
        w._sync_main_channel_post = main_post
        w.upload_to_target_channel = upload

    async def asyncTearDown(self):
        for task in list(self.worker.anime_worker_tasks.values()):
            task.cancel()
        await asyncio.gather(*self.worker.anime_worker_tasks.values(), return_exceptions=True)
        self._save.stop()
        await super().asyncTearDown()

    # ---- helpers
    def live_post(self, msg_id, quality="360p", ep="01"):
        """The message a source channel update delivers (no sender, a video with a release-group file name)."""
        msg = ft.FakeMsg(msg_id, SOURCE_ID, video=ft.media(post_name(quality, ep), 700_000_000))
        self.connect().register(msg)
        return msg

    async def channel_gets(self, *posts):
        """What source_channel_watcher does for each new post."""
        results = []
        for post in posts:
            results.append(await self.worker.enqueue_episode(post, db.get_anime(SOURCE_ID), notify=True))
        return results

    async def finished(self, count=1, timeout=30):
        """Wait until `count` episodes are done (completed or failed), then let the fake chats settle."""
        deadline = time.monotonic() + timeout
        while self.worker.total_completed + self.worker.total_failed < count:
            self.assertLess(time.monotonic(), deadline, "the episodes did not finish in time")
            await asyncio.sleep(0.02)
        for chat in self.chats:
            await chat.drain()

    def kinds(self, kind):
        return [text for k, text in self.alerts if k == kind]

    @contextlib.contextmanager
    def instant_sleep(self):
        """asyncio.sleep() takes no time but still lets the other tasks run (a plain mock would never yield to them);
        the list it yields holds every delay that was asked for."""
        delays = []
        real_sleep = asyncio.sleep

        async def sleep(delay, *args, **kwargs):
            delays.append(delay)
            await real_sleep(0)

        with mock.patch("asyncio.sleep", new=sleep):
            yield delays

    def break_sending(self, exc):
        """copy_message and forward_messages both raise `exc` (a new instance every call)."""
        async def broken(*args, **kwargs):
            raise exc() if callable(exc) else exc
        self.connect().copy_message = broken
        self.app.forward_messages = broken


# =============================================================================
# THE HAPPY PATH
# =============================================================================
class ChannelPostIsUploadedByItself(AutoCase):
    async def test_one_post_is_renamed_with_the_buttons_and_uploaded(self):
        chat = self.add_bot(four())
        post = self.live_post(77)
        self.assertEqual(await self.channel_gets(post), ["added"])
        await self.finished()

        self.assertEqual(self.kinds("error"), [], "no failure alert is expected")
        self.assertEqual(len(self.kinds("success")), 1)
        self.assertEqual(len(self.uploads), 1)
        up = self.uploads[0]
        self.assertEqual((up.target, up.name), (TARGET_ID, final_name()))
        self.assertIsNotNone(up.media.video, "video mode: the renamed VIDEO is what gets uploaded")
        self.assertPerfect(chat, ["video", "tap:rename", f"text:{final_name()}", "tap:video"])
        self.assertEqual((self.worker.total_completed, self.worker.total_failed), (1, 0))

    async def test_document_mode_uploads_the_document(self):
        db.data["settings"]["rename_output"] = "document"
        chat = self.add_bot(four())
        await self.channel_gets(self.live_post(77))
        await self.finished()
        self.assertEqual(self.kinds("error"), [])
        self.assertIsNotNone(self.uploads[0].media.document)
        self.assertPerfect(chat, ["video", "tap:rename", f"text:{final_name()}", "tap:document"])

    async def test_all_qualities_of_an_episode_posted_together(self):
        chat = self.add_bot(four(), duplicate_events=True)
        posts = [self.live_post(70 + i, q) for i, q in enumerate(("360p", "480p", "720p"))]
        self.assertEqual(await self.channel_gets(*posts), ["added"] * 3)
        await self.finished(3)

        self.assertEqual(self.kinds("error"), [])
        self.assertEqual([u.name for u in self.uploads], [final_name(q) for q in ("360p", "480p", "720p")])
        expected = []
        for q in ("360p", "480p", "720p"):
            expected += ["video", "tap:rename", f"text:{final_name(q)}", "tap:video"]
        self.assertPerfect(chat, expected)

    async def test_the_same_post_twice_is_uploaded_once(self):
        chat = self.add_bot(four())
        post = self.live_post(77)
        self.assertEqual(await self.channel_gets(post, post), ["added", "skipped_duplicate"])
        await self.finished()
        self.assertEqual(len(self.uploads), 1)
        self.assertEqual(chat.bot.received.count("video"), 1)

    async def test_two_rename_bots_configured(self):
        first = self.add_bot(four(), username="first_rename_bot")
        second = self.add_bot(four(), username="second_rename_bot")
        await self.channel_gets(*[self.live_post(60 + i, q) for i, q in enumerate(("360p", "480p"))])
        await self.finished(2)
        self.assertEqual(self.kinds("error"), [])
        self.assertEqual(len(self.uploads), 2)
        for chat in (first, second):
            self.assertEqual((chat.errors, chat.bot.violations), ([], []))

    async def test_a_command_bot_is_uploaded_too(self):
        chat = self.add_bot(lambda c: ft.CommandBot(c), username="cmd_rename_bot", command="/rename")
        await self.channel_gets(self.live_post(77))
        await self.finished()
        self.assertEqual(self.kinds("error"), [])
        self.assertEqual(len(self.uploads), 1)
        self.assertEqual((chat.errors, chat.bot.violations), ([], []))


# =============================================================================
# WHEN SOMETHING GOES WRONG THE OWNER MUST BE TOLD WHAT
# =============================================================================
class FailureAlertsNameTheReason(AutoCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.worker.copy_retry_delay = 0

    async def test_no_rename_bot_configured(self):
        db.data["rename_bots"] = []
        self.connect()
        await self.channel_gets(self.live_post(77))
        await self.finished()
        (alert,) = self.kinds("error")
        self.assertIn("no rename bot is configured", alert.lower())
        self.assertIn("/add_rename", alert)
        self.assertEqual(self.uploads, [])

    async def test_file_cannot_be_handed_to_the_bot_protected_channel(self):
        chat = self.add_bot(four())
        self.connect()
        self.break_sending(lambda: RuntimeError("[400 CHAT_FORWARDS_RESTRICTED] The chat restricts forwarding content"))
        await self.channel_gets(self.live_post(77))
        await self.finished()
        (alert,) = self.kinds("error")
        self.assertIn("@fourgb_rename_bot", alert)
        self.assertIn("could not send the file", alert.lower())
        self.assertIn("CHAT_FORWARDS_RESTRICTED", alert)
        self.assertEqual(chat.bot.received, [])
        self.assertEqual(self.uploads, [])

    async def test_a_permanent_error_is_not_tried_again_and_again(self):
        self.add_bot(four())
        self.connect()
        calls = []

        async def refuse(*args, **kwargs):
            calls.append(1)
            raise RuntimeError("[400 CHAT_FORWARDS_RESTRICTED] The chat restricts forwarding content")

        self.app.copy_message = refuse
        self.app.forward_messages = refuse
        await self.channel_gets(self.live_post(77))
        await self.finished()
        self.assertEqual(len(calls), 2, "one copy + one forward, nothing more for an error that cannot go away")

    async def test_the_number_of_tries_is_limited(self):
        self.add_bot(four())
        self.connect()
        self.worker.copy_rounds = 3
        calls = []

        async def refuse(*args, **kwargs):
            calls.append(1)
            raise RuntimeError("[400 MEDIA_EMPTY] The media is empty")

        self.app.copy_message = refuse
        self.app.forward_messages = refuse
        await self.channel_gets(self.live_post(77))
        await self.finished()
        self.assertEqual(len(calls), 6, "3 rounds of (copy + forward), then it gives up")
        (alert,) = self.kinds("error")
        self.assertIn("MEDIA_EMPTY", alert)

    async def test_parallel_episodes_each_get_their_own_reason(self):
        # Two anime channels hand files over at the same time. Episode one fails for good WHILE episode two is
        # waiting out its last flood wait; each caller must still read ITS OWN reason, not the other's.
        w = self.worker
        w.copy_rounds = 4
        self.connect()
        real_sleep = asyncio.sleep
        one_may_fail = asyncio.Event()           # opens while episode two sits in its LAST flood wait
        waits_of_two = []

        async def copy_message(chat_id, from_chat_id, message_id, **kwargs):
            if from_chat_id == 1:
                await one_may_fail.wait()
                raise RuntimeError("[400 CHAT_FORWARDS_RESTRICTED] reason-of-channel-one")
            raise FloodWait(5)

        async def sleep(delay, *args, **kwargs):
            if delay == 6:                       # the flood wait of episode two (5 s + 1)
                waits_of_two.append(delay)
                if len(waits_of_two) == w.copy_rounds:
                    one_may_fail.set()
                for _ in range(5):               # episode one finishes inside this pause
                    await real_sleep(0)
            else:
                await real_sleep(0)

        self.app.copy_message = copy_message
        self.app.forward_messages = lambda chat_id, from_chat_id, message_ids, **kw: copy_message(
            chat_id, from_chat_id, message_ids)

        seen = {}

        async def hand_over(name, source_chat):
            message = SimpleNamespace(chat=SimpleNamespace(id=source_chat), id=10)
            result = await w._safe_copy_or_forward(message, 4242)
            seen[name] = (result, w.last_send_error)          # read right after the call, like the real callers

        with mock.patch("asyncio.sleep", new=sleep):
            # (the timeout turns "episode one waits for ever" into a clear failure should the rounds ever change)
            await asyncio.wait_for(asyncio.gather(hand_over("one", 1), hand_over("two", 2)), timeout=5)

        self.assertEqual(len(waits_of_two), 4, "episode two really went through all its rounds")
        self.assertEqual(seen["one"][0], None)
        self.assertEqual(seen["two"][0], None)
        self.assertIn("reason-of-channel-one", seen["one"][1])
        self.assertIn("FloodWait", seen["two"][1])
        self.assertNotIn("reason-of-channel-one", seen["two"][1])

    async def test_the_alert_says_which_build_runs(self):
        from rename_flow import RENAME_FLOW_BUILD
        self.add_bot(four())
        self.connect()
        self.break_sending(RuntimeError("boom"))
        await self.channel_gets(self.live_post(77))
        await self.finished()
        (alert,) = self.kinds("error")
        self.assertIn(f"**Build:** `{RENAME_FLOW_BUILD}`", alert)
        self.assertRegex(RENAME_FLOW_BUILD, r"^rename-flow \d{4}-\d{2}-\d{2}\.\d+$")

    async def test_the_bot_never_answers(self):
        Config.RENAME_TIMEOUT = 0.4                    # (the original value is restored by asyncTearDown)
        self.add_bot(lambda c: ft.SilentBot(c))
        await self.channel_gets(self.live_post(77))
        await self.finished()
        (alert,) = self.kinds("error")
        self.assertIn("@fourgb_rename_bot", alert)
        self.assertIn("waiting for", alert)

    async def test_a_bot_that_refuses_the_file(self):
        self.add_bot(lambda c: ft.ErrorBot(c))
        await self.channel_gets(self.live_post(77))
        await self.finished()
        (alert,) = self.kinds("error")
        self.assertIn("last bot message", alert)
        self.assertIn("daily limit", alert)

    async def test_flood_wait_is_named(self):
        self.add_bot(four())
        self.connect()
        self.break_sending(lambda: FloodWait(7))
        with self.instant_sleep() as delays:
            await self.channel_gets(self.live_post(77))
            await self.finished()
        (alert,) = self.kinds("error")
        self.assertIn("could not send the file", alert.lower())
        self.assertIn("FLOOD", alert.upper())
        self.assertIn(8, delays, "the 7 s of the flood wait + 1 were waited out before giving up")

    async def test_an_unexpected_error_is_shown_with_its_text(self):
        self.add_bot(four())
        app = self.connect()

        async def get_chat(ref):
            raise RuntimeError("[400 USERNAME_NOT_OCCUPIED] The username is not occupied by anyone")

        app.get_chat = get_chat
        await self.channel_gets(self.live_post(77))
        await self.finished()
        (alert,) = self.kinds("error")
        self.assertIn("@fourgb_rename_bot", alert)
        self.assertIn("RuntimeError", alert)
        self.assertIn("USERNAME_NOT_OCCUPIED", alert)

    async def test_flood_wait_while_talking_to_the_bot_is_named(self):
        # a "/rename <name>" bot: the userbot itself sends the command, and Telegram answers "wait 3 s"
        self.add_bot(lambda c: ft.CommandBot(c), username="cmd_rename_bot", command="/rename")
        app = self.connect()

        async def flood(*args, **kwargs):
            raise FloodWait(3)

        app.send_message = flood
        with self.instant_sleep() as delays:
            await self.channel_gets(self.live_post(77))
            await self.finished()
        (alert,) = self.kinds("error")
        self.assertIn("@cmd_rename_bot", alert)
        self.assertIn("flood wait of 3s", alert)
        self.assertIn(3, delays)


# =============================================================================
# A POST THAT TELEGRAM HAS JUST PUBLISHED CAN FAIL ONCE AND WORK A MOMENT LATER
# =============================================================================
class TransientTroubleIsRetried(AutoCase):
    def fail_first(self, *failures):
        """The first calls of copy_message / forward_messages fail the given ways (an Exception is raised, None is
        returned); after that the real fake client does its job."""
        app = self.connect()
        real = app.copy_message
        queue = list(failures)
        self.attempts = []

        async def flaky(chat_id, from_chat_id, message_id, **kwargs):
            self.attempts.append(message_id)
            if queue:
                failure = queue.pop(0)
                if isinstance(failure, BaseException):
                    raise failure
                return failure
            return await real(chat_id, from_chat_id, message_id, **kwargs)

        app.copy_message = flaky
        app.forward_messages = lambda chat_id, from_chat_id, message_ids, **kw: flaky(chat_id, from_chat_id, message_ids)

    async def test_media_that_is_not_ready_yet(self):
        chat = self.add_bot(four())
        self.fail_first(RuntimeError("[400 MEDIA_EMPTY] The media is empty"),
                        RuntimeError("[400 MEDIA_EMPTY] The media is empty"))
        await self.channel_gets(self.live_post(77))
        await self.finished()
        self.assertEqual(self.kinds("error"), [])
        self.assertEqual(len(self.uploads), 1)
        self.assertPerfect(chat, ["video", "tap:rename", f"text:{final_name()}", "tap:video"])
        self.assertEqual(len(self.attempts), 3, "copy + forward failed, the next round copied it")

    async def test_copy_that_returns_nothing(self):
        # pyrogram answers None (no exception) when it finds the message "empty" - that is not a delivered file
        chat = self.add_bot(four())
        self.fail_first(None, None)
        await self.channel_gets(self.live_post(77))
        await self.finished()
        self.assertEqual(self.kinds("error"), [])
        self.assertEqual(len(self.uploads), 1)
        self.assertEqual(chat.bot.received.count("video"), 1)

    async def test_flood_wait_is_waited_out(self):
        chat = self.add_bot(four())
        self.fail_first(FloodWait(2))
        with self.instant_sleep() as delays:
            await self.channel_gets(self.live_post(77))
            await self.finished()
        self.assertEqual(self.kinds("error"), [])
        self.assertEqual(len(self.uploads), 1)
        self.assertIn(3, delays, "waited the 2 s of the flood wait + 1")
        self.assertEqual(chat.bot.received.count("video"), 1)

    async def test_a_pause_comes_before_every_new_try(self):
        # Telegram needs a moment to make a fresh post available: 3 s, then 6 s, then 9 s - not three instant tries
        self.add_bot(four())
        self.worker.copy_retry_delay = 3.0
        self.fail_first(RuntimeError("[400 MEDIA_EMPTY] The media is empty"),
                        RuntimeError("[400 MEDIA_EMPTY] The media is empty"),
                        RuntimeError("[400 MEDIA_EMPTY] The media is empty"),
                        RuntimeError("[400 MEDIA_EMPTY] The media is empty"))
        with self.instant_sleep() as delays:
            await self.channel_gets(self.live_post(77))
            await self.finished()
        self.assertEqual(self.kinds("error"), [])
        self.assertEqual(len(self.uploads), 1)
        self.assertEqual([d for d in delays if d in (3.0, 6.0, 9.0)], [3.0, 6.0])

    async def test_the_source_chat_is_looked_up_before_the_second_try(self):
        # a freshly started userbot may not "know" the channel yet: get_chat() meets it, then the copy works
        chat = self.add_bot(four())
        app = self.connect()
        met = []
        real_get_chat = app.get_chat

        async def get_chat(ref):
            if ref == SOURCE_ID:
                met.append(ref)
                return SimpleNamespace(id=SOURCE_ID)
            return await real_get_chat(ref)

        app.get_chat = get_chat
        self.fail_first(RuntimeError("[400 PEER_ID_INVALID] unknown peer"), RuntimeError("[400 PEER_ID_INVALID] unknown peer"))
        await self.channel_gets(self.live_post(77))
        await self.finished()
        self.assertEqual(self.kinds("error"), [])
        self.assertEqual(met, [SOURCE_ID])
        self.assertEqual(chat.bot.received.count("video"), 1)


# =============================================================================
# THE SMALL HELPERS BEHIND THE ALERT TEXT
# =============================================================================
class ErrorTextHelpers(unittest.TestCase):
    def test_permanent_errors_are_recognised_however_they_are_written(self):
        for text in ("[400 CHAT_FORWARDS_RESTRICTED] The chat restricts forwarding",
                     "ChatForwardsRestricted: nope", "chat forwards restricted",
                     "copy: X | forward: [403 USER_IS_BLOCKED] blocked", "[400 CHANNEL_PRIVATE] private"):
            self.assertTrue(AutomationWorker._is_permanent_send_error(text), text)

    def test_errors_that_may_go_away_are_not_permanent(self):
        for text in ("[400 MEDIA_EMPTY] The media is empty", "[400 MESSAGE_ID_INVALID]", "[400 PEER_ID_INVALID]",
                     "FloodWait: [420 FLOOD_WAIT_5]", "copy_message returned nothing", "", "TimeoutError"):
            self.assertFalse(AutomationWorker._is_permanent_send_error(text), text)

    def test_describe_error_is_one_short_line(self):
        self.assertEqual(AutomationWorker._describe_error(RuntimeError("a\n  b\tc")), "RuntimeError: a b c")
        self.assertEqual(AutomationWorker._describe_error(TimeoutError()), "TimeoutError")
        self.assertLessEqual(len(AutomationWorker._describe_error(ValueError("x" * 5000))), 300)


if __name__ == "__main__":
    unittest.main()
