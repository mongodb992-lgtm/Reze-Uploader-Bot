"""
Tests of the NON-BLOCKING database saves (v6): a slow / dead MongoDB or a Telegram FloodWait must never freeze the bot.

  save_db()  ->  local file at once, returns immediately
  MongoDB    ->  ONE background writer that merges a burst of saves into one write
  Telegram   ->  ONE background uploader with throttle / debounce / FloodWait pause / back-off (it never sleeps in a handler)

Run:   python -m unittest discover -s tests -v        (or:  python -m pytest tests -q)
"""
import asyncio
import contextlib
import copy
import json
import os
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fake_telegram as ft  # noqa: E402,F401  (installs the pyrogram stand-in if needed, adds the project root to sys.path)

import database as dbmod  # noqa: E402
from config import Config  # noqa: E402
from database import Database  # noqa: E402
from pyrogram.errors import FloodWait  # noqa: E402


class FakeStore:
    """Stands in for storage.store (MongoDB). `gate` makes save() hang until it is set."""

    def __init__(self, configured=True):
        self.configured = configured
        self.enabled = configured
        self.saves = []            # a deep copy of the data at every finished save
        self.started = 0
        self.gate = None
        self.fail = None
        self.closed = False

    async def save(self, data, force=False):
        self.started += 1
        snap = copy.deepcopy(data)
        if self.gate is not None:
            await self.gate.wait()
        if self.fail is not None:
            raise self.fail
        self.saves.append(snap)
        return 1

    async def close(self):
        self.closed = True


class FakeMsg:
    def __init__(self, mid):
        self.id = mid

    async def pin(self, disable_notification=True):
        return True


class FakeClient:
    """Stands in for the controller bot: records the uploads the DB channel would receive."""

    def __init__(self):
        self.docs = 0
        self.edits = 0
        self.texts = 0
        self.error = None
        self._next = 100

    def _raise(self):
        if self.error is not None:
            raise self.error

    async def send_document(self, chat_id, document, caption=""):
        self._raise()
        self.docs += 1
        self._next += 1
        return FakeMsg(self._next)

    async def edit_message_media(self, chat_id, message_id, media):
        self._raise()
        self.edits += 1

    async def send_message(self, chat_id, text, **kw):
        self._raise()
        self.texts += 1
        self._next += 1
        return FakeMsg(self._next)

    async def edit_message_text(self, chat_id, message_id, text):
        self._raise()
        self.texts += 1

    async def delete_messages(self, chat_id, ids):
        return True

    @property
    def uploads(self):
        return self.docs + self.edits


