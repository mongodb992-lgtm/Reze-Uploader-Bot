"""
Unit tests of rename_flow.py - the pure decision engine (no Telegram, no asyncio).

Run:   python -m unittest discover -s tests -v        (or:  python -m pytest tests -q)
"""
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rename_flow import (  # noqa: E402
    Btn, OUTPUT_DOCUMENT, OUTPUT_VIDEO, RenameFlow, flow_buttons, has_flow_buttons, is_force_reply,
    is_hard_error_text, is_progress_text, label_role, normalize_output_mode, parse_output_mode, pick_format_button,
)

NAME = "[S01E01] Solo Leveling [720p] @Reze_Anime_Hindi.mkv"

RENAME = Btn("✏️ Rename", "rn")
ADVANCED = Btn("⚙️ Advanced", "adv")
CANCEL = Btn("❌ Cancel", "cx")
DOCUMENT = Btn("📄 Document", "doc")
VIDEO = Btn("🎬 Video", "vid")
RETRY = Btn("🔄 Try Again", "retry")

FILE_READY = "📁 File ready\n\nsome.mkv\n\nChoose what to do next."
PROMPT = "✏️ Send the new filename (the extension is optional)."
FORMAT = f"📄 {NAME}\n\nChoose the output format:"
TIMES_UP = "⏰ Time's Up!\n\nThe 60 second window has closed."


class OutputMode(unittest.TestCase):
    def test_words_that_mean_video(self):
        for word in ("video", "Video", " VIDEO ", "vid", "v", "stream", "वीडियो", "विडियो"):
            self.assertEqual(parse_output_mode(word), OUTPUT_VIDEO, word)

    def test_words_that_mean_document(self):
        for word in ("document", "Document", "doc", "docs", "d", "file", "डॉक्यूमेंट", "डॉक्यूमेंट्स", "डॉक"):
            self.assertEqual(parse_output_mode(word), OUTPUT_DOCUMENT, word)

    def test_anything_else_is_none_and_normalize_falls_back(self):
        for word in ("", "   ", None, "banana", "videoo", 5):
            self.assertIsNone(parse_output_mode(word), repr(word))
        self.assertEqual(normalize_output_mode("banana"), OUTPUT_VIDEO)
        self.assertEqual(normalize_output_mode(None), OUTPUT_VIDEO)
        self.assertEqual(normalize_output_mode("banana", default=OUTPUT_DOCUMENT), OUTPUT_DOCUMENT)
        self.assertEqual(normalize_output_mode("doc"), OUTPUT_DOCUMENT)


