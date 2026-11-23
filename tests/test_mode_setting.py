"""
Tests of the Document / Video "mode" setting:  config (env)  ->  database  ->  panel buttons  ->  /rename_mode.

Run:   python -m unittest discover -s tests -v        (or:  python -m pytest tests -q)
"""
import asyncio
import copy
import os
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fake_telegram as ft  # noqa: E402  (installs the pyrogram stand-in if needed, adds the project root to sys.path)

from config import Config  # noqa: E402
from database import db  # noqa: E402

import commands  # noqa: E402
import pro_commands  # noqa: E402


def run_python(code: str, **env) -> str:
    """Runs `code` in a fresh interpreter (so Config reads the given environment variables)."""
    full_env = dict(os.environ, **env)
    full_env.pop("DEFAULT_RENAME_OUTPUT", None) if "DEFAULT_RENAME_OUTPUT" not in env else None
    script = f"import sys; sys.path.insert(0, {ft.PROJECT_ROOT!r})\n" + code
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=full_env, cwd=ft.PROJECT_ROOT)
    if proc.returncode != 0:
        raise AssertionError(proc.stderr)
    return proc.stdout.strip()


class Settings(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._data = copy.deepcopy(db.data)
        self._save = mock.patch.object(db, "save_db", new=mock.AsyncMock())
        self._save.start()

    async def asyncTearDown(self):
        self._save.stop()
        db.data = self._data

    async def test_default_is_video(self):
        self.assertEqual(db.get_rename_output(), "video")
        self.assertEqual(db.data["settings"]["rename_output"], "video")

    async def test_set_and_get(self):
        await db.set_rename_output("document")
        self.assertEqual(db.get_rename_output(), "document")
        await db.set_rename_output("Video")
        self.assertEqual(db.get_rename_output(), "video")
        await db.set_rename_output("डॉक्यूमेंट")                    # Hindi works too
        self.assertEqual(db.get_rename_output(), "document")
        db.save_db.assert_awaited()

    async def test_nonsense_keeps_the_current_value(self):
        await db.set_rename_output("document")
        await db.set_rename_output("banana")
        self.assertEqual(db.get_rename_output(), "document")

    async def test_an_old_database_without_the_setting_or_with_garbage_still_works(self):
        db.data["settings"].pop("rename_output", None)
        self.assertEqual(db.get_rename_output(), "video")
        db.data["settings"]["rename_output"] = "???"
        self.assertEqual(db.get_rename_output(), "video")
        db.data["settings"]["rename_output"] = None
        self.assertEqual(db.get_rename_output(), "video")


class EnvironmentDefault(unittest.TestCase):
    def test_env_variable_sets_the_default(self):
        code = ("from config import Config; from rename_flow import normalize_output_mode as n; "
                "print(n(Config.DEFAULT_RENAME_OUTPUT))")
        self.assertEqual(run_python(code, DEFAULT_RENAME_OUTPUT="Document"), "document")
        self.assertEqual(run_python(code, DEFAULT_RENAME_OUTPUT="video"), "video")
        self.assertEqual(run_python(code, DEFAULT_RENAME_OUTPUT="  DOC "), "document")
        self.assertEqual(run_python(code, DEFAULT_RENAME_OUTPUT="nonsense"), "video")
        self.assertEqual(run_python(code, DEFAULT_RENAME_OUTPUT=""), "video")
        self.assertEqual(run_python(code), "video")

    def test_step_delay_env_is_validated(self):
        code = "from config import Config; print(Config.FLOW_STEP_DELAY)"
        self.assertEqual(run_python(code, FLOW_STEP_DELAY="0.5"), "0.5")
        self.assertEqual(run_python(code, FLOW_STEP_DELAY="abc").splitlines()[-1], "1.5")     # bad value -> default
        self.assertEqual(run_python(code, FLOW_STEP_DELAY="0"), "0.0")


class Panels(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._data = copy.deepcopy(db.data)
        self._save = mock.patch.object(db, "save_db", new=mock.AsyncMock())
        self._save.start()
        pro_commands.CUR.clear()

    async def asyncTearDown(self):
        self._save.stop()
        db.data = self._data
        pro_commands.CUR.clear()

    @staticmethod
    def buttons(markup):
        return [b for row in markup.inline_keyboard for b in row]

    def test_leech_panel_shows_the_mode_and_two_choice_buttons(self):
        banner, blocks, markup = pro_commands.p_leech()
        self.assertEqual(banner, "leech")
        text = "\n".join(blocks)
        self.assertIn("Output type", text)
        self.assertIn("video", text)
        by_data = {b.callback_data: b.text for b in self.buttons(markup)}
        self.assertIn("c:outmode:video", by_data)
        self.assertIn("c:outmode:document", by_data)
        self.assertIn("✅", by_data["c:outmode:video"])                  # video is the active one
        self.assertNotIn("✅", by_data["c:outmode:document"])
        self.assertTrue(all(len(b.callback_data.encode()) <= 64 for b in self.buttons(markup) if b.callback_data))

    async def test_leech_panel_follows_the_setting(self):
        await db.set_rename_output("document")
        _, blocks, markup = pro_commands.p_leech()
        self.assertIn("document", "\n".join(blocks))
        by_data = {b.callback_data: b.text for b in self.buttons(markup)}
        self.assertIn("✅", by_data["c:outmode:document"])
        self.assertNotIn("✅", by_data["c:outmode:video"])

    async def test_the_mode_line_survives_a_long_panel(self):
        # many groups and bots: whole blocks are dropped from the END when the caption gets too long
        db.data["leech_groups"] = [{"group_id": -1001234567890 - i, "command": "/leech", "flag": "-n"} for i in range(6)]
        db.data["rename_bots"] = [{"username": f"@A_Very_Long_Rename_Bot_Name_{i}", "command": "DIRECT"} for i in range(6)]
        _, blocks, _ = pro_commands.p_leech()
        self.assertIn("Output type", blocks[0])

    def test_upload_settings_panel_has_a_cycle_button(self):
        _, _, markup = pro_commands.p_st_up()
        found = [b for b in self.buttons(markup) if b.callback_data == "c:outmode"]
        self.assertEqual(len(found), 1)
        self.assertIn("Rename Output", found[0].text)
        self.assertIn("Video", found[0].text)

    async def choose(self, *parts):
        query = SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(id=1), id=2))
        with mock.patch.object(pro_commands, "_render", new=mock.AsyncMock()) as render:
            toast = await pro_commands._choose(None, query, list(parts))
        return toast, render

    async def test_buttons_set_the_mode_and_redraw_the_panel_that_was_shown(self):
        pro_commands.CUR[(1, 2)] = "p:leech"
        toast, render = await self.choose("outmode", "document")
        self.assertEqual(db.get_rename_output(), "document")
        self.assertIn("document", toast)
        render.assert_awaited_once()
        self.assertEqual(render.await_args.args[2], "p:leech")
        toast, _ = await self.choose("outmode", "video")
        self.assertEqual(db.get_rename_output(), "video")

    async def test_cycle_button_flips_the_mode_and_returns_to_the_settings_panel(self):
        pro_commands.CUR[(1, 2)] = "p:st_up"
        _, render = await self.choose("outmode")
        self.assertEqual(db.get_rename_output(), "document")
        self.assertEqual(render.await_args.args[2], "p:st_up")
        await self.choose("outmode")
        self.assertEqual(db.get_rename_output(), "video")

    async def test_unknown_value_changes_nothing(self):
        await db.set_rename_output("document")
        await self.choose("outmode", "banana")
        self.assertEqual(db.get_rename_output(), "document")

    async def test_unknown_message_falls_back_to_the_leech_panel(self):
        _, render = await self.choose("outmode", "document")           # a message the panel system never drew
        self.assertEqual(render.await_args.args[2], "p:leech")

    async def test_help_page_explains_the_mode_and_still_fits_in_a_caption(self):
        import ui
        titles = [title for title, _ in pro_commands.HELP_PAGES]
        number = 1 + titles.index("⚡ Leech & Rename")
        _, blocks, _ = pro_commands.p_help(str(number))
        text = "\n".join(blocks)
        self.assertIn("/rename_mode", text)
        self.assertIn("Document", text)
        self.assertIn("4gb Rename Bot", text)
        # blocks that do not fit are dropped from the end: the explanation (2nd block) must survive
        self.assertEqual(ui.fit_blocks(blocks, ui.CAPTION_LIMIT), text)


