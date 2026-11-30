import asyncio
import io
import time
from datetime import datetime, timedelta, timezone
import re
import os
import json
import html
import urllib.request
from collections import deque
from pyrogram import filters
from pyrogram.enums import ParseMode
from pyrogram.types import InlineKeyboardMarkup, InputMediaPhoto
from pyrogram.errors import FloodWait, SlowmodeWait, UserAlreadyParticipant, MessageNotModified
try:
    from pyrogram.errors import BotResponseTimeout
except ImportError:  # unusual library build: keep a placeholder so the except clauses below still work
    class BotResponseTimeout(Exception):
        pass
import fancy
from config import Config
from database import db
from parser import parser
from buttons import build_main_post_markup
from rename_flow import (
    RENAME_FLOW_BUILD, RenameFlow, flow_buttons, has_flow_buttons, is_force_reply, is_hard_error_text,
    is_progress_text, pick_format_button,
)

# "/add_rename @Bot <word>" words that mean "no command - the bot renames by itself or drives a button flow"
DIRECT_WORDS = ("DIRECT", "BUTTONS", "BUTTON", "FLOW", "AUTO")


class MultiQueueView:
    """
    Provides backward-compatible queue inspection (.qsize(), .empty(), ._queue)
    across all parallel per-anime queues so /status and /queue commands work seamlessly.
    """
    def __init__(self, worker_ref):
        self._worker = worker_ref

    def qsize(self) -> int:
        return sum(q.qsize() for q in self._worker.anime_queues.values())

    def empty(self) -> bool:
        return self.qsize() == 0

    @property
    def _queue(self) -> list:
        combined = []
        for q in self._worker.anime_queues.values():
            combined.extend(list(q._queue))
        return combined