class ButtonRoles(unittest.TestCase):
    def test_roles(self):
        table = {
            "Rename": "rename", "✏️ Rename": "rename", "📋 Rename File": "rename", "ʀᴇɴᴀᴍᴇ": "rename",
            "𝗥𝗲𝗻𝗮𝗺𝗲": "rename", "RENAME": "rename", "Change Name": "rename", "New Name": "rename",
            "Auto Rename": "", "Advanced": "", "⚙️ Settings": "", "Thumbnail": "",
            "Cancel": "cancel", "❌ Cancel": "cancel", "⊗ Cancel": "cancel", "Close": "cancel", "🔙 Back": "cancel",
            "Document": "document", "📄 Document": "document", "As Document": "document", "ᴅᴏᴄᴜᴍᴇɴᴛ": "document",
            "Docs": "document", "File": "document", "📁 Send as File": "document",
            "Video": "video", "🎬 Video": "video", "🎥 As Video": "video", "ᴠɪᴅᴇᴏ": "video", "𝗩𝗶𝗱𝗲𝗼": "video",
            "Media": "video", "Streamable": "video",
            "Try Again": "retry", "🔄 Try again": "retry", "Retry": "retry", "Start Again": "retry",
            "Video + Document": "", "Video / Document": "", "": "", "📢 Join Channel": "", "Yes": "",
        }
        for label, role in table.items():
            self.assertEqual(label_role(label), role, label)

    def test_buttons_from_a_pyrogram_like_markup(self):
        markup = SimpleNamespace(inline_keyboard=[
            [SimpleNamespace(text="Rename", callback_data="rn", url=None),
             SimpleNamespace(text="Channel", callback_data=None, url="https://t.me/x")],
            [SimpleNamespace(text="Cancel", callback_data=b"cx", url=None)],
        ])
        buttons = flow_buttons(markup)
        self.assertEqual([b.text for b in buttons], ["Rename", "Channel", "Cancel"])
        self.assertEqual([b.clickable for b in buttons], [True, False, True])
        self.assertEqual(flow_buttons(None), [])
        self.assertEqual(flow_buttons(SimpleNamespace()), [])            # a reply keyboard / force-reply has no rows
        self.assertEqual(flow_buttons(SimpleNamespace(inline_keyboard=None)), [])

    def test_force_reply_is_recognised_by_its_class_name(self):
        class ForceReply:
            pass

        self.assertTrue(is_force_reply(ForceReply()))
        self.assertFalse(is_force_reply(None))
        self.assertFalse(is_force_reply(SimpleNamespace(inline_keyboard=[])))

    def test_pick_format_button(self):
        row = [DOCUMENT, VIDEO, CANCEL]
        self.assertEqual(pick_format_button(row, "video"), (VIDEO, False))
        self.assertEqual(pick_format_button(row, "document"), (DOCUMENT, False))
        self.assertEqual(pick_format_button([DOCUMENT, CANCEL], "video"), (DOCUMENT, True))      # only the other type
        self.assertEqual(pick_format_button([VIDEO, CANCEL], "document"), (VIDEO, True))
        self.assertEqual(pick_format_button([RENAME, CANCEL], "video"), (None, False))
        self.assertEqual(pick_format_button([], "video"), (None, False))
        # a plain "Video" beats "Video (MP4 + subs)", and url-only buttons are never chosen
        fancy, plain = Btn("Video (MP4 + subs)", "v2"), Btn("Video", "v1")
        self.assertEqual(pick_format_button([fancy, plain], "video"), (plain, False))
        self.assertEqual(pick_format_button([Btn("Video", None, "https://t.me/x")], "video"), (None, False))

    def test_has_flow_buttons(self):
        self.assertTrue(has_flow_buttons([RENAME]))
        self.assertTrue(has_flow_buttons([CANCEL, VIDEO]))
        self.assertTrue(has_flow_buttons([RETRY]))
        self.assertFalse(has_flow_buttons([CANCEL, ADVANCED]))
        self.assertFalse(has_flow_buttons([]))


class TextHelpers(unittest.TestCase):
    def test_progress_posts(self):
        for text in ("⏳ Processing your file ...", "📥 Downloading 40%", "Uploading...", "You are queued", "In Progress"):
            self.assertTrue(is_progress_text(text), text)
        for text in ("You must join @Channel", "❌ Error: limit reached", "Choose the output format", ""):
            self.assertFalse(is_progress_text(text), text)

    def test_hard_errors(self):
        for text in ("❌ Error: something", "Upload FAILED", "Floodwait 30s", "You are banned", "Upgrade to premium",
                     "Invalid file", "Quota exceeded"):
            self.assertTrue(is_hard_error_text(text), text)
        for text in ("size limit 4 GB", "Bot is busy", "Processing", ""):
            self.assertFalse(is_hard_error_text(text), text)


