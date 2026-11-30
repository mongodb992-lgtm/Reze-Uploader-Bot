"""
Tests of the BUTTON side of the "hang / dead buttons" fix.

  pro_commands.pro_callback  ->  answers at once (or "Working..." after 2.5 s), one tap at a time per panel,
                                 time-limited, errors become toasts, a busy Telegram never deletes the panel
  ui.edit / ui.send / ui.reply ->  temporary errors keep the old panel, permanent ones send the new panel FIRST,
                                 broken formatting falls back to plain text, a long FloodWait is reported not slept

Run:   python -m unittest discover -s tests -v        (or:  python -m pytest tests -q)
"""
import asyncio
import copy
import os
import sys
import time
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fake_telegram as ft  # noqa: E402,F401  (installs the pyrogram stand-in if needed, adds the project root to sys.path)

import pro_commands  # noqa: E402
import ui  # noqa: E402
from config import Config  # noqa: E402
from database import db  # noqa: E402
from pyrogram.enums import ParseMode  # noqa: E402
from pyrogram.errors import FloodWait  # noqa: E402


class _Stop(Exception):
    """What pyrogram's query.stop_propagation() raises."""


class FakeApp:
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


class FakeQuery:
    def __init__(self, data, mid=2, chat_id=1):
        self.data = data
        self.from_user = SimpleNamespace(id=Config.OWNER_ID or 1)
        self.replies = []

        async def reply_text(text, **kwargs):
            self.replies.append(text)
            return SimpleNamespace(id=99, chat=SimpleNamespace(id=chat_id))
        self.message = SimpleNamespace(chat=SimpleNamespace(id=chat_id), id=mid, photo=object(), reply_text=reply_text)
        self.answers = []
        self.stopped = False

    async def answer(self, text="", show_alert=False):
        self.answers.append((text, show_alert))

    def stop_propagation(self):
        self.stopped = True
        raise _Stop()


class TapBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        app = FakeApp()
        pro_commands.register_pro_handlers(app, None, ft._Filter("owner"))
        self.handler = next(f for name, group, f in app.handlers if f.__name__ == "pro_callback")
        self.group = next(g for name, g, f in app.handlers if f.__name__ == "pro_callback")
        self.log = []

    async def tap(self, query):
        """Calls the handler like pyrogram would; returns True when it stopped propagation."""
        try:
            await self.handler(None, query)
        except _Stop:
            return True
        return False

    async def settle(self):
        """Lets detached taps finish."""
        deadline = time.monotonic() + 3
        while pro_commands._TAP_JOBS and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.02)

    def route_returning(self, value, delay=0.0):
        async def route(client, query, data):
            self.log.append(("start", data))
            if delay:
                await asyncio.sleep(delay)
            self.log.append(("end", data))
            if isinstance(value, BaseException):
                raise value
            return value
        return mock.patch.object(pro_commands, "route", new=route)


class Answers(TapBase):
    async def test_runs_before_the_old_router(self):
        self.assertLess(self.group, 0)

    async def test_fast_tap_is_answered_with_its_toast(self):
        q = FakeQuery("p:home")
        with self.route_returning("✅ Saved"):
            self.assertTrue(await self.tap(q))
        self.assertEqual(q.answers, [("✅ Saved", False)])

    async def test_silent_tap_is_answered_with_an_empty_toast(self):
        q = FakeQuery("p:home")
        with self.route_returning(""):
            await self.tap(q)
        self.assertEqual(q.answers, [("", False)])                       # the spinner must always stop

    async def test_bang_makes_it_an_alert_popup(self):
        q = FakeQuery("x:rshelp")
        with self.route_returning("!Read this"):
            await self.tap(q)
        self.assertEqual(q.answers, [("Read this", True)])

    async def test_long_toast_is_cut_to_telegrams_limit(self):
        q = FakeQuery("p:home")
        with self.route_returning("x" * 500):
            await self.tap(q)
        self.assertEqual(len(q.answers[0][0]), 190)

    async def test_a_button_that_is_not_ours_is_left_for_the_other_handlers(self):
        q = FakeQuery("totally_unknown")
        with self.route_returning("never used") as _:
            self.assertFalse(await self.tap(q))
        self.assertEqual((q.answers, q.stopped, self.log), ([], False, []))

    async def test_route_not_knowing_the_button_leaves_it_to_the_old_router(self):
        q = FakeQuery("x:something_new")
        with self.route_returning(None):
            self.assertFalse(await self.tap(q))
        self.assertEqual((q.answers, q.stopped), ([], False))

    async def test_old_button_names_are_still_ours(self):
        q = FakeQuery("ui_home")                                          # a button of an old panel message
        with self.route_returning(""):
            self.assertTrue(await self.tap(q))