class FakeApp:
    """Records the handlers register_all_handlers() installs, so a command can be called directly."""

    def __init__(self):
        self.handlers = []

    def __getattr__(self, name):
        if name.startswith("on_"):
            def factory(flt=None, group=0):
                def decorate(func):
                    self.handlers.append((name, flt, func))
                    return func
                return decorate
            return factory
        raise AttributeError(name)

    async def set_bot_commands(self, commands_list, *args, **kwargs):
        self.menu = commands_list

    def command(self, name):
        for _, flt, func in self.handlers:
            if isinstance(flt, ft._Filter) and flt.has_command(name):
                return func
        raise LookupError(f"/{name} is not registered")


class FakeCommandMessage:
    def __init__(self, text):
        self.text = text
        self.from_user = SimpleNamespace(id=Config.OWNER_ID or 1)
        self.chat = SimpleNamespace(id=1)
        self.replies = []

    async def reply_text(self, text, **kwargs):
        self.replies.append(text)
        return SimpleNamespace(id=1, chat=self.chat)


class Commands(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._data = copy.deepcopy(db.data)
        self._save = mock.patch.object(db, "save_db", new=mock.AsyncMock())
        self._save.start()
        self.app = FakeApp()
        # registering needs a running loop (it schedules the menu sync); the sync itself is not under test
        with mock.patch.object(commands, "_spawn", new=lambda coro: coro.close()):
            commands.register_all_handlers(self.app, FakeApp())

    async def asyncTearDown(self):
        self._save.stop()
        db.data = self._data

    async def test_rename_mode_sets_video_and_document(self):
        handler = self.app.command("rename_mode")
        for word, expected in (("document", "document"), ("video", "video"), ("doc", "document"), ("वीडियो", "video"),
                               ("DOCUMENT", "document")):
            message = FakeCommandMessage(f"/rename_mode {word}")
            await handler(self.app, message)
            self.assertEqual(db.get_rename_output(), expected, word)
            self.assertIn(expected, message.replies[-1].lower())

    async def test_rename_mode_with_nonsense_explains_usage_and_changes_nothing(self):
        await db.set_rename_output("document")
        message = FakeCommandMessage("/rename_mode banana")
        await self.app.command("rename_mode")(self.app, message)
        self.assertEqual(db.get_rename_output(), "document")
        self.assertIn("/rename_mode video", message.replies[-1])
        self.assertIn("/rename_mode document", message.replies[-1])

    async def test_rename_mode_without_a_word_opens_the_leech_and_rename_panel(self):
        message = FakeCommandMessage("/rename_mode")
        with mock.patch.object(commands, "open_panel", new=mock.AsyncMock()) as open_panel:
            await self.app.command("rename_mode")(self.app, message)
        open_panel.assert_awaited_once()
        self.assertEqual(open_panel.await_args.args[2], "p:leech")

    async def test_rename_list_shows_the_mode(self):
        db.data["rename_bots"] = [{"username": "@fourgb_rename_bot", "command": "DIRECT"}]
        await db.set_rename_output("document")
        message = FakeCommandMessage("/rename_list")
        await self.app.command("rename_list")(self.app, message)
        self.assertIn("@fourgb_rename_bot", message.replies[-1])
        self.assertIn("document", message.replies[-1])
        self.assertIn("/rename_mode", message.replies[-1])

    async def test_add_rename_usage_mentions_button_bots_and_the_mode(self):
        message = FakeCommandMessage("/add_rename")
        await self.app.command("add_rename")(self.app, message)
        reply = message.replies[-1]
        self.assertIn("DIRECT", reply)
        self.assertIn("/rename_mode", reply)

    async def test_the_command_is_in_the_telegram_menu_and_the_menu_stays_within_telegrams_limit(self):
        app = FakeApp()
        captured = []

        async def fake_set(commands_list, *args, **kwargs):
            captured.extend(commands_list)

        app.set_bot_commands = fake_set
        scheduled = []
        with mock.patch.object(commands, "_spawn", new=lambda coro: scheduled.append(coro)):
            commands.register_all_handlers(app, FakeApp())
        self.assertEqual(len(scheduled), 1, "the delayed menu sync should have been scheduled")

        real_sleep = asyncio.sleep

        async def no_wait(*args, **kwargs):          # the real sync waits 5 s before it talks to Telegram
            await real_sleep(0)

        with mock.patch("asyncio.sleep", new=no_wait):
            await scheduled[0]
        names = [c.command for c in captured]
        self.assertTrue(names, "the menu was never sent to Telegram")
        self.assertIn("rename_mode", names)
        self.assertLessEqual(len(names), 100)                           # Telegram allows 100 menu commands
        self.assertEqual(len(names), len(set(names)))
        description = next(c.description for c in captured if c.command == "rename_mode")
        self.assertLessEqual(len(description), 256)                     # Telegram's limit for a command description


if __name__ == "__main__":
    unittest.main()