class Flow(unittest.TestCase):
    """RenameFlow.observe() - one message in, at most one step out."""

    def setUp(self):
        self.flow = RenameFlow(NAME, "video", base_msg_id=100)

    def test_the_whole_conversation_video(self):
        step = self.flow.observe(101, FILE_READY, [RENAME, ADVANCED, CANCEL])
        self.assertEqual((step.action, step.button), ("click", RENAME))
        step = self.flow.observe(102, PROMPT, [])
        self.assertEqual((step.action, step.text), ("send_name", NAME))
        step = self.flow.observe(103, FORMAT, [DOCUMENT, VIDEO, CANCEL])
        self.assertEqual((step.action, step.button, step.fallback), ("click", VIDEO, False))
        self.assertIsNone(self.flow.observe(104, "⏳ Processing your file ...", []))
        self.assertEqual(self.flow.trace, ["tap '✏️ Rename'", "send new name", "tap '🎬 Video'"])

    def test_document_mode(self):
        flow = RenameFlow(NAME, "document", base_msg_id=100)
        flow.observe(101, FILE_READY, [RENAME, CANCEL])
        flow.observe(102, PROMPT, [])
        step = flow.observe(103, FORMAT, [DOCUMENT, VIDEO, CANCEL])
        self.assertEqual(step.button, DOCUMENT)

    def test_missing_type_falls_back_and_says_so(self):
        self.flow.observe(101, FILE_READY, [RENAME])
        self.flow.observe(102, PROMPT, [])
        step = self.flow.observe(103, FORMAT, [DOCUMENT, CANCEL])
        self.assertEqual((step.button, step.fallback), (DOCUMENT, True))
        self.assertIn("(fallback)", step.describe())

    def test_the_same_card_twice_gives_one_step(self):                  # edits / duplicate updates
        self.assertIsNotNone(self.flow.observe(101, FILE_READY, [RENAME]))
        self.assertIsNone(self.flow.observe(101, FILE_READY, [RENAME]))
        self.assertIsNotNone(self.flow.observe(102, PROMPT, []))
        self.assertIsNone(self.flow.observe(102, PROMPT, []))
        self.assertIsNotNone(self.flow.observe(103, FORMAT, [DOCUMENT, VIDEO]))
        self.assertIsNone(self.flow.observe(103, FORMAT, [DOCUMENT, VIDEO]))

    def test_one_edited_message_walks_through_every_stage(self):
        step = self.flow.observe(101, FILE_READY, [RENAME, CANCEL])
        self.assertEqual(step.role, "rename")
        step = self.flow.observe(101, PROMPT, [CANCEL])
        self.assertEqual(step.action, "send_name")
        step = self.flow.observe(101, FORMAT, [DOCUMENT, VIDEO, CANCEL])
        self.assertEqual(step.role, "video")
        self.assertIsNone(self.flow.observe(101, FORMAT, [DOCUMENT, VIDEO, CANCEL]))

    def test_messages_of_an_earlier_upload_are_ignored(self):
        self.assertIsNone(self.flow.observe(99, FILE_READY, [RENAME]))
        self.assertIsNone(self.flow.observe(100, FILE_READY, [RENAME]))      # the id of our own video
        self.assertIsNotNone(self.flow.observe(101, FILE_READY, [RENAME]))

    def test_force_reply_is_a_prompt_whatever_the_words(self):
        self.flow.observe(101, FILE_READY, [RENAME])
        step = self.flow.observe(102, "नया नाम भेजें (limit 60)", [], force_reply=True)
        self.assertEqual(step.action, "send_name")

    def test_prompt_wordings(self):
        for text in ("Send the new filename", "Please enter a new name for the file", "Reply with the new file name",
                     "What should the new filename be?", "Type your custom name here",
                     "Send me new name (extension is optional)"):
            flow = RenameFlow(NAME, "video")
            step = flow.observe(5, text, [])
            self.assertIsNotNone(step, text)
            self.assertEqual(step.action, "send_name", text)

    def test_after_tapping_rename_any_plain_text_is_the_prompt_but_status_posts_are_not(self):
        flow = RenameFlow(NAME, "video")
        flow.observe(1, FILE_READY, [RENAME])
        self.assertIsNone(flow.observe(2, "⏳ Processing your file ...", []))
        self.assertIsNone(flow.observe(3, "❌ Error: limit reached", []))
        self.assertIsNone(flow.observe(4, "You must join @Channel", []))
        step = flow.observe(5, "नया नाम भेजो", [])
        self.assertEqual(step.action, "send_name")

    def test_ordinary_text_before_rename_is_not_a_prompt(self):
        self.assertIsNone(self.flow.observe(101, "Hello! Send me a video to rename.", []))
        self.assertIsNone(self.flow.observe(102, "नया नाम भेजो", []))

    def test_a_file_name_that_looks_like_a_prompt_does_not_fool_the_flow(self):
        tricky = "Please Send The New Filename S01E01.mkv"
        flow = RenameFlow(tricky, "video")
        flow.observe(1, FILE_READY, [RENAME])
        flow.observe(2, PROMPT, [])
        step = flow.observe(3, f"📄 {tricky}\n\nChoose the output format:", [DOCUMENT, VIDEO, CANCEL])
        self.assertEqual((step.action, step.role), ("click", "video"))        # buttons win over words
        self.assertIsNone(flow.observe(4, f"✅ {tricky} is being processed", []))   # name already sent

    def test_command_mode_never_taps_rename_and_never_sends_the_name(self):
        flow = RenameFlow(NAME, "video", name_sent=True)
        self.assertIsNone(flow.observe(1, FILE_READY, [RENAME, CANCEL]))
        self.assertIsNone(flow.observe(2, PROMPT, []))
        self.assertIsNone(flow.observe(3, PROMPT, [], force_reply=True))
        step = flow.observe(4, FORMAT, [DOCUMENT, VIDEO])
        self.assertEqual(step.role, "video")

    def test_a_card_that_offers_rename_and_the_formats_is_renamed_first(self):
        step = self.flow.observe(101, "Choose", [RENAME, DOCUMENT, VIDEO])
        self.assertEqual(step.role, "rename")
        self.flow.observe(102, PROMPT, [])
        step = self.flow.observe(103, "Choose", [RENAME, DOCUMENT, VIDEO])
        self.assertEqual(step.role, "video")

    def test_time_is_up_taps_try_again_and_the_conversation_starts_over(self):
        self.flow.observe(101, FILE_READY, [RENAME])
        step = self.flow.observe(102, TIMES_UP, [RETRY])
        self.assertEqual((step.action, step.role), ("click", "retry"))
        self.assertIsNone(self.flow.observe(102, TIMES_UP, [RETRY]))             # duplicate
        step = self.flow.observe(103, FILE_READY, [RENAME])                      # a fresh round: everything can happen again
        self.assertEqual(step.role, "rename")
        step = self.flow.observe(104, PROMPT, [])
        self.assertEqual(step.action, "send_name")                               # the name is sent again in the new round

    def test_time_is_up_wordings(self):
        for text in ("⏰ Time's Up!", "Time is up", "Request timed out", "Session expired", "The window has closed"):
            flow = RenameFlow(NAME, "video")
            step = flow.observe(5, text, [RETRY])
            self.assertEqual(step.role, "retry", text)

    def test_time_is_up_without_a_retry_button_starts_over(self):
        step = self.flow.observe(101, TIMES_UP, [])
        self.assertEqual(step.action, "restart")

    def test_try_again_is_limited(self):
        flow = RenameFlow(NAME, "video", max_retries=2)
        taken = []
        for i in range(5):
            step = flow.observe(10 + i, TIMES_UP, [RETRY])
            taken.append(step.role if step.action == "click" else step.action)
        # two Try Again taps, then the flow gives up on this window and asks to send the video again
        self.assertEqual(taken, ["retry", "retry", "restart", "restart", "restart"])
        self.assertEqual(flow.retries, 2)

    def test_release_lets_the_same_card_be_answered_again(self):
        step = self.flow.observe(101, FILE_READY, [RENAME])
        self.assertIsNone(self.flow.observe(101, FILE_READY, [RENAME]))
        self.flow.release(step)
        again = self.flow.observe(101, FILE_READY, [RENAME])
        self.assertEqual(again.role, "rename")
        self.assertIn("FAILED", " ".join(self.flow.trace))

    def test_release_of_a_name_allows_sending_it_again(self):
        self.flow.observe(101, FILE_READY, [RENAME])
        step = self.flow.observe(102, PROMPT, [])
        self.assertTrue(self.flow.name_sent)
        self.flow.release(step)
        self.assertFalse(self.flow.name_sent)
        self.assertEqual(self.flow.observe(102, PROMPT, []).action, "send_name")

    def test_a_looping_bot_cannot_make_us_click_forever(self):
        flow = RenameFlow(NAME, "video", max_steps=5)
        steps = [flow.observe(10 + i, FILE_READY, [RENAME]) for i in range(20)]
        self.assertEqual(len([s for s in steps if s is not None]), 5)

    def test_media_that_is_only_the_menu_card(self):
        flow = RenameFlow(NAME, "video")
        self.assertTrue(flow.media_is_card([RENAME, CANCEL]))                    # a preview card: still offers Rename
        self.assertTrue(flow.media_is_card([DOCUMENT, VIDEO]))                   # ... or still asks Document / Video
        self.assertFalse(flow.media_is_card([]))                                 # no buttons: the finished file
        self.assertFalse(flow.media_is_card([CANCEL]))
        flow.observe(101, FILE_READY, [RENAME])
        self.assertTrue(flow.media_is_card([CANCEL], 101))                       # the same preview, edited into the name prompt
        self.assertFalse(flow.media_is_card([CANCEL], 150))                      # another file is not a card
        flow.observe(102, PROMPT, [])
        self.assertFalse(flow.media_is_card([RENAME]))                           # the name is sent: Rename is no card any more
        self.assertTrue(flow.media_is_card([DOCUMENT, VIDEO]))                   # but the format is still to be chosen
        flow.observe(103, FORMAT, [DOCUMENT, VIDEO])
        self.assertFalse(flow.media_is_card([DOCUMENT, VIDEO]))                  # format chosen: every NEW file is the result
        self.assertFalse(flow.media_is_card([], 150))
        self.assertTrue(flow.media_is_card([], 103))                             # the card we tapped, now "Processing ..."
        command = RenameFlow(NAME, "video", name_sent=True)                      # "/rename <name>" bots
        self.assertFalse(command.media_is_card([RENAME]))
        self.assertTrue(command.media_is_card([DOCUMENT, VIDEO]))

    def test_short_lines_that_ask_for_a_name(self):
        for text in ("New name?", "Filename:", "Name:", "Your new file name:", "नया name?"):
            step = RenameFlow(NAME, "video").observe(5, text, [])
            self.assertIsNotNone(step, text)
            self.assertEqual(step.action, "send_name", text)

    def test_other_short_lines_that_mention_a_name_are_not_prompts(self):
        for text in ("Name: abc.mkv", "File ready:", "The name is saved", "Rename failed:", "Processing name:",
                     "Join @Channel to set a name:", "Choose a name for your file.",
                     "This is a much longer line that mentions the file name somewhere in the middle of it:"):
            self.assertIsNone(RenameFlow(NAME, "video").observe(5, text, []), text)

    def test_progress_text_tells_where_it_stands(self):
        text = self.flow.progress_text()
        self.assertIn("no step yet", text)
        self.assertIn("Rename", text)
        self.flow.observe(101, FILE_READY, [RENAME])
        self.assertIn("new-name prompt", self.flow.progress_text())
        self.flow.observe(102, PROMPT, [])
        self.assertIn("Document / Video", self.flow.progress_text())
        self.flow.observe(103, FORMAT, [DOCUMENT, VIDEO])
        self.assertIn("renamed file", self.flow.progress_text())

    def test_odd_input_never_raises(self):
        for text in (None, "", "   ", "😀😀", "\x00", "a" * 5000):
            for buttons in ([], [Btn("", None)], [Btn(None, "x")], [Btn("Rename", None)]):
                RenameFlow(NAME, "video").observe(1, text, buttons)
                RenameFlow(NAME, "banana").observe(None, text, buttons, force_reply=True)


if __name__ == "__main__":
    unittest.main()