class SlowTaps(TapBase):
    async def test_a_slow_tap_gets_a_working_toast_and_frees_the_handler(self):
        q = FakeQuery("x:tgbk")
        started = time.monotonic()
        with mock.patch.object(pro_commands, "TAP_ACK_AFTER", 0.1), self.route_returning("☁️ done", delay=0.6):
            self.assertTrue(await self.tap(q))
            self.assertLess(time.monotonic() - started, 0.4)               # the handler did NOT wait for the slow action
            self.assertEqual(q.answers, [("⏳ Working...", False)])
            await self.settle()
        self.assertEqual(self.log[-1], ("end", "x:tgbk"))                  # ... but the action still ran to the end
        self.assertEqual(q.answers, [("⏳ Working...", False)])            # (no second answer: Telegram would refuse it)
        self.assertEqual(q.replies, [])                                    # a plain success needs no extra message

    async def test_an_error_after_the_working_toast_is_still_shown(self):
        q = FakeQuery("x:tgbk")
        with mock.patch.object(pro_commands, "TAP_ACK_AFTER", 0.05), self.route_returning("⚠️ Telegram backup failed", delay=0.2):
            await self.tap(q)
            await self.settle()
        self.assertEqual(len(q.replies), 1)
        self.assertIn("Telegram backup failed", q.replies[0])

    async def test_a_stuck_action_is_stopped_and_reported(self):
        q = FakeQuery("x:diag")
        with mock.patch.object(pro_commands, "TAP_ACK_AFTER", 0.05), mock.patch.object(pro_commands, "TAP_MAX_TIME", 0.25), \
                self.route_returning("never", delay=60):
            await self.tap(q)
            await self.settle()
        self.assertEqual(q.answers, [("⏳ Working...", False)])
        self.assertEqual(len(q.replies), 1)
        self.assertIn("took too long", q.replies[0])
        self.assertEqual(pro_commands._TAP_JOBS, set())                    # nothing is left running

    async def test_a_stuck_action_does_not_block_other_panels(self):
        slow, other = FakeQuery("x:diag", mid=2), FakeQuery("p:home", mid=3)

        async def route(client, query, data):
            if data == "x:diag":
                await asyncio.sleep(30)
            return "ok"
        with mock.patch.object(pro_commands, "TAP_ACK_AFTER", 0.05), mock.patch.object(pro_commands, "route", new=route):
            await self.tap(slow)
            started = time.monotonic()
            await self.tap(other)
            self.assertLess(time.monotonic() - started, 0.3)
            self.assertEqual(other.answers, [("ok", False)])
            for job in list(pro_commands._TAP_JOBS):
                job.cancel()
            await asyncio.sleep(0.05)


class Failures(TapBase):
    async def test_an_exception_becomes_a_toast(self):
        q = FakeQuery("t:pause")
        with self.route_returning(ValueError("bad value")), mock.patch("builtins.print"):
            await self.tap(q)
        self.assertEqual(q.answers, [("⚠️ ValueError: bad value", False)])

    async def test_message_not_modified_is_silent(self):
        q = FakeQuery("p:home")
        with self.route_returning(Exception("[400 MESSAGE_NOT_MODIFIED] same content")):
            await self.tap(q)
        self.assertEqual(q.answers, [("", False)])

    async def test_busy_telegram_says_the_change_is_saved(self):
        q = FakeQuery("t:pause")
        with self.route_returning(ui.PanelBusy(30, "FloodWait")):
            await self.tap(q)
        text = q.answers[0][0]
        self.assertIn("30s", text)
        self.assertIn("saved", text)

    async def test_flood_wait_from_anywhere_is_a_toast_not_a_crash(self):
        q = FakeQuery("t:pause")
        with self.route_returning(FloodWait(value=45)):
            await self.tap(q)
        self.assertIn("45s", q.answers[0][0])

    async def test_a_failing_answer_does_not_break_the_handler(self):
        q = FakeQuery("p:home")

        async def broken(text="", show_alert=False):
            raise RuntimeError("QUERY_ID_INVALID")
        q.answer = broken
        with self.route_returning("fine"):
            self.assertTrue(await self.tap(q))                             # still stops propagation, no exception

    async def test_a_hanging_answer_cannot_hang_the_handler(self):
        q = FakeQuery("p:home")

        async def hang(text="", show_alert=False):
            await asyncio.sleep(3600)
        q.answer = hang
        started = time.monotonic()
        with self.route_returning("fine"), mock.patch.object(pro_commands, "TAP_ANSWER_TIMEOUT", 0.1):
            self.assertTrue(await self.tap(q))
        self.assertLess(time.monotonic() - started, 2.0)


