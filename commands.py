import asyncio
import html
import logging
import time
from pyrogram import filters
from pyrogram.enums import ParseMode
from pyrogram.errors import UserAlreadyParticipant, FloodWait
from pyrogram.types import InlineKeyboardMarkup, BotCommand
from config import Config
from database import db
from parser import parser
from worker import worker
from pro_commands import PENDING, open_panel, register_pro_handlers
from rename_flow import parse_output_mode
from buttons import (
    make_button, next_color, normalize_url, build_main_post_markup,
    style_mode_label, COLOR_ALIASES, COLOR_EMOJI
)


_bg_tasks = set()  # strong references so fire-and-forget tasks are not garbage-collected


def _spawn(coro):
    task = asyncio.get_running_loop().create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return task


def _esc(val) -> str:
    """Safely escapes dynamic strings for Telegram HTML parse mode."""
    return html.escape(str(val if val is not None else ""))


JOIN_FLOOD_MAX = 30     # seconds a command is willing to wait for Telegram's "too many joins" limit (longer = report it)


class JoinRateLimited(Exception):
    """Telegram does not let the userbot join more channels for `seconds` seconds."""

    def __init__(self, seconds: int = 0):
        super().__init__(f"joining is rate-limited for {int(seconds or 0)}s")
        self.seconds = int(seconds or 0)


async def join_chat_limited(user_app, target):
    """
    user_app.join_chat(target) with a BOUNDED FloodWait: a limit of up to JOIN_FLOOD_MAX seconds is waited out once,
    a longer one raises JoinRateLimited at once. (The old code slept for the whole limit - sometimes hours - and then
    called itself again, so the command, and one of the bot's workers, hung for that long.)
    """
    try:
        return await user_app.join_chat(target)
    except FloodWait as e:
        wait = int(getattr(e, "value", 0) or 0)
        if not 0 < wait <= JOIN_FLOOD_MAX:
            raise JoinRateLimited(wait) from e
    await asyncio.sleep(wait + 1)
    try:
        return await user_app.join_chat(target)
    except FloodWait as e:
        raise JoinRateLimited(int(getattr(e, "value", 0) or 0)) from e