class AutomationWorker:
    def __init__(self):
        # Multi-Channel Parallel Queues: source_id -> asyncio.Queue
        self.anime_queues = {}
        self.anime_worker_tasks = {}
        self.active_tasks_by_anime = {}
        self.queue = MultiQueueView(self)

        self.pending_keys = set()  # Prevents duplicate episodes from entering queues
        self._bg_tasks = set()     # Strong refs to fire-and-forget tasks (asyncio keeps only weak refs)

        self.user_app = None
        self.bot_app = None
        self.user_id = None
        self.user_username = None
        self.bot_id = None
        self.bot_username = None
        self.bridge_initialized = False

        # Tracks which custom anime thumbnail is currently active on each rename bot
        self.bot_last_thumb = {}
        # Tracks leech bots that have already been started in PM by Userbot
        self.started_leech_bots = set()
        # Cache for automatically fetched AniList genres per anime title
        self.genres_cache = {}

        # Per-Target Channel video counter for Auto-Sticker Divider (Every 3 videos)
        self.target_upload_counts = {}

        # Concurrency Locks & Waiters for Parallel Multi-Channel Execution
        self.leech_lock = asyncio.Lock()
        self.bridge_lock = asyncio.Lock()
        self.thumb_bridge_lock = asyncio.Lock()
        self.rename_bot_locks = {}       # bot_username_lower -> asyncio.Lock()
        self.main_post_locks = {}        # source_id -> asyncio.Lock() (Per-Anime Smart Lock)
        self.active_rename_waiters = {}  # bot_chat_id -> waiter dict

        self.active_leech_waiter = None
        self.active_bridge_waiter = None
        self.active_thumb_bridge_waiter = None

        # Live Status Trackers for /status and /queue commands
        self.is_processing = False
        self.current_task_info = "Idle (Standing by for new episodes)"
        self.total_completed = 0
        self.total_failed = 0
        self.total_skipped = 0

        # Pro controls
        self.paused = False  # /pause stops NEW uploads from starting; running ones finish
        self._persist_task = None  # debounced save of the waiting queue (restart safety)

        # v5 sticker engine
        self.sticker_log = deque(maxlen=40)   # last decisions (shown in Sticker Center -> Decisions)
        self._sticker_timers = {}             # episode group -> pending "wait for another quality" timer
        self._resuming = False                # True while the queue is being restored after a restart
        self._progress_handles = set()        # live "Uploading" messages (deleted on shutdown)
        self._progress_by_id = {}
        self.started_at = time.time()
        self.retry_delay = 15                 # extra seconds before a retried episode is tried again

        # Rename-bot button flow (Rename -> new name -> Document / Video)
        self._pressed_format_msgs = deque(maxlen=300)   # (chat_id, msg_id) of Document/Video cards already answered (leech bots)

        # Handing a file to another chat (copy / forward): a post that Telegram has only just published can fail
        # once and work a moment later, so a failed round is repeated (copy_rounds rounds in all), waiting
        # copy_retry_delay x round number seconds in between (3 s, 6 s, 9 s ...)
        self.copy_rounds = 4
        self.copy_retry_delay = 3.0
        self.history_scan = 60                # newest posts of a source chat that are searched for a file whose id Telegram rejects
        self.last_send_error = ""             # why the last _safe_copy_or_forward() returned None

    def reset_thumb_cache(self):
        """Clears the thumbnail cache when a new anime poster is set via /set_thumb."""
        self.bot_last_thumb.clear()

    def _refresh_status_summary(self):
        """Updates the human-readable status string with all parallel active anime tasks."""
        if not self.active_tasks_by_anime:
            self.is_processing = False
            self.current_task_info = "Idle (Standing by for new episodes)"
        else:
            self.is_processing = True
            self.current_task_info = " ⚡ ".join(self.active_tasks_by_anime.values())

    def _get_rename_lock(self, bot_username: str) -> asyncio.Lock:
        key = bot_username.lower().strip()
        if key not in self.rename_bot_locks:
            self.rename_bot_locks[key] = asyncio.Lock()
        return self.rename_bot_locks[key]

    def _get_main_post_lock(self, source_id: int) -> asyncio.Lock:
        """Returns a dedicated lock per anime so Solo Leveling and Demon Slayer post independently."""
        if source_id not in self.main_post_locks:
            self.main_post_locks[source_id] = asyncio.Lock()
        return self.main_post_locks[source_id]

    # =========================================================================
    # 1. START WORKER & ATTACH SMART LISTENERS TO USERBOT & CONTROLLER BOT
    # =========================================================================
    async def start_worker(self, user_app, bot_app):
        """Initializes listeners and starts the multi-channel parallel worker engine."""
        self.user_app = user_app
        self.bot_app = bot_app

        me = await self.user_app.get_me()
        self.user_id = me.id
        self.user_username = (me.username or "").lower()

        bot_me = await self.bot_app.get_me()
        self.bot_id = bot_me.id
        self.bot_username = bot_me.username

        print(f"[Worker Ready] Userbot: {me.first_name} ({self.user_id}) | Uploader Bot: @{self.bot_username}")

        # Listen to all incoming and edited messages on the Userbot (Groups + Bot DMs)
        @self.user_app.on_message(filters.incoming, group=-1)
        async def _master_incoming_router(client, message):
            await self._handle_incoming_message(message)

        @self.user_app.on_edited_message(filters.incoming, group=-1)
        async def _master_edited_router(client, message):
            await self._handle_incoming_message(message)

        # Bridge Receiver on Controller Bot (Receives final video from Userbot via DM)
        @self.bot_app.on_message(filters.private, group=-1)
        async def _bot_bridge_receiver(client, message):
            if message.chat and message.chat.id == self.user_id:
                if message.video or message.document:
                    if self.active_bridge_waiter and not self.active_bridge_waiter.done():
                        self.active_bridge_waiter.set_result(message)

        report_task = asyncio.create_task(self._daily_report_loop())
        self._bg_tasks.add(report_task)
        report_task.add_done_callback(self._bg_tasks.discard)

        resume_task = asyncio.create_task(self.resume_after_restart())
        self._bg_tasks.add(resume_task)
        resume_task.add_done_callback(self._bg_tasks.discard)

        print(
            "[Worker Started] Multi-Channel Parallel Engine, 12h Auto-Edit Main Poster "
            "& Auto-Sticker Divider Active!"
        )

    # =========================================================================
    # 2. LIVE TARGET CHANNEL UPLOADING PROGRESS BAR (AUTO-DELETE)
    # =========================================================================
    @staticmethod
    def _build_progress_bar_text(quality_label: str, percent: float) -> str:
        """
        Builds the live uploading status bar for the Target Channel:
        📤 Uploading 1080p
        ███████░░░░░ 70.9%
        """
        total_blocks = 12
        filled_blocks = int(round((percent / 100.0) * total_blocks))
        filled_blocks = max(1, min(total_blocks, filled_blocks))
        empty_blocks = total_blocks - filled_blocks

        bar = ("█" * filled_blocks) + ("░" * empty_blocks)
        return f"📤 **Uploading {quality_label}**\n`{bar}` **{percent:.1f}%**"

    async def _animate_channel_progress(self, status_msg, quality_label: str, stop_event: asyncio.Event):
        """Smoothly updates the progress percentage in the Target Channel until the upload completes."""
        stages = [24.5, 42.8, 58.3, 70.9, 83.4, 91.2, 96.8]
        idx = 0

        while not stop_event.is_set() and idx < len(stages):
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=3.5)
                break
            except asyncio.TimeoutError:
                pass

            if stop_event.is_set():
                break

            pct = stages[idx]
            idx += 1
            try:
                await status_msg.edit_text(
                    self._build_progress_bar_text(quality_label, pct),
                    parse_mode=ParseMode.MARKDOWN
                )
            except MessageNotModified:
                pass
            except FloodWait as e:
                await asyncio.sleep(e.value)
            except Exception:
                break

    async def _start_channel_progress(self, target_chat_id: int, quality: str):
        """Sends the initial 'Uploading <Quality>' message to the Target Channel and starts animation."""
        quality_label = quality if (quality and quality.lower() != "unknown") else "Episode"
        if not db.get_progress_bar():
            return None  # switched off in Settings -> Upload
        try:
            try:
                await self.bot_app.get_chat(target_chat_id)
            except Exception:
                pass

            initial_text = self._build_progress_bar_text(quality_label, 12.4)
            status_msg = await self.bot_app.send_message(
                chat_id=target_chat_id,
                text=initial_text,
                parse_mode=ParseMode.MARKDOWN
            )
            stop_event = asyncio.Event()
            anim_task = asyncio.create_task(
                self._animate_channel_progress(status_msg, quality_label, stop_event)
            )
            handle = {
                "msg": status_msg,
                "stop_event": stop_event,
                "task": anim_task,
                "quality_label": quality_label
            }
            self._progress_handles.add(id(handle))
            handle["_id"] = id(handle)
            self._progress_by_id[id(handle)] = handle
            return handle
        except Exception as e:
            print(f"[Channel Progress Info] Could not post progress bar in {target_chat_id}: {e}")
            return None

    async def _stop_and_delete_channel_progress(self, progress_handle):
        """Stops the progress animation and immediately deletes the status message from Target Channel."""
        if not progress_handle:
            return
        self._progress_handles.discard(progress_handle.get("_id"))
        self._progress_by_id.pop(progress_handle.get("_id"), None)

        try:
            progress_handle["stop_event"].set()
            if progress_handle.get("task"):
                progress_handle["task"].cancel()
        except Exception:
            pass

        try:
            await progress_handle["msg"].delete()
        except Exception as e:
            print(f"[Channel Progress Delete Info] {e}")

    # =========================================================================
    # 3. MULTI-CHANNEL PARALLEL QUEUE & PER-ANIME WORKER LOOP
    # =========================================================================
    async def enqueue_episode(self, message, anime_cfg: dict, notify: bool = True) -> str:
        """
        Validates incoming source messages and dispatches them to a dedicated
        per-anime queue so multiple anime channels upload in parallel without blocking each other.
        """
        source_id = int(anime_cfg["source_id"])
        fresh_cfg = db.get_anime(source_id) or anime_cfg

        custom_tag = db.get_tag()
        parsed_info = parser.parse_telegram_message(
            message=message,
            anime_title=fresh_cfg["title"],
            default_season=fresh_cfg["season"],
            custom_tag=custom_tag,
            episode_offset=int(fresh_cfg.get("offset", 0) or 0),
            name_template=db.get_filename_template()
        )

        quality = parsed_info.get("quality", "Unknown")
        ep_num = parsed_info.get("episode", "00")
        season_str = parsed_info.get("season", fresh_cfg["season"])

        # Unique Episode Key: SourceID_Season_Episode_Quality
        ep_key = f"{source_id}_{season_str}_E{ep_num}_{quality}"

        # 0. Ignore keywords / minimum file size (Pro filters, both OFF by default)
        ignore_reason = self._ignore_reason(message, parsed_info)
        if ignore_reason:
            self.total_skipped += 1
            db.stats_add("skipped")
            print(f"[Ignore Filter] Skipped: {parsed_info['file_name']} ({ignore_reason})")
            return "skipped_filter"

        # 1. Quality Filter Check (this anime's own list first, else the global list)
        if not db.is_quality_allowed(quality, fresh_cfg.get("qualities")):
            self.total_skipped += 1
            db.stats_add("skipped")
            print(f"[Quality Filter] Skipped: {parsed_info['file_name']} (Resolution {quality} not allowed)")
            return "skipped_quality"

        # 2. Duplicate Episode Blocker Check
        if ep_num != "00" and (db.is_duplicate_ep(ep_key) or ep_key in self.pending_keys):
            self.total_skipped += 1
            db.stats_add("skipped")
            print(f"[Duplicate Blocker] Skipped: {parsed_info['file_name']} (Already uploaded or queued)")
            return "skipped_duplicate"

        if ep_num != "00":
            self.pending_keys.add(ep_key)

        task = {
            "source_msg": message,
            "anime_cfg": fresh_cfg,
            "parsed": parsed_info,
            "ep_key": ep_key,
            "added_at": time.strftime("%H:%M:%S")
        }
        try:
            chat_id_for_resume = int(message.chat.id)
            task["resume_id"] = f"{chat_id_for_resume}:{int(message.id)}"
            db.resume_add({
                "rid": task["resume_id"], "source_id": int(source_id),
                "chat_id": chat_id_for_resume, "msg_id": int(message.id),
                "file_name": parsed_info.get("file_name", "")
            })
            self._schedule_persist()
        except Exception:
            pass  # restart-safety is a bonus; never block a real episode because of it

        if source_id not in self.anime_queues:
            self.anime_queues[source_id] = asyncio.Queue()

        await self.anime_queues[source_id].put(task)

        # Spawn dedicated parallel worker task for this anime channel if not already running
        if source_id not in self.anime_worker_tasks or self.anime_worker_tasks[source_id].done():
            self.anime_worker_tasks[source_id] = asyncio.create_task(
                self._anime_worker_loop(source_id)
            )

        anime_q_size = self.anime_queues[source_id].qsize()
        total_q_size = self.queue.qsize()
        print(
            f"[Parallel Queue Added] {parsed_info['file_name']} | "
            f"Anime Queue: #{anime_q_size} | Total Queued: #{total_q_size}"
        )

        if notify:
            pic_info = db.get_anime_post_pic(source_id)
            has_pic = "Set ✅" if (pic_info.get("file_id") or pic_info.get("msg_id")) else "Default"
            await self._notify_owner(
                "📥 **𝐍𝐄𝐖 𝐄𝐏𝐈𝐒𝐎𝐃𝐄 𝐀𝐃𝐃𝐄𝐃 𝐓𝐎 𝐐𝐔𝐄𝐔𝐄**\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"╭ 🎬 **Anime:** `{fresh_cfg['title']}`\n"
                f"├ 🏷 **Target Name:** `{parsed_info['file_name']}`\n"
                f"├ 🎞 **Quality:** `{quality}`\n"
                f"├ 🖼 **Poster / Post Pic:** `{has_pic}`\n"
                f"├ ⚙️ **Mode:** `{fresh_cfg['mode']}`\n"
                f"╰ 📊 **Anime Queue Pos:** `#{anime_q_size}` (Total: `#{total_q_size}`)",
                "info"
            )

        return "added"

    async def _anime_worker_loop(self, source_id: int):
        """Dedicated worker loop for a single anime channel (runs in parallel with other anime channels)."""
        q = self.anime_queues[source_id]
        while True:
            task = await q.get()

            # /pause and Quiet Hours: put the episode back at the FRONT of the queue and wait, so it
            # stays visible in /qlist, can be removed with /qremove and is cleared by /clear_queue.
            if self.paused or self._in_quiet_hours():
                q._queue.appendleft(task)
                await self._wait_until_allowed(source_id)
                continue

            parsed = task["parsed"]
            anime_cfg = db.get_anime(source_id) or task["anime_cfg"]
            task["anime_cfg"] = anime_cfg
            ep_key = task.get("ep_key")
            requeued = False

            try:
                self.active_tasks_by_anime[source_id] = f"{anime_cfg['title']} ({parsed.get('quality', 'EP')})"
                self._refresh_status_summary()
                print(f"\n[Parallel Task Start | {anime_cfg['title']}] ---> {parsed['file_name']}")

                success = await self._execute_task_pipeline(task)
                retry = (not success) and self._can_retry(task)
                if not retry:
                    db.resume_remove(task.get("resume_id"))  # finished (ok or failed) -> not "waiting" any more

                if success:
                    self.total_completed += 1
                    if ep_key and "_E00_" not in ep_key:
                        await db.mark_ep_completed(ep_key)
                    db.stats_add("completed", anime_cfg.get("title"))
                    await self._clear_failure(task)
                    print(f"[Parallel Task Success | {anime_cfg['title']}] Uploaded: {parsed['file_name']}")
                elif retry:
                    requeued = await self._requeue_for_retry(q, task, task.get("fail_reason") or "Pipeline failed")
                else:
                    self.total_failed += 1
                    db.stats_add("failed")
                    await self._record_failure(task, anime_cfg, task.get("fail_reason") or "Pipeline failed")
                    print(f"[Parallel Task Failed | {anime_cfg['title']}] Could not complete: {parsed['file_name']}")

            except Exception as e:
                print(f"[Anime Worker Error | {source_id}] {e}")
                try:
                    if self._can_retry(task):
                        requeued = await self._requeue_for_retry(q, task, f"Error: {e}")
                    else:
                        self.total_failed += 1
                        db.stats_add("failed")
                        db.resume_remove(task.get("resume_id"))
                        await self._record_failure(task, anime_cfg, f"Error: {e}")
                except Exception:
                    pass
            finally:
                if ep_key and not requeued:
                    self.pending_keys.discard(ep_key)
                cooldown = db.get_cooldown() + (self.retry_delay if requeued else 0)
                self.active_tasks_by_anime[source_id] = f"{anime_cfg['title']} (Cooldown {cooldown}s)"
                self._refresh_status_summary()
                await asyncio.sleep(cooldown)
                self.active_tasks_by_anime.pop(source_id, None)
                self._refresh_status_summary()
                q.task_done()

    def _can_retry(self, task: dict) -> bool:
        """Auto-Retry (Settings -> Upload): a failed episode goes back to the end of the queue N times first."""
        return int(task.get("retries", 0)) < db.get_auto_retry() and not task.get("no_retry")

    async def _requeue_for_retry(self, q, task: dict, reason: str) -> bool:
        task["retries"] = int(task.get("retries", 0)) + 1
        task.pop("fail_reason", None)
        q.put_nowait(task)
        name = (task.get("parsed") or {}).get("file_name", "?")
        print(f"[Auto-Retry] {name} -> attempt {task['retries'] + 1}/{db.get_auto_retry() + 1} ({reason})")
        try:
            await self._notify_owner(
                f"🔁 **Auto-Retry {task['retries']}/{db.get_auto_retry()}**\n`{name}`\n⚠️ {reason}", "info"
            )
        except Exception:
            pass
        return True

    # =========================================================================
    # 4. MASTER PIPELINE (UPLOAD + STICKER DIVIDER + 12H MAIN CHANNEL POST)
    # =========================================================================
    async def _execute_task_pipeline(self, task: dict) -> bool:
        """
        Executes Leech/Rename workflow with a live 'Uploading <Quality>' bar in the Target Channel,
        posts the Auto-Sticker Divider after every 3 qualities, and creates/edits the Main Channel post.
        """
        source_msg = task["source_msg"]
        anime_cfg = task["anime_cfg"]
        parsed = task["parsed"]
        mode = anime_cfg["mode"]
        new_filename = parsed["file_name"]
        quality = parsed.get("quality", "Unknown")
        source_id = int(anime_cfg["source_id"])
        target_chat_id = int(anime_cfg["target_id"])

        thumb_msg_id = db.get_anime_thumb(source_id)
        current_media_msg = source_msg

        # Start live "📤 Uploading <Quality>" progress bar in Target Channel
        progress_handle = await self._start_channel_progress(target_chat_id, quality)

        try:
            # STEP A: AUTO-LEECH WITH DUAL GROUP + BOT DM RECEIVER
            if mode in ["leech_only", "leech_rename"]:
                self.active_tasks_by_anime[source_id] = f"Leeching {anime_cfg['title']} ({quality})"
                self._refresh_status_summary()
                leeched_msg = await self.process_with_leech_fallback(current_media_msg, new_filename)
                if not leeched_msg:
                    task["fail_reason"] = "Leech failed in all groups"
                    await self._notify_owner(
                        "❌ **𝐋𝐄𝐄𝐂𝐇 𝐅𝐀𝐈𝐋𝐄𝐃 𝐈𝐍 𝐀𝐋𝐋 𝐆𝐑𝐎𝐔𝐏𝐒**\n"
                        "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"╭ 🎬 **Anime:** `{anime_cfg['title']}`\n"
                        f"├ 📂 **File:** `{new_filename}`\n"
                        f"╰ ⚠️ **Reason:** All configured public leech groups timed out or returned an error.",
                        "error"
                    )
                    return False
                current_media_msg = leeched_msg

            # STEP B: AUTO-RENAME + PER-ANIME THUMBNAIL SYNC + FORCE-JOIN BYPASS
            if mode in ["rename_only", "leech_rename"]:
                self.active_tasks_by_anime[source_id] = f"Renaming {anime_cfg['title']} ({quality})"
                self._refresh_status_summary()
                rename_diag = {}
                renamed_msg = await self.process_with_rename_fallback(
                    media_msg=current_media_msg,
                    new_filename=new_filename,
                    thumb_msg_id=thumb_msg_id,
                    anime_title=anime_cfg["title"],
                    diag=rename_diag
                )
                if not renamed_msg:
                    task["fail_reason"] = "Rename failed in all bots"
                    # WHY: no bot configured / the file could not be handed to the bot (and the Telegram error) /
                    # where exactly the button flow got stuck
                    why = str(rename_diag.get("trace") or "no details were recorded").replace("`", "'")[:1500]
                    await self._notify_owner(
                        "❌ **𝐑𝐄𝐍𝐀𝐌𝐄 𝐅𝐀𝐈𝐋𝐄𝐃 𝐈𝐍 𝐀𝐋𝐋 𝐁𝐎𝐓𝐒**\n"
                        "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"╭ 🎬 **Anime:** `{anime_cfg['title']}`\n"
                        f"├ 📂 **File:** `{new_filename}`\n"
                        f"├ ⚠️ **Reason:** All configured rename bots failed or timed out.\n"
                        f"├ 🔍 **Details:** `{why}`\n"
                        f"╰ 🧩 **Build:** `{RENAME_FLOW_BUILD}`",
                        "error"
                    )
                    return False
                current_media_msg = renamed_msg

            # STEP C: FINAL UPLOAD VIA CONTROLLER BOT TO TARGET CHANNEL
            self.active_tasks_by_anime[source_id] = f"Uploading {anime_cfg['title']} ({quality})"
            self._refresh_status_summary()
            uploaded_msg = await self.upload_to_target_channel(
                media_msg=current_media_msg,
                target_chat_id=target_chat_id,
                clean_filename=new_filename,
                caption_vars={
                    "title": anime_cfg.get("title", ""),
                    "season": parsed.get("season", ""),
                    "episode": parsed.get("episode", ""),
                    "quality": quality,
                    "tag": db.get_tag()
                },
                caption_override=(anime_cfg.get("video_caption") or None)
            )

            # Immediately delete the "Uploading <Quality>" status message once uploaded
            await self._stop_and_delete_channel_progress(progress_handle)
            progress_handle = None

            if uploaded_msg:
                # STEP D: AUTO-STICKER DIVIDER (this anime's own sticker / interval, else the global one)
                await self._check_and_send_sticker_divider(target_chat_id, source_id, task=task)

                # STEP E: 12-HOUR SMART AUTO-POST / AUTO-EDIT IN MAIN CHANNEL WITH PICTURE & 3 BUTTONS
                main_post_status = await self._sync_main_channel_post(
                    anime_cfg=anime_cfg,
                    parsed=parsed,
                    uploaded_msg=uploaded_msg
                )

                await self._notify_owner(
                    "✅ **𝐄𝐏𝐈𝐒𝐎𝐃𝐄 𝐔𝐏𝐋𝐎𝐀𝐃𝐄𝐃 𝐒𝐔𝐂𝐂𝐄𝐒𝐒𝐅𝐔𝐋𝐋𝐘**\n"
                    "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"╭ 🎬 **Anime:** `{anime_cfg['title']}`\n"
                    f"├ 📂 **Final File:** `{new_filename}`\n"
                    f"├ 🎞 **Quality:** `{quality}`\n"
                    f"├ 🖼 **Custom Poster:** `{'Applied ✅' if thumb_msg_id else 'Default'}`\n"
                    f"├ 🌟 **Main Channel Post:** `{main_post_status}`\n"
                    f"╰ 📢 **Target Chat ID:** `{target_chat_id}`",
                    "success"
                )
                return True
            task["fail_reason"] = "Upload to target channel failed"
            return False

        finally:
            if progress_handle:
                await self._stop_and_delete_channel_progress(progress_handle)

    # =========================================================================
    # 5. AUTO-STICKER DIVIDER ENGINE  (v5)
    #    4 modes (Sticker Center in the bot):
    #      episode  = ONE sticker after the LAST quality of every episode   (default)
    #      count    = after every N uploaded videos
    #      quality  = right after a chosen quality (e.g. after 1080p)
    #      off
    #    Every decision is logged ("[Sticker] ... -> SEND/SKIP/WAIT: reason") and kept in `sticker_log`.
    # =========================================================================
    @staticmethod
    def _episode_group(ep_key) -> str:
        """'<source>_<season>_E<ep>_<quality>' -> '<source>_<season>_E<ep>' (None when the episode is unknown)."""
        if not ep_key or "_" not in ep_key:
            return None
        group = ep_key.rsplit("_", 1)[0]
        return None if group.endswith("_E00") else group

    def _sticker_expected_set(self, source_id, cfg: dict) -> set:
        """Qualities that make one episode 'complete': the sticker's own list, else the anime's filter, else the global filter."""
        quals = list(cfg.get("expected") or [])
        if not quals:
            info = db.get_anime(source_id) if source_id is not None else None
            if info and info.get("qualities"):
                quals = list(info["qualities"])
        if not quals:
            quals = db.get_qualities()
        return {str(q).lower() for q in quals if q and str(q).upper() != "ALL"}

    def _auto_sticker_interval(self, source_id=None) -> int:
        """Number of qualities that make an episode complete (3 when nothing is configured)."""
        expected = self._sticker_expected_set(source_id, db.get_sticker(source_id))
        return max(1, len(expected)) if expected else 3

    def _pending_same(self, source_id, group) -> bool:
        q = self.anime_queues.get(int(source_id)) if source_id is not None else None
        return bool(q) and any(self._episode_group(t.get("ep_key")) == group for t in list(q._queue))

    def _pending_other(self, source_id, group) -> bool:
        q = self.anime_queues.get(int(source_id)) if source_id is not None else None
        return bool(q) and any(self._episode_group(t.get("ep_key")) != group for t in list(q._queue))

    def _sticker_log_add(self, source_id, group, quality, mode, act, why, rnd=None):
        info = db.get_anime(source_id) if source_id is not None else None
        title = (info or {}).get("title", str(source_id))
        ep = group.rsplit("_", 1)[-1] if group else "E??"
        entry = {
            "t": time.strftime("%H:%M:%S"), "anime": title, "ep": ep, "q": quality or "?",
            "mode": mode, "act": act, "why": why, "round": list((rnd or {}).get("q", [])),
        }
        self.sticker_log.append(entry)
        print(f"[Sticker] {title} {ep} {quality or '?'} | mode={mode} round={entry['round']} -> {act.upper()}: {why}")

    def _sticker_decide(self, source_id, group, quality: str, cfg: dict) -> dict:
        """Pure decision (no sending). Returns {"act": send|skip|wait, "why": text, "round": round-or-None}."""
        mode = cfg["mode"]
        quality = quality or "Unknown"
        if mode == "off":
            return {"act": "skip", "why": "sticker mode is OFF", "round": None}

        if mode == "quality":
            want = (cfg.get("quality") or "").strip().lower()
            if not want:
                return {"act": "skip", "why": "no quality chosen (Sticker Center -> When)", "round": None}
            if quality.lower() == want:
                return {"act": "send", "why": f"{quality} uploaded (chosen quality)", "round": None}
            return {"act": "skip", "why": f"waiting for {want} (this was {quality})", "round": None}

        if mode == "count" or not group:
            n = int(cfg.get("interval") or 0) if mode == "count" else 0
            if n <= 0:
                n = self._auto_sticker_interval(source_id)
            key = str(source_id)
            cur = db.get_sticker_count(key) + 1
            if cur >= n:
                db.set_sticker_count(key, 0)
                return {"act": "send", "why": f"{n} videos reached", "round": None}
            db.set_sticker_count(key, cur)
            return {"act": "skip", "why": f"{cur}/{n} videos so far" + ("" if mode == "count" else " (episode number unknown)"), "round": None}

        # ---- mode "episode" (episode number known) ----
        rnd = db.ep_round_record(group, quality)
        done = {x.lower() for x in rnd["q"]}
        expected = self._sticker_expected_set(source_id, cfg)
        if expected and expected <= done:
            return {"act": "send", "why": f"all qualities uploaded ({', '.join(rnd['q'])})", "round": rnd}
        if self._pending_same(source_id, group):
            return {"act": "skip", "why": "more qualities of this episode are still in the queue", "round": rnd}
        if self._resuming:
            return {"act": "wait", "why": "queue is being restored after a restart", "round": rnd}
        if self._pending_other(source_id, group):
            return {"act": "send", "why": "episode finished (the next episode is already queued)", "round": rnd}
        if int(cfg.get("grace") or 0) <= 0:
            return {"act": "send", "why": "no more qualities of this episode in the queue", "round": rnd}
        return {"act": "wait", "why": f"nothing else queued - waiting {cfg['grace']}s for another quality", "round": rnd}

    async def _check_and_send_sticker_divider(self, target_chat_id: int, source_id: int = None, task: dict = None):
        """Called after every successful upload. Decides (and logs) whether the divider sticker is sent now."""
        cfg = db.get_sticker(source_id)
        if cfg["mode"] == "off":
            return
        ep_key = (task or {}).get("ep_key") or ""
        quality = ((task or {}).get("parsed") or {}).get("quality") or (ep_key.rsplit("_", 1)[-1] if "_" in ep_key else "")
        group = self._episode_group(ep_key)
        if group:  # a newer upload of the same episode takes over from any waiting timer
            old = self._sticker_timers.pop(group, None)
            if old and not old.done():
                old.cancel()
        if not (cfg.get("msg_id") or cfg.get("file_id")):
            self._sticker_log_add(source_id, group, quality, cfg["mode"], "skip", "no sticker set for this anime / globally")
            return

        decision = self._sticker_decide(source_id, group, quality, cfg)
        self._sticker_log_add(source_id, group, quality, cfg["mode"], decision["act"], decision["why"], decision.get("round"))
        if decision["act"] == "send":
            await self._send_sticker_now(target_chat_id, cfg, group)
        elif decision["act"] == "wait" and group:
            delay = max(20, int(cfg.get("grace") or 0)) if self._resuming else int(cfg.get("grace") or 0)
            self._start_sticker_timer(target_chat_id, source_id, group, delay)
        self._schedule_persist()

    def _start_sticker_timer(self, target_chat_id: int, source_id: int, group: str, delay: float):
        async def _run():
            try:
                await asyncio.sleep(max(1, delay))
                rnd = db.ep_round_get(group)
                if not rnd or rnd.get("sent") or not db.get_anime(source_id):
                    return
                if self._pending_same(source_id, group):
                    return  # another quality was queued meanwhile: ITS upload decides
                cfg = db.get_sticker(source_id)
                if cfg["mode"] != "episode" or not (cfg.get("msg_id") or cfg.get("file_id")):
                    return
                self._sticker_log_add(source_id, group, "-", "episode", "send", f"waited {int(delay)}s, no more qualities came", rnd)
                await self._send_sticker_now(target_chat_id, cfg, group)
                self._schedule_persist()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"[Sticker Timer Warning] {e}")
            finally:
                if self._sticker_timers.get(group) is asyncio.current_task():
                    self._sticker_timers.pop(group, None)

        task = asyncio.get_running_loop().create_task(_run())
        self._sticker_timers[group] = task

    async def _send_sticker_now(self, chat_id: int, cfg: dict, group: str = None) -> bool:
        """Sends the divider sticker (file id first, copy from the DB channel as second chance)."""
        sent = False
        if cfg.get("file_id"):
            try:
                await self.bot_app.send_sticker(chat_id=chat_id, sticker=cfg["file_id"])
                sent = True
            except Exception as e:
                print(f"[Sticker Warning] file_id send failed in {chat_id}: {e}")
        if not sent and cfg.get("msg_id") and Config.DB_CHANNEL_ID:
            try:
                await self.bot_app.copy_message(
                    chat_id=chat_id, from_chat_id=Config.DB_CHANNEL_ID, message_id=int(cfg["msg_id"])
                )
                sent = True
            except Exception as e:
                print(f"[Sticker Warning] copy from DB channel failed in {chat_id}: {e}")
        if sent:
            if group:
                db.ep_round_mark_sent(group)
            print(f"[Sticker Divider] Posted {cfg.get('scope', 'global')} sticker in {chat_id}")
        return sent

    async def send_sticker_test(self, chat_id: int, source_id=None) -> str:
        """Panel button: sends the sticker once to `chat_id` so you can check it works. Returns a status text."""
        cfg = db.get_sticker(source_id)
        if not (cfg.get("msg_id") or cfg.get("file_id")):
            return "No sticker is set yet."
        ok = await self._send_sticker_now(chat_id, cfg, None)
        return "Sticker sent ✅" if ok else "Could not send the sticker (see logs) ❌"

    # =========================================================================
    # 6. MAIN CHANNEL AUTO-POST ENGINE (12-HOUR AUTO-EDIT + GUARANTEED PICTURE)
    # =========================================================================
    async def _fetch_anilist_genres(self, anime_title: str, fallback_genres: str) -> str:
        """Automatically fetches real anime genres from AniList if default genres are unchanged."""
        if fallback_genres and fallback_genres != "Action, Adventure, Fantasy":
            return fallback_genres

        clean_title = re.sub(r"(?i)\b(season\s*\d+|s\d+|part\s*\d+|cour\s*\d+)\b", "", anime_title).strip()
        if not clean_title:
            clean_title = anime_title

        if clean_title.lower() in self.genres_cache:
            return self.genres_cache[clean_title.lower()]

        def _sync_query():
            url = "https://graphql.anilist.co"
            query = """
            query ($search: String) {
              Media (search: $search, type: ANIME) {
                genres
              }
            }
            """
            payload = json.dumps({"query": query, "variables": {"search": clean_title}}).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=payload,
                headers={"Content-Type": "application/json", "Accept": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                genres_list = ((data.get("data") or {}).get("Media") or {}).get("genres") or []
                if genres_list:
                    return ", ".join(genres_list[:5])
            return None

        try:
            fetched = await asyncio.to_thread(_sync_query)
            if fetched:
                self.genres_cache[clean_title.lower()] = fetched
                return fetched
        except Exception:
            pass

        return fallback_genres or "Action, Adventure, Fantasy"

    @staticmethod
    def _sort_qualities(qualities: list) -> list:
        order_map = {"144p": 1, "240p": 2, "360p": 3, "480p": 4, "720p": 5, "1080p": 6, "2160p": 7, "4k": 8}
        unique = []
        for q in qualities:
            if q and q.lower() != "unknown" and q not in unique:
                unique.append(q)
        return sorted(unique, key=lambda x: order_map.get(x.lower(), 99))

    @staticmethod
    def _format_episodes_display(episodes: list) -> str:
        """
        Formats the episode number(s) cleanly for the 12-hour active post:
        - Single episode (e.g. ['05']) -> '05'
        - Multiple episodes within 12 hours (e.g. ['03', '04']) -> '03 & 04'
        """
        clean_eps = []
        for e in episodes:
            val = str(e).strip()
            if val and val not in clean_eps:
                clean_eps.append(val)

        if not clean_eps:
            return "01"

        try:
            clean_eps.sort(key=lambda x: int(re.sub(r"\D", "", x) or 0))
        except Exception:
            pass

        if len(clean_eps) == 1:
            return clean_eps[0]
        return f"{clean_eps[0]} & {clean_eps[-1]}"

    @staticmethod
    def _format_season_display(season_str: str) -> str:
        """Formats 'S04' into 'S - 04' to match the official Main Channel post design."""
        m = re.match(r"^[Ss](\d+)$", season_str.strip())
        if m:
            return f"S - {int(m.group(1)):02d}"
        return season_str

    async def _build_target_post_link(self, target_chat_id: int, message_id: int) -> str:
        """Builds a direct Telegram link to the uploaded episode in the Target Channel."""
        try:
            chat = await self.bot_app.get_chat(target_chat_id)
            if getattr(chat, "username", None):
                return f"https://t.me/{chat.username}/{message_id}"
        except Exception:
            pass

        clean_cid = str(target_chat_id)
        if clean_cid.startswith("-100"):
            clean_cid = clean_cid[4:]
        elif clean_cid.startswith("-"):
            clean_cid = clean_cid[1:]
        return f"https://t.me/c/{clean_cid}/{message_id}"

    async def _resolve_post_picture(self, source_id: int) -> tuple:
        """
        Guarantees the anime's post picture is available for Main Channel posting.
        Returns (pic_file_id, pic_msg_id). If only pic_msg_id exists in DB_CHANNEL_ID,
        fetches the photo message once and caches its file_id permanently!
        """
        pic_info = db.get_anime_post_pic(source_id)
        pic_file_id = pic_info.get("file_id")
        pic_msg_id = pic_info.get("msg_id")

        if not pic_file_id and pic_msg_id and Config.DB_CHANNEL_ID:
            try:
                cloud_msg = await self.bot_app.get_messages(Config.DB_CHANNEL_ID, int(pic_msg_id))
                if cloud_msg and cloud_msg.photo:
                    pic_file_id = cloud_msg.photo.file_id
                    await db.set_anime_post_pic(source_id, pic_msg_id=int(pic_msg_id), pic_file_id=pic_file_id)
            except Exception as e:
                print(f"[Post Pic Resolve Info] {e}")

        return pic_file_id, pic_msg_id

    async def _send_new_main_post_with_pic(
        self,
        main_channel_id,
        source_id: int,
        caption_html: str,
        reply_markup: InlineKeyboardMarkup
    ):
        """
        Sends a brand new Main Channel post with the anime's picture on top.
        Uses 3-layer fallback (Direct file_id -> DB Channel Copy -> Download & Upload)
        so the picture never fails to appear!
        """
        pic_file_id, pic_msg_id = await self._resolve_post_picture(source_id)

        # Layer 1: Direct send_photo via cached file_id (Fastest & 100% reliable)
        if pic_file_id:
            try:
                msg = await self.bot_app.send_photo(
                    chat_id=main_channel_id,
                    photo=pic_file_id,
                    caption=caption_html,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup
                )
                return msg, True
            except Exception as e:
                print(f"[Main Post Layer 1 Photo Warning] {e}")

        # Layer 2: Copy photo message from DB_CHANNEL_ID
        if pic_msg_id and Config.DB_CHANNEL_ID:
            try:
                msg = await self.bot_app.copy_message(
                    chat_id=main_channel_id,
                    from_chat_id=Config.DB_CHANNEL_ID,
                    message_id=int(pic_msg_id),
                    caption=caption_html,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup
                )
                return msg, True
            except Exception as e:
                print(f"[Main Post Layer 2 Copy Warning] {e}")

            # Layer 3: Download photo from DB_CHANNEL_ID and re-upload as photo
            try:
                cloud_msg = await self.bot_app.get_messages(Config.DB_CHANNEL_ID, int(pic_msg_id))
                if cloud_msg and (cloud_msg.photo or cloud_msg.document):
                    dl_path = await self.bot_app.download_media(cloud_msg, file_name=f"post_pic_{source_id}.jpg")
                    if dl_path and os.path.exists(dl_path):
                        msg = await self.bot_app.send_photo(
                            chat_id=main_channel_id,
                            photo=dl_path,
                            caption=caption_html,
                            parse_mode=ParseMode.HTML,
                            reply_markup=reply_markup
                        )
                        if msg and msg.photo:
                            await db.set_anime_post_pic(source_id, pic_msg_id=int(pic_msg_id), pic_file_id=msg.photo.file_id)
                        os.remove(dl_path)
                        return msg, True
            except Exception as e:
                print(f"[Main Post Layer 3 Download Warning] {e}")

        # Fallback if the user has not set any picture for this anime yet
        msg = await self.bot_app.send_message(
            chat_id=main_channel_id,
            text=caption_html,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
            disable_web_page_preview=True
        )
        return msg, False

    async def _sync_main_channel_post(self, anime_cfg: dict, parsed: dict, uploaded_msg) -> str:
        """
        12-Hour Smart Single-Post Auto-Edit Engine:
        - Each anime has its own independent lock so Solo Leveling and Demon Slayer post separately.
        - Within 12 hours, new qualities (480p, 720p, 1080p) OR new episodes (e.g. E03 & E04)
          of the SAME anime EDIT the existing Main Channel post instead of spamming new posts!
        - After 12 hours of inactivity for that anime, the next episode creates a fresh post.
        """
        main_channel_id = db.get_main_channel()
        if not main_channel_id or not db.get_auto_post():
            return "Disabled (Set via /set_main_channel)"

        source_id = int(anime_cfg["source_id"])
        target_chat_id = int(anime_cfg["target_id"])
        anime_lock = self._get_main_post_lock(source_id)

        async with anime_lock:
            fresh_cfg = db.get_anime(source_id) or anime_cfg
            season_raw = parsed.get("season", fresh_cfg["season"])
            ep_num = parsed.get("episode", "01")
            quality = parsed.get("quality", "720p")

            # Check if there is an active Main Channel post for this anime within the last 12 hours
            active_record = db.get_active_anime_main_post(source_id)

            if active_record:
                episodes = active_record.get("episodes", [])
                qualities = active_record.get("qualities", [])
                first_target_msg_id = active_record.get("target_msg_id") or uploaded_msg.id
                created_at = active_record.get("created_at", time.time())
            else:
                episodes = []
                qualities = []
                first_target_msg_id = uploaded_msg.id
                created_at = time.time()

            if ep_num and ep_num != "00" and ep_num not in episodes:
                episodes.append(ep_num)
            elif not episodes:
                episodes.append(ep_num)

            if quality and quality.lower() != "unknown":
                qualities.append(quality)
            qualities = self._sort_qualities(qualities)

            ep_display = self._format_episodes_display(episodes)
            quality_str = ", ".join(qualities) if qualities else "480p, 720p, 1080p"

            auto_episode_link = await self._build_target_post_link(target_chat_id, first_target_msg_id)

            # Resolve per-anime custom button links or fallback to global links
            global_btns = db.get_global_buttons()
            watch_text = global_btns["watch_text"]
            news_text = global_btns["news_text"]
            backup_text = global_btns["backup_text"]

            custom_watch_url = (fresh_cfg.get("watch_url") or "AUTO").strip()
            if not custom_watch_url or custom_watch_url.upper() == "AUTO":
                watch_url = auto_episode_link
            else:
                watch_url = custom_watch_url

            news_url = (fresh_cfg.get("news_url") or global_btns["news_url"] or "https://t.me/FlyTon_Anime").strip()
            backup_url = (fresh_cfg.get("backup_url") or global_btns["backup_url"] or "https://t.me/FlyTon_Anime").strip()

            def _norm_url(u: str) -> str:
                if u.startswith("@"):
                    return f"https://t.me/{u[1:]}"
                if not u.startswith(("http://", "https://", "tg://")):
                    return f"https://t.me/{u}"
                return u

            watch_url = _norm_url(watch_url)
            news_url = _norm_url(news_url)
            backup_url = _norm_url(backup_url)

            # 3 coloured buttons (default: all RED) - colours are set with /set_btn_colors
            reply_markup = build_main_post_markup(
                watch_text, watch_url,
                news_text, news_url,
                backup_text, backup_url,
                db.get_post_btn_colors()
            )

            genres_str = await self._fetch_anilist_genres(
                fresh_cfg["title"],
                fresh_cfg.get("genres", "Action, Adventure, Fantasy")
            )
            audio_str = fresh_cfg.get("audio", "Hindi [Dual Audio]")
            part_raw = (fresh_cfg.get("part_label") or "").strip()
            part_str = f" | [{part_raw}]" if part_raw and not part_raw.startswith("|") else (f" {part_raw}" if part_raw else "")
            season_display = self._format_season_display(season_raw)
            tag_str = db.get_tag()

            template = fresh_cfg.get("post_template") or db.get_post_caption_template()
            try:
                caption_html = template.format(
                    title=html.escape(str(fresh_cfg["title"])),
                    season=html.escape(str(season_display)),
                    raw_season=html.escape(str(season_raw)),
                    episode=html.escape(str(ep_display)),
                    part=html.escape(str(part_str)),
                    audio=html.escape(str(audio_str)),
                    quality=html.escape(str(quality_str)),
                    genres=html.escape(str(genres_str)),
                    tag=html.escape(str(tag_str)),
                    status=html.escape(str(fresh_cfg.get("status") or "")),
                    next_ep=html.escape(str(fresh_cfg.get("next_ep") or ""))
                )
            except Exception as fmt_err:
                print(f"[Post Template Format Warning] {fmt_err}, using default template.")
                caption_html = (
                    f"<blockquote><b>➲ {html.escape(str(fresh_cfg['title']))} ({html.escape(str(season_display))})</b></blockquote>\n"
                    "╭─────────────────────────\n"
                    f"◈ <b>Episode:</b> {html.escape(str(ep_display))}{html.escape(str(part_str))}\n"
                    f"◈ <b>Audio:</b> {html.escape(str(audio_str))}\n"
                    f"◈ <b>Quality:</b> {html.escape(str(quality_str))}\n"
                    f"◈ <b>Genres:</b> {html.escape(str(genres_str))}\n"
                    "╰─────────────────────────\n"
                    f"<blockquote><b>• Main Channel : 『{html.escape(str(tag_str))}』</b></blockquote>"
                )

            try:
                try:
                    await self.bot_app.get_chat(main_channel_id)
                except Exception:
                    pass

                # CASE 1: Active post exists within 12 hours -> EDIT existing post (No duplicate posts!)
                if active_record and active_record.get("main_msg_id"):
                    existing_main_msg_id = int(active_record["main_msg_id"])
                    has_photo = active_record.get("has_photo", False)
                    pic_file_id, _ = await self._resolve_post_picture(source_id)

                    try:
                        if has_photo:
                            # If user updated the anime's post picture, update both photo and caption
                            if pic_file_id and active_record.get("pic_file_id") and pic_file_id != active_record.get("pic_file_id"):
                                await self.bot_app.edit_message_media(
                                    chat_id=main_channel_id,
                                    message_id=existing_main_msg_id,
                                    media=InputMediaPhoto(
                                        media=pic_file_id,
                                        caption=caption_html,
                                        parse_mode=ParseMode.HTML
                                    ),
                                    reply_markup=reply_markup
                                )
                            else:
                                await self.bot_app.edit_message_caption(
                                    chat_id=main_channel_id,
                                    message_id=existing_main_msg_id,
                                    caption=caption_html,
                                    parse_mode=ParseMode.HTML,
                                    reply_markup=reply_markup
                                )
                        else:
                            # If old post had no photo but user now set a photo, replace text post with photo post
                            if pic_file_id:
                                try:
                                    await self.bot_app.delete_messages(main_channel_id, existing_main_msg_id)
                                except Exception:
                                    pass
                                sent_msg, used_photo = await self._send_new_main_post_with_pic(
                                    main_channel_id, source_id, caption_html, reply_markup
                                )
                                existing_main_msg_id = sent_msg.id
                                has_photo = used_photo
                            else:
                                await self.bot_app.edit_message_text(
                                    chat_id=main_channel_id,
                                    message_id=existing_main_msg_id,
                                    text=caption_html,
                                    parse_mode=ParseMode.HTML,
                                    reply_markup=reply_markup,
                                    disable_web_page_preview=True
                                )

                        await db.save_active_anime_main_post(source_id, {
                            "main_msg_id": existing_main_msg_id,
                            "target_msg_id": first_target_msg_id,
                            "episodes": episodes,
                            "qualities": qualities,
                            "has_photo": has_photo,
                            "pic_file_id": pic_file_id,
                            "created_at": created_at,
                            "updated_at": time.time()
                        })
                        print(
                            f"[Main Channel Auto-Edited (12h Window)] {fresh_cfg['title']} "
                            f"Ep: {ep_display} | Quality: {quality_str}"
                        )
                        return f"Edited (Ep {ep_display} | {quality_str}) ✅"

                    except MessageNotModified:
                        return f"Synced (Ep {ep_display} | {quality_str}) ✅"
                    except Exception as edit_err:
                        print(f"[Main Post Edit Info] Could not edit old post ({edit_err}), sending fresh post...")

                # CASE 2: No active post within the last 12 hours -> Create 1 new post with Picture on top
                pic_file_id, _ = await self._resolve_post_picture(source_id)
                sent_main_msg, used_photo = await self._send_new_main_post_with_pic(
                    main_channel_id=main_channel_id,
                    source_id=source_id,
                    caption_html=caption_html,
                    reply_markup=reply_markup
                )

                await db.save_active_anime_main_post(source_id, {
                    "main_msg_id": sent_main_msg.id,
                    "target_msg_id": first_target_msg_id,
                    "episodes": episodes,
                    "qualities": qualities,
                    "has_photo": used_photo,
                    "pic_file_id": pic_file_id,
                    "created_at": time.time(),
                    "updated_at": time.time()
                })
                print(
                    f"[Main Channel Auto-Posted] Published {fresh_cfg['title']} "
                    f"(Ep {ep_display}) with Photo={used_photo}!"
                )
                return f"Posted with Pic ✅ (Ep {ep_display})" if used_photo else f"Posted (Ep {ep_display}) ✅"

            except Exception as e:
                print(f"[Main Channel Post Error] {e}")
                return f"Failed ({e})"

    # =========================================================================
    # 7. PER-ANIME THUMBNAIL (POSTER) SYNC ENGINE (CONCURRENCY SAFE)
    # =========================================================================
    async def _sync_thumbnail_to_rename_bot(self, bot_chat_id: int, bot_username: str, thumb_msg_id: int):
        """
        Fetches the anime's saved poster from DB_CHANNEL_ID via Controller Bot
        and forwards it to the active Rename Bot before renaming the episode.
        """
        if not thumb_msg_id or not Config.DB_CHANNEL_ID:
            return

        bot_key = bot_username.lower()
        if self.bot_last_thumb.get(bot_key) == thumb_msg_id:
            return

        async with self.thumb_bridge_lock:
            try:
                await self._ensure_bridge_handshake()

                loop = asyncio.get_running_loop()
                self.active_thumb_bridge_waiter = loop.create_future()

                # Step 1: Controller Bot copies the saved photo from DB Channel to Userbot DM
                await self.bot_app.copy_message(
                    chat_id=self.user_id,
                    from_chat_id=Config.DB_CHANNEL_ID,
                    message_id=int(thumb_msg_id)
                )

                # Step 2: Wait for Userbot to receive the photo
                user_photo_msg = await asyncio.wait_for(self.active_thumb_bridge_waiter, timeout=20)

                # Step 3: Userbot sends the photo to the Rename Bot to set custom thumbnail
                await self._safe_copy_or_forward(user_photo_msg, bot_chat_id)
                await asyncio.sleep(2.5)

                self.bot_last_thumb[bot_key] = thumb_msg_id
                print(f"[Thumbnail Synced] Applied Poster ID #{thumb_msg_id} on {bot_username}")

                try:
                    await user_photo_msg.delete()
                except Exception:
                    pass

            except Exception as e:
                print(f"[Thumbnail Sync Warning] Failed to set poster on {bot_username}: {e}")
            finally:
                self.active_thumb_bridge_waiter = None

    # =========================================================================
    # 8. UPGRADED PRO AUTO-LEECH ENGINE (CAPTURES VIDEO FROM GROUP OR BOT DM)
    # =========================================================================
    async def _send_with_slowmode_retry(self, chat_id: int, text: str, reply_to_message_id: int = None):
        """Automatically waits out SlowmodeWait or FloodWait in public leech groups."""
        for _ in range(3):
            try:
                return await self.user_app.send_message(
                    chat_id=chat_id,
                    text=text,
                    reply_to_message_id=reply_to_message_id
                )
            except SlowmodeWait as e:
                print(f"[Leech SlowmodeWait] Group {chat_id} requires waiting {e.value + 1}s...")
                await asyncio.sleep(e.value + 1)
            except FloodWait as e:
                await asyncio.sleep(e.value + 1)
        return None

    async def _ensure_leech_bot_started_in_pm(self, bot_identifier, start_param: str = ""):
        """Ensures the Userbot has started the Leech Bot in private chat so it can receive DM videos."""
        if not bot_identifier:
            return
        key = f"{str(bot_identifier).lower()}_{start_param}"
        if key in self.started_leech_bots:
            return
        try:
            cmd = f"/start {start_param}".strip()
            await self.user_app.send_message(bot_identifier, cmd)
            self.started_leech_bots.add(key)
            print(f"[Leech Bot PM Started] Sent '{cmd}' to {bot_identifier} in DM!")
            await asyncio.sleep(1.0)
        except Exception as e:
            print(f"[Leech Bot PM Info] Could not message {bot_identifier}: {e}")

    async def process_with_leech_fallback(self, source_msg, new_filename: str):
        leech_groups = db.get_leech_list()
        if not leech_groups:
            print("[Leech Error] No Leech Groups configured! Use /add_leech first.")
            return None

        has_direct_media = bool(source_msg.video or source_msg.document)
        raw_text = (source_msg.text or source_msg.caption or "").strip()
        link_match = re.search(r"(magnet:\?[^\s]+|https?://[^\s]+)", raw_text)

        async with self.leech_lock:
            for idx, grp in enumerate(leech_groups, start=1):
                group_id = int(grp["group_id"])
                cmd = grp["command"].strip()
                flag = grp.get("flag", "").strip()

                print(f"[Leech Try #{idx}] Group: {group_id} | Command: {cmd} {flag}")

                try:
                    try:
                        await self.user_app.get_chat(group_id)
                    except Exception:
                        pass

                    pre_bot_ids = set()
                    if "@" in cmd:
                        target_bot_uname = "@" + cmd.split("@", 1)[1].split()[0].strip()
                        await self._ensure_leech_bot_started_in_pm(target_bot_uname)
                        try:
                            b_chat = await self.user_app.get_chat(target_bot_uname)
                            pre_bot_ids.add(b_chat.id)
                        except Exception:
                            pass

                    for attempt in range(2):
                        loop = asyncio.get_running_loop()
                        future = loop.create_future()

                        self.active_leech_waiter = {
                            "group_id": group_id,
                            "tracked_ids": set(),
                            "bot_ids": set(pre_bot_ids),
                            "pm_retry_needed": False,
                            "started_at": time.time(),
                            "future": future
                        }

                        # CASE 1: Source message is a Link/Magnet
                        if not has_direct_media and link_match:
                            extracted_link = link_match.group(1)
                            if flag and "-n" in flag:
                                single_cmd = f"{cmd} {extracted_link} {flag} {new_filename}"
                            elif flag:
                                single_cmd = f"{cmd} {extracted_link} {flag}"
                            else:
                                single_cmd = f"{cmd} {extracted_link}"

                            cmd_msg = await self._send_with_slowmode_retry(group_id, single_cmd)
                            if not cmd_msg:
                                print(f"[Leech Warning] Could not send command in group {group_id}, trying next...")
                                break
                            self.active_leech_waiter["tracked_ids"].add(cmd_msg.id)

                        # CASE 2: Source message is a Video/Document
                        else:
                            sent_media = await self._safe_copy_or_forward(source_msg, group_id)
                            if not sent_media:
                                print(f"[Leech Warning] Could not copy media to group {group_id}, trying next...")
                                break

                            self.active_leech_waiter["tracked_ids"].add(sent_media.id)
                            await asyncio.sleep(Config.REPLY_DELAY)

                            if flag and "-n" in flag:
                                reply_text = f"{cmd} {flag} {new_filename}"
                            elif flag:
                                reply_text = f"{cmd} {flag}"
                            else:
                                reply_text = cmd

                            cmd_msg = await self._send_with_slowmode_retry(
                                chat_id=group_id,
                                text=reply_text,
                                reply_to_message_id=sent_media.id
                            )
                            if not cmd_msg:
                                print(f"[Leech Warning] Could not send reply command in group {group_id}, trying next...")
                                break
                            self.active_leech_waiter["tracked_ids"].add(cmd_msg.id)

                        result_msg = await asyncio.wait_for(future, timeout=Config.LEECH_TIMEOUT)
                        pm_retry = self.active_leech_waiter.get("pm_retry_needed", False)
                        self.active_leech_waiter = None

                        if result_msg:
                            print(f"[Leech Success] Received final leeched video (Chat ID: {result_msg.chat.id})!")
                            return result_msg

                        if pm_retry and attempt == 0:
                            print(f"[Leech PM Auto-Retry] Bot was started in PM! Re-sending leech command in {group_id}...")
                            await asyncio.sleep(2.5)
                            continue
                        break

                except asyncio.TimeoutError:
                    print(f"[Leech Timeout] Group {group_id} timed out after {Config.LEECH_TIMEOUT}s. Switching group...")
                except FloodWait as e:
                    await asyncio.sleep(e.value)
                except Exception as e:
                    print(f"[Leech Error] Group {group_id} failed: {e}. Switching group...")
                finally:
                    self.active_leech_waiter = None

        return None

    # =========================================================================
    # 9. PARALLEL SMART AUTO-RENAME ENGINE (MULTI-BOT LOAD BALANCING)
    # =========================================================================
    @staticmethod
    def _is_direct_command(command) -> bool:
        """DIRECT / BUTTONS / FLOW / AUTO = no '/command' is sent: the bot renames by itself or runs its button flow."""
        return str(command or "").strip().upper() in DIRECT_WORDS

    async def process_with_rename_fallback(
        self, media_msg, new_filename: str, thumb_msg_id: int = None, anime_title: str = "", diag: dict = None
    ):
        """
        Allocates an available Rename Bot for this episode.
        If multiple rename bots are configured, Solo Leveling and Demon Slayer will automatically
        pick free rename bots and rename simultaneously in parallel!

        Rename bots that talk through BUTTONS (File ready -> [Rename] -> "send the new filename" ->
        "choose the output format" [Document] [Video]) are driven automatically by rename_flow.RenameFlow;
        Document or Video is tapped according to the output mode (/rename_mode).
        `diag` (optional dict) receives {"trace": ...}: where the button flow stopped, when every bot failed.
        """
        rename_bots = db.get_rename_list()
        if not rename_bots:
            print("[Rename Error] No Rename Bots configured! Use /add_rename first.")
            if diag is not None:
                diag["trace"] = "no rename bot is configured - add one with /add_rename @BotUsername DIRECT"
            return None

        output_mode = db.get_rename_output()   # what gets tapped on "Choose the output format": video | document
        sorted_bots = sorted(rename_bots, key=lambda b: self._get_rename_lock(b["username"]).locked())
        traces = []                            # per bot: how far the button flow got (shown in the failure alert)

        for idx, rbot in enumerate(sorted_bots, start=1):
            bot_username = rbot["username"]
            reply_cmd = rbot["command"]
            is_direct = self._is_direct_command(reply_cmd)
            bot_lock = self._get_rename_lock(bot_username)

            async with bot_lock:
                print(
                    f"[Rename Try #{idx} | {anime_title}] Using Bot: {bot_username} -> {new_filename} "
                    f"(output: {output_mode})"
                )
                bot_chat_id = None
                flow = None
                try:
                    bot_dialog = await self.user_app.get_chat(bot_username)
                    bot_chat_id = bot_dialog.id

                    if thumb_msg_id:
                        await self._sync_thumbnail_to_rename_bot(bot_chat_id, bot_username, thumb_msg_id)

                    for attempt in range(2):
                        loop = asyncio.get_running_loop()
                        future = loop.create_future()

                        # Brain of this attempt. With a "/command name" bot the name travels in the command,
                        # so the flow only has to tap the Document / Video choice.
                        flow = RenameFlow(new_filename, output_mode, name_sent=not is_direct)
                        waiter_data = {
                            "bot_chat_id": bot_chat_id,
                            "bot_username": bot_username,
                            "reply_cmd": reply_cmd,
                            "new_filename": new_filename,
                            "sent_video_id": None,
                            "force_join_fixed": False,
                            "restart": False,
                            "generic_clicked": set(),
                            "flow": flow,
                            "future": future
                        }
                        self.active_rename_waiters[bot_chat_id] = waiter_data

                        sent_video = await self._safe_copy_or_forward(media_msg, bot_chat_id)
                        if not sent_video:
                            print(f"[Rename Warning] Could not send video to {bot_username}, trying next bot...")
                            self.active_rename_waiters.pop(bot_chat_id, None)
                            traces.append(
                                f"{bot_username}: could not send the file to the bot "
                                f"({self.last_send_error or 'unknown error'})"
                            )
                            break

                        waiter_data["sent_video_id"] = sent_video.id
                        flow.base_msg_id = sent_video.id   # older messages in this chat belong to earlier episodes

                        if not is_direct:
                            await asyncio.sleep(Config.REPLY_DELAY)
                            full_reply = f"{reply_cmd} {new_filename}".strip()
                            await self.user_app.send_message(
                                chat_id=bot_chat_id,
                                text=full_reply,
                                reply_to_message_id=sent_video.id
                            )
                            print(f"[Rename Command Sent] Replied with: {full_reply}")

                        renamed_msg = await asyncio.wait_for(future, timeout=Config.RENAME_TIMEOUT)
                        force_joined = waiter_data.get("force_join_fixed", False)
                        restart = waiter_data.get("restart", False)
                        self.active_rename_waiters.pop(bot_chat_id, None)

                        if renamed_msg:
                            steps = " > ".join(flow.trace) if flow.trace else "automatic"
                            print(f"[Rename Success | {anime_title}] {bot_username} returned the renamed file! (flow: {steps})")
                            return renamed_msg

                        if (force_joined or restart) and attempt == 0:
                            if force_joined:
                                print(f"[Force-Join Bypassed] Joined required channel for {bot_username}, retrying video...")
                            else:
                                print(f"[Rename Flow Restart] {bot_username} closed its window, sending the video again...")
                            await asyncio.sleep(2)
                            continue
                        traces.append(f"{bot_username}: {flow.progress_text()}")
                        break

                except asyncio.TimeoutError:
                    note = flow.progress_text() if flow is not None else "no flow started"
                    traces.append(f"{bot_username}: {note}")
                    print(
                        f"[Rename Timeout] {bot_username} timed out after {Config.RENAME_TIMEOUT}s. "
                        f"Flow: {note}. Trying next bot..."
                    )
                except FloodWait as e:
                    traces.append(f"{bot_username}: Telegram flood wait of {e.value}s while talking to the bot")
                    await asyncio.sleep(e.value)
                except Exception as e:
                    traces.append(f"{bot_username}: error {self._describe_error(e)}")
                    print(f"[Rename Error] {bot_username} failed: {e}. Trying next bot...")
                finally:
                    if bot_chat_id:
                        self.active_rename_waiters.pop(bot_chat_id, None)

        if diag is not None:
            diag["trace"] = " || ".join(traces)
        return None

    # =========================================================================
    # 10. MASTER INCOMING MESSAGE DETECTOR (GROUP + BOT DM + PARALLEL RENAME)
    # =========================================================================
    def _is_userbot_mentioned_in_entities(self, message) -> bool:
        """Checks if a bot tagged our Userbot via text_mention entities (even without @username)."""
        all_entities = (message.entities or []) + (message.caption_entities or [])
        for ent in all_entities:
            if getattr(ent, "user", None) and ent.user.id == self.user_id:
                return True
        return False

    async def _auto_start_leech_bot_from_buttons(self, message) -> bool:
        """
        Inspects inline buttons for 'Start in PM' / 'Click Here' deep links
        and automatically starts the Leech Bot in private chat!
        """
        started_any = False
        if message.reply_markup and getattr(message.reply_markup, "inline_keyboard", None):
            for row in message.reply_markup.inline_keyboard:
                for btn in row:
                    url = getattr(btn, "url", None) or ""
                    if "t.me/" in url and ("?start=" in url or "bot" in url.lower()):
                        part = url.split("t.me/")[-1]
                        bot_uname = part.split("?")[0].split("/")[0].strip()
                        start_param = ""
                        if "?start=" in url:
                            start_param = url.split("?start=")[-1].split("&")[0].strip()
                        if bot_uname:
                            await self._ensure_leech_bot_started_in_pm(f"@{bot_uname}", start_param)
                            started_any = True

        if not started_any and message.from_user and message.from_user.is_bot:
            target = f"@{message.from_user.username}" if message.from_user.username else message.from_user.id
            await self._ensure_leech_bot_started_in_pm(target)
            started_any = True

        return started_any

    async def _handle_incoming_message(self, message):
        if not message.chat:
            return

        chat_id = message.chat.id

        # 0. CHECK IF CONTROLLER BOT SENT THUMBNAIL PHOTO TO USERBOT
        if chat_id == self.bot_id and message.photo:
            if self.active_thumb_bridge_waiter and not self.active_thumb_bridge_waiter.done():
                self.active_thumb_bridge_waiter.set_result(message)
            return

        text = (message.text or message.caption or "").lower()
        has_media = bool(message.video or message.document)

        # =====================================================================
        # A. ACTIVE PARALLEL RENAME BOT DETECTOR (SUPPORTS MULTIPLE BOTS AT ONCE)
        # =====================================================================
        if chat_id in self.active_rename_waiters:
            waiter = self.active_rename_waiters[chat_id]
            if waiter["future"].done():
                return

            if message.from_user and message.from_user.id == self.user_id:
                return

            # A message that is OLDER than the file we sent belongs to an earlier episode: the late result of a task
            # that already timed out, a repeated update of the file we got a moment ago ... It must never be taken
            # for THIS episode's renamed file (that would upload the wrong file under this name), nor set off an
            # old "limit reached" text.  Message ids only ever grow, so "older" is a plain comparison.
            sent_id = waiter.get("sent_video_id")
            if sent_id and message.id and message.id <= sent_id:
                return

            await self._handle_rename_bot_message(waiter, message, text, has_media)
            return

        # =====================================================================
        # B1. LEECH BOT PRIVATE DM DETECTOR (WHEN VIDEO ARRIVES IN BOT PM!)
        # =====================================================================
        if self.active_leech_waiter and chat_id != self.active_leech_waiter["group_id"]:
            waiter = self.active_leech_waiter
            future = waiter["future"]

            if not future.done() and chat_id > 0 and chat_id not in [self.bot_id, self.user_id]:
                is_from_leech_bot = (
                    chat_id in waiter["bot_ids"]
                    or (message.from_user and message.from_user.is_bot)
                )
                if is_from_leech_bot:
                    if has_media:
                        print(f"[Leech Bot DM] Captured leeched video directly from Bot PM (Bot ID: {chat_id})!")
                        future.set_result(message)
                        return

                    if message.reply_markup and getattr(message.reply_markup, "inline_keyboard", None):
                        await self._auto_click_with_format_mode(
                            message,
                            prefer_keywords=["default", "video", "mkv", "start", "yes", "leech", "continue", "done"]
                        )
                    return

        # =====================================================================
        # B2. ACTIVE PUBLIC LEECH GROUP DETECTOR (STATUS & GROUP VIDEO TRACKER)
        # =====================================================================
        if self.active_leech_waiter and chat_id == self.active_leech_waiter["group_id"]:
            waiter = self.active_leech_waiter
            future = waiter["future"]
            if future.done():
                return

            if message.from_user and message.from_user.id == self.user_id:
                return

            replied_id = message.reply_to_message_id
            is_for_us = False

            if replied_id and replied_id in waiter["tracked_ids"]:
                is_for_us = True
            elif self.user_username and f"@{self.user_username}" in text:
                is_for_us = True
            elif str(self.user_id) in text:
                is_for_us = True
            elif message.mentioned or self._is_userbot_mentioned_in_entities(message):
                is_for_us = True
            elif message.reply_to_message and message.reply_to_message.from_user:
                if message.reply_to_message.from_user.id == self.user_id:
                    is_for_us = True

            if not is_for_us:
                return

            waiter["tracked_ids"].add(message.id)

            if message.from_user and message.from_user.is_bot:
                bot_uid = message.from_user.id
                waiter["bot_ids"].add(bot_uid)
                target_bot = f"@{message.from_user.username}" if message.from_user.username else bot_uid
                _t = asyncio.create_task(self._ensure_leech_bot_started_in_pm(target_bot))
                self._bg_tasks.add(_t)
                _t.add_done_callback(self._bg_tasks.discard)

            if has_media:
                future.set_result(message)
                return

            pm_error_keywords = [
                "start me in pm", "start me first", "in pm", "in private",
                "bot in pm", "start the bot", "haven't started", "initiate"
            ]
            if any(k in text for k in pm_error_keywords) and "sent" not in text:
                print(f"[Leech Bot PM Prompt] Bot requested PM start: '{text[:60]}'")
                await self._auto_start_leech_bot_from_buttons(message)
                waiter["pm_retry_needed"] = True
                future.set_result(None)
                return

            if any(k in text for k in ["join", "subscribe", "must join", "update channel"]):
                await self._auto_bypass_force_join(message)

            if message.reply_markup and getattr(message.reply_markup, "inline_keyboard", None):
                await self._auto_start_leech_bot_from_buttons(message)
                await self._auto_click_with_format_mode(
                    message,
                    prefer_keywords=["default", "video", "mkv", "start", "yes", "leech", "continue", "done"]
                )

            error_keywords = [
                "error", "failed", "limit", "flood", "not allowed",
                "token", "expired", "dead", "cannot", "invalid link", "no link"
            ]
            if any(err in text for err in error_keywords) and "downloading" not in text and "uploading" not in text:
                print(f"[Leech Bot Error Detected] '{text[:60]}' -> Switching to next group!")
                future.set_result(None)
                return

    # =========================================================================
    # 11. FORCE-JOIN AUTO-BYPASS & RELIABLE BOT UPLOADER BRIDGE
    # =========================================================================
    async def _auto_bypass_force_join(self, message) -> bool:
        """
        Extracts required update channel links from inline buttons or text
        and automatically joins them using the Userbot.
        """
        joined_any = False
        targets_to_join = []

        if message.reply_markup and getattr(message.reply_markup, "inline_keyboard", None):
            for row in message.reply_markup.inline_keyboard:
                for btn in row:
                    if getattr(btn, "url", None) and "t.me/" in btn.url:
                        targets_to_join.append(btn.url)

        raw_text = message.text or message.caption or ""
        found_links = re.findall(r"(https?://t\.me/[^\s\)\]]+|@[a-zA-Z0-9_]{4,})", raw_text)
        targets_to_join.extend(found_links)

        for link in targets_to_join:
            clean = link.strip()
            if "t.me/" in clean and "+" not in clean and "joinchat" not in clean:
                slug = clean.split("t.me/")[-1].split("/")[0].split("?")[0]
                if slug:
                    clean = f"@{slug}"
            try:
                await self.user_app.join_chat(clean)
                joined_any = True
                print(f"[Force-Join Auto-Bypass] Joined channel: {clean}")
                await asyncio.sleep(1.5)
            except UserAlreadyParticipant:
                joined_any = True
            except Exception as e:
                print(f"[Force-Join Warning] Could not join {clean}: {e}")

        if joined_any and message.reply_markup and getattr(message.reply_markup, "inline_keyboard", None):
            await self._auto_click_inline_button(
                message,
                prefer_keywords=["join", "check", "try", "verify", "refresh", "done", "✅", "🔄"]
            )

        return joined_any

    async def _press_inline_button(self, chat_id, message_id, callback_data) -> None:
        """
        Taps an inline button as the userbot.  A bot that does not answer the tap in time makes Telegram report
        BOT_RESPONSE_TIMEOUT (or the request simply times out) although the bot DID receive the tap - that is
        not a failure, so it is swallowed.  Everything else (FloodWait, deleted message, ...) is raised.
        """
        try:
            await self.user_app.request_callback_answer(
                chat_id=chat_id,
                message_id=message_id,
                callback_data=callback_data
            )
        except (asyncio.TimeoutError, TimeoutError, BotResponseTimeout):
            pass

    @staticmethod
    def _match_inline_button(message, prefer_keywords: list):
        """First tappable inline button whose label contains one of the keywords (None if there is none)."""
        markup = getattr(message, "reply_markup", None)
        for row in getattr(markup, "inline_keyboard", None) or []:
            for btn in row:
                btn_text = (btn.text or "").lower()
                if any(k in btn_text for k in prefer_keywords) and btn.callback_data:
                    return btn
        return None

    async def _auto_click_inline_button(self, message, prefer_keywords: list) -> bool:
        try:
            btn = self._match_inline_button(message, prefer_keywords)
            if btn is not None:
                await self._press_inline_button(message.chat.id, message.id, btn.callback_data)
                print(f"[Auto-Clicked Button] '{btn.text}'")
                return True
        except Exception as e:
            print(f"[Button Click Info] {e}")
        return False

    async def _auto_click_with_format_mode(self, message, prefer_keywords: list) -> bool:
        """
        Leech bots: when a card asks "Document or Video?", tap the one chosen with /rename_mode (each card once).
        Any other card - or a card that does not offer the wanted type - gets the normal keyword click.
        """
        mode = db.get_rename_output()
        btn, fallback = pick_format_button(flow_buttons(message.reply_markup), mode)
        if btn is None or fallback:
            return await self._auto_click_inline_button(message, prefer_keywords)

        key = (message.chat.id, message.id)
        if key in self._pressed_format_msgs:
            return False                      # an edit / duplicate of a card we already answered
        self._pressed_format_msgs.append(key)
        try:
            await self._press_inline_button(message.chat.id, message.id, btn.data)
            print(f"[Auto-Clicked Button] '{btn.text}' (output mode: {mode})")
            return True
        except Exception as e:
            print(f"[Button Click Info] {e}")
            try:
                self._pressed_format_msgs.remove(key)    # the tap failed: allow a retry on the next update
            except ValueError:
                pass
            return False

    # =========================================================================
    # 10b. RENAME-BOT BUTTON FLOW   ( File ready [Rename] -> "send new filename" -> [Document] [Video] )
    # =========================================================================
    @staticmethod
    def _resolve_waiter(future, value) -> None:
        """Sets a waiter's result once - a second update that arrives while we were busy is simply ignored."""
        if not future.done():
            future.set_result(value)

    @staticmethod
    def _plain_text_kwargs() -> dict:
        """send_message kwargs that keep Telegram formatting away from a file name (_ * [ ] stay literal)."""
        disabled = getattr(ParseMode, "DISABLED", None)
        return {"parse_mode": disabled} if disabled is not None else {}

    async def _handle_rename_bot_message(self, waiter: dict, message, text: str, has_media: bool):
        """
        One message (new OR edited) from the rename bot we are waiting for.  `text` is the lower-cased text.
        Order matters:  finished file -> button flow -> force-join wall -> error message -> other known buttons.
        """
        future = waiter["future"]
        flow = waiter.get("flow")
        buttons = flow_buttons(message.reply_markup)

        # 1. The renamed file came back = success (unless it is only the bot's menu card showing a file preview)
        if has_media and not (flow is not None and flow.media_is_card(buttons, message.id)):
            self._resolve_waiter(future, message)
            return

        if flow is not None:
            # 2. Button flow: File ready [Rename] -> "send the new filename" -> "choose the output format" [Document] [Video]
            if await self._run_flow_step(waiter, message, buttons):
                return
            # a card of that flow we have already answered (Telegram also sends edits / duplicates): leave it alone
            if not flow.command_mode and has_flow_buttons(buttons):
                return

        # A plain progress post ("Downloading ... Join @channel for updates", "Processing (limit 4 GB)") is neither
        # a force-join wall nor a refusal - unless it carries a t.me link button / a really bad word.
        progress_only = is_progress_text(text)

        # 3. Force-join wall: join the channel, then the video is sent again
        has_join_link = any("t.me/" in (b.url or "") for b in buttons)
        if any(k in text for k in ["join", "subscribe", "update channel", "must join", "force"]) \
                and (has_join_link or not progress_only):
            joined_any = await self._auto_bypass_force_join(message)
            if joined_any:
                waiter["force_join_fixed"] = True
                self._resolve_waiter(future, None)
                return

        # 4. The bot refuses (limit, premium, error ...): switch to the next rename bot
        error_keywords = [
            "error", "failed", "limit", "flood", "banned", "busy",
            "upgrade", "premium", "invalid", "quota"
        ]
        if (
            any(err in text for err in error_keywords) and "enter" not in text and "send" not in text
            and (not progress_only or is_hard_error_text(text))
        ):
            print(f"[Rename Bot Error Detected] '{text[:60]}' -> Switching to next bot!")
            self._resolve_waiter(future, None)
            return

        # 5. Any other card with a known default choice (mkv / default / yes).  "/command" bots keep the old
        #    behaviour of tapping a Rename button on a confirm card.  Each card is tapped once.
        if buttons and message.id not in waiter["generic_clicked"]:
            keywords = ["mkv", "default", "yes"]
            if flow is not None and flow.command_mode:
                keywords.insert(0, "rename")
            if self._match_inline_button(message, keywords) is not None:
                waiter["generic_clicked"].add(message.id)    # claimed before the await: an edit is not tapped twice
                await self._auto_click_inline_button(message, keywords)

    async def _run_flow_step(self, waiter: dict, message, buttons: list) -> bool:
        """
        Gives the message to this attempt's RenameFlow and carries out the step it asks for:
        tap Rename / send the new name / tap Document or Video / tap Try Again / start over.
        True = the message was consumed by the flow.
        """
        flow = waiter["flow"]
        step = flow.observe(
            message.id,
            message.text or message.caption or "",
            buttons,
            force_reply=is_force_reply(message.reply_markup),
        )
        if step is None:
            return False

        bot_name = waiter.get("bot_username", "?")
        future = waiter["future"]

        if step.action == "restart":
            print(f"[Rename Flow | {bot_name}] The bot's time window closed and it offers no retry -> sending the video again")
            waiter["restart"] = True
            self._resolve_waiter(future, None)
            return True

        # short human-like pause (the first card often arrives together with other updates)
        pause = Config.REPLY_DELAY if step.action == "send_name" else Config.FLOW_STEP_DELAY
        await asyncio.sleep(max(0.0, float(pause)))

        for _ in range(3):
            if future.done():                 # the renamed file already arrived: nothing left to press
                return True
            try:
                await self._perform_flow_step(message, step)
            except FloodWait as e:
                await asyncio.sleep(e.value + 1)
                continue
            except (OSError, asyncio.TimeoutError) as e:
                if step.action == "click":        # a network hiccup: tapping the same button again is harmless
                    print(f"[Rename Flow Info | {bot_name}] {step.describe()} hit {type(e).__name__}; trying again")
                    await asyncio.sleep(1.0)
                    continue
                # a name that may already have been delivered must never be sent twice
                print(f"[Rename Flow Warning | {bot_name}] {step.describe()} failed: {e}")
                break
            except Exception as e:
                print(f"[Rename Flow Warning | {bot_name}] {step.describe()} failed: {e}")
                break
            detail = f" -> {step.text}" if step.action == "send_name" else ""
            print(f"[Rename Flow | {bot_name}] {step.describe()}{detail}")
            return True

        flow.release(step)                    # failed: let the next update of this card try again
        return True

    async def _perform_flow_step(self, message, step) -> None:
        chat_id = message.chat.id
        if step.action == "click":
            await self._press_inline_button(chat_id, message.id, step.button.data)
        elif step.action == "send_name":
            plain = self._plain_text_kwargs()
            try:
                await self.user_app.send_message(
                    chat_id=chat_id, text=step.text, reply_to_message_id=message.id, **plain
                )
            except (FloodWait, OSError, asyncio.TimeoutError):
                raise                         # network trouble: the name may already be out - never send it twice
            except Exception as reply_err:    # e.g. the bot deleted its prompt: answer without the reply link
                print(f"[Rename Flow Info] reply to the prompt failed ({reply_err}); sending the name without a reply")
                await self.user_app.send_message(chat_id=chat_id, text=step.text, **plain)

    # Telegram errors that do not go away by trying again (compared with every non-letter/digit removed)
    _PERMANENT_SEND_ERRORS = (
        "CHATFORWARDSRESTRICTED",     # the source channel forbids copying / forwarding its posts
        "CHATWRITEFORBIDDEN", "USERISBLOCKED", "USERBANNEDINCHANNEL", "USERDEACTIVATED", "CHANNELPRIVATE",
    )

    @staticmethod
    def _describe_error(exc) -> str:
        """One short line: 'FloodWait: ...' / 'RuntimeError: [400 CHAT_FORWARDS_RESTRICTED] ...'."""
        text = " ".join(str(exc).split())
        name = type(exc).__name__
        return (f"{name}: {text}" if text else name)[:300]

    @classmethod
    def _is_permanent_send_error(cls, error_text: str) -> bool:
        squashed = "".join(ch for ch in str(error_text).upper() if ch.isalnum())
        return any(code in squashed for code in cls._PERMANENT_SEND_ERRORS)

    async def _meet_chat(self, chat_id):
        """Asks Telegram for the chat once, so that the userbot knows it (access hash) before copying from it."""
        try:
            await self.user_app.get_chat(chat_id)
        except Exception:
            pass

    @staticmethod
    def _is_protected_content(message) -> bool:
        """True when the post (or its whole chat) says 'restrict saving content' - such a file is never copied around that."""
        chat = getattr(message, "chat", None)
        return (getattr(message, "has_protected_content", None) is True
                or getattr(chat, "has_protected_content", None) is True)

    @classmethod
    def _describe_source(cls, message) -> str:
        """'chat -1001, post #77, 7 min old, SCHEDULED post' - which post it was, so that it can be found in the channel."""
        chat = getattr(message, "chat", None)
        parts = [f"chat {getattr(chat, 'id', '?')}", f"post #{getattr(message, 'id', '?')}"]
        try:
            age = max(0, int(time.time() - message.date.timestamp()))
            parts.append(f"{age} s old" if age < 120 else f"{age // 60} min old" if age < 7200 else f"{age // 3600} h old")
        except Exception:
            pass                                  # this object has no usable date
        if getattr(message, "scheduled", None) is True:
            parts.append("SCHEDULED post")        # scheduled posts have an id space of their own
        if cls._is_protected_content(message):
            parts.append("saving is restricted")
        return ", ".join(parts)

    @staticmethod
    def _file_signature(message):
        """(unique id, file name, size) of the file inside a post - what 'the same file' means. None: no file in the post."""
        for kind in ("video", "document", "audio", "animation"):
            item = getattr(message, kind, None)
            if item is not None:
                return (str(getattr(item, "file_unique_id", "") or ""),
                        str(getattr(item, "file_name", "") or ""),
                        int(getattr(item, "file_size", 0) or 0))
        return None

    @staticmethod
    def _same_file(wanted, other) -> bool:
        """The same unique id is the same file; without one, the same name AND size count as the same file."""
        if not wanted or not other:
            return False
        if wanted[0] and wanted[0] == other[0]:
            return True
        return bool(wanted[1]) and wanted[1] == other[1] and wanted[2] == other[2]

    @staticmethod
    async def _copy_in_hand(post, target_chat_id):
        """post.copy(): sends a post that is already in hand - Telegram is not asked to look it up by its id."""
        copy = getattr(post, "copy", None)
        if not callable(copy):
            return None
        return await copy(chat_id=target_chat_id)

    async def _find_same_post(self, message):
        """
        Telegram does not know the post under its id (it was deleted and posted again, ...): looks through the newest
        posts of the same chat for the same file. Returns (post, "") when found, else (None, note) - the note tells
        the owner what the search saw (the newest ids show whether the id of this post can exist at all).
        """
        wanted = self._file_signature(message)
        if wanted is None:
            return None, "search: the post has no file to look for"
        newest, scanned = [], 0
        try:
            async for post in self.user_app.get_chat_history(message.chat.id, limit=max(1, int(self.history_scan))):
                scanned += 1
                if len(newest) < 3:
                    newest.append(post.id)
                if self._same_file(wanted, self._file_signature(post)):
                    return post, ""
        except (SlowmodeWait, FloodWait):
            raise
        except Exception as err:
            return None, f"search: {self._describe_error(err)}"
        ids = " ".join(f"#{i}" for i in newest) or "none"
        return None, f"search: the same file is not among the newest {scanned} posts (newest: {ids})"

    async def _try_way(self, label, call):
        """
        Runs ONE way of sending (`call` builds the awaitable). Returns (sent_message, "") or (None, "label: why it
        failed"). SlowmodeWait / FloodWait are not caught here - the caller waits them out.
        """
        try:
            sent = await call()
        except (SlowmodeWait, FloodWait):
            raise
        except Exception as err:
            return None, f"{label}: {self._describe_error(err)}"
        if sent:
            return sent, ""
        return None, f"{label}: nothing was sent (the post looks empty or deleted)"

    async def _hand_over_round(self, message, target_chat_id):
        """
        ONE round of every way to hand `message` to `target_chat_id`. Returns (sent_message, "") or
        (None, "why it did not work"). FloodWait / SlowmodeWait are passed on - the caller waits them out.

            1. copy by id             the first choice
            2. forward by id          the second choice
            3. copy the post in hand  no lookup by id, so it still works when Telegram answers "Empty messages
                                      cannot be copied" / MESSAGE_ID_INVALID for a post that just came in
            4. search the chat        the same file under another id (deleted and posted again ...), then copy that

        A restriction on saving is never worked around: an error that cannot go away ends the round after way 2,
        and ways 3 and 4 are not used for a post that is marked as protected.
        """
        source_chat = message.chat.id
        problems = []

        async def attempt(label, call):
            sent, problem = await self._try_way(label, call)
            if problem:
                problems.append(problem)
            return sent

        def failed():
            return None, " | ".join(problems)

        sent = await attempt("copy", lambda: self.user_app.copy_message(
            chat_id=target_chat_id, from_chat_id=source_chat, message_id=message.id))
        if sent:
            return sent, ""
        sent = await attempt("forward", lambda: self.user_app.forward_messages(
            chat_id=target_chat_id, from_chat_id=source_chat, message_ids=message.id))
        if sent:
            return sent, ""
        if self._is_permanent_send_error(" | ".join(problems)):
            return failed()
        if self._is_protected_content(message):
            problems.append("own copy: not tried - the post restricts saving and that is never worked around")
            return failed()

        # Telegram does not find the post by its id. The post itself is in hand, so that is what gets sent.
        if callable(getattr(message, "copy", None)):
            sent = await attempt("own copy", lambda: self._copy_in_hand(message, target_chat_id))
            if sent:
                print(f"[Copy/Forward Info] {self._describe_source(message)}: Telegram did not find the post by "
                      f"its id ({problems[0]}) - the post itself was copied instead")
                return sent, ""
            if self._is_permanent_send_error(problems[-1]):
                return failed()

        # Still nothing: perhaps the same file sits in the chat under another id.
        found, note = await self._find_same_post(message)
        if found is None:
            problems.append(note)
            return failed()
        if self._is_protected_content(found):
            problems.append(f"search: the file is post #{found.id}, but that post restricts saving - not copied")
            return failed()
        sent = await attempt(f"search: copy of post #{found.id}", lambda: self._copy_in_hand(found, target_chat_id))
        if sent:
            print(f"[Copy/Forward Info] {self._describe_source(message)}: not found by its id, but the same file "
                  f"is post #{found.id} - that one was copied instead")
            return sent, ""
        return failed()

    async def _safe_copy_or_forward(self, message, target_chat_id):
        """
        Hands `message` to another chat. Every round tries the ways of _hand_over_round() one after the other (copy
        by id, forward by id, copy of the post in hand, the same file found in the chat). A round that failed is
        repeated (self.copy_rounds rounds at most, a pause of copy_retry_delay x round number seconds in between,
        the source chat is looked up again) because a post that Telegram has only just published can need a moment.
        SlowmodeWait / FloodWait are waited out. An error that cannot go away (forwarding restricted, blocked ...)
        stops at once.
        Returns the sent message, or None - self.last_send_error then says why and which post it was (it is written
        just before the return, so the caller can read it straight away, even while other episodes are being handled
        in parallel).
        """
        source_chat = message.chat.id
        rounds = max(1, int(self.copy_rounds))
        last_error = ""
        for round_no in range(rounds):
            try:
                sent, error = await self._hand_over_round(message, target_chat_id)
            except SlowmodeWait as e:
                print(f"[SlowmodeWait] Waiting {e.value + 1}s before sending media to {target_chat_id}...")
                last_error = self._describe_error(e)
                await asyncio.sleep(e.value + 1)
                continue
            except FloodWait as e:
                last_error = self._describe_error(e)
                await asyncio.sleep(e.value + 1)
                continue
            if sent:
                return sent
            last_error = error
            if self._is_permanent_send_error(error) or round_no == rounds - 1:
                break
            print(f"[Copy/Forward Retry] Chat {target_chat_id}: {error} - trying again ({round_no + 2}/{rounds})")
            await asyncio.sleep(self.copy_retry_delay * (round_no + 1))
            await self._meet_chat(source_chat)

        last_error = f"{last_error} [{self._describe_source(message)}]"
        self.last_send_error = last_error
        print(f"[Copy/Forward Error] Chat {target_chat_id}: {last_error}")
        return None

    async def _ensure_bridge_handshake(self):
        """Initializes DM communication between Userbot and Controller Bot."""
        if not self.bridge_initialized:
            try:
                await self.user_app.send_message(self.bot_username, "/start")
                await asyncio.sleep(1)
                self.bridge_initialized = True
            except Exception as e:
                print(f"[Bridge Handshake Info] {e}")

    async def upload_to_target_channel(
        self, media_msg, target_chat_id: int, clean_filename: str,
        caption_vars: dict = None, caption_override: str = None
    ):
        """
        Transfers the final video from Userbot to Controller Bot via DM,
        and Controller Bot uploads it directly to the Target Channel.
        Returns the uploaded Message object on success, or None on failure.
        """
        caption_mode = db.get_caption_mode()
        if caption_override:
            # This anime has its own caption template (Anime Manager) - it wins over the global mode
            upload_caption = db.build_video_caption(clean_filename, caption_vars, template=caption_override)
        elif caption_mode == "custom":
            # Custom caption template set from the bot (/set_video_caption)
            upload_caption = db.build_video_caption(clean_filename, caption_vars)
        else:
            final_caption = "" if caption_mode == "empty" else clean_filename
            upload_caption = f"**{final_caption}**" if final_caption else ""

        async with self.bridge_lock:
            try:
                await self._ensure_bridge_handshake()

                try:
                    await self.bot_app.get_chat(target_chat_id)
                except Exception as peer_err:
                    print(f"[Target Peer Info] {peer_err}")

                loop = asyncio.get_running_loop()
                self.active_bridge_waiter = loop.create_future()

                # Step 1: Userbot sends final video to Controller Bot DM
                sent_to_bot = await self._safe_copy_or_forward(media_msg, self.bot_username)
                if not sent_to_bot:
                    print("[Bridge Error] Userbot failed to send media to Controller Bot DM!")
                    return None

                # Step 2: Wait for Controller Bot to receive the media (Max 30s)
                bot_media_msg = await asyncio.wait_for(self.active_bridge_waiter, timeout=30)

                # Step 3: Controller Bot uploads the video to Target Channel
                uploaded_msg = await self.bot_app.copy_message(
                    chat_id=target_chat_id,
                    from_chat_id=bot_media_msg.chat.id,
                    message_id=bot_media_msg.id,
                    caption=upload_caption
                )

                # Step 4: Clean up Controller Bot DM
                try:
                    await bot_media_msg.delete()
                except Exception:
                    pass

                return uploaded_msg

            except FloodWait as e:
                await asyncio.sleep(e.value)
            except Exception as e:
                print(f"[Bot Target Upload Error] Channel {target_chat_id}: {e}")
                await self._notify_owner(
                    "⚠️ **𝐓𝐀𝐑𝐆𝐄𝐓 𝐂𝐇𝐀𝐍𝐍𝐄𝐋 𝐔𝐏𝐋𝐎𝐀𝐃 𝐄𝐑𝐑𝐎𝐑**\n"
                    "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"╭ 📢 **Target Chat:** `{target_chat_id}`\n"
                    f"├ 🤖 **Uploader Bot:** `@{self.bot_username}`\n"
                    f"╰ ❌ **Error:** `{e}`\n\n"
                    "Please verify that the Controller Bot is an **Admin** with 'Post Messages' permission in the Target Channel!",
                    "error"
                )
                return None
            finally:
                self.active_bridge_waiter = None

        return None

    def _log_targets(self) -> list:
        """Where notifications go: owner DM and/or the log channel (/log_mode)."""
        mode = db.get_log_mode()
        targets = []
        if mode in ("owner", "both"):
            targets.append(Config.OWNER_ID)
        log_ch = db.get_log_channel()
        if mode in ("channel", "both") and log_ch:
            targets.append(int(log_ch))
        if not targets:
            targets.append(Config.OWNER_ID)  # never lose a notification
        return targets

    async def _notify_owner(self, text: str, kind: str = "info"):
        """kind: info | success | error | report.  Settings -> Alerts decides how much is sent (all / important / errors)."""
        level = db.get_notify_level()
        if level == "errors" and kind not in ("error", "report"):
            return
        if level == "important" and kind == "info":
            return
        # New design: the alert goes out as boxes (title box + details box); fancy.py then makes the small caps.
        # If Telegram refuses the boxed version, the original Markdown text is sent instead - an alert is never lost.
        boxed = fancy.md_box(text) if db.get_fancy_ui() else None
        for chat_id in self._log_targets():
            try:
                if boxed:
                    try:
                        await self.bot_app.send_message(chat_id, boxed, parse_mode=ParseMode.HTML)
                        continue
                    except FloodWait:
                        continue
                    except Exception:
                        pass
                await self.bot_app.send_message(
                    chat_id,
                    text,
                    parse_mode=ParseMode.MARKDOWN
                )
            except Exception:
                pass

    # =========================================================================
    # 7. PRO CONTROLS: PAUSE, QUIET HOURS, FILTERS, FAILED LIST, REPORT, BACKUP
    # =========================================================================
    @staticmethod
    def _local_now() -> datetime:
        return datetime.now(timezone(timedelta(hours=db.get_tz_offset())))

    def _in_quiet_hours(self) -> bool:
        q = db.get_quiet_hours()
        if not q["enabled"] or q["start"] == q["end"]:
            return False
        hour = self._local_now().hour
        if q["start"] < q["end"]:
            return q["start"] <= hour < q["end"]
        return hour >= q["start"] or hour < q["end"]  # wraps past midnight (e.g. 23 -> 6)

    async def _wait_until_allowed(self, source_id: int, anime_cfg: dict = None):
        """Blocks while the bot is paused or inside Quiet Hours. Cancelling the worker still works."""
        title = (anime_cfg or db.get_anime(source_id) or {}).get("title", str(source_id))
        waited = False
        while self.paused or self._in_quiet_hours():
            waited = True
            label = "Paused" if self.paused else "Quiet hours"
            self.active_tasks_by_anime[source_id] = f"{title} ({label})"
            self._refresh_status_summary()
            await asyncio.sleep(3)
        if waited:
            self.active_tasks_by_anime.pop(source_id, None)
            self._refresh_status_summary()

    @staticmethod
    def _message_size_bytes(message) -> int:
        for attr in ("video", "document"):
            media = getattr(message, attr, None)
            size = getattr(media, "file_size", None) if media else None
            if isinstance(size, (int, float)):
                return int(size)
        return 0

    def _ignore_reason(self, message, parsed_info: dict) -> str:
        """Returns a short reason when the file must be ignored (keyword / too small), else ''."""
        words = db.get_ignore_keywords()
        if words:
            haystack = " ".join([
                str(getattr(getattr(message, "video", None), "file_name", "") or ""),
                str(getattr(getattr(message, "document", None), "file_name", "") or ""),
                str(getattr(message, "caption", "") or ""),
            ]).lower()
            for w in words:
                if w and w in haystack:
                    return f"keyword '{w}'"
        min_mb = db.get_min_size_mb()
        if min_mb > 0:
            size = self._message_size_bytes(message)
            if size and size < min_mb * 1024 * 1024:
                return f"smaller than {min_mb} MB"
        return ""

    async def _record_failure(self, task: dict, anime_cfg: dict, reason: str):
        msg = task.get("source_msg")
        chat = getattr(msg, "chat", None)
        parsed = task.get("parsed", {})
        try:
            await db.add_failed({
                "source_id": int(anime_cfg["source_id"]),
                "chat_id": int(getattr(chat, "id", 0) or anime_cfg["source_id"]),
                "msg_id": int(getattr(msg, "id", 0) or 0),
                "file_name": parsed.get("file_name", ""),
                "anime": anime_cfg.get("title", ""),
                "quality": parsed.get("quality", ""),
                "ep_key": task.get("ep_key", ""),
                "reason": str(reason)[:200],
                "time": time.strftime("%d %b %H:%M")
            })
        except Exception as e:
            print(f"[Failed List Warning] {e}")

    async def _clear_failure(self, task: dict):
        msg = task.get("source_msg")
        try:
            source_id = int(task["anime_cfg"]["source_id"])
            await db.remove_failed(source_id, int(getattr(msg, "id", 0) or 0))
        except Exception:
            pass

    def status_snapshot(self) -> dict:
        """Numbers for the Live Status panel."""
        per_anime = []
        for sid, q in self.anime_queues.items():
            info = db.get_anime(sid) or {}
            per_anime.append({"id": sid, "title": info.get("title", str(sid)), "waiting": q.qsize(),
                              "now": self.active_tasks_by_anime.get(sid, "")})
        return {
            "paused": self.paused, "busy": self.is_processing, "queue": self.queue.qsize(),
            "done": self.total_completed, "failed": self.total_failed, "skipped": self.total_skipped,
            "uptime": int(time.time() - self.started_at), "per_anime": per_anime, "task": self.current_task_info,
        }

    def list_pending(self) -> list:
        """[(source_id, task), ...] in queue order (this is the numbering /qlist and /qremove use)."""
        out = []
        for sid, q in self.anime_queues.items():
            for task in list(q._queue):
                out.append((sid, task))
        return out

    def remove_pending(self, number: int):
        """Removes the Nth (1-based) waiting episode. Returns its task, or None."""
        if number < 1:
            return None
        count = 0
        for sid, q in self.anime_queues.items():
            for idx, task in enumerate(list(q._queue)):
                count += 1
                if count == number:
                    del q._queue[idx]
                    try:
                        q.task_done()
                    except ValueError:
                        pass
                    if task.get("ep_key"):
                        self.pending_keys.discard(task["ep_key"])
                    db.resume_remove(task.get("resume_id"))
                    self._schedule_persist()
                    return task
        return None

    async def retry_failed(self) -> tuple:
        """Re-fetches every failed source message and queues it again. Returns (queued, skipped)."""
        queued = skipped = 0
        if not self.user_app:
            return 0, 0
        for rec in list(db.get_failed()):
            try:
                cfg = db.get_anime(rec.get("source_id"))
                if not cfg:
                    skipped += 1
                    continue
                msg = await self.user_app.get_messages(int(rec["chat_id"]), int(rec["msg_id"]))
                if not msg or getattr(msg, "empty", False):
                    skipped += 1
                    continue
                result = await self.enqueue_episode(msg, cfg, notify=False)
                if result == "added":
                    await db.remove_failed(rec["source_id"], rec["msg_id"])
                    queued += 1
                else:
                    skipped += 1
            except Exception as e:
                print(f"[Retry Failed Warning] {e}")
                skipped += 1
        return queued, skipped

    def _build_report_text(self) -> str:
        st = db.get_stats()
        done = int(st.get("completed", 0))
        failed = int(st.get("failed", 0))
        skipped = int(st.get("skipped", 0))
        lines = [
            "📊 **𝐃𝐀𝐈𝐋𝐘 𝐑𝐄𝐏𝐎𝐑𝐓**",
            "━━━━━━━━━━━━━━━━━━━━━━━━━━",
            f"╭ 📅 **Date:** `{self._local_now().strftime('%d %b %Y')}`",
            f"├ ✅ **Uploaded:** `{done}`",
            f"├ ❌ **Failed:** `{failed}`",
            f"├ ⏭ **Skipped:** `{skipped}`",
            f"╰ 📋 **Still waiting in queue:** `{self.queue.qsize()}`",
        ]
        by = st.get("by_anime") or {}
        if by:
            lines.append("")
            lines.append("🎬 **Per anime:**")
            for name, n in sorted(by.items(), key=lambda kv: -kv[1])[:15]:
                lines.append(f"• {name}: `{n}`")
        pending_failed = len(db.get_failed())
        if pending_failed:
            lines.append("")
            lines.append(f"⚠️ `{pending_failed}` failed episode(s) waiting - open /failed to retry.")
        return "\n".join(lines)

    async def send_report_now(self):
        await self._notify_owner(self._build_report_text(), "report")

    async def send_backup_file(self, caption: str = "💾 FlyTon bot backup") -> bool:
        """Sends the full database as a .json file (restore with /restore on that file)."""
        ok = False
        payload = db.export_json().encode("utf-8")
        for chat_id in self._log_targets():
            try:
                buf = io.BytesIO(payload)
                buf.name = f"flyton_backup_{self._local_now().strftime('%Y%m%d_%H%M')}.json"
                await self.bot_app.send_document(chat_id, buf, caption=caption)
                ok = True
            except Exception as e:
                print(f"[Backup Send Warning] {chat_id}: {e}")
        return ok

    async def _daily_report_loop(self):
        """Once a day at the report hour: report text (+ backup file if auto-backup is on)."""
        while True:
            try:
                await asyncio.sleep(60)
                if not db.get_daily_report() and not db.get_auto_backup():
                    continue
                now = self._local_now()
                today = now.strftime("%Y-%m-%d")
                if now.hour != db.get_report_hour() or db.get_stats().get("last_report") == today:
                    continue
                if db.get_daily_report():
                    await self.send_report_now()
                if db.get_auto_backup():
                    await self.send_backup_file("💾 Daily auto-backup")
                db.stats_mark_reported()
                await db.save_db()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"[Daily Report Warning] {e}")

    def drop_anime_pending(self, source_id: int) -> int:
        """Removes every waiting episode of one anime (used by /del_anime). Returns how many."""
        q = self.anime_queues.get(int(source_id))
        count = 0
        if q:
            for task in list(q._queue):
                try:
                    q._queue.remove(task)
                    q.task_done()
                except Exception:
                    continue
                if task.get("ep_key"):
                    self.pending_keys.discard(task["ep_key"])
                db.resume_remove(task.get("resume_id"))
                count += 1
        if count:
            self._schedule_persist()
        return count

    def clear_pending_queue(self) -> int:
        count = 0
        for q in self.anime_queues.values():
            while not q.empty():
                try:
                    q.get_nowait()
                    q.task_done()
                    count += 1
                except Exception:
                    break
        self.pending_keys.clear()
        db.resume_clear()
        self._schedule_persist()
        return count

    # =========================================================================
    # 8. RESTART SAFETY: the waiting queue is saved to the cloud DB and restored on start
    # =========================================================================
    def _schedule_persist(self, delay: float = 5.0):
        """One cloud save a few seconds after the last queue change (a 119-episode batch = 1 save, not 119)."""
        if self._persist_task and not self._persist_task.done():
            return
        async def _run():
            try:
                await asyncio.sleep(delay)
                await db.save_db()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"[Queue Persist Warning] {e}")
        try:
            self._persist_task = asyncio.get_running_loop().create_task(_run())
        except RuntimeError:
            self._persist_task = None

    async def cleanup_progress_messages(self):
        """Shutdown: delete the 'Uploading ...' bars that would otherwise stay in the channel forever."""
        for hid in list(self._progress_handles):
            handle = self._progress_by_id.get(hid)
            if not handle:
                continue
            try:
                await asyncio.wait_for(self._stop_and_delete_channel_progress(handle), timeout=4)
            except Exception:
                pass

    async def flush_state(self):
        """Called on shutdown (Render sends SIGTERM): save the queue right now."""
        for timer in list(self._sticker_timers.values()):
            timer.cancel()
        await self.cleanup_progress_messages()
        if self._persist_task and not self._persist_task.done():
            self._persist_task.cancel()
        try:
            await asyncio.wait_for(db.save_db(), timeout=20)
            print(f"[Shutdown] Queue saved ({len(db.get_resume_queue())} waiting episodes).")
        except Exception as e:
            print(f"[Shutdown] Could not save queue: {e}")

    async def resume_after_restart(self) -> int:
        """Puts the episodes that were waiting before the restart back into the queues. Returns how many."""
        saved = list(db.get_resume_queue())
        if not saved or not self.user_app:
            return 0
        self._resuming = True   # the sticker engine waits while the queue is being rebuilt
        try:
            return await self._resume_after_restart_inner(saved)
        finally:
            self._resuming = False

    async def _resume_after_restart_inner(self, saved: list) -> int:
        db.resume_clear()  # enqueue_episode() re-adds each one that really gets queued
        by_chat = {}
        for rec in saved:
            by_chat.setdefault((rec.get("chat_id"), rec.get("source_id")), []).append(rec.get("msg_id"))
        restored = 0
        for (chat_id, source_id), ids in by_chat.items():
            cfg = db.get_anime(source_id)
            if not cfg or chat_id is None:
                continue
            ids = sorted(i for i in ids if i)
            for i in range(0, len(ids), 50):
                try:
                    msgs = await self.user_app.get_messages(int(chat_id), ids[i:i + 50])
                    if not isinstance(msgs, list):
                        msgs = [msgs]
                    for msg in msgs:
                        if not msg or getattr(msg, "empty", False):
                            continue
                        if await self.enqueue_episode(msg, db.get_anime(source_id) or cfg, notify=False) == "added":
                            restored += 1
                    await asyncio.sleep(1)
                except Exception as e:
                    print(f"[Resume Warning] {e}")
        if restored:
            self._schedule_persist()
            await self._notify_owner(
                f"♻️ **Restart ke baad queue wapas aa gayi!**\n`{restored}` episodes dobara queue me daal diye gaye (jo pehle se ho chuke the wo skip).",
                "info"
            )
        print(f"[Resume] Restored {restored} waiting episodes after restart.")
        return restored


# Global Worker Instance
worker = AutomationWorker()