class OneAtATime(TapBase):
    async def test_taps_on_one_panel_run_one_after_another(self):
        first, second = FakeQuery("t:a", mid=5), FakeQuery("t:b", mid=5)
        with self.route_returning("ok", delay=0.15):
            await asyncio.gather(self.tap(first), self.tap(second))
        starts = [i for i, (kind, _) in enumerate(self.log) if kind == "start"]
        ends = [i for i, (kind, _) in enumerate(self.log) if kind == "end"]
        self.assertLess(ends[0], starts[1])                                # the 2nd tap started only after the 1st ended
        self.assertEqual([a for a, _ in first.answers + second.answers], ["ok", "ok"])   # and NEITHER tap was lost

    async def test_taps_on_different_panels_do_not_wait_for_each_other(self):
        first, second = FakeQuery("t:a", mid=5), FakeQuery("t:b", mid=6)
        with self.route_returning("ok", delay=0.15):
            await asyncio.gather(self.tap(first), self.tap(second))
        self.assertEqual([k for k, _ in self.log[:2]], ["start", "start"])

    async def test_a_tap_gives_up_when_the_previous_one_is_stuck(self):
        stuck, waiting = FakeQuery("t:a", mid=5), FakeQuery("t:b", mid=5)

        async def route(client, query, data):
            if data == "t:a":
                await asyncio.sleep(30)
            return "ok"
        with mock.patch.object(pro_commands, "TAP_WAIT", 0.1), mock.patch.object(pro_commands, "TAP_ACK_AFTER", 1.0), \
                mock.patch.object(pro_commands, "route", new=route):
            task = asyncio.ensure_future(self.tap(stuck))
            await asyncio.sleep(0.05)
            await self.tap(waiting)
        self.assertIn("still running", waiting.answers[0][0])
        task.cancel()
        for job in list(pro_commands._TAP_JOBS):
            job.cancel()
        await asyncio.sleep(0.05)

    async def test_idle_locks_are_dropped(self):
        with self.route_returning("ok"):
            await self.tap(FakeQuery("t:a", mid=7))
        self.assertEqual(pro_commands._TAPS._slots, {})


class FakeClient:
    """Records what the UI asks Telegram to do; `script[method]` is a list of errors to raise (None = succeed)."""

    def __init__(self):
        self.calls = []
        self.script = {}
        self.me = SimpleNamespace(id=777)
        self._mid = 500

    def _step(self, method, **info):
        self.calls.append((method, info))
        queue = self.script.get(method) or []
        err = queue.pop(0) if queue else None
        if err is not None:
            raise err

    def _msg(self, chat_id):
        self._mid += 1
        return SimpleNamespace(id=self._mid, chat=SimpleNamespace(id=chat_id), photo=SimpleNamespace(file_id=f"F{self._mid}"))

    async def send_photo(self, chat_id, photo, caption=None, parse_mode=None, reply_markup=None):
        self._step("send_photo", chat_id=chat_id, caption=caption)
        return self._msg(chat_id)

    async def send_message(self, chat_id, text, reply_markup=None, parse_mode=None, **kw):
        self._step("send_message", chat_id=chat_id, text=text, parse_mode=parse_mode, reply_markup=reply_markup)
        return self._msg(chat_id)

    async def edit_message_caption(self, chat_id, message_id, caption, parse_mode=None, reply_markup=None):
        self._step("edit_message_caption", chat_id=chat_id, message_id=message_id)
        return self._msg(chat_id)

    async def edit_message_media(self, chat_id, message_id, media, reply_markup=None):
        self._step("edit_message_media", chat_id=chat_id, message_id=message_id)
        return self._msg(chat_id)

    async def edit_message_text(self, chat_id, message_id, text, parse_mode=None, reply_markup=None, **kw):
        self._step("edit_message_text", chat_id=chat_id, message_id=message_id)
        return self._msg(chat_id)

    async def delete_messages(self, chat_id, ids):
        self._step("delete_messages", chat_id=chat_id, ids=ids)
        return True

    def names(self):
        return [c[0] for c in self.calls]