def register_all_handlers(bot_app, user_app):
    """
    Registers all owner commands, Pro Blue-Box (<blockquote>) HTML UI callbacks,
    automatic Telegram Menu command synchronization, and the parallel source watcher.
    """
    async def _owner_or_sudo(_flt, _client, update) -> bool:
        """Owner always; sudo users (/addsudo) can use the panel and commands too."""
        user = getattr(update, "from_user", None)
        uid = getattr(user, "id", None)
        return bool(uid) and (uid == Config.OWNER_ID or uid in db.get_sudo_users())

    owner_filter = filters.create(_owner_or_sudo, "owner_or_sudo_filter")

    # =========================================================================
    # 0. AUTO-SYNC ALL COMMANDS TO TELEGRAM "MENU" BUTTON
    # =========================================================================
    def _iv_label(interval) -> str:
        iv = int(interval or 0)
        return "Auto (after all qualities)" if iv <= 0 else f"Every {iv} Videos"

    async def sync_telegram_menu_commands():
        """Automatically registers all old and new commands into the Telegram Menu button."""
        commands_list = [
            BotCommand("start", "⚡ Open Pro Control Panel & Live Status"),
            BotCommand("help", "📖 Open Interactive Commands & Help Guide"),
            BotCommand("status", "📊 View Live Parallel Engine & Queue Status"),
            BotCommand("add_anime", "🎬 Link Source & Target Channel (Auto-Join)"),
            BotCommand("anime_list", "📋 View Connected Anime Channels & Modes"),
            BotCommand("del_anime", "🗑 Remove Connected Anime Channel"),
            BotCommand("set_post_pic", "🖼 Set Main Channel Post Picture per Anime"),
            BotCommand("set_thumb", "🎴 Set Custom Rename Thumbnail per Anime"),
            BotCommand("set_anime_buttons", "🔗 Set Custom Button Links per Anime"),
            BotCommand("set_anime_info", "🎭 Set Audio, Genres & Part per Anime"),
            BotCommand("set_main_channel", "📢 Set Main Channel for Auto-Posting"),
            BotCommand("auto_post", "🚀 Enable or Disable Main Channel Auto-Post"),
            BotCommand("reset_main_post", "🔄 Force Fresh Main Channel Post (Reset 12h Edit)"),
            BotCommand("set_buttons", "🔘 Set Global News & Backup Button Links"),
            BotCommand("set_btn_names", "🏷 Customize Main Post 3 Button Labels"),
            BotCommand("set_post_caption", "✍️ Set Custom Main Channel Post Caption"),
            BotCommand("reset_post_caption", "♻️ Reset Main Post Caption to Default"),
            BotCommand("set_sticker", "✨ Set Divider Sticker (global or per anime)"),
            BotCommand("sticker_count", "🔢 Sticker Interval (auto / number / per anime)"),
            BotCommand("del_sticker", "❌ Remove Divider Sticker (global or per anime)"),
            BotCommand("batch", "📦 Queue Old Episodes from Source Channel"),
            BotCommand("add_leech", "⚡ Add Public Leech Group with Fallback"),
            BotCommand("leech_list", "📑 View Saved Public Leech Groups"),
            BotCommand("del_leech", "🗑 Remove Saved Public Leech Group"),
            BotCommand("add_rename", "🤖 Add Auto-Rename Bot to Parallel Pool"),
            BotCommand("rename_list", "🤖 View Saved Auto-Rename Bots"),
            BotCommand("del_rename", "🗑 Remove Saved Auto-Rename Bot"),
            BotCommand("rename_mode", "🎬 Rename Bot Output: Document or Video button"),
            BotCommand("quality", "🎞 Set Allowed Video Qualities (480p/720p/1080p)"),
            BotCommand("dup_check", "🛡 Toggle Duplicate Episode Blocker ON/OFF"),
            BotCommand("clear_dups", "🧹 Clear Completed Episode History"),
            BotCommand("set_tag", "🏷 Set Custom Branding Tag (@Username)"),
            BotCommand("caption_mode", "📝 Switch Video Caption Mode (clean/empty/custom)"),
            BotCommand("settings", "⚙️ Open Pro Settings Panel (toggles & colors)"),
            BotCommand("set_btn_colors", "🎨 Set Main Post Button Colors (red/green/blue)"),
            BotCommand("set_video_caption", "💬 Set Custom Video Caption Template"),
            BotCommand("reset_video_caption", "♻️ Reset Video Caption to Default"),
            BotCommand("set_edit_window", "⏱ Set Main Post Auto-Edit Window (hours)"),
            BotCommand("preview_post", "👁 Preview Main Channel Post & Colored Buttons"),
            BotCommand("clear_queue", "🚮 Clear All Pending Episodes in Queue"),
            BotCommand("test_parse", "🧪 Test 4-Layer Filename Parser"),
            BotCommand("pro", "🚀 Pro Center (pause, quiet hours, report, backup)"),
            BotCommand("links", "🔗 Set Watch / News / Backup Button Links (easy)"),
            BotCommand("manage", "🎬 Anime Manager (per-anime quality, caption, sticker)"),
            BotCommand("failed", "❌ Failed Episodes List + Retry"),
            BotCommand("retry", "🔁 Retry All Failed Episodes"),
            BotCommand("pause", "⏸ Pause Queue"),
            BotCommand("resume", "▶️ Resume Queue"),
            BotCommand("qlist", "📋 Show Pending Queue"),
            BotCommand("qremove", "🗑 Remove One Pending Episode"),
            BotCommand("quiet", "🌙 Quiet Hours (no uploads at night)"),
            BotCommand("ignore_words", "🚫 Skip Files Containing Words"),
            BotCommand("min_size", "📏 Skip Files Smaller Than N MB"),
            BotCommand("set_filename", "📝 Custom File Name Format"),
            BotCommand("reset_filename", "♻️ Reset File Name Format"),
            BotCommand("set_offset", "🔢 Episode Number Offset per Anime"),
            BotCommand("set_log_channel", "📋 Set Log Channel"),
            BotCommand("log_mode", "📡 Log Mode (owner / channel / both)"),
            BotCommand("daily_report", "📊 Daily Report ON/OFF"),
            BotCommand("auto_backup", "💾 Daily Auto-Backup ON/OFF"),
            BotCommand("backup", "💾 Send Database Backup Now"),
            BotCommand("restore", "♻️ Restore Backup (reply to backup file)"),
            BotCommand("addsudo", "👥 Add Co-Admin"),
            BotCommand("delsudo", "👥 Remove Co-Admin"),
            BotCommand("sudo_list", "👥 Co-Admin List"),
            BotCommand("cancel", "❌ Cancel Pending Input"),
            BotCommand("panel", "🎛 Open the Picture Control Center"),
            BotCommand("sticker", "✨ Sticker Center (rules, decisions, test)"),
            BotCommand("dbstatus", "🗄 Database & MongoDB Clusters"),
            BotCommand("add_mongo", "🍃 Add One More MongoDB Cluster"),
            BotCommand("diag", "🩺 Health Report (database, sticker, queue)"),
            BotCommand("sticker_test", "🧪 Send the Saved Sticker as a Test")
        ]
        try:
            await bot_app.set_bot_commands(commands_list)
            print(f"[Menu Synced] Successfully updated all {len(commands_list)} commands in Telegram Menu button!")
        except Exception as e:
            print(f"[Menu Sync Info] {e}")

    async def _delayed_menu_sync():
        await asyncio.sleep(5)
        await sync_telegram_menu_commands()

    try:
        _spawn(_delayed_menu_sync())
    except RuntimeError:
        pass  # no running loop (should not happen: called from async main())

    # =========================================================================
    # SMART HELPER: USERBOT AUTO-JOIN & CHAT ID EXTRACTOR
    # =========================================================================
    async def auto_join_and_get_id(chat_input: str):
        clean_input = chat_input.strip()

        if "t.me/" in clean_input and "+" not in clean_input and "joinchat" not in clean_input:
            slug = clean_input.split("t.me/")[-1].split("/")[0].split("?")[0]
            if slug and slug.lower() != "c":
                clean_input = f"@{slug}"

        target = clean_input
        if clean_input.lstrip("-").isdigit():
            target = int(clean_input)

        try:
            chat = await join_chat_limited(user_app, target)
            return chat.id, getattr(chat, "title", str(chat.id)), "Auto-Joined Successfully ✅"
        except UserAlreadyParticipant:
            chat = await user_app.get_chat(target)
            return chat.id, getattr(chat, "title", str(chat.id)), "Already Joined ✅"
        except JoinRateLimited as limited:
            # Telegram will not let the userbot join for a while - it may be a member already, so look before giving up
            try:
                chat = await user_app.get_chat(target)
            except Exception as inner_e:
                raise Exception(
                    f"Telegram does not allow the userbot to join channels for <code>{limited.seconds}</code> s right now "
                    f"(<code>{_esc(inner_e)}</code>).\nThe bot keeps working - try again after that, "
                    "or add the userbot to the channel by hand."
                ) from limited
            return chat.id, getattr(chat, "title", str(chat.id)), "Access Verified ✅ (joining is rate-limited)"
        except Exception:
            try:
                chat = await user_app.get_chat(target)
                try:
                    await user_app.join_chat(chat.id)
                    status = "Auto-Joined Successfully ✅"
                except UserAlreadyParticipant:
                    status = "Already Joined ✅"
                except Exception:
                    status = "Public Access Verified ✅"
                return chat.id, getattr(chat, "title", str(chat.id)), status
            except Exception as inner_e:
                raise Exception(
                    f"Could not access or join chat (<code>{_esc(inner_e)}</code>).\n"
                    "Tip: Use the channel <code>@username</code> or <code>https://t.me/...</code> invite link."
                ) from inner_e

    async def resolve_target_channel_id(target_input: str) -> int:
        clean = target_input.strip()
        if "t.me/" in clean and "+" not in clean and "joinchat" not in clean:
            slug = clean.split("t.me/")[-1].split("/")[0].split("?")[0]
            if slug and slug.lower() != "c":
                clean = f"@{slug}"

        if clean.lstrip("-").isdigit():
            return int(clean)

        chat = await bot_app.get_chat(clean)
        return chat.id

    # =========================================================================
    # PRO BLUE-BOX (<blockquote>) UI BUILDERS
    # =========================================================================
    def build_dashboard_text() -> str:
        animes_count = len(db.get_all_animes())
        leech_count = len(db.get_leech_list())
        rename_count = len(db.get_rename_list())
        q_size = worker.queue.qsize()
        qualities = ", ".join(db.get_qualities())
        dup_state = "ENABLED 🟢" if db.get_dup_check() else "DISABLED 🔴"
        engine_state = "🟢 ACTIVE (PARALLEL MODE)" if worker.is_processing else "💤 IDLE (STANDING BY)"

        main_ch = db.get_main_channel() or "Not Set"
        auto_post_state = "ENABLED 🟢" if (main_ch != "Not Set" and db.get_auto_post()) else "DISABLED 🔴"
        sticker_cfg = db.get_sticker()
        sticker_state = (
            f"Active ({_iv_label(sticker_cfg['interval'])}) ✅"
            if (sticker_cfg.get("msg_id") or sticker_cfg.get("file_id"))
            else "Not Set ❌"
        )
        db_parts = len(getattr(db, "part_msg_ids", [])) or 1
        colors_str = " ".join(COLOR_EMOJI[c] for c in db.get_post_btn_colors())

        return (
            "<blockquote>⚡ <b>𝐅𝐋𝐘𝐓𝐎𝐍 𝐏𝐑𝐎 𝐀𝐔𝐓𝐎𝐌𝐀𝐓𝐈𝐎𝐍 𝐒𝐔𝐈𝐓𝐄</b> ⚡</blockquote>\n"
            "<blockquote>"
            f"🖥 <b>Engine State:</b> <code>{_esc(engine_state)}</code>\n"
            f"🔄 <b>Active Task:</b> <code>{_esc(worker.current_task_info)}</code>\n"
            f"📥 <b>Pending Queue:</b> <code>{q_size} Episode(s)</code>"
            "</blockquote>\n"
            "<blockquote>"
            "📊 <b>𝐒𝐘𝐒𝐓𝐄𝐌 𝐂𝐎𝐍𝐅𝐈𝐆𝐔𝐑𝐀𝐓𝐈𝐎𝐍 𝐎𝐕𝐄𝐑𝐕𝐈𝐄𝐖</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"╭ 🎬 <b>Anime Channels:</b> <code>{animes_count} Connected (Parallel)</code>\n"
            f"├ 📢 <b>Main Auto-Post:</b> <code>{_esc(auto_post_state)}</code> (<code>{_esc(main_ch)}</code>)\n"
            f"├ ✨ <b>Sticker Divider:</b> <code>{_esc(sticker_state)}</code>\n"
            f"├ ⚡ <b>Leech Groups:</b> <code>{leech_count} Group(s)</code>\n"
            f"├ 🤖 <b>Rename Bots:</b> <code>{rename_count} Bot(s)</code>\n"
            f"├ 🎬 <b>Rename Output:</b> <code>{_esc(db.get_rename_output())}</code>\n"
            f"├ 🎞 <b>Quality Filter:</b> <code>{_esc(qualities)}</code>\n"
            f"├ 🛡 <b>Duplicate Blocker:</b> <code>{dup_state}</code>\n"
            f"├ 🏷 <b>Branding Tag:</b> <code>{_esc(db.get_tag())}</code>\n"
            f"├ 📝 <b>Caption Mode:</b> <code>{_esc(db.get_caption_mode())}</code>\n"
            f"├ 🎨 <b>Post Button Colors:</b> <code>{colors_str}</code>\n"
            f"├ 🖌 <b>Color Engine:</b> <code>{_esc(style_mode_label())}</code>\n"
            f"╰ 💾 <b>Cloud DB Storage:</b> <code>{db_parts} JSON File(s)</code>"
            "</blockquote>\n"
            "<blockquote>👇 <b>Select a module button below to manage your bot:</b></blockquote>"
        )

    def build_anime_list_html() -> str:
        animes = db.get_all_animes()
        if not animes:
            return (
                "<blockquote>📭 <b>𝐍𝐎 𝐀𝐍𝐈𝐌𝐄 𝐂𝐇𝐀𝐍𝐍𝐄𝐋𝐒 𝐂𝐎𝐍𝐍𝐄𝐂𝐓𝐄𝐃</b></blockquote>\n"
                "<blockquote>Use <code>/add_anime</code> to link your first source & target channel!</blockquote>"
            )

        blocks = ["<blockquote>🎬 <b>𝐂𝐎𝐍𝐍𝐄𝐂𝐓𝐄𝐃 𝐀𝐍𝐈𝐌𝐄 𝐂𝐇𝐀𝐍𝐍𝐄𝐋𝐒 ({})</b></blockquote>".format(len(animes))]
        for idx, (_, info) in enumerate(animes.items(), start=1):
            has_thumb = "Custom Set ✅" if info.get("thumb_msg_id") else "Default"
            has_pic = "Set ✅" if (info.get("post_pic_file_id") or info.get("post_pic_msg_id")) else "Default"
            mode_str = info.get("mode", "rename_only")
            watch_btn = info.get("watch_url", "AUTO")
            audio_str = info.get("audio", "Hindi [Dual Audio]")

            card = (
                "<blockquote>"
                f"🎬 <b>{idx}. {_esc(info['title'])}</b> (<code>{_esc(info['season'])}</code>)\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"╭ ⚙️ <b>Mode:</b> <code>{_esc(mode_str)}</code>\n"
                f"├ 📥 <b>Source ID:</b> <code>{info['source_id']}</code>\n"
                f"├ 📤 <b>Target ID:</b> <code>{info['target_id']}</code>\n"
                f"├ 🖼 <b>Thumbnail:</b> <code>{has_thumb}</code>\n"
                f"├ 🌟 <b>Post Pic:</b> <code>{has_pic}</code>\n"
                f"├ 🔊 <b>Audio:</b> <code>{_esc(audio_str)}</code>\n"
                f"╰ 🔗 <b>Watch Button:</b> <code>{_esc(watch_btn)}</code>"
                "</blockquote>"
            )
            blocks.append(card)

        return "\n".join(blocks)

    def get_dashboard_buttons() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([
            [
                make_button("📊 Live Status", "blue", callback_data="ui_status"),
                make_button("🎬 Anime Channels", "green", callback_data="ui_animes")
            ],
            [
                make_button("📢 Main Post & Sticker", "red", callback_data="ui_mainpost"),
                make_button("⚡ Leech & Rename", "blue", callback_data="ui_leech")
            ],
            [
                make_button("⚙️ Pro Settings & Colors", "green", callback_data="ui_settings"),
                make_button("👁 Preview Post", "red", callback_data="ui_preview")
            ],
            [
                make_button("🚀 Pro Center", "red", callback_data="pc_home"),
                make_button("🔗 Button Links", "green", callback_data="lk_home")
            ],
            [
                make_button("🎬 Anime Manager", "blue", callback_data="am_list"),
                make_button(f"❌ Failed ({len(db.get_failed())})", "red", callback_data="fl_home")
            ],
            [
                make_button("📖 Interactive Commands & Help Guide", "blue", callback_data="ui_help_main")
            ],
            [
                make_button("🧹 Clear Queue", "red", callback_data="ui_clear_q"),
                make_button("🔄 Refresh Panel", "green", callback_data="ui_home")
            ]
        ])

    def get_help_buttons() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([
            [
                make_button("🎬 1. Anime & Pics", "green", callback_data="help_anime"),
                make_button("📢 2. Main Post & Sticker", "red", callback_data="help_mainpost")
            ],
            [
                make_button("🖼 3. Thumb & Batch", "blue", callback_data="help_thumb"),
                make_button("⚡ 4. Leech & Rename", "green", callback_data="help_leech")
            ],
            [
                make_button("🎞 5. Filters & Tags", "red", callback_data="help_filter"),
                make_button("⚙️ 6. Settings & Colors", "blue", callback_data="help_settings")
            ],
            [
                make_button("🔙 Main Dashboard", "green", callback_data="ui_home")
            ]
        ])

    def build_help_home_text() -> str:
        return (
            "<blockquote>🛠 <b>𝐏𝐑𝐎 𝐂𝐎𝐌𝐌𝐀𝐍𝐃𝐒 & 𝐇𝐄𝐋𝐏 𝐂𝐄𝐍𝐓𝐄𝐑</b> 🛠</blockquote>\n"
            "<blockquote>"
            "╭ 🎬 <b>1. Anime & Pics:</b> Link channels, set mode, post pics & buttons\n"
            "├ 📢 <b>2. Main Post & Sticker:</b> 12h auto-edit post & per-episode sticker\n"
            "├ 🖼 <b>3. Thumb & Batch:</b> Per-anime rename poster & old episode batch\n"
            "├ ⚡ <b>4. Leech & Rename:</b> Public leech groups & parallel rename bots\n"
            "├ 🎞 <b>5. Filters & Tags:</b> Quality filter, duplicate blocker & tags\n"
            "╰ ⚙️ <b>6. Settings & Colors:</b> Button colors, captions, toggles & preview"
            "</blockquote>\n"
            "<blockquote>👇 <b>Tap any module below to view exact commands & examples:</b></blockquote>"
        )

    # =========================================================================
    # 1. START & HELP COMMANDS
    # =========================================================================
    @bot_app.on_message(filters.command("start") & owner_filter)
    async def start_cmd(client, message):
        _spawn(sync_telegram_menu_commands())
        if await open_panel(client, message, "p:home") is not None:   # picture Control Center
            return
        await message.reply_text(
            build_dashboard_text(),
            reply_markup=get_dashboard_buttons(),
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("help") & owner_filter)
    async def help_cmd(client, message):
        if await open_panel(client, message, "p:help:0") is not None:
            return
        await message.reply_text(
            build_help_home_text(),
            reply_markup=get_help_buttons(),
            parse_mode=ParseMode.HTML
        )

    # =========================================================================
    # 2. MULTI-CHANNEL ANIME MAPPING & PER-ANIME BUTTONS/PICTURE COMMANDS
    # =========================================================================
    @bot_app.on_message(filters.command("add_anime") & owner_filter)
    async def add_anime_cmd(client, message):
        parts = message.text.split(maxsplit=5)
        if len(parts) < 6:
            return await message.reply_text(
                "<blockquote>⚠️ <b>𝐈𝐍𝐕𝐀𝐋𝐈𝐃 𝐂𝐎𝐌𝐌𝐀𝐍𝐃 𝐅𝐎𝐑𝐌𝐀𝐓</b></blockquote>\n"
                "<blockquote>"
                "<b>Usage:</b>\n"
                "<code>/add_anime [source] [target] [season] [mode] [Anime Title]</code>\n\n"
                "📌 <b>Example:</b>\n"
                "<code>/add_anime @SourceChan -100987654321 S01 rename_only Solo Leveling</code>"
                "</blockquote>\n"
                "<blockquote>"
                "⚙️ <b>Available Pipeline Modes:</b>\n"
                "• <code>rename_only</code> — Direct video rename & upload\n"
                "• <code>leech_rename</code> — Leech in group/DM first, then rename\n"
                "• <code>leech_only</code> — Leech in group/DM & upload directly"
                "</blockquote>",
                parse_mode=ParseMode.HTML
            )

        source_input = parts[1].strip()
        target_input = parts[2].strip()
        season = parts[3].upper().strip()
        mode = parts[4].lower().strip()
        title = parts[5].strip()

        if mode not in ["rename_only", "leech_only", "leech_rename"]:
            return await message.reply_text(
                "<blockquote>❌ <b>Invalid Mode!</b> Choose one of:\n"
                "<code>rename_only</code> | <code>leech_rename</code> | <code>leech_only</code></blockquote>",
                parse_mode=ParseMode.HTML
            )

        wait_msg = await message.reply_text(
            "<blockquote>⏳ <b>Connecting and auto-joining source channel via Userbot...</b></blockquote>",
            parse_mode=ParseMode.HTML
        )

        try:
            source_id, source_title, join_status = await auto_join_and_get_id(source_input)
        except Exception as e:
            return await wait_msg.edit_text(
                f"<blockquote>❌ <b>Source Channel Error:</b>\n{e}</blockquote>",
                parse_mode=ParseMode.HTML
            )

        try:
            target_id = await resolve_target_channel_id(target_input)
        except Exception as e:
            return await wait_msg.edit_text(
                f"<blockquote>❌ <b>Target Channel Error:</b> <code>{_esc(e)}</code>\n"
                "Ensure Controller Bot is an Admin in the Target Channel!</blockquote>",
                parse_mode=ParseMode.HTML
            )

        await db.add_anime(source_id, target_id, season, mode, title)
        await wait_msg.edit_text(
            "<blockquote>✅ <b>𝐀𝐍𝐈𝐌𝐄 𝐂𝐇𝐀𝐍𝐍𝐄𝐋 𝐋𝐈𝐍𝐊𝐄𝐃 𝐒𝐔𝐂𝐂𝐄𝐒𝐒𝐅𝐔𝐋𝐋𝐘</b></blockquote>\n"
            "<blockquote>"
            f"╭ 🎬 <b>Anime Title:</b> <code>{_esc(title)}</code>\n"
            f"├ ⚙️ <b>Pipeline Mode:</b> <code>{_esc(mode)}</code>\n"
            f"├ 🔢 <b>Default Season:</b> <code>{_esc(season)}</code>\n"
            f"├ 🤖 <b>Userbot Status:</b> <code>{_esc(join_status)}</code>\n"
            f"├ 📥 <b>Source Chat:</b> <code>{_esc(source_title)}</code> (<code>{source_id}</code>)\n"
            f"╰ 📤 <b>Target Chat ID:</b> <code>{target_id}</code>"
            "</blockquote>\n"
            "<blockquote>"
            "💡 <b>Next Step:</b> Send a picture and reply with:\n"
            f"<code>/set_post_pic {_esc(title)}</code>"
            "</blockquote>",
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("del_anime") & owner_filter)
    async def del_anime_cmd(client, message):
        tokens = message.text.split()[1:]
        keep_channel = bool(tokens) and tokens[-1].lower() == "keep"
        if keep_channel:
            tokens = tokens[:-1]
        if not tokens:
            return await message.reply_text(
                "<blockquote>⚠️ <b>Usage:</b> <code>/del_anime [source_channel_id or anime name]</code>\n"
                "The 2nd ID (userbot) also <b>leaves</b> the source channel.\n"
                "To remove but stay in the channel: <code>/del_anime [id] keep</code></blockquote>",
                parse_mode=ParseMode.HTML
            )

        query_text = " ".join(tokens)
        if query_text.lstrip("-").isdigit():
            source_id = int(query_text)
        else:
            found_key, _found = db.find_anime_by_query(query_text)
            if not found_key:
                return await message.reply_text(
                    f"<blockquote>⚠️ <b>Not Found:</b> <code>{_esc(query_text)}</code> is not in your list.</blockquote>",
                    parse_mode=ParseMode.HTML
                )
            source_id = int(found_key)

        removed = await db.del_anime(source_id)
        if removed:
            dropped = worker.drop_anime_pending(source_id)
            leave_line = "🚪 <b>2nd ID:</b> stayed in the channel (keep)"
            if not keep_channel:
                try:
                    await user_app.leave_chat(source_id)
                    leave_line = "🚪 <b>2nd ID:</b> left the source channel ✅"
                except Exception as leave_err:
                    leave_line = f"🚪 <b>2nd ID:</b> could not leave ⚠️ <code>{_esc(str(leave_err)[:120])}</code>"
            await message.reply_text(
                f"<blockquote>🗑 <b>Removed:</b> Source Channel <code>{source_id}</code> has been unlinked.\n"
                f"🧹 <b>Waiting episodes cleared:</b> <code>{dropped}</code>\n{leave_line}</blockquote>",
                parse_mode=ParseMode.HTML
            )
        else:
            await message.reply_text(
                f"<blockquote>⚠️ <b>Not Found:</b> Channel <code>{source_id}</code> is not in your list.</blockquote>",
                parse_mode=ParseMode.HTML
            )

    @bot_app.on_message(filters.command("anime_list") & owner_filter)
    async def anime_list_cmd(client, message):
        if await open_panel(client, message, "p:animes") is not None:
            return
        await message.reply_text(
            build_anime_list_html(),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True
        )

    @bot_app.on_message(filters.command("set_post_pic") & owner_filter)
    async def set_post_pic_cmd(client, message):
        if not message.reply_to_message or not message.reply_to_message.photo:
            return await message.reply_text(
                "<blockquote>🖼 <b>𝐒𝐄𝐓 𝐌𝐀𝐈𝐍 𝐂𝐇𝐀𝐍𝐍𝐄𝐋 𝐏𝐎𝐒𝐓 𝐏𝐈𝐂𝐓𝐔𝐑𝐄</b></blockquote>\n"
                "<blockquote>"
                "1. Send the anime picture to this bot.\n"
                "2. Reply to that photo with:\n"
                "<code>/set_post_pic [Anime Title or Source ID]</code>\n\n"
                "📌 <b>Example:</b> <code>/set_post_pic Solo Leveling</code>"
                "</blockquote>",
                parse_mode=ParseMode.HTML
            )

        parts = message.text.split(maxsplit=1)
        if len(parts) < 2:
            return await message.reply_text(
                "<blockquote>⚠️ <b>Please specify the Anime Title!</b>\n"
                "Example: <code>/set_post_pic Solo Leveling</code></blockquote>",
                parse_mode=ParseMode.HTML
            )

        query = parts[1].strip()
        source_key, anime_info = db.find_anime_by_query(query)

        if not anime_info:
            return await message.reply_text(
                f"<blockquote>❌ <b>Anime Not Found:</b> Could not find <code>{_esc(query)}</code>.\n"
                "Check <code>/anime_list</code> for exact titles.</blockquote>",
                parse_mode=ParseMode.HTML
            )

        if not Config.DB_CHANNEL_ID:
            return await message.reply_text(
                "<blockquote>❌ <b>Error:</b> <code>DB_CHANNEL_ID</code> is not configured!</blockquote>",
                parse_mode=ParseMode.HTML
            )

        try:
            saved_photo = await client.copy_message(
                chat_id=Config.DB_CHANNEL_ID,
                from_chat_id=message.chat.id,
                message_id=message.reply_to_message.id
            )
            pic_msg_id = saved_photo.id
            pic_file_id = message.reply_to_message.photo.file_id
        except Exception as e:
            return await message.reply_text(
                f"<blockquote>❌ <b>Failed to save picture in DB Channel:</b> <code>{_esc(e)}</code></blockquote>",
                parse_mode=ParseMode.HTML
            )

        await db.set_anime_post_pic(int(source_key), pic_msg_id=pic_msg_id, pic_file_id=pic_file_id)

        await message.reply_text(
            "<blockquote>✅ <b>𝐌𝐀𝐈𝐍 𝐂𝐇𝐀𝐍𝐍𝐄𝐋 𝐏𝐎𝐒𝐓 𝐏𝐈𝐂𝐓𝐔𝐑𝐄 𝐒𝐀𝐕𝐄𝐃</b></blockquote>\n"
            "<blockquote>"
            f"╭ 🎬 <b>Anime Title:</b> <code>{_esc(anime_info['title'])}</code>\n"
            f"├ ⚙️ <b>Mode:</b> <code>{_esc(anime_info.get('mode', 'rename_only'))}</code>\n"
            f"├ 📥 <b>Source ID:</b> <code>{source_key}</code>\n"
            f"╰ 🌟 <b>Cloud Picture ID:</b> <code>#msg_{pic_msg_id}</code>"
            "</blockquote>\n"
            "<blockquote>All Main Channel auto-posts for this anime will now display this picture on top!</blockquote>",
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("set_anime_buttons") & owner_filter)
    async def set_anime_buttons_cmd(client, message):
        raw_args = message.text.split(maxsplit=1)
        if len(raw_args) < 2:
            return await message.reply_text(
                "<blockquote>🔗 <b>𝐏𝐄𝐑-𝐀𝐍𝐈𝐌𝐄 𝐁𝐔𝐓𝐓𝐎𝐍 𝐋𝐈𝐍𝐊 𝐒𝐄𝐓𝐔𝐏</b></blockquote>\n"
                "<blockquote>"
                "<b>Format 1 (Watch Button Only):</b>\n"
                "<code>/set_anime_buttons Solo Leveling | https://t.me/+InviteLink</code>\n\n"
                "<b>Format 2 (All 3 Buttons for this Anime):</b>\n"
                "<code>/set_anime_buttons Solo Leveling | https://t.me/Watch | https://t.me/News | https://t.me/Backup</code>\n\n"
                "💡 Use <code>AUTO</code> to link directly to the uploaded episode!"
                "</blockquote>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True
            )

        body = raw_args[1].strip()
        watch_url = None
        news_url = None
        backup_url = None

        if "|" in body:
            segments = [s.strip() for s in body.split("|")]
            if len(segments) < 2 or not segments[0] or not segments[1]:
                return await message.reply_text(
                    "<blockquote>⚠️ <b>Invalid Format!</b> Separate Anime Name and Link with <code>|</code>.</blockquote>",
                    parse_mode=ParseMode.HTML
                )
            query = segments[0]
            watch_url = segments[1]
            if len(segments) > 2 and segments[2]:
                news_url = segments[2]
            if len(segments) > 3 and segments[3]:
                backup_url = segments[3]
        else:
            tokens = body.rsplit(maxsplit=1)
            if len(tokens) < 2:
                return await message.reply_text(
                    "<blockquote>⚠️ <b>Usage:</b> <code>/set_anime_buttons Solo Leveling | https://t.me/Link</code></blockquote>",
                    parse_mode=ParseMode.HTML
                )
            query, watch_url = tokens[0].strip(), tokens[1].strip()

        source_key, anime_info = db.find_anime_by_query(query)
        if not anime_info:
            return await message.reply_text(
                f"<blockquote>❌ <b>Anime Not Found:</b> <code>{_esc(query)}</code></blockquote>",
                parse_mode=ParseMode.HTML
            )

        await db.set_anime_buttons(int(source_key), watch_url=watch_url, news_url=news_url, backup_url=backup_url)
        updated_info = db.get_anime(int(source_key))

        await message.reply_text(
            "<blockquote>✅ <b>𝐏𝐄𝐑-𝐀𝐍𝐈𝐌𝐄 𝐁𝐔𝐓𝐓𝐎𝐍𝐒 𝐔𝐏𝐃𝐀𝐓𝐄𝐃</b></blockquote>\n"
            "<blockquote>"
            f"╭ 🎬 <b>Anime:</b> <code>{_esc(updated_info['title'])}</code>\n"
            f"├ 📥 <b>Watch & Download:</b> <code>{_esc(updated_info.get('watch_url', 'AUTO'))}</code>\n"
            f"├ 📰 <b>Anime News Link:</b> <code>{_esc(updated_info.get('news_url') or 'Global Default')}</code>\n"
            f"╰ 🛡 <b>All Backup Link:</b> <code>{_esc(updated_info.get('backup_url') or 'Global Default')}</code>"
            "</blockquote>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True
        )

    @bot_app.on_message(filters.command("set_anime_info") & owner_filter)
    async def set_anime_info_cmd(client, message):
        raw_args = message.text.split(maxsplit=1)
        if len(raw_args) < 2 or "|" not in raw_args[1]:
            return await message.reply_text(
                "<blockquote>🎭 <b>𝐏𝐄𝐑-𝐀𝐍𝐈𝐌𝐄 𝐀𝐔𝐃𝐈𝐎 & 𝐆𝐄𝐍𝐑𝐄𝐒 𝐒𝐄𝐓𝐔𝐏</b></blockquote>\n"
                "<blockquote>"
                "<b>Usage:</b>\n"
                "<code>/set_anime_info [Anime Name] | [Audio] | [Genres] | [Optional Part]</code>\n\n"
                "📌 <b>Example:</b>\n"
                "<code>/set_anime_info JoJo | Hindi [Dual Audio] | Action, Supernatural | Part 5</code>"
                "</blockquote>",
                parse_mode=ParseMode.HTML
            )

        segments = [s.strip() for s in raw_args[1].split("|")]
        query = segments[0]
        audio = segments[1] if len(segments) > 1 and segments[1] else None
        genres = segments[2] if len(segments) > 2 and segments[2] else None
        part_label = segments[3] if len(segments) > 3 else None

        source_key, anime_info = db.find_anime_by_query(query)
        if not anime_info:
            return await message.reply_text(
                f"<blockquote>❌ <b>Anime Not Found:</b> <code>{_esc(query)}</code></blockquote>",
                parse_mode=ParseMode.HTML
            )

        await db.set_anime_metadata(int(source_key), audio=audio, genres=genres, part_label=part_label)
        updated = db.get_anime(int(source_key))
        await message.reply_text(
            "<blockquote>✅ <b>𝐀𝐍𝐈𝐌𝐄 𝐏𝐎𝐒𝐓 𝐃𝐄𝐓𝐀𝐈𝐋𝐒 𝐔𝐏𝐃𝐀𝐓𝐄𝐃</b></blockquote>\n"
            "<blockquote>"
            f"╭ 🎬 <b>Anime:</b> <code>{_esc(updated['title'])}</code>\n"
            f"├ 🔊 <b>Audio:</b> <code>{_esc(updated.get('audio'))}</code>\n"
            f"├ 🎭 <b>Genres:</b> <code>{_esc(updated.get('genres'))}</code>\n"
            f"╰ 🏷 <b>Part Label:</b> <code>{_esc(updated.get('part_label') or 'None')}</code>"
            "</blockquote>",
            parse_mode=ParseMode.HTML
        )

    # =========================================================================
    # 3. MAIN CHANNEL AUTO-POST, 12H EDIT WINDOW & STICKER COMMANDS
    # =========================================================================
    @bot_app.on_message(filters.command("set_main_channel") & owner_filter)
    async def set_main_channel_cmd(client, message):
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2:
            current = db.get_main_channel() or "Not Set"
            return await message.reply_text(
                "<blockquote>📢 <b>𝐌𝐀𝐈𝐍 𝐂𝐇𝐀𝐍𝐍𝐄𝐋 𝐀𝐔𝐓𝐎-𝐏𝐎𝐒𝐓 𝐒𝐄𝐓𝐔𝐏</b></blockquote>\n"
                "<blockquote>"
                f"╭ 📢 <b>Current Main Channel:</b> <code>{_esc(current)}</code>\n"
                "╰ 📌 <b>Usage:</b> <code>/set_main_channel @FlyTon_Anime</code>"
                "</blockquote>",
                parse_mode=ParseMode.HTML
            )

        try:
            main_id = await resolve_target_channel_id(parts[1].strip())
        except Exception as e:
            return await message.reply_text(
                f"<blockquote>❌ <b>Could not access Main Channel:</b> <code>{_esc(e)}</code>\n"
                "Make sure Controller Bot is an Admin in your Main Channel!</blockquote>",
                parse_mode=ParseMode.HTML
            )

        await db.set_main_channel(main_id)
        await db.set_auto_post(True)
        await message.reply_text(
            "<blockquote>✅ <b>𝐌𝐀𝐈𝐍 𝐂𝐇𝐀𝐍𝐍𝐄𝐋 𝐂𝐎𝐍𝐅𝐈𝐆𝐔𝐑𝐄𝐃</b></blockquote>\n"
            "<blockquote>"
            f"╭ 📢 <b>Main Channel ID:</b> <code>{main_id}</code>\n"
            "├ 🚀 <b>Auto-Post Status:</b> <code>ENABLED 🟢</code>\n"
            "╰ ⏱ <b>Smart Auto-Edit Window:</b> <code>12 Hours (Single Post per Anime)</code>"
            "</blockquote>",
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("auto_post") & owner_filter)
    async def auto_post_cmd(client, message):
        parts = message.text.split()
        if len(parts) < 2 or parts[1].lower() not in ["on", "off"]:
            state = "ENABLED 🟢" if db.get_auto_post() else "DISABLED 🔴"
            return await message.reply_text(
                f"<blockquote>📢 <b>Main Channel Auto-Post:</b> <code>{state}</code>\n"
                "<b>Usage:</b> <code>/auto_post on</code> or <code>/auto_post off</code></blockquote>",
                parse_mode=ParseMode.HTML
            )
        enable = (parts[1].lower() == "on")
        await db.set_auto_post(enable)
        await message.reply_text(
            f"<blockquote>✅ <b>Main Channel Auto-Post:</b> <code>{'ENABLED 🟢' if enable else 'DISABLED 🔴'}</code></blockquote>",
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("reset_main_post") & owner_filter)
    async def reset_main_post_cmd(client, message):
        parts = message.text.split(maxsplit=1)
        if len(parts) > 1:
            query = parts[1].strip()
            _, anime_info = db.find_anime_by_query(query)
            if anime_info:
                await db.clear_active_anime_main_post(int(anime_info["source_id"]))
                return await message.reply_text(
                    f"<blockquote>✅ <b>Reset Active Post:</b> Next upload for <code>{_esc(anime_info['title'])}</code> "
                    "will create a brand new post in Main Channel!</blockquote>",
                    parse_mode=ParseMode.HTML
                )
            return await message.reply_text(
                f"<blockquote>❌ Anime <code>{_esc(query)}</code> not found.</blockquote>",
                parse_mode=ParseMode.HTML
            )

        await db.clear_active_anime_main_post()
        await message.reply_text(
            "<blockquote>✅ <b>All active 12-hour post trackers cleared!</b>\n"
            "The next uploaded episode for each anime will create a fresh post in the Main Channel.</blockquote>",
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("set_buttons") & owner_filter)
    async def set_buttons_cmd(client, message):
        parts = message.text.split()
        if len(parts) < 3:
            g = db.get_global_buttons()
            return await message.reply_text(
                "<blockquote>🔘 <b>𝐆𝐋𝐎𝐁𝐀𝐋 𝟑-𝐁𝐔𝐓𝐓𝐎𝐍 𝐒𝐄𝐓𝐓𝐈𝐍𝐆𝐒</b></blockquote>\n"
                "<blockquote>"
                f"╭ 1️⃣ <b>Top Button:</b> <code>{_esc(g['watch_text'])}</code>\n"
                f"├ 2️⃣ <b>Left Button:</b> <code>{_esc(g['news_text'])}</code> -> <code>{_esc(g['news_url'])}</code>\n"
                f"╰ 3️⃣ <b>Right Button:</b> <code>{_esc(g['backup_text'])}</code> -> <code>{_esc(g['backup_url'])}</code>"
                "</blockquote>\n"
                "<blockquote>"
                "<b>Usage:</b>\n"
                "<code>/set_buttons [news_channel_link] [backup_channel_link]</code>"
                "</blockquote>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True
            )

        news_url = parts[1].strip()
        backup_url = parts[2].strip()
        await db.set_global_buttons(news_url=news_url, backup_url=backup_url)
        await message.reply_text(
            "<blockquote>✅ <b>𝐆𝐋𝐎𝐁𝐀𝐋 𝐁𝐔𝐓𝐓𝐎𝐍 𝐋𝐈𝐍𝐊𝐒 𝐒𝐀𝐕𝐄𝐃</b></blockquote>\n"
            "<blockquote>"
            f"╭ 📰 <b>Anime News Link:</b> <code>{_esc(news_url)}</code>\n"
            f"╰ 🛡 <b>All Backup Link:</b> <code>{_esc(backup_url)}</code>"
            "</blockquote>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True
        )

    @bot_app.on_message(filters.command("set_btn_names") & owner_filter)
    async def set_btn_names_cmd(client, message):
        raw = message.text.split(maxsplit=1)
        if len(raw) < 2 or "|" not in raw[1]:
            return await message.reply_text(
                "<blockquote>🏷 <b>𝐂𝐔𝐒𝐓𝐎𝐌𝐈𝐙𝐄 𝟑 𝐁𝐔𝐓𝐓𝐎𝐍 𝐋𝐀𝐁𝐄𝐋𝐒</b></blockquote>\n"
                "<blockquote>"
                "<b>Usage:</b>\n"
                "<code>/set_btn_names 📤 WATCH & DOWNLOAD 📤 | • ANIME NEWS • | • ALL BACKUP •</code>"
                "</blockquote>",
                parse_mode=ParseMode.HTML
            )
        segs = [s.strip() for s in raw[1].split("|")]
        watch_t = segs[0] if len(segs) > 0 and segs[0] else None
        news_t = segs[1] if len(segs) > 1 and segs[1] else None
        backup_t = segs[2] if len(segs) > 2 and segs[2] else None
        await db.set_global_buttons(watch_text=watch_t, news_text=news_t, backup_text=backup_t)
        g = db.get_global_buttons()
        await message.reply_text(
            "<blockquote>✅ <b>𝐁𝐔𝐓𝐓𝐎𝐍 𝐋𝐀𝐁𝐄𝐋𝐒 𝐔𝐏𝐃𝐀𝐓𝐄𝐃</b></blockquote>\n"
            "<blockquote>"
            f"╭ 1️⃣ <code>{_esc(g['watch_text'])}</code>\n"
            f"├ 2️⃣ <code>{_esc(g['news_text'])}</code>\n"
            f"╰ 3️⃣ <code>{_esc(g['backup_text'])}</code>"
            "</blockquote>",
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("set_post_caption") & owner_filter)
    async def set_post_caption_cmd(client, message):
        new_template = None
        if message.reply_to_message and (message.reply_to_message.text or message.reply_to_message.caption):
            new_template = message.reply_to_message.text or message.reply_to_message.caption
        else:
            parts = message.text.split(maxsplit=1)
            if len(parts) > 1:
                new_template = parts[1]

        if not new_template:
            current_tpl = db.get_post_caption_template()
            return await message.reply_text(
                "<blockquote>✍️ <b>𝐌𝐀𝐈𝐍 𝐂𝐇𝐀𝐍𝐍𝐄𝐋 𝐏𝐎𝐒𝐓 𝐂𝐀𝐏𝐓𝐈𝐎𝐍 𝐓𝐄𝐌𝐏𝐋𝐀𝐓𝐄</b></blockquote>\n"
                "<blockquote>"
                "<b>Variables:</b> <code>{title}</code>, <code>{season}</code>, <code>{episode}</code>, "
                "<code>{part}</code>, <code>{audio}</code>, <code>{quality}</code>, <code>{genres}</code>, <code>{tag}</code>, "
                "<code>{status}</code>, <code>{next_ep}</code>\n\n"
                "Reply to any text message with <code>/set_post_caption</code> or use <code>/reset_post_caption</code>."
                "</blockquote>\n"
                f"<blockquote><b>Current Template:</b>\n<code>{_esc(current_tpl)}</code></blockquote>",
                parse_mode=ParseMode.HTML
            )

        await db.set_post_caption_template(new_template)
        await message.reply_text(
            "<blockquote>✅ <b>Custom Main Channel Post Caption Saved!</b></blockquote>",
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("reset_post_caption") & owner_filter)
    async def reset_post_caption_cmd(client, message):
        await db.reset_post_caption_template()
        await message.reply_text(
            "<blockquote>♻️ <b>Main Channel Post Caption Reset to Default Quote-Box Template!</b></blockquote>",
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("set_sticker") & owner_filter)
    async def set_sticker_cmd(client, message):
        parts = message.text.split(maxsplit=1)
        name = parts[1].strip() if len(parts) > 1 else ""
        source_key, anime_info = (None, None)
        if name:
            source_key, anime_info = db.find_anime_by_query(name)
            if not anime_info:
                return await message.reply_text(
                    f"<blockquote>❌ <b>Anime Not Found:</b> <code>{_esc(name)}</code></blockquote>",
                    parse_mode=ParseMode.HTML
                )

        reply = message.reply_to_message
        if not reply or not reply.sticker:
            if anime_info:
                # Easy way: "/set_sticker Solo Leveling" then just send the sticker
                uid = message.from_user.id if message.from_user else Config.OWNER_ID
                PENDING[uid] = {"kind": "sticker", "key": source_key, "field": None,
                                "back": f"am_open:{source_key}", "ts": time.time()}
                return await message.reply_text(
                    f"<blockquote>✨ <b>Now send the sticker for:</b> <code>{_esc(anime_info['title'])}</code>\n"
                    "(waiting 5 minutes - or /cancel)</blockquote>",
                    parse_mode=ParseMode.HTML
                )
            return await message.reply_text(
                "<blockquote>✨ <b>𝐒𝐄𝐓 𝐃𝐈𝐕𝐈𝐃𝐄𝐑 𝐒𝐓𝐈𝐂𝐊𝐄𝐑</b></blockquote>\n"
                "<blockquote>"
                "🌐 <b>One sticker for ALL anime:</b> reply to a sticker with <code>/set_sticker</code>\n\n"
                "🎬 <b>Different sticker per anime:</b> reply to a sticker with\n"
                "<code>/set_sticker Solo Leveling</code>\n"
                "or send <code>/set_sticker Solo Leveling</code> and then the sticker.\n\n"
                "🔢 <b>How often?</b> <code>/sticker_count auto</code> (after all qualities) or "
                "<code>/sticker_count Solo Leveling | 3</code>\n"
                "Easiest: <code>/manage</code> → pick anime → ✨ Set Sticker."
                "</blockquote>",
                parse_mode=ParseMode.HTML
            )

        sticker_file_id = reply.sticker.file_id
        sticker_msg_id = None

        if Config.DB_CHANNEL_ID:
            try:
                copied = await client.copy_message(
                    chat_id=Config.DB_CHANNEL_ID,
                    from_chat_id=message.chat.id,
                    message_id=reply.id
                )
                sticker_msg_id = copied.id
            except Exception as e:
                print(f"[Sticker Save Info] {e}")

        if anime_info:
            await db.set_anime_sticker(int(source_key), sticker_msg_id=sticker_msg_id, sticker_file_id=sticker_file_id)
            scope_line = f"🎬 <b>For:</b> <code>{_esc(anime_info['title'])}</code> only"
            cfg = db.get_sticker(int(source_key))
        else:
            await db.set_sticker(sticker_msg_id=sticker_msg_id, sticker_file_id=sticker_file_id)
            scope_line = "🌐 <b>For:</b> <code>All anime without their own sticker</code>"
            cfg = db.get_sticker()

        await message.reply_text(
            "<blockquote>✅ <b>𝐃𝐈𝐕𝐈𝐃𝐄𝐑 𝐒𝐓𝐈𝐂𝐊𝐄𝐑 𝐒𝐀𝐕𝐄𝐃</b></blockquote>\n"
            "<blockquote>"
            f"╭ {scope_line}\n"
            f"├ ✨ <b>Sticker ID:</b> <code>{sticker_msg_id or 'Direct File ID'}</code>\n"
            f"╰ 🔢 <b>Trigger:</b> <code>{_iv_label(cfg.get('interval', 0))}</code>"
            "</blockquote>",
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("del_sticker") & owner_filter)
    async def del_sticker_cmd(client, message):
        parts = message.text.split(maxsplit=1)
        if len(parts) > 1:
            source_key, anime_info = db.find_anime_by_query(parts[1].strip())
            if not anime_info:
                return await message.reply_text(
                    f"<blockquote>❌ <b>Anime Not Found:</b> <code>{_esc(parts[1].strip())}</code></blockquote>",
                    parse_mode=ParseMode.HTML
                )
            await db.del_anime_sticker(int(source_key))
            return await message.reply_text(
                f"<blockquote>🗑 <b>Sticker removed for:</b> <code>{_esc(anime_info['title'])}</code> "
                "(the global sticker is used again, if set)</blockquote>",
                parse_mode=ParseMode.HTML
            )
        await db.del_sticker()
        await message.reply_text(
            "<blockquote>🗑 <b>Global Divider Sticker Disabled & Removed!</b>\n"
            "Remove one anime's sticker: <code>/del_sticker Solo Leveling</code></blockquote>",
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("sticker_count") & owner_filter)
    async def sticker_count_cmd(client, message):
        text = message.text.split(maxsplit=1)
        arg = text[1].strip() if len(text) > 1 else ""

        def _usage():
            curr = db.get_sticker().get("interval", 0)
            return (
                f"<blockquote>🔢 <b>Global Sticker Interval:</b> <code>{_iv_label(curr)}</code>\n\n"
                "<code>/sticker_count auto</code> → sticker after all qualities of an episode\n"
                "<code>/sticker_count 3</code> → after every 3 videos (all anime)\n"
                "<code>/sticker_count Solo Leveling | 2</code> → only for that anime\n"
                "<code>/sticker_count Solo Leveling | global</code> → back to global</blockquote>"
            )

        if not arg:
            return await message.reply_text(_usage(), parse_mode=ParseMode.HTML)

        if "|" in arg:
            name, _, val_raw = arg.partition("|")
            source_key, anime_info = db.find_anime_by_query(name.strip())
            if not anime_info:
                return await message.reply_text(
                    f"<blockquote>❌ <b>Anime Not Found:</b> <code>{_esc(name.strip())}</code></blockquote>",
                    parse_mode=ParseMode.HTML
                )
            val_raw = val_raw.strip().lower()
            if val_raw in ("global", "auto", "0", "default"):
                val = 0
            elif val_raw.isdigit():
                val = max(1, min(50, int(val_raw)))
            else:
                return await message.reply_text(_usage(), parse_mode=ParseMode.HTML)
            await db.set_anime_sticker_interval(int(source_key), val)
            return await message.reply_text(
                f"<blockquote>✅ <b>{_esc(anime_info['title'])}:</b> "
                f"<code>{'Uses global interval' if not val else f'Sticker after every {val} videos'}</code></blockquote>",
                parse_mode=ParseMode.HTML
            )

        if arg.lower() in ("auto", "0"):
            await db.set_sticker_interval(0)
            return await message.reply_text(
                "<blockquote>✅ <b>Sticker Interval: AUTO</b> - the sticker comes after all qualities of an episode "
                "(480p + 720p + 1080p = after 3 videos).</blockquote>",
                parse_mode=ParseMode.HTML
            )
        if not arg.isdigit():
            return await message.reply_text(_usage(), parse_mode=ParseMode.HTML)
        val = max(1, min(50, int(arg)))
        await db.set_sticker_interval(val)
        await message.reply_text(
            f"<blockquote>✅ <b>Sticker Interval Updated:</b> <code>Every {val} uploaded videos</code></blockquote>",
            parse_mode=ParseMode.HTML
        )

    # =========================================================================
    # 4. PER-ANIME THUMBNAIL & BATCH PROCESSING COMMANDS
    # =========================================================================
    @bot_app.on_message(filters.command("set_thumb") & owner_filter)
    async def set_thumb_cmd(client, message):
        if not message.reply_to_message or not message.reply_to_message.photo:
            return await message.reply_text(
                "<blockquote>🎴 <b>𝐒𝐄𝐓 𝐂𝐔𝐒𝐓𝐎𝐌 𝐀𝐍𝐈𝐌𝐄 𝐓𝐇𝐔𝐌𝐁𝐍𝐀𝐈𝐋</b></blockquote>\n"
                "<blockquote>"
                "1. Send the poster image to this bot.\n"
                "2. Reply to that photo with:\n"
                "<code>/set_thumb [Anime Title or Source ID]</code>"
                "</blockquote>",
                parse_mode=ParseMode.HTML
            )

        parts = message.text.split(maxsplit=1)
        if len(parts) < 2:
            return await message.reply_text(
                "<blockquote>⚠️ <b>Please specify the Anime Title or Source ID!</b></blockquote>",
                parse_mode=ParseMode.HTML
            )

        query = parts[1].strip()
        source_key, anime_info = db.find_anime_by_query(query)

        if not anime_info:
            return await message.reply_text(
                f"<blockquote>❌ <b>Anime Not Found:</b> <code>{_esc(query)}</code></blockquote>",
                parse_mode=ParseMode.HTML
            )

        if not Config.DB_CHANNEL_ID:
            return await message.reply_text(
                "<blockquote>❌ <b>Error:</b> <code>DB_CHANNEL_ID</code> is not configured!</blockquote>",
                parse_mode=ParseMode.HTML
            )

        try:
            saved_photo = await client.copy_message(
                chat_id=Config.DB_CHANNEL_ID,
                from_chat_id=message.chat.id,
                message_id=message.reply_to_message.id
            )
            thumb_msg_id = saved_photo.id
            photo_file_id = message.reply_to_message.photo.file_id
        except Exception as e:
            return await message.reply_text(
                f"<blockquote>❌ <b>Failed to save thumbnail:</b> <code>{_esc(e)}</code></blockquote>",
                parse_mode=ParseMode.HTML
            )

        await db.set_anime_thumb(int(source_key), thumb_msg_id, photo_file_id)
        worker.reset_thumb_cache()

        await message.reply_text(
            "<blockquote>✅ <b>𝐂𝐔𝐒𝐓𝐎𝐌 𝐀𝐍𝐈𝐌𝐄 𝐏𝐎𝐒𝐓𝐄𝐑 & 𝐓𝐇𝐔𝐌𝐁𝐍𝐀𝐈𝐋 𝐒𝐀𝐕𝐄𝐃</b></blockquote>\n"
            "<blockquote>"
            f"╭ 🎬 <b>Anime Title:</b> <code>{_esc(anime_info['title'])}</code>\n"
            f"├ ⚙️ <b>Mode:</b> <code>{_esc(anime_info.get('mode', 'rename_only'))}</code>\n"
            f"╰ 🖼 <b>Cloud Poster ID:</b> <code>#msg_{thumb_msg_id}</code>"
            "</blockquote>",
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("batch") & owner_filter)
    async def batch_cmd(client, message):
        parts = message.text.split()
        if len(parts) < 4:
            return await message.reply_text(
                "<blockquote>📦 <b>𝐁𝐀𝐓𝐂𝐇 𝐏𝐑𝐎𝐂𝐄𝐒𝐒 𝐎𝐋𝐃 𝐄𝐏𝐈𝐒𝐎𝐃𝐄𝐒</b></blockquote>\n"
                "<blockquote>"
                "<b>Usage:</b> <code>/batch [source_channel] [start_msg_id] [end_msg_id]</code>\n"
                "<b>Example:</b> <code>/batch @SourceChan 100 125</code>"
                "</blockquote>",
                parse_mode=ParseMode.HTML
            )

        source_input = parts[1].strip()
        try:
            start_id = int(parts[2])
            end_id = int(parts[3])
        except ValueError:
            return await message.reply_text(
                "<blockquote>❌ <b>Error:</b> Start and End Message IDs must be numbers!</blockquote>",
                parse_mode=ParseMode.HTML
            )

        if end_id < start_id:
            start_id, end_id = end_id, start_id

        wait_msg = await message.reply_text(
            "<blockquote>⏳ <b>Scanning source channel for batch episodes...</b></blockquote>",
            parse_mode=ParseMode.HTML
        )

        try:
            source_id, _, _ = await auto_join_and_get_id(source_input)
        except Exception as e:
            return await wait_msg.edit_text(
                f"<blockquote>❌ <b>Source Access Error:</b>\n{e}</blockquote>",
                parse_mode=ParseMode.HTML
            )

        anime_cfg = db.get_anime(source_id)
        if not anime_cfg:
            return await wait_msg.edit_text(
                f"<blockquote>❌ <b>Unregistered Channel:</b> <code>{source_id}</code> is not linked yet.</blockquote>",
                parse_mode=ParseMode.HTML
            )

        added_count = 0
        skipped_count = 0
        msg_ids = list(range(start_id, end_id + 1))

        for i in range(0, len(msg_ids), 50):
            chunk = msg_ids[i:i + 50]
            try:
                messages = await user_app.get_messages(source_id, chunk)
                for msg in messages:
                    if not msg:
                        continue
                    has_media = bool(msg.video or msg.document)
                    text_c = msg.text or msg.caption or ""
                    has_link = any(k in text_c for k in ["magnet:?", "http://", "https://", ".mkv", ".mp4"])
                    if has_media or (anime_cfg["mode"] != "rename_only" and has_link):
                        res = await worker.enqueue_episode(msg, anime_cfg, notify=False)
                        if res == "added":
                            added_count += 1
                        else:
                            skipped_count += 1
                await asyncio.sleep(1)
            except Exception as e:
                print(f"[Batch Error] {e}")

        await wait_msg.edit_text(
            "<blockquote>📦 <b>𝐁𝐀𝐓𝐂𝐇 𝐐𝐔𝐄𝐔𝐄 𝐂𝐎𝐌𝐏𝐋𝐄𝐓𝐄𝐃</b></blockquote>\n"
            "<blockquote>"
            f"╭ 🎬 <b>Anime Title:</b> <code>{_esc(anime_cfg['title'])}</code>\n"
            f"├ ⚙️ <b>Mode:</b> <code>{_esc(anime_cfg.get('mode', 'rename_only'))}</code>\n"
            f"├ 📥 <b>Queued Episodes:</b> <code>{added_count} Files</code>\n"
            f"╰ ⏭ <b>Skipped (Dup/Filter):</b> <code>{skipped_count} Files</code>"
            "</blockquote>",
            parse_mode=ParseMode.HTML
        )

    # =========================================================================
    # 5. LEECH GROUPS & RENAME BOTS COMMANDS
    # =========================================================================
    @bot_app.on_message(filters.command("add_leech") & owner_filter)
    async def add_leech_cmd(client, message):
        parts = message.text.split(maxsplit=3)
        if len(parts) < 3:
            return await message.reply_text(
                "<blockquote>⚡ <b>𝐀𝐃𝐃 𝐏𝐔𝐁𝐋𝐈𝐂 𝐋𝐄𝐄𝐂𝐇 𝐆𝐑𝐎𝐔𝐏</b></blockquote>\n"
                "<blockquote>"
                "<b>Usage:</b> <code>/add_leech [group_link_or_id] [command] [optional_flag]</code>\n"
                "<b>Example:</b> <code>/add_leech @PublicLeechGroup /leech -n</code>"
                "</blockquote>",
                parse_mode=ParseMode.HTML
            )

        group_input = parts[1].strip()
        cmd = parts[2].strip()
        flag = parts[3].strip() if len(parts) > 3 else ""

        wait_msg = await message.reply_text(
            "<blockquote>⏳ <b>Auto-joining leech group via Userbot...</b></blockquote>",
            parse_mode=ParseMode.HTML
        )
        try:
            group_id, group_title, join_status = await auto_join_and_get_id(group_input)
        except Exception as e:
            return await wait_msg.edit_text(
                f"<blockquote>❌ <b>Auto-Join Error:</b>\n{e}</blockquote>",
                parse_mode=ParseMode.HTML
            )

        await db.add_leech(group_id, cmd, flag)
        await wait_msg.edit_text(
            "<blockquote>✅ <b>𝐋𝐄𝐄𝐂𝐇 𝐆𝐑𝐎𝐔𝐏 𝐂𝐎𝐍𝐍𝐄𝐂𝐓𝐄𝐃</b></blockquote>\n"
            "<blockquote>"
            f"╭ 👥 <b>Group:</b> <code>{_esc(group_title)}</code> (<code>{group_id}</code>)\n"
            f"├ 🤖 <b>Status:</b> <code>{_esc(join_status)}</code>\n"
            f"╰ ⚡ <b>Command:</b> <code>{_esc(cmd)} {_esc(flag)}</code>"
            "</blockquote>",
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("del_leech") & owner_filter)
    async def del_leech_cmd(client, message):
        parts = message.text.split()
        if len(parts) < 2:
            return await message.reply_text(
                "<blockquote>⚠️ <b>Usage:</b> <code>/del_leech [group_id]</code></blockquote>",
                parse_mode=ParseMode.HTML
            )
        try:
            removed = await db.del_leech(int(parts[1]))
            await message.reply_text(
                "<blockquote>🗑 <b>Leech Group Removed!</b></blockquote>"
                if removed else "<blockquote>⚠️ <b>Group ID not found.</b></blockquote>",
                parse_mode=ParseMode.HTML
            )
        except ValueError:
            await message.reply_text(
                "<blockquote>❌ <b>Error:</b> Group ID must be an integer.</blockquote>",
                parse_mode=ParseMode.HTML
            )

    @bot_app.on_message(filters.command("leech_list") & owner_filter)
    async def leech_list_cmd(client, message):
        groups = db.get_leech_list()
        if not groups:
            return await message.reply_text(
                "<blockquote>📭 <b>No Leech Groups Configured!</b> Use <code>/add_leech</code>.</blockquote>",
                parse_mode=ParseMode.HTML
            )
        blocks = ["<blockquote>⚡ <b>𝐒𝐀𝐕𝐄𝐃 𝐋𝐄𝐄𝐂𝐇 𝐆𝐑𝐎𝐔𝐏𝐒 ({})</b></blockquote>".format(len(groups))]
        for idx, g in enumerate(groups, 1):
            blocks.append(
                f"<blockquote><b>#{idx}. Group ID:</b> <code>{g['group_id']}</code>\n"
                f"╰ ⚡ <b>Command:</b> <code>{_esc(g['command'])} {_esc(g.get('flag', ''))}</code></blockquote>"
            )
        await message.reply_text("\n".join(blocks), parse_mode=ParseMode.HTML)

    @bot_app.on_message(filters.command("add_rename") & owner_filter)
    async def add_rename_cmd(client, message):
        parts = message.text.split(maxsplit=2)
        if len(parts) < 2:
            return await message.reply_text(
                "<blockquote>🤖 <b>𝐀𝐃𝐃 𝐀𝐔𝐓𝐎-𝐑𝐄𝐍𝐀𝐌𝐄 𝐁𝐎𝐓</b></blockquote>\n"
                "<blockquote>"
                "<b>Usage:</b> <code>/add_rename [@BotUsername] [DIRECT_or_command]</code>\n"
                "<b>Example:</b> <code>/add_rename @RenameBot DIRECT</code>\n"
                "<b>Button bots</b> (File ready → Rename → name → Document / Video): "
                "<code>DIRECT</code> is enough - the 2nd ID taps every button by itself.\n"
                "<b>Document or Video?</b> → <code>/rename_mode video</code> | <code>/rename_mode document</code>"
                "</blockquote>",
                parse_mode=ParseMode.HTML
            )

        username = parts[1].strip()
        if not username.startswith("@"):
            username = f"@{username}"
        cmd = parts[2].strip() if len(parts) > 2 else "DIRECT"

        try:
            await user_app.send_message(username, "/start")
        except Exception:
            pass

        await db.add_rename(username, cmd)
        await message.reply_text(
            "<blockquote>✅ <b>𝐑𝐄𝐍𝐀𝐌𝐄 𝐁𝐎𝐓 𝐀𝐃𝐃𝐄𝐃 𝐓𝐎 𝐏𝐀𝐑𝐀𝐋𝐋𝐄𝐋 𝐏𝐎𝐎𝐋</b></blockquote>\n"
            "<blockquote>"
            f"╭ 🤖 <b>Bot:</b> <code>{_esc(username)}</code>\n"
            f"├ 💬 <b>Mode:</b> <code>{_esc(cmd)}</code>\n"
            f"╰ 🎬 <b>Output button:</b> <code>{_esc(db.get_rename_output())}</code> (change: <code>/rename_mode</code>)"
            "</blockquote>",
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("del_rename") & owner_filter)
    async def del_rename_cmd(client, message):
        parts = message.text.split()
        if len(parts) < 2:
            return await message.reply_text(
                "<blockquote>⚠️ <b>Usage:</b> <code>/del_rename [@BotUsername]</code></blockquote>",
                parse_mode=ParseMode.HTML
            )
        removed = await db.del_rename(parts[1])
        await message.reply_text(
            "<blockquote>🗑 <b>Rename Bot Removed!</b></blockquote>"
            if removed else "<blockquote>⚠️ <b>Bot not found.</b></blockquote>",
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("rename_list") & owner_filter)
    async def rename_list_cmd(client, message):
        bots = db.get_rename_list()
        if not bots:
            return await message.reply_text(
                "<blockquote>📭 <b>No Rename Bots Configured!</b> Use <code>/add_rename</code>.</blockquote>",
                parse_mode=ParseMode.HTML
            )
        blocks = ["<blockquote>🤖 <b>𝐒𝐀𝐕𝐄𝐃 𝐑𝐄𝐍𝐀𝐌𝐄 𝐁𝐎𝐓𝐒 ({})</b></blockquote>".format(len(bots))]
        for idx, b in enumerate(bots, 1):
            blocks.append(
                f"<blockquote><b>#{idx}. Bot:</b> <code>{_esc(b['username'])}</code>\n"
                f"╰ ⚙️ <b>Mode:</b> <code>{_esc(b['command'])}</code></blockquote>"
            )
        blocks.append(
            f"<blockquote>🎬 <b>Output button:</b> <code>{_esc(db.get_rename_output())}</code> "
            "(Document / Video - change: <code>/rename_mode</code>)</blockquote>"
        )
        await message.reply_text("\n".join(blocks), parse_mode=ParseMode.HTML)

    @bot_app.on_message(filters.command("rename_mode") & owner_filter)
    async def rename_mode_cmd(client, message):
        """
        /rename_mode            -> opens the Leech & Rename panel (current type + 🎬 Video / 📄 Document buttons)
        /rename_mode video      -> rename / leech bots ask "Choose the output format": the 2nd ID taps Video
        /rename_mode document   -> ... taps Document      (also understood: doc, file, वीडियो, डॉक्यूमेंट)
        """
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2:
            return await open_panel(client, message, "p:leech")
        wanted = parse_output_mode(parts[1])
        if wanted is None:
            return await message.reply_text(
                f"<blockquote>🎬 <b>Rename Output:</b> <code>{_esc(db.get_rename_output())}</code>\n"
                "<b>Usage:</b> <code>/rename_mode video</code> | <code>/rename_mode document</code>\n"
                "Rename / Leech bots ask <i>Document or Video?</i> - the 2nd ID taps the one you choose.</blockquote>",
                parse_mode=ParseMode.HTML
            )
        await db.set_rename_output(wanted)
        await message.reply_text(
            f"<blockquote>✅ <b>Rename Output Updated:</b> <code>{_esc(wanted)}</code>\n"
            f"Next time a rename / leech bot asks <i>Document or Video?</i> the 2nd ID taps "
            f"<b>{'Video' if wanted == 'video' else 'Document'}</b>. "
            "(If that button is missing, it taps the other one.)</blockquote>",
            parse_mode=ParseMode.HTML
        )

    # =========================================================================
    # 6. QUALITY FILTER, DUPLICATES, TAGS & STATUS COMMANDS
    # =========================================================================
    @bot_app.on_message(filters.command("quality") & owner_filter)
    async def quality_cmd(client, message):
        parts = message.text.split()
        if len(parts) < 2:
            current = ", ".join(db.get_qualities())
            return await message.reply_text(
                f"<blockquote>🎞 <b>Active Quality Filter:</b> <code>{_esc(current)}</code>\n"
                "<b>Usage:</b> <code>/quality 480p 720p 1080p</code> or <code>/quality ALL</code></blockquote>",
                parse_mode=ParseMode.HTML
            )
        new_q = [q.strip() for q in parts[1:]]
        await db.set_qualities(new_q)
        await message.reply_text(
            f"<blockquote>✅ <b>Quality Filter Updated:</b> <code>{_esc(', '.join(new_q))}</code></blockquote>",
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("dup_check") & owner_filter)
    async def dup_check_cmd(client, message):
        parts = message.text.split()
        if len(parts) < 2 or parts[1].lower() not in ["on", "off"]:
            status = "ENABLED 🟢" if db.get_dup_check() else "DISABLED 🔴"
            return await message.reply_text(
                f"<blockquote>🛡 <b>Duplicate Blocker:</b> <code>{status}</code>\n"
                "<b>Usage:</b> <code>/dup_check on</code> or <code>/dup_check off</code></blockquote>",
                parse_mode=ParseMode.HTML
            )
        enable = (parts[1].lower() == "on")
        await db.set_dup_check(enable)
        await message.reply_text(
            f"<blockquote>✅ <b>Duplicate Blocker:</b> <code>{'ENABLED 🟢' if enable else 'DISABLED 🔴'}</code></blockquote>",
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("clear_dups") & owner_filter)
    async def clear_dups_cmd(client, message):
        count = await db.clear_completed_eps()
        await message.reply_text(
            f"<blockquote>🧹 <b>Duplicate History Cleared!</b> Removed <code>{count}</code> entries.</blockquote>",
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("set_tag") & owner_filter)
    async def set_tag_cmd(client, message):
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2:
            return await message.reply_text(
                f"<blockquote>🏷 <b>Current Tag:</b> <code>{_esc(db.get_tag())}</code>\n"
                "<b>Usage:</b> <code>/set_tag @FlyTon_Anime</code></blockquote>",
                parse_mode=ParseMode.HTML
            )
        await db.set_tag(parts[1].strip())
        await message.reply_text(
            f"<blockquote>✅ <b>Channel Tag Updated:</b> <code>{_esc(parts[1].strip())}</code></blockquote>",
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("caption_mode") & owner_filter)
    async def caption_mode_cmd(client, message):
        parts = message.text.split()
        if len(parts) < 2 or parts[1].lower() not in ["clean", "empty", "custom"]:
            return await message.reply_text(
                f"<blockquote>📝 <b>Caption Mode:</b> <code>{_esc(db.get_caption_mode())}</code>\n"
                "<b>Usage:</b> <code>/caption_mode clean</code> | <code>empty</code> | <code>custom</code>\n"
                "(custom = your template from <code>/set_video_caption</code>)</blockquote>",
                parse_mode=ParseMode.HTML
            )
        await db.set_caption_mode(parts[1].lower())
        await message.reply_text(
            f"<blockquote>✅ <b>Caption Mode Updated:</b> <code>{_esc(parts[1].lower())}</code></blockquote>",
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("test_parse") & owner_filter)
    async def test_parse_cmd(client, message):
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2:
            return await message.reply_text(
                "<blockquote>🧪 <b>Usage:</b> <code>/test_parse [Sample Filename]</code></blockquote>",
                parse_mode=ParseMode.HTML
            )
        res = parser.build_clean_filename(parts[1], "Solo Leveling", "S01", db.get_tag(), parts[1])
        await message.reply_text(
            "<blockquote>🧠 <b>𝟒-𝐋𝐀𝐘𝐄𝐑 𝐒𝐌𝐀𝐑𝐓 𝐏𝐀𝐑𝐒𝐄𝐑 𝐑𝐄𝐒𝐔𝐋𝐓</b></blockquote>\n"
            "<blockquote>"
            f"╭ 📥 <b>Input:</b> <code>{_esc(parts[1])}</code>\n"
            f"├ 🏷 <b>Output:</b> <code>{_esc(res['file_name'])}</code>\n"
            f"├ 🔢 <b>Season/Ep:</b> <code>{_esc(res['season'])}</code> | <code>E{_esc(res['episode'])}</code>\n"
            f"╰ 🎞 <b>Quality:</b> <code>{_esc(res['quality'])}</code>"
            "</blockquote>",
            parse_mode=ParseMode.HTML
        )

    # =========================================================================
    # 6b. PRO SETTINGS: PANEL, BUTTON COLORS, VIDEO CAPTION, EDIT WINDOW, PREVIEW
    # =========================================================================
    def _on_off(flag: bool) -> str:
        return "ON 🟢" if flag else "OFF 🔴"

    def build_settings_text() -> str:
        colors = db.get_post_btn_colors()
        g = db.get_global_buttons()
        st = db.get_sticker()
        win_h = db.get_post_edit_window_seconds() / 3600.0
        return (
            "<blockquote>⚙️ <b>𝐏𝐑𝐎 𝐒𝐄𝐓𝐓𝐈𝐍𝐆𝐒 𝐏𝐀𝐍𝐄𝐋</b> ⚙️</blockquote>\n"
            "<blockquote>"
            f"╭ 🚀 <b>Main Auto-Post:</b> <code>{_on_off(db.get_auto_post())}</code>\n"
            f"├ ⏱ <b>Auto-Edit Window:</b> <code>{win_h:g} Hour(s)</code>\n"
            f"├ 🛡 <b>Duplicate Blocker:</b> <code>{_on_off(db.get_dup_check())}</code>\n"
            f"├ ✨ <b>Sticker Divider:</b> <code>{_iv_label(st['interval'])}</code>\n"
            f"├ 💬 <b>Video Caption:</b> <code>{_esc(db.get_caption_mode())}</code>\n"
            f"├ 1️⃣ <b>Watch Button:</b> <code>{COLOR_EMOJI[colors[0]]} {_esc(g['watch_text'])}</code>\n"
            f"├ 2️⃣ <b>News Button:</b> <code>{COLOR_EMOJI[colors[1]]} {_esc(g['news_text'])}</code>\n"
            f"├ 3️⃣ <b>Backup Button:</b> <code>{COLOR_EMOJI[colors[2]]} {_esc(g['backup_text'])}</code>\n"
            f"╰ 🖌 <b>Color Engine:</b> <code>{_esc(style_mode_label())}</code>"
            "</blockquote>\n"
            "<blockquote>"
            "👇 <b>Tap to change instantly.</b> Tap a numbered button to cycle its color "
            "(🔴 red → 🟢 green → 🔵 blue → ⚪ none).\n"
            "Text commands: <code>/set_btn_colors</code> • <code>/set_video_caption</code> • "
            "<code>/set_post_caption</code> • <code>/set_edit_window</code>"
            "</blockquote>"
        )

    def get_settings_buttons() -> InlineKeyboardMarkup:
        colors = db.get_post_btn_colors()
        st = db.get_sticker()
        win_h = db.get_post_edit_window_seconds() / 3600.0
        ap, dup = db.get_auto_post(), db.get_dup_check()
        return InlineKeyboardMarkup([
            [
                make_button(f"🚀 Auto-Post {'ON' if ap else 'OFF'}", "green" if ap else "red", callback_data="tg_autopost"),
                make_button(f"🛡 Dup Blocker {'ON' if dup else 'OFF'}", "green" if dup else "red", callback_data="tg_dup")
            ],
            [
                make_button(f"💬 Video Caption: {db.get_caption_mode().upper()} (tap to switch)", "blue", callback_data="cyc_capmode")
            ],
            [
                make_button("1️⃣ Watch", colors[0], callback_data="cyc_btn_0"),
                make_button("2️⃣ News", colors[1], callback_data="cyc_btn_1"),
                make_button("3️⃣ Backup", colors[2], callback_data="cyc_btn_2")
            ],
            [
                make_button("➖", "red", callback_data="win_dec"),
                make_button(f"⏱ {win_h:g}h Edit Window", "none", callback_data="noop"),
                make_button("➕", "green", callback_data="win_inc")
            ],
            [
                make_button("➖", "red", callback_data="int_dec"),
                make_button(f"✨ Sticker / {'Auto' if not st['interval'] else str(st['interval']) + ' Videos'}", "none", callback_data="noop"),
                make_button("➕", "green", callback_data="int_inc")
            ],
            [
                make_button("👁 Preview Post", "red", callback_data="ui_preview"),
                make_button("🔙 Dashboard", "blue", callback_data="ui_home")
            ]
        ])

    def build_preview_post():
        """Sample Main Channel post (caption + coloured buttons) built from the current settings."""
        sample = {
            "title": "Solo Leveling", "season": "S - 01", "raw_season": "S01", "episode": "05",
            "part": "", "audio": "Hindi [Dual Audio]", "quality": "480p, 720p, 1080p",
            "genres": "Action, Adventure, Fantasy", "tag": db.get_tag(),
            "status": "Ongoing", "next_ep": "Friday 8 PM"
        }
        try:
            caption = db.get_post_caption_template().format(**{k: html.escape(v) for k, v in sample.items()})
        except Exception as fmt_err:
            caption = f"<b>⚠️ Caption template error:</b> <code>{_esc(fmt_err)}</code>"
        g = db.get_global_buttons()
        markup = build_main_post_markup(
            g["watch_text"], "https://t.me/FlyTon_Anime",
            g["news_text"], normalize_url(g["news_url"]),
            g["backup_text"], normalize_url(g["backup_url"]),
            db.get_post_btn_colors()
        )
        return caption, markup

    @bot_app.on_message(filters.command("settings") & owner_filter)
    async def settings_cmd(client, message):
        if await open_panel(client, message, "p:settings") is not None:
            return
        await message.reply_text(
            build_settings_text(),
            reply_markup=get_settings_buttons(),
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("preview_post") & owner_filter)
    async def preview_post_cmd(client, message):
        caption, markup = build_preview_post()
        await message.reply_text(
            caption,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True
        )

    @bot_app.on_message(filters.command("set_btn_colors") & owner_filter)
    async def set_btn_colors_cmd(client, message):
        args = message.text.split()[1:]
        if len(args) not in (1, 3):
            cur = " ".join(f"{COLOR_EMOJI[c]} {c}" for c in db.get_post_btn_colors())
            return await message.reply_text(
                "<blockquote>🎨 <b>𝐌𝐀𝐈𝐍 𝐏𝐎𝐒𝐓 𝐁𝐔𝐓𝐓𝐎𝐍 𝐂𝐎𝐋𝐎𝐑𝐒</b></blockquote>\n"
                "<blockquote>"
                f"╭ 🎨 <b>Current:</b> <code>{_esc(cur)}</code> (Watch | News | Backup)\n"
                "├ 📌 <b>All 3 same:</b> <code>/set_btn_colors red</code>\n"
                "├ 📌 <b>Each button:</b> <code>/set_btn_colors red green blue</code>\n"
                "╰ 🎯 <b>Colors:</b> <code>red</code> • <code>green</code> • <code>blue</code> • <code>none</code>"
                "</blockquote>",
                parse_mode=ParseMode.HTML
            )

        bad = [a for a in args if a.strip().lower() not in COLOR_ALIASES]
        if bad:
            return await message.reply_text(
                f"<blockquote>❌ <b>Unknown color:</b> <code>{_esc(', '.join(bad))}</code>\n"
                "Use: <code>red</code>, <code>green</code>, <code>blue</code> or <code>none</code></blockquote>",
                parse_mode=ParseMode.HTML
            )

        colors = [COLOR_ALIASES[a.strip().lower()] for a in args]
        if len(colors) == 1:
            colors = colors * 3
        await db.set_post_btn_colors(colors)
        await message.reply_text(
            "<blockquote>✅ <b>𝐁𝐔𝐓𝐓𝐎𝐍 𝐂𝐎𝐋𝐎𝐑𝐒 𝐒𝐀𝐕𝐄𝐃</b></blockquote>\n"
            "<blockquote>"
            f"╭ 1️⃣ <b>Watch:</b> <code>{COLOR_EMOJI[colors[0]]} {colors[0]}</code>\n"
            f"├ 2️⃣ <b>News:</b> <code>{COLOR_EMOJI[colors[1]]} {colors[1]}</code>\n"
            f"├ 3️⃣ <b>Backup:</b> <code>{COLOR_EMOJI[colors[2]]} {colors[2]}</code>\n"
            f"╰ 🖌 <b>Engine:</b> <code>{_esc(style_mode_label())}</code>"
            "</blockquote>\n"
            "<blockquote>Applies from the next post / edit. Use <code>/preview_post</code> to see it now.</blockquote>",
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("set_video_caption") & owner_filter)
    async def set_video_caption_cmd(client, message):
        new_template = None
        if message.reply_to_message and (message.reply_to_message.text or message.reply_to_message.caption):
            new_template = message.reply_to_message.text or message.reply_to_message.caption
        else:
            parts = message.text.split(maxsplit=1)
            if len(parts) > 1:
                new_template = parts[1]

        if not new_template:
            return await message.reply_text(
                "<blockquote>💬 <b>𝐂𝐔𝐒𝐓𝐎𝐌 𝐕𝐈𝐃𝐄𝐎 𝐂𝐀𝐏𝐓𝐈𝐎𝐍</b></blockquote>\n"
                "<blockquote>"
                "<b>Variables:</b> <code>{filename}</code>, <code>{title}</code>, <code>{season}</code>, "
                "<code>{episode}</code>, <code>{quality}</code>, <code>{tag}</code>, <code>{ext}</code>\n\n"
                "📌 <b>Example:</b>\n"
                "<code>/set_video_caption **{title}** - {season}E{episode} [{quality}] {tag}</code>\n\n"
                "You can also reply to any text with <code>/set_video_caption</code>.\n"
                "Reset: <code>/reset_video_caption</code>"
                "</blockquote>\n"
                f"<blockquote><b>Current:</b> <code>{_esc(db.get_video_caption_template())}</code> "
                f"(mode: <code>{_esc(db.get_caption_mode())}</code>)</blockquote>",
                parse_mode=ParseMode.HTML
            )

        sample_vars = {"title": "Solo Leveling", "season": "S01", "episode": "05", "quality": "720p", "tag": db.get_tag()}
        try:
            preview = db.render_video_caption(new_template, "[S01E05] Solo Leveling [720p] " + db.get_tag() + ".mkv", sample_vars)
        except Exception as e:
            return await message.reply_text(
                f"<blockquote>❌ <b>Invalid template:</b> <code>{_esc(e)}</code>\n"
                "Use only named variables like <code>{title}</code> (no empty <code>{}</code>).</blockquote>",
                parse_mode=ParseMode.HTML
            )

        await db.set_video_caption_template(new_template)
        await db.set_caption_mode("custom")
        await message.reply_text(
            "<blockquote>✅ <b>𝐂𝐔𝐒𝐓𝐎𝐌 𝐕𝐈𝐃𝐄𝐎 𝐂𝐀𝐏𝐓𝐈𝐎𝐍 𝐒𝐀𝐕𝐄𝐃</b> (mode → <code>custom</code>)</blockquote>\n"
            f"<blockquote><b>Preview:</b>\n<code>{_esc(preview)}</code></blockquote>",
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("reset_video_caption") & owner_filter)
    async def reset_video_caption_cmd(client, message):
        await db.reset_video_caption_template()
        await db.set_caption_mode("clean")
        await message.reply_text(
            "<blockquote>♻️ <b>Video caption reset!</b> Mode → <code>clean</code> (plain file name).</blockquote>",
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("set_edit_window") & owner_filter)
    async def set_edit_window_cmd(client, message):
        parts = message.text.split()
        try:
            hours = float(parts[1])
            if not 1 <= hours <= 72:
                raise ValueError
        except (IndexError, ValueError):
            cur = db.get_post_edit_window_seconds() / 3600.0
            return await message.reply_text(
                f"<blockquote>⏱ <b>Main Post Auto-Edit Window:</b> <code>{cur:g} Hour(s)</code>\n"
                "<b>Usage:</b> <code>/set_edit_window 12</code> (1 to 72 hours)</blockquote>",
                parse_mode=ParseMode.HTML
            )
        await db.set_post_edit_window_hours(hours)
        await message.reply_text(
            f"<blockquote>✅ <b>Auto-Edit Window:</b> <code>{hours:g} Hour(s)</code></blockquote>",
            parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command(["status", "queue"]) & owner_filter)
    async def status_cmd(client, message):
        panel = "p:queue" if (message.text or "").lower().startswith("/queue") else "p:status"
        if await open_panel(client, message, panel) is not None:
            return
        q_size = worker.queue.qsize()
        active_channels = len(worker.active_tasks_by_anime)
        text = (
            "<blockquote>📊 <b>𝐋𝐈𝐕𝐄 𝐀𝐔𝐓𝐎𝐌𝐀𝐓𝐈𝐎𝐍 𝐄𝐍𝐆𝐈𝐍𝐄 𝐒𝐓𝐀𝐓𝐔𝐒</b></blockquote>\n"
            "<blockquote>"
            f"╭ ⚙️ <b>Engine State:</b> <code>{'🟢 Active (' + str(active_channels) + ' Parallel)' if worker.is_processing else '💤 Idle (Standing By)'}</code>\n"
            f"├ 🔄 <b>Active Tasks:</b> <code>{_esc(worker.current_task_info)}</code>\n"
            f"├ 📥 <b>Pending Queue:</b> <code>{q_size} Episodes</code>\n"
            f"├ ✅ <b>Completed:</b> <code>{worker.total_completed}</code>\n"
            f"├ ❌ <b>Failed:</b> <code>{worker.total_failed}</code>\n"
            f"╰ ⏭ <b>Skipped (Dup/Filter):</b> <code>{worker.total_skipped}</code>"
            "</blockquote>"
        )
        await message.reply_text(text, parse_mode=ParseMode.HTML)

    @bot_app.on_message(filters.command("clear_queue") & owner_filter)
    async def clear_queue_cmd(client, message):
        cleared = worker.clear_pending_queue()
        await message.reply_text(
            f"<blockquote>🧹 <b>Queue Cleared!</b> Removed <code>{cleared}</code> pending tasks.</blockquote>",
            parse_mode=ParseMode.HTML
        )

    # =========================================================================
    # 7. INTERACTIVE INLINE BUTTON CALLBACK ROUTER (PRO BLUE-BOX HTML UI)
    # =========================================================================
    @bot_app.on_callback_query(owner_filter)
    async def callback_router(client, query):
        data = query.data
        back_btn = InlineKeyboardMarkup([
            [make_button("🔙 Back to Main Dashboard", "blue", callback_data="ui_home")]
        ])

        try:
            if data == "ui_home":
                await query.message.edit_text(
                    build_dashboard_text(),
                    reply_markup=get_dashboard_buttons(),
                    parse_mode=ParseMode.HTML
                )

            elif data in ["ui_status", "btn_status"]:
                q_size = worker.queue.qsize()
                active_channels = len(worker.active_tasks_by_anime)
                text = (
                    "<blockquote>📊 <b>𝐋𝐈𝐕𝐄 𝐀𝐔𝐓𝐎𝐌𝐀𝐓𝐈𝐎𝐍 𝐄𝐍𝐆𝐈𝐍𝐄 𝐒𝐓𝐀𝐓𝐔𝐒</b></blockquote>\n"
                    "<blockquote>"
                    f"╭ ⚙️ <b>Engine State:</b> <code>{'🟢 Active (' + str(active_channels) + ' Parallel)' if worker.is_processing else '💤 Idle (Standing By)'}</code>\n"
                    f"├ 🔄 <b>Active Tasks:</b> <code>{_esc(worker.current_task_info)}</code>\n"
                    f"├ 📥 <b>Pending Queue:</b> <code>{q_size} Episodes</code>\n"
                    f"├ ✅ <b>Completed:</b> <code>{worker.total_completed}</code>\n"
                    f"├ ❌ <b>Failed:</b> <code>{worker.total_failed}</code>\n"
                    f"╰ ⏭ <b>Skipped:</b> <code>{worker.total_skipped}</code>"
                    "</blockquote>"
                )
                await query.message.edit_text(text, reply_markup=back_btn, parse_mode=ParseMode.HTML)

            elif data in ["ui_animes", "btn_animes"]:
                await query.message.edit_text(
                    build_anime_list_html(),
                    reply_markup=back_btn,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True
                )

            elif data == "ui_mainpost":
                main_ch = db.get_main_channel() or "Not Set"
                auto_p = "ENABLED 🟢" if db.get_auto_post() else "DISABLED 🔴"
                g_btns = db.get_global_buttons()
                st_cfg = db.get_sticker()
                st_status = (
                    f"Set ({_iv_label(st_cfg['interval'])}) ✅"
                    if (st_cfg.get("msg_id") or st_cfg.get("file_id"))
                    else "Not Set ❌"
                )
                text = (
                    "<blockquote>📢 <b>𝐌𝐀𝐈𝐍 𝐂𝐇𝐀𝐍𝐍𝐄𝐋 𝐀𝐔𝐓𝐎-𝐏𝐎𝐒𝐓 & 𝐒𝐓𝐈𝐂𝐊𝐄𝐑</b></blockquote>\n"
                    "<blockquote>"
                    f"╭ 📢 <b>Main Channel:</b> <code>{_esc(main_ch)}</code>\n"
                    f"├ 🚀 <b>Auto-Post (12h Edit):</b> <code>{auto_p}</code>\n"
                    f"├ ✨ <b>Sticker Divider:</b> <code>{st_status}</code>\n"
                    f"├ 1️⃣ <b>Watch Btn:</b> <code>{_esc(g_btns['watch_text'])}</code>\n"
                    f"├ 2️⃣ <b>News Btn:</b> <code>{_esc(g_btns['news_text'])}</code> (<code>{_esc(g_btns['news_url'])}</code>)\n"
                    f"╰ 3️⃣ <b>Backup Btn:</b> <code>{_esc(g_btns['backup_text'])}</code> (<code>{_esc(g_btns['backup_url'])}</code>)"
                    "</blockquote>\n"
                    "<blockquote>"
                    "💡 <b>Quick Commands:</b>\n"
                    "• <code>/set_main_channel @FlyTon_Anime</code>\n"
                    "• <code>/set_post_pic [Anime Name]</code> (Reply to photo)\n"
                    "• <code>/set_anime_buttons Solo Leveling | [link]</code>\n"
                    "• <code>/set_sticker</code> (Reply to sticker)"
                    "</blockquote>"
                )
                await query.message.edit_text(
                    text,
                    reply_markup=back_btn,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True
                )

            elif data in ["ui_leech", "btn_leech", "ui_rename", "btn_rename"]:
                groups = db.get_leech_list()
                bots = db.get_rename_list()
                blocks = ["<blockquote>⚡ <b>𝐋𝐄𝐄𝐂𝐇 𝐆𝐑𝐎𝐔𝐏𝐒 & 𝐑𝐄𝐍𝐀𝐌𝐄 𝐁𝐎𝐓𝐒</b></blockquote>"]

                if not groups:
                    blocks.append("<blockquote>📭 <b>Leech Groups:</b> None (Use <code>/add_leech</code>)</blockquote>")
                else:
                    g_lines = ["👥 <b>Saved Leech Groups:</b>"]
                    for idx, g in enumerate(groups, 1):
                        g_lines.append(f"• <code>#{idx}</code> <code>{g['group_id']}</code> (<code>{_esc(g['command'])} {_esc(g.get('flag', ''))}</code>)")
                    blocks.append("<blockquote>" + "\n".join(g_lines) + "</blockquote>")

                if not bots:
                    blocks.append("<blockquote>📭 <b>Rename Bots:</b> None (Use <code>/add_rename</code>)</blockquote>")
                else:
                    b_lines = ["🤖 <b>Parallel Rename Bots Pool:</b>"]
                    for idx, b in enumerate(bots, 1):
                        b_lines.append(f"• <code>#{idx}</code> <code>{_esc(b['username'])}</code> (Mode: <code>{_esc(b['command'])}</code>)")
                    blocks.append("<blockquote>" + "\n".join(b_lines) + "</blockquote>")

                blocks.append(
                    f"<blockquote>🎬 <b>Output button (Document / Video):</b> <code>{_esc(db.get_rename_output())}</code> "
                    "(change: <code>/rename_mode</code>)</blockquote>"
                )
                await query.message.edit_text("\n".join(blocks), reply_markup=back_btn, parse_mode=ParseMode.HTML)

            elif data == "ui_clear_q":
                cleared = worker.clear_pending_queue()
                await query.answer(f"Cleared {cleared} pending tasks from queue!", show_alert=True)
                await query.message.edit_text(
                    build_dashboard_text(),
                    reply_markup=get_dashboard_buttons(),
                    parse_mode=ParseMode.HTML
                )

            elif data == "ui_settings":
                await query.message.edit_text(
                    build_settings_text(), reply_markup=get_settings_buttons(), parse_mode=ParseMode.HTML
                )

            elif data == "ui_preview":
                caption, markup = build_preview_post()
                await query.message.reply_text(
                    caption, reply_markup=markup, parse_mode=ParseMode.HTML, disable_web_page_preview=True
                )

            elif data in ("tg_autopost", "tg_dup", "cyc_capmode", "win_dec", "win_inc", "int_dec", "int_inc") \
                    or data.startswith("cyc_btn_"):
                if data == "tg_autopost":
                    await db.set_auto_post(not db.get_auto_post())
                elif data == "tg_dup":
                    await db.set_dup_check(not db.get_dup_check())
                elif data == "cyc_capmode":
                    order = ["clean", "empty", "custom"]
                    cur_mode = db.get_caption_mode()
                    nxt = order[(order.index(cur_mode) + 1) % len(order)] if cur_mode in order else "clean"
                    await db.set_caption_mode(nxt)
                elif data in ("win_dec", "win_inc"):
                    hours = db.get_post_edit_window_seconds() / 3600.0
                    hours = hours - 1 if data == "win_dec" else hours + 1
                    await db.set_post_edit_window_hours(min(72, max(1, hours)))
                elif data in ("int_dec", "int_inc"):
                    interval = db.get_sticker().get("interval", 3)
                    interval = interval - 1 if data == "int_dec" else interval + 1
                    await db.set_sticker_interval(min(20, max(0, interval)))
                else:
                    idx = int(data.rsplit("_", 1)[1])
                    if 0 <= idx <= 2:
                        colors = db.get_post_btn_colors()
                        colors[idx] = next_color(colors[idx])
                        await db.set_post_btn_colors(colors)
                await query.message.edit_text(
                    build_settings_text(), reply_markup=get_settings_buttons(), parse_mode=ParseMode.HTML
                )

            elif data == "noop":
                pass

            elif data == "help_settings":
                text = (
                    "<blockquote>⚙️ <b>𝐌𝐎𝐃𝐔𝐋𝐄 𝟔: 𝐒𝐄𝐓𝐓𝐈𝐍𝐆𝐒 & 𝐂𝐎𝐋𝐎𝐑𝐒</b></blockquote>\n"
                    "<blockquote>"
                    "🔹 <b>Settings Panel (all toggles):</b> <code>/settings</code>\n"
                    "🔹 <b>Main Post Button Colors:</b> <code>/set_btn_colors red green blue</code>\n"
                    "🔹 <b>Preview Post + Buttons:</b> <code>/preview_post</code>\n"
                    "🔹 <b>Main Post Caption:</b> <code>/set_post_caption</code> | <code>/reset_post_caption</code>\n"
                    "🔹 <b>Video Caption (Target Channel):</b> <code>/set_video_caption {title} {season}E{episode} [{quality}]</code>\n"
                    "🔹 <b>Auto-Edit Window:</b> <code>/set_edit_window 12</code>"
                    "</blockquote>"
                )
                await query.message.edit_text(text, reply_markup=get_help_buttons(), parse_mode=ParseMode.HTML)

            elif data == "ui_help_main":
                await query.message.edit_text(
                    build_help_home_text(),
                    reply_markup=get_help_buttons(),
                    parse_mode=ParseMode.HTML
                )

            elif data == "help_anime":
                text = (
                    "<blockquote>🎬 <b>𝐌𝐎𝐃𝐔𝐋𝐄 𝟏: 𝐀𝐍𝐈𝐌𝐄, 𝐌𝐎𝐃𝐄𝐒 & 𝐏𝐈𝐂𝐓𝐔𝐑𝐄𝐒</b></blockquote>\n"
                    "<blockquote>"
                    "🔹 <b>Link Anime Channel:</b>\n"
                    "<code>/add_anime [source] [target] [season] [mode] [Title]</code>\n"
                    "Modes: <code>rename_only</code> | <code>leech_rename</code> | <code>leech_only</code>"
                    "</blockquote>\n"
                    "<blockquote>"
                    "🔹 <b>Set Main Post Picture per Anime:</b>\n"
                    "Reply to a photo with: <code>/set_post_pic Solo Leveling</code>\n\n"
                    "🔹 <b>Set Custom Button Link per Anime:</b>\n"
                    "<code>/set_anime_buttons Solo Leveling | https://t.me/+InviteLink</code>\n\n"
                    "🔹 <b>Set Audio & Genres per Anime:</b>\n"
                    "<code>/set_anime_info JoJo | Hindi [Dual Audio] | Action, Supernatural</code>\n\n"
                    "🔹 <b>View / Remove Channels:</b>\n"
                    "<code>/anime_list</code> | <code>/del_anime [source_id]</code>"
                    "</blockquote>\n"
                    "<blockquote>"
                    "🚀 <b>Pro tools (tap-and-send, no long commands):</b>\n"
                    "• <code>/links</code> → set Watch / News / Backup button links\n"
                    "• <code>/manage</code> → per-anime quality, caption, offset, sticker\n"
                    "• <code>/pro</code> → pause, quiet hours, report, backup, log channel\n"
                    "• <code>/failed</code> + <code>/retry</code> → failed episodes\n"
                    "• <code>/qlist</code>, <code>/qremove 3</code> → queue control\n"
                    "• <code>/ignore_words</code>, <code>/min_size</code>, <code>/set_filename</code>\n"
                    "• <code>/backup</code>, <code>/restore</code>, <code>/addsudo</code>"
                    "</blockquote>"
                )
                await query.message.edit_text(text, reply_markup=get_help_buttons(), parse_mode=ParseMode.HTML)

            elif data == "help_mainpost":
                text = (
                    "<blockquote>📢 <b>𝐌𝐎𝐃𝐔𝐋𝐄 𝟐: 𝐌𝐀𝐈𝐍 𝐏𝐎𝐒𝐓 & 𝐒𝐓𝐈𝐂𝐊𝐄𝐑</b></blockquote>\n"
                    "<blockquote>"
                    "🔹 <b>Set Main Channel (12h Auto-Edit):</b>\n"
                    "<code>/set_main_channel @FlyTon_Anime</code>\n\n"
                    "🔹 <b>Force Fresh Post (Reset 12h Window):</b>\n"
                    "<code>/reset_main_post</code>\n\n"
                    "🔹 <b>Set Global News & Backup Links:</b>\n"
                    "<code>/set_buttons https://t.me/News https://t.me/Backup</code>"
                    "</blockquote>\n"
                    "<blockquote>"
                    "🔹 <b>Divider Sticker:</b>\n"
                    "All anime: reply to a sticker with <code>/set_sticker</code>\n"
                    "One anime: <code>/set_sticker Solo Leveling</code> (reply to sticker, or send sticker next)\n"
                    "Count: <code>/sticker_count auto</code> | <code>/sticker_count 3</code> | "
                    "<code>/sticker_count Solo Leveling | 2</code>\n"
                    "Remove: <code>/del_sticker</code> or <code>/del_sticker Solo Leveling</code>\n"
                    "🔗 Button links: <code>/links</code>"
                    "</blockquote>"
                )
                await query.message.edit_text(text, reply_markup=get_help_buttons(), parse_mode=ParseMode.HTML)

            elif data == "help_thumb":
                text = (
                    "<blockquote>🖼 <b>𝐌𝐎𝐃𝐔𝐋𝐄 𝟑: 𝐓𝐇𝐔𝐌𝐁𝐍𝐀𝐈𝐋𝐒 & 𝐁𝐀𝐓𝐂𝐇 𝐌𝐎𝐃𝐄</b></blockquote>\n"
                    "<blockquote>"
                    "🔹 <b>Set Custom Rename Thumbnail per Anime:</b>\n"
                    "Reply to a photo with: <code>/set_thumb Solo Leveling</code>\n\n"
                    "🔹 <b>Batch Process Old Episodes:</b>\n"
                    "<code>/batch [source_channel] [start_msg_id] [end_msg_id]</code>"
                    "</blockquote>"
                )
                await query.message.edit_text(text, reply_markup=get_help_buttons(), parse_mode=ParseMode.HTML)

            elif data == "help_leech":
                text = (
                    "<blockquote>⚡ <b>𝐌𝐎𝐃𝐔𝐋𝐄 𝟒: 𝐋𝐄𝐄𝐂𝐇 & 𝐑𝐄𝐍𝐀𝐌𝐄 𝐁𝐎𝐓𝐒</b></blockquote>\n"
                    "<blockquote>"
                    "🔹 <b>Add Leech Group:</b> <code>/add_leech @LeechGroup /leech -n</code>\n"
                    "🔹 <b>Add Rename Bot:</b> <code>/add_rename @RenameBot DIRECT</code>\n"
                    "🔹 <b>Button bots</b> (File ready → Rename → name → Document / Video): the 2nd ID taps everything by itself\n"
                    "🔹 <b>Document or Video?</b> <code>/rename_mode video</code> | <code>/rename_mode document</code>\n"
                    "🔹 <b>Manage Lists:</b> <code>/leech_list</code>, <code>/del_leech</code>, <code>/rename_list</code>, <code>/del_rename</code>"
                    "</blockquote>"
                )
                await query.message.edit_text(text, reply_markup=get_help_buttons(), parse_mode=ParseMode.HTML)

            elif data == "help_filter":
                text = (
                    "<blockquote>🎞 <b>𝐌𝐎𝐃𝐔𝐋𝐄 𝟓: 𝐅𝐈𝐋𝐓𝐄𝐑𝐒, 𝐓𝐀𝐆𝐒 & 𝐓𝐎𝐎𝐋𝐒</b></blockquote>\n"
                    "<blockquote>"
                    "🔹 <b>Quality Filter:</b> <code>/quality 480p 720p 1080p</code> (or <code>ALL</code>)\n"
                    "🔹 <b>Duplicate Blocker:</b> <code>/dup_check on</code> / <code>off</code> | <code>/clear_dups</code>\n"
                    "🔹 <b>Channel Tag:</b> <code>/set_tag @FlyTon_Anime</code>\n"
                    "🔹 <b>Caption Mode:</b> <code>/caption_mode empty</code> / <code>clean</code>\n"
                    "🔹 <b>Test Parser:</b> <code>/test_parse S01E05 1080p.mkv</code>"
                    "</blockquote>"
                )
                await query.message.edit_text(text, reply_markup=get_help_buttons(), parse_mode=ParseMode.HTML)

        except Exception as cb_err:
            if "MESSAGE_NOT_MODIFIED" not in str(cb_err).upper().replace(" ", "_"):
                logging.getLogger("commands").warning("Callback %r failed: %s", data, cb_err)
        try:
            await query.answer()  # may already be answered by the Pro panel handler
        except Exception:
            pass

    # =========================================================================
    # 8. MULTI-CHANNEL PARALLEL SOURCE WATCHER (DEDICATED HANDLER GROUP=2)
    # =========================================================================
    @user_app.on_message(filters.channel & filters.incoming, group=2)
    async def source_channel_watcher(client, message):
        if not message.chat:
            return

        anime_cfg = db.get_anime(message.chat.id)
        if not anime_cfg:
            return

        has_media = bool(message.video or message.document)
        text_content = message.text or message.caption or ""
        has_link = any(k in text_content for k in ["magnet:?", "http://", "https://", ".mkv", ".mp4"])

        if has_media or (anime_cfg["mode"] != "rename_only" and has_link):
            await worker.enqueue_episode(message, anime_cfg, notify=True)

    # =========================================================================
    # 9. PRO MODULE (Button Links, Anime Manager, Pro Center, Failed list, sudo, backup...)
    # =========================================================================
    register_pro_handlers(bot_app, user_app, owner_filter, cmd_funcs={
        "add_anime": add_anime_cmd, "del_anime": del_anime_cmd, "set_post_pic": set_post_pic_cmd,
        "set_thumb": set_thumb_cmd, "set_main_channel": set_main_channel_cmd, "batch": batch_cmd,
        "add_leech": add_leech_cmd, "add_rename": add_rename_cmd, "test_parse": test_parse_cmd,
    })