async def until(pred, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        await asyncio.sleep(0.01)
    return pred()


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._cwd = os.getcwd()
        os.chdir(self._tmp.name)                       # the DB writes db_backup.json / flyton_db_part1.json in the cwd
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(os.chdir, self._cwd)

    async def asyncSetUp(self):
        self.store = FakeStore()
        for patcher in (
            mock.patch.object(dbmod, "store", self.store),
            mock.patch.object(dbmod, "TG_MIN_GAP", 0.05),
            mock.patch.object(Config, "DB_CHANNEL_ID", 0),
            mock.patch.object(Config, "TG_DB_SYNC", "auto"),
            mock.patch.object(Config, "TG_DB_SYNC_INTERVAL", 900),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.db = Database()
        self.db.mongo_state = "loaded"

    async def asyncTearDown(self):
        for task in (self.db._flush_task, self.db._tg_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    def with_telegram(self, mode="always"):
        """DB channel + a fake bot client, so the Telegram backup is active."""
        self.client = FakeClient()
        self.db.client = self.client
        patchers = (mock.patch.object(Config, "DB_CHANNEL_ID", -1001234), mock.patch.object(Config, "TG_DB_SYNC", mode))
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)


class SaveNeverBlocks(Base):
    async def test_returns_at_once_even_when_mongo_is_stuck(self):
        self.store.gate = asyncio.Event()                         # MongoDB never answers
        self.db.data["settings"]["custom_tag"] = "@Stuck"
        await asyncio.wait_for(self.db.save_db(), timeout=1.0)    # must NOT wait for MongoDB
        with open("db_backup.json", encoding="utf-8") as f:       # ... but the local copy is already there
            self.assertEqual(json.load(f)["settings"]["custom_tag"], "@Stuck")
        self.assertTrue(await until(lambda: self.store.started == 1))
        self.store.gate.set()
        self.assertTrue(await self.db.flush(timeout=2))
        self.assertEqual(self.store.saves[-1]["settings"]["custom_tag"], "@Stuck")

    async def test_every_setter_is_instant_while_mongo_is_stuck(self):
        self.store.gate = asyncio.Event()
        started = time.monotonic()
        for i in range(25):                                       # 25 button taps in a row
            await asyncio.wait_for(self.db.set_cooldown(i), timeout=1.0)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(self.db.get_cooldown(), 24)

    async def test_a_burst_of_saves_becomes_very_few_writes(self):
        self.store.gate = asyncio.Event()
        await self.db.save_db()
        self.assertTrue(await until(lambda: self.store.started == 1))   # the first write is running (and stuck)
        for i in range(40):
            self.db.data["settings"]["min_size_mb"] = i
            await self.db.save_db()
        self.store.gate.set()
        self.assertTrue(await self.db.flush(timeout=2))
        self.assertLessEqual(len(self.store.saves), 3)                  # 41 saves -> at most 3 MongoDB writes
        self.assertEqual(self.store.saves[-1]["settings"]["min_size_mb"], 39)   # ... and the LAST change is in it

    async def test_a_change_made_during_a_running_write_is_not_lost(self):
        self.store.gate = asyncio.Event()
        self.db.data["settings"]["custom_tag"] = "@A"
        await self.db.save_db()
        self.assertTrue(await until(lambda: self.store.started == 1))
        self.db.data["settings"]["custom_tag"] = "@B"
        await self.db.save_db()
        self.store.gate.set()
        self.assertTrue(await self.db.flush(timeout=2))
        self.assertEqual(self.store.saves[-1]["settings"]["custom_tag"], "@B")

    async def test_mongo_error_marks_dirty_and_never_raises(self):
        self.store.fail = RuntimeError("cluster exploded")
        await self.db.save_db()
        self.assertFalse(await self.db.flush(timeout=2))                # reported as "not written" ...
        self.assertTrue(self.db.mongo_dirty)                            # ... and the 45 s repair loop will retry it
        self.store.fail = None
        await self.db.save_db()
        self.assertTrue(await self.db.flush(timeout=2))
        self.assertFalse(self.db.mongo_dirty)

    async def test_no_cloud_at_all_is_just_the_local_file(self):
        self.store.configured = False
        self.store.enabled = False
        await self.db.save_db()
        self.assertIsNone(self.db._flush_task)                          # nothing to write to: no background task at all
        self.assertTrue(os.path.exists("db_backup.json"))

    async def test_save_from_plain_sync_code_does_not_crash(self):
        # (no running loop in a helper thread) the request is simply ignored, the local file was written
        await asyncio.get_running_loop().run_in_executor(None, self.db._request_flush)

    async def test_completed_eps_are_trimmed(self):
        self.db.data["completed_eps"] = [f"e{i}" for i in range(5200)]
        await self.db.save_db()
        self.assertEqual(len(self.db.data["completed_eps"]), 5000)
        self.assertEqual(self.db.data["completed_eps"][-1], "e5199")


class FlushAndClose(Base):
    async def test_flush_waits_until_mongo_has_it(self):
        self.store.gate = asyncio.Event()
        await self.db.save_db()
        asyncio.get_running_loop().call_later(0.2, self.store.gate.set)
        started = time.monotonic()
        self.assertTrue(await self.db.flush(timeout=3))
        self.assertGreaterEqual(time.monotonic() - started, 0.15)
        self.assertEqual(len(self.store.saves), 1)

    async def test_flush_gives_up_after_the_timeout(self):
        self.store.gate = asyncio.Event()
        await self.db.save_db()
        started = time.monotonic()
        self.assertFalse(await self.db.flush(timeout=0.3))
        self.assertLess(time.monotonic() - started, 1.5)

    async def test_close_saves_once_more_and_stops_everything(self):
        self.db.data["settings"]["custom_tag"] = "@Bye"
        await self.db.save_db()
        await self.db.close()
        self.assertEqual(self.store.saves[-1]["settings"]["custom_tag"], "@Bye")
        self.assertTrue(self.store.closed)
        self.assertTrue(self.db._flush_task is None or self.db._flush_task.done())

    async def test_close_does_not_hang_when_everything_is_stuck(self):
        self.store.gate = asyncio.Event()
        await self.db.save_db()
        real_flush = self.db.flush
        with mock.patch.object(self.db, "flush", new=lambda timeout=12.0, force_tg=False: real_flush(timeout=0.3, force_tg=force_tg)):
            await asyncio.wait_for(self.db.close(), timeout=3)

    async def test_restore_returns_only_after_the_data_is_in_mongo(self):
        ok, _info = await self.db.restore_from_dict({"animes": {"-100": {"title": "Restored Show"}}, "settings": {}})
        self.assertTrue(ok)
        self.assertEqual(self.store.saves[-1]["animes"]["-100"]["title"], "Restored Show")


class TelegramBackup(Base):
    async def test_telegram_upload_never_holds_up_mongo(self):
        self.with_telegram("always")

        async def hang():
            await asyncio.sleep(3600)
            return True
        self.db._tg_upload_state = hang                                 # Telegram is completely stuck
        await self.db.save_db()
        self.assertTrue(await until(lambda: self.db._tg_lock is not None and self.db._tg_lock.locked()))
        before = len(self.store.saves)
        for i in range(5):
            self.db.data["settings"]["min_size_mb"] = i
            await asyncio.wait_for(self.db.save_db(), timeout=1.0)
        self.assertTrue(await until(lambda: self.store.saves and self.store.saves[-1]["settings"]["min_size_mb"] == 4))
        self.assertGreater(len(self.store.saves), before)               # MongoDB kept getting every change

    async def test_flood_wait_pauses_the_backup_but_nothing_sleeps(self):
        self.with_telegram("always")
        self.client.error = FloodWait(value=600)
        started = time.monotonic()
        ok = await self.db.backup_to_telegram_now()
        self.assertFalse(ok)
        self.assertLess(time.monotonic() - started, 1.0)                # it did NOT sleep for 600 seconds
        self.assertGreaterEqual(self.db.tg_wait_left(), 590)            # the panel can say "paused 600 s"
        self.assertIn("FloodWait", self.db.tg_last_error)
        calls = self.client.docs
        self.client.error = None
        self.assertFalse(await self.db.backup_to_telegram_now())        # still paused: Telegram is not hammered
        self.assertEqual(self.client.docs, calls)
        self.assertGreater(self.db._tg_wait_needed(), 500)

    async def test_a_failed_upload_backs_off_and_is_retried_later(self):
        self.with_telegram("always")
        self.client.error = RuntimeError("CHAT_ADMIN_REQUIRED")
        self.assertFalse(await self.db.backup_to_telegram_now())
        self.assertEqual(self.db._tg_fail_n, 1)
        self.assertGreater(self.db._tg_retry_at, time.time() + 15)
        self.assertTrue(self.db._tg_dirty)                              # remembered: it will be tried again by itself
        self.assertIn("CHAT_ADMIN_REQUIRED", self.db.tg_last_error)
        self.client.error = None
        self.db._tg_retry_at = 0.0
        self.assertTrue(await self.db.backup_to_telegram_now())
        self.assertEqual((self.db._tg_fail_n, self.db.tg_last_error), (0, ""))
        self.assertFalse(self.db._tg_dirty)

    async def test_back_off_grows_but_stays_below_15_minutes(self):
        self.with_telegram("always")
        self.client.error = RuntimeError("down")
        waits = []
        for _ in range(9):
            self.db._tg_retry_at = 0.0
            await self.db.backup_to_telegram_now()
            waits.append(self.db._tg_retry_at - time.time())
        self.assertLess(waits[0], waits[2])
        self.assertLessEqual(max(waits), 900.5)

    async def test_telegram_only_mode_merges_a_burst_into_one_upload(self):
        self.store.configured = False
        self.store.enabled = False
        self.db.mongo_state = "off"
        self.with_telegram("auto")
        for i in range(12):
            self.db.data["settings"]["min_size_mb"] = i
            await self.db.save_db()
        self.assertTrue(await until(lambda: self.client.docs == 1))
        await asyncio.sleep(0.3)
        self.assertEqual((self.client.docs, self.client.edits), (1, 0))  # ONE upload for twelve saves, not twelve uploads

    async def test_with_mongo_the_telegram_backup_is_throttled(self):
        self.with_telegram("auto")                                       # MongoDB is the main database
        await self.db.save_db()
        self.assertTrue(await until(lambda: self.client.docs == 1))      # first backup goes out (after the short debounce)
        for i in range(5):
            self.db.data["settings"]["min_size_mb"] = i
            await self.db.save_db()
        await asyncio.sleep(0.4)
        self.assertEqual(self.client.docs, 1)                            # the next one waits for the long interval
        self.assertTrue(self.db._tg_dirty)

    async def test_force_wakes_the_sleeping_uploader(self):
        self.with_telegram("auto")
        await self.db.save_db()
        self.assertTrue(await until(lambda: self.client.docs == 1))
        self.db.data["settings"]["min_size_mb"] = 7
        await self.db.save_db()
        await asyncio.sleep(0.2)
        self.assertEqual(self.client.docs, 1)
        await self.db.save_db(force_tg=True)                             # "upload NOW" must not sleep through the throttle
        self.assertTrue(await until(lambda: self.client.edits >= 1))

    async def test_mode_off_never_uploads_but_the_button_still_can(self):
        self.with_telegram("off")
        await self.db.save_db()
        await asyncio.sleep(0.3)
        self.assertEqual(self.client.uploads, 0)
        self.assertTrue(await self.db.backup_to_telegram_now())          # explicit button press = allowed
        self.assertGreaterEqual(self.client.docs, 1)

    async def test_a_protected_telegram_database_is_never_overwritten(self):
        self.with_telegram("always")
        self.db.cloud_sync_blocked = True
        await self.db.save_db()
        await asyncio.sleep(0.3)
        self.assertEqual(self.client.uploads, 0)
        self.assertFalse(await self.db.backup_to_telegram_now())

    async def test_busy_uploader_makes_the_button_give_up_instead_of_hanging(self):
        self.with_telegram("always")
        lock = self.db._tg_get_lock()
        await lock.acquire()                                             # an upload is "running"
        try:
            started = time.monotonic()
            with mock.patch.object(self.db, "_tg_upload_state", new=mock.AsyncMock(return_value=True)):
                ok = await asyncio.wait_for(self.db._tg_run_upload(lock_timeout=0.2), timeout=2)
            self.assertFalse(ok)
            self.assertLess(time.monotonic() - started, 1.0)
        finally:
            lock.release()

    async def test_upload_timeout_is_reported_not_raised(self):
        self.with_telegram("always")

        async def slow():
            await asyncio.sleep(3600)
        with mock.patch.object(self.db, "_tg_upload_inner", new=slow), mock.patch.object(dbmod, "TG_UPLOAD_TIMEOUT", 0.2):
            self.assertFalse(await self.db._tg_upload_state())
        self.assertIn("timeout", self.db.tg_last_error)

    async def test_temp_files_are_cleaned_up(self):
        self.with_telegram("always")
        self.assertTrue(await self.db.backup_to_telegram_now())
        self.assertEqual([n for n in os.listdir(".") if n.startswith("flyton_db_part")], [])
        self.client.error = RuntimeError("boom")
        self.assertFalse(await self.db.backup_to_telegram_now())
        self.assertEqual([n for n in os.listdir(".") if n.startswith("flyton_db_part")], [])


class StateLine(Base):
    async def test_the_state_line_tells_what_the_telegram_backup_is_doing(self):
        self.assertEqual(self.db.tg_backup_state(), "no DB channel set")
        self.with_telegram("always")
        self.assertEqual(self.db.tg_backup_state(), "no backup yet since start")
        self.assertTrue(await self.db.backup_to_telegram_now())
        self.assertEqual(self.db.tg_backup_state(), "last OK 0s ago")
        self.db._tg_last -= 600
        self.assertEqual(self.db.tg_backup_state(), "last OK 10 min ago")
        self.client.error = FloodWait(value=120)
        await self.db.backup_to_telegram_now()
        self.assertRegex(self.db.tg_backup_state(), r"paused 1[12]\d+s \(FloodWait\)|paused 12\ds \(FloodWait\)")
        self.db.cloud_sync_blocked = True
        self.assertIn("unreadable", self.db.tg_backup_state())

    async def test_database_panel_and_diagnostics_show_it(self):
        import pro_commands
        _banner, blocks, _markup = await pro_commands.p_database()
        self.assertIn("Last backup", blocks[0])
        self.assertIn("Telegram backup:", pro_commands.diag_text())


class LoopSafety(unittest.TestCase):
    """The global `db` lives for the whole process but tests (and Python 3.8/3.9) use several event loops."""

    def test_lock_is_recreated_for_every_event_loop(self):
        db = Database()

        async def grab():
            lock = db._tg_get_lock()
            await lock.acquire()
            lock.release()
            return id(lock)
        first = asyncio.run(grab())
        second = asyncio.run(grab())                                     # a lock of the old (closed) loop would raise here
        self.assertIsInstance(first, int)
        self.assertIsInstance(second, int)

    def test_task_alive_ignores_tasks_of_a_closed_loop(self):
        db = Database()

        async def make():
            return asyncio.ensure_future(asyncio.sleep(3600))
        loop = asyncio.new_event_loop()
        task = loop.run_until_complete(make())
        task._log_destroy_pending = False            # silence "Task was destroyed but it is pending"
        loop.close()

        async def check():
            return db._task_alive(task)
        self.assertFalse(asyncio.run(check()))


class FancySwitch(Base):
    async def test_default_follows_the_env_switch_and_can_be_overridden(self):
        with mock.patch.object(Config, "FANCY_UI", True):
            self.assertTrue(self.db.get_fancy_ui())
            await self.db.set_fancy_ui(False)
            self.assertFalse(self.db.get_fancy_ui())
            await self.db.set_fancy_ui(None)                             # back to "follow the env switch"
            self.assertTrue(self.db.get_fancy_ui())
        with mock.patch.object(Config, "FANCY_UI", False):
            self.assertFalse(self.db.get_fancy_ui())


if __name__ == "__main__":
    unittest.main()