PANEL = ("home", [ui.bq("<b>Hello</b> world")], ui.board([ui.btn("Go", "p:home", "blue", 1)]))


class PanelSafety(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._data = copy.deepcopy(db.data)
        self.client = FakeClient()
        self.msg = ui.msg_ref(1, 10, photo=True)
        ui._SHOWN.clear()
        self.addCleanup(setattr, db, "data", self._data)
        self._print = mock.patch("builtins.print")
        self._print.start()
        self.addCleanup(self._print.stop)

    async def test_busy_telegram_keeps_the_old_panel(self):
        for err in (FloodWait(value=300), asyncio.TimeoutError(), ConnectionError("reset"), Exception("[500 INTERNAL] x"),
                    Exception("Request timed out")):
            self.client.calls.clear()
            self.client.script = {"edit_message_media": [err], "edit_message_caption": [err]}
            with self.assertRaises(ui.PanelBusy):
                await ui.edit(self.client, self.msg, PANEL)
            self.assertNotIn("delete_messages", self.client.names(), repr(err))      # the panel is NOT thrown away
            self.assertNotIn("send_photo", self.client.names(), repr(err))
            self.assertNotIn("send_message", self.client.names(), repr(err))

    async def test_text_panels_are_protected_too(self):
        text_msg = ui.msg_ref(1, 11, photo=False)
        self.client.script = {"edit_message_text": [asyncio.TimeoutError()]}
        with mock.patch.object(ui, "pic_mode", return_value="off"), self.assertRaises(ui.PanelBusy):
            await ui.edit(self.client, text_msg, PANEL)
        self.assertEqual(self.client.names(), ["edit_message_text"])

    async def test_a_permanent_failure_sends_the_new_panel_BEFORE_deleting_the_old(self):
        self.client.script = {"edit_message_media": [Exception("[400 MESSAGE_ID_INVALID]")]}
        out = await ui.edit(self.client, self.msg, PANEL)
        self.assertIsNotNone(out)
        names = self.client.names()
        self.assertEqual(names[-2:], ["send_photo", "delete_messages"])
        self.assertEqual(self.client.calls[-1][1]["ids"], 10)

    async def test_when_the_new_panel_cannot_be_sent_the_old_one_stays(self):
        boom = Exception("[400 MEDIA_EMPTY]")
        self.client.script = {"edit_message_media": [boom], "send_photo": [boom, boom], "send_message": [boom, boom, boom]}
        out = await ui.edit(self.client, self.msg, PANEL)
        self.assertIsNone(out)
        self.assertNotIn("delete_messages", self.client.names())

    async def test_message_not_modified_counts_as_success(self):
        self.client.script = {"edit_message_media": [Exception("[400 MESSAGE_NOT_MODIFIED] same")]}
        out = await ui.edit(self.client, self.msg, PANEL)
        self.assertIs(out, self.msg)
        self.assertEqual(self.client.names(), ["edit_message_media"])

    async def test_a_short_flood_wait_is_waited_out_once(self):
        self.client.script = {"edit_message_media": [FloodWait(value=2)]}
        with mock.patch.object(ui.asyncio, "sleep", new=mock.AsyncMock()) as nap:
            out = await ui.edit(self.client, self.msg, PANEL)
        self.assertIsNotNone(out)
        nap.assert_awaited_once()
        self.assertLess(nap.await_args.args[0], 4)
        self.assertEqual(self.client.names(), ["edit_message_media", "edit_message_media"])

    async def test_a_long_flood_wait_is_reported_at_once_without_sleeping(self):
        self.client.script = {"edit_message_media": [FloodWait(value=40)]}
        with mock.patch.object(ui.asyncio, "sleep", new=mock.AsyncMock()) as nap, self.assertRaises(ui.PanelBusy) as ctx:
            await ui.edit(self.client, self.msg, PANEL)
        nap.assert_not_awaited()
        self.assertEqual(ctx.exception.seconds, 40)

    async def test_a_second_flood_wait_is_reported_not_slept_again(self):
        self.client.script = {"edit_message_media": [FloodWait(value=2), FloodWait(value=2)]}
        with mock.patch.object(ui.asyncio, "sleep", new=mock.AsyncMock()), self.assertRaises(ui.PanelBusy):
            await ui.edit(self.client, self.msg, PANEL)

    async def test_send_uses_plain_text_when_telegram_refuses_the_formatting(self):
        self.client.script = {"send_photo": [Exception("[400 ENTITY_BOUNDS_INVALID]")] * 2,
                              "send_message": [Exception("[400 ENTITY_BOUNDS_INVALID]")]}
        out = await ui.send(self.client, 1, PANEL)
        self.assertIsNotNone(out)
        sent = [c[1] for c in self.client.calls if c[0] == "send_message"]
        self.assertEqual(sent[0]["parse_mode"], ParseMode.HTML)
        self.assertEqual(sent[-1]["parse_mode"], ParseMode.DISABLED)
        self.assertIn("Hello world", sent[-1]["text"])
        self.assertNotIn("<", sent[-1]["text"])                            # plain: no tags left

    async def test_send_drops_the_buttons_as_the_very_last_resort(self):
        bad = Exception("[400 BUTTON_DATA_INVALID]")
        self.client.script = {"send_photo": [bad, bad], "send_message": [bad, bad]}
        out = await ui.send(self.client, 1, PANEL)
        self.assertIsNotNone(out)
        self.assertIsNone([c[1] for c in self.client.calls if c[0] == "send_message"][-1]["reply_markup"])

    async def test_send_does_not_retry_plain_text_when_the_network_is_down(self):
        down = ConnectionError("network unreachable")
        self.client.script = {"send_photo": [down, down], "send_message": [down, down, down]}
        self.assertIsNone(await ui.send(self.client, 1, PANEL))
        self.assertEqual(self.client.names().count("send_message"), 1)

    async def test_send_reports_a_long_flood_wait_as_none_without_sleeping(self):
        self.client.script = {"send_photo": [FloodWait(value=500)]}
        with mock.patch.object(ui.asyncio, "sleep", new=mock.AsyncMock()) as nap:
            self.assertIsNone(await ui.send(self.client, 1, PANEL))
        nap.assert_not_awaited()
        self.assertEqual(self.client.names(), ["send_photo"])

    async def test_reply_retries_as_plain_text(self):
        calls = []

        async def reply_text(text, reply_markup=None, parse_mode=None, **kw):
            calls.append((text, parse_mode))
            if parse_mode == ParseMode.HTML:
                raise Exception("[400 ENTITY_BOUNDS_INVALID]")
            return "sent"
        message = SimpleNamespace(reply_text=reply_text)
        self.assertEqual(await ui.reply(message, ui.bq("<b>Hi</b>")), "sent")
        self.assertEqual([c[1] for c in calls], [ParseMode.HTML, ParseMode.DISABLED])
        self.assertEqual(calls[-1][0], "Hi")

    async def test_reply_gives_up_quietly_when_telegram_is_busy(self):
        async def reply_text(text, **kw):
            raise FloodWait(value=90)
        with mock.patch.object(ui.asyncio, "sleep", new=mock.AsyncMock()) as nap:
            self.assertIsNone(await ui.reply(SimpleNamespace(reply_text=reply_text), "hello"))
        nap.assert_not_awaited()


class Classifier(unittest.TestCase):
    def test_temporary_errors(self):
        for err in (FloodWait(value=5), asyncio.TimeoutError(), TimeoutError(), ConnectionResetError("x"),
                    Exception("[500 INTERNAL_SERVER_ERROR]"), Exception("Request timed out"), Exception("FLOOD_WAIT_X"),
                    Exception("[-503 Timeout]"), ui.PanelBusy(3)):
            self.assertTrue(ui._is_transient(err), repr(err))

    def test_permanent_errors(self):
        for err in (Exception("[400 MESSAGE_ID_INVALID]"), Exception("[400 MEDIA_EMPTY]"), ValueError("bad"),
                    Exception("[400 ENTITY_BOUNDS_INVALID]"), Exception("[400 BUTTON_DATA_INVALID]"),
                    Exception("[400 MESSAGE_NOT_MODIFIED]"), KeyError("k")):
            self.assertFalse(ui._is_transient(err), repr(err))

    def test_not_modified_detection(self):
        self.assertTrue(ui._not_modified(Exception("[400 MESSAGE_NOT_MODIFIED]: same")))
        self.assertTrue(ui._not_modified(Exception("message not modified")))
        self.assertFalse(ui._not_modified(Exception("MESSAGE_ID_INVALID")))


if __name__ == "__main__":
    unittest.main()
