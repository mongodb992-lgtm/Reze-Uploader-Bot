import copy
import json
import os
import time
import asyncio
from datetime import datetime, timedelta, timezone
from pyrogram.types import InputMediaDocument
from pyrogram.errors import FloodWait, MessageNotModified
from config import Config
from storage import store
from rename_flow import normalize_output_mode

# Local backup file and Cloud Multi-File constants
LOCAL_DB_FILE = "db_backup.json"
LEGACY_DB_HEADER = "DATABASE_STORAGE_V1"
INDEX_HEADER = "DATABASE_FILE_INDEX_V2\n"

# Maximum size per JSON file part before rolling over to a new file (350 KB per part)
MAX_PART_SIZE_BYTES = 350 * 1024

# Telegram backup pacing (the bot itself never waits for it, see Database.save_db)
TG_MIN_GAP = 3.0            # saves that arrive within this many seconds share ONE Telegram upload
TG_UPLOAD_TIMEOUT = 120.0   # one Telegram backup may take at most this long (it is retried later)

DEFAULT_POST_TEMPLATE = (
    "<blockquote><b>{title} ({season})</b></blockquote>\n"
    "╭───────────────────\n"
    "➥ <b>Episode: {episode}{part}</b>\n"
    "➥ <b>Language: Hindi (Official)</b>\n"
    "➥ <b>Quality: {quality}</b>\n"
    "╰───────────────────\n"
    "<blockquote><b>‣ Power By: {tag}</b></blockquote>"
)

# Video caption template used when caption_mode = "custom" (set with /set_video_caption)
DEFAULT_VIDEO_CAPTION_TEMPLATE = "{filename}"
_BTN_COLORS = ("red", "green", "blue", "none")

# Every top-level part of the database (each one is its own document in MongoDB)
DATA_KEYS = (
    "animes", "leech_groups", "rename_bots", "completed_eps", "main_posts", "failed_eps", "stats",
    "sticker_counts", "resume_queue", "sticker_done", "ep_rounds", "ui_cache",
)
STICKER_MODES = ("episode", "count", "quality", "off")
NOTIFY_LEVELS = ("all", "important", "errors")


class _SafeDict(dict):
    """Unknown {variables} stay as literal text instead of crashing the caption."""
    def __missing__(self, key):
        return "{" + key + "}"


class Database:
    def __init__(self):
        self.client = None
        self.pinned_msg_id = None
        self.part_msg_ids = []  # Tracks message IDs of flyton_db_part1.json, part2.json, etc.
        self.cloud_sync_blocked = False  # True when the Telegram DB could not be read (protects it from being overwritten)

        # --- v5: MongoDB (primary) + throttled Telegram backup ---
        self.mongo_state = "off"      # off | loaded | fresh | down
        self.mongo_hold = False       # True = do NOT write to Mongo (Telegram data could not be read, protects your data)
        self.loaded_from = "new"      # mongo | telegram | local | new
        self.mongo_dirty = False
        self.alert_cb = None          # set by main.py: async callback(text) -> owner notification
        self._tg_last = 0.0
        self._tg_dirty = False
        self._tg_task = None
        self._mongo_task = None
        self._base_copy = {}
        self._mongo_alerted = False

        # --- v6: NON-BLOCKING saves. A slow / dead MongoDB or a Telegram FloodWait must never freeze the bot or its buttons.
        #     save_db() writes the local file and returns at once; ONE background task pushes the newest data to MongoDB
        #     (a burst of saves becomes one write) and ONE more task keeps the Telegram backup up to date.
        self._flush_task = None        # the MongoDB writer
        self._flush_wanted = False     # something was saved since the writer last looked
        self._flush_force_tg = False   # a save asked for an immediate Telegram backup
        self._tg_lock = None           # one Telegram upload at a time (created lazily: it belongs to the running event loop)
        self._tg_lock_loop = None
        self._tg_force = False         # next Telegram backup must not wait for the throttle interval
        self._tg_dirty_since = 0.0
        self._tg_wake = None           # wakes the sleeping uploader (set while it runs)
        self._tg_block_until = 0.0     # Telegram FloodWait: no upload before this moment (nothing sleeps, it just waits)
        self._tg_retry_at = 0.0        # after a failed upload: next try not before this moment (exponential back-off)
        self._tg_fail_n = 0
        self.tg_last_error = ""

        # Default database structure supporting all advanced automation features
        self.data = {
            "animes": {},         # Source ID -> {target_id, season, mode, title, thumb_msg_id, post_pic_file_id, ...}
            "leech_groups": [],   # List of {group_id, command, flag}
            "rename_bots": [],    # List of {username, command}
            "completed_eps": [],  # Duplicate Episode Blocker records
            "main_posts": {},     # Per-Anime 12-Hour Active Main Channel Post Tracker
            "failed_eps": [],     # Episodes that failed (for /failed + /retry)
            "stats": {},          # Daily report counters
            "sticker_counts": {}, # Per-anime sticker divider counters
            "resume_queue": [],   # Waiting episodes (chat_id + msg_id) so a Render restart does not lose the queue
            "sticker_done": [],   # (old, kept for compatibility)
            "ep_rounds": {},      # v5: per-episode upload rounds -> {"<src>_<season>_E<ep>": {"q": [...], "sent": bool, "ts": t}}
            "ui_cache": {},       # v5: Telegram file_ids of the panel pictures
            "settings": {
                "custom_tag": Config.DEFAULT_TAG,
                "caption_mode": Config.DEFAULT_CAPTION_MODE,
                "rename_output": normalize_output_mode(Config.DEFAULT_RENAME_OUTPUT),   # video | document
                "allowed_qualities": ["ALL"],
                "duplicate_check": True,
                "default_thumb_id": None,
                "default_post_pic_msg_id": None,
                "default_post_pic_file_id": None,
                # Sticker Divider Settings (After every 3 uploaded videos)
                "sticker_msg_id": None,
                "sticker_file_id": None,
                "sticker_interval": 0,        # only used in mode "count" (every N videos)
                "sticker_auto_v4": True,
                "sticker_v5": True,
                "sticker_mode": "episode",    # episode = after the LAST quality of an episode | count | quality | off
                "sticker_quality": "",        # mode "quality": send the sticker after this quality (e.g. 1080p)
                "sticker_expected": [],       # qualities that make an episode "complete" ([] = detect automatically)
                "sticker_grace": 60,          # seconds to wait for another quality before the sticker is sent (auto detect)
                # Main Channel Auto-Post & 12-Hour Auto-Edit Settings
                "main_channel_id": None,
                "auto_post_enabled": True,
                "post_edit_window_hours": 12,
                "watch_btn_text": "📤 WATCH & DOWNLOAD 📤",
                "news_btn_text": "• ANIME NEWS •",
                "news_btn_url": "https://t.me/FlyTon_Anime",
                "backup_btn_text": "• ALL BACKUP •",
                "backup_btn_url": "https://t.me/FlyTon_Anime",
                "post_caption_template": DEFAULT_POST_TEMPLATE,
                # Colours of the 3 Main Channel post buttons: [watch, news, backup]
                "post_btn_colors": ["red", "red", "red"],
                # Custom caption for videos uploaded in the Target Channel (caption_mode = custom)
                "video_caption_template": DEFAULT_VIDEO_CAPTION_TEMPLATE,
                # ---- Pro controls (all OFF / neutral by default, so behaviour stays the same) ----
                "ignore_keywords": [],
                "min_size_mb": 0,
                "sudo_users": [],
                "log_channel_id": None,
                "log_mode": "both",
                "quiet_hours": {"enabled": False, "start": 2, "end": 6},
                "daily_report": True,
                "report_hour": 23,
                "auto_backup": True,
                "filename_template": "",
                # ---- v5 pro settings ----
                "notify_level": "all",        # all | important | errors
                "progress_bar": True,         # the "Uploading 720p" bar in the target channel
                "cooldown": None,             # seconds between two uploads (None = QUEUE_COOLDOWN env)
                "auto_retry": 0,              # retry a failed episode 0-3 times before it goes to the Failed list
                "tz_offset": None,            # hours from UTC (None = TZ_OFFSET_HOURS env)
                "panel_pic_mode": "auto",     # auto (picture per panel) | custom (your photo) | off
                "panel_pic_file_id": None,
                "panel_pic_msg_id": None,
                "fancy_ui": None,             # v6: boxed small-caps look for the bot's messages (None = follow the FANCY_UI env switch)
                "mongo_extra": []             # Mongo URIs added from the bot panel (never exported in backups)
            }
        }

    # =========================================================================
    # 1. STORAGE: MongoDB (multi-cluster mirror) first, Telegram DB-channel as backup / migration source
    # =========================================================================
    async def init_db(self, bot_client):
        """
        Start-up order:
          1. local disk copy (only a cache - Render wipes it on every deploy)
          2. MongoDB (all clusters, newest copy of every part wins)      <- the real database now
          3. Telegram DB channel: read ONLY when MongoDB is empty (first-time migration) or not configured
        Nothing is ever overwritten with defaults when a source could not be read.
        """
        self.client = bot_client
        self._load_local()

        self.mongo_state = await self._init_mongo()
        if self.mongo_state == "loaded":
            self.loaded_from = "mongo"
            self._finish_load()
            await self._mongo_sync_after_load()
            self._start_background()
            return

        tg = await self._init_telegram()
        self.loaded_from = {"loaded": "telegram", "migrated": "telegram"}.get(tg, "local" if tg in ("blocked", "error", "nochannel") else "new")
        self._finish_load()

        if self.mongo_state == "fresh":
            if tg in ("blocked", "error"):
                # Telegram HAS data but could not be read right now: do not fill the empty MongoDB with defaults.
                self.mongo_hold = True
                print("[DB Warning] Telegram DB unreadable and MongoDB is empty -> MongoDB writes are ON HOLD. Restart the bot to retry.")
            else:
                wrote = await store.save(self.data, force=True)
                print(f"[DB Migration] Settings copied to MongoDB ({wrote} cluster(s)) from {self.loaded_from}.")
        elif tg in ("migrated", "fresh", "emptyindex") and self.mongo_state == "off":
            await self.save_db()
        if self.mongo_state != "off":
            self._start_background()

    # ---- step 1: local disk cache
    def _load_local(self):
        if os.path.exists(LOCAL_DB_FILE):
            try:
                with open(LOCAL_DB_FILE, "r", encoding="utf-8") as f:
                    self._merge_loaded_data(json.load(f))
            except Exception as e:
                print(f"[DB Warning] Local backup file read error: {e}")

    def _finish_load(self):
        """Remember what the data looked like right after loading (used to merge safely if MongoDB comes back later)."""
        self._base_copy = copy.deepcopy(self.data)

    # ---- step 2: MongoDB
    async def _init_mongo(self) -> str:
        """Returns: off (not configured) | down (configured, unreachable) | fresh (empty) | loaded."""
        uris = Config.mongo_uris()
        extra = [u for u in (self.data["settings"].get("mongo_extra") or []) if isinstance(u, str)]
        if not uris and not extra:
            return "off"
        if not store.available:
            print(f"[DB Warning] MONGO_URI is set but pymongo is not installed ({store.import_error}). Using Telegram storage.")
            return "off"
        print(f"[DB] Connecting to {len(uris) + len(extra)} MongoDB cluster(s)...")
        await store.connect(uris, extra)
        if not store.healthy:
            await asyncio.sleep(4)                     # Atlas cold start / DNS hiccup: one more try
            for node in store.nodes:
                node.retry_at = 0.0
            await store.heal()
        if not store.healthy:
            print("[DB Warning] MongoDB is configured but NOT reachable. Running on Telegram/local data until it comes back.")
            return "down"
        snapshot = await store.load()
        if snapshot is None:
            print("[DB] MongoDB is empty (first start with MongoDB).")
            return "fresh"
        self._merge_loaded_data(snapshot)
        self._save_local()
        # clusters that were added from the bot panel live inside the database itself
        more = [u for u in (self.data["settings"].get("mongo_extra") or []) if isinstance(u, str)]
        if more:
            await store.connect([], more)
        print(f"[DB Success] Loaded from MongoDB ({len(store.healthy)} cluster(s) online, version {store.version}).")
        return "loaded"

    async def _mongo_sync_after_load(self):
        """Repairs clusters that were behind / newly added (only the differences are written)."""
        try:
            await store.save(self.data)
        except Exception as e:
            print(f"[DB Warning] Mongo repair sync failed: {e}")

    # ---- step 3: Telegram DB channel (legacy storage)
    async def _init_telegram(self) -> str:
        """Returns: loaded | migrated | fresh | emptyindex | blocked | error | nochannel."""
        if not Config.DB_CHANNEL_ID:
            print("[DB Warning] DB_CHANNEL_ID is not configured! Operating with local disk storage only.")
            return "nochannel"

        try:
            chat = await self.client.get_chat(Config.DB_CHANNEL_ID)
            pinned = chat.pinned_message

            # CASE A: Multi-File JSON Index (V2)
            if pinned and pinned.text and pinned.text.startswith("DATABASE_FILE_INDEX_V2"):
                self.pinned_msg_id = pinned.id
                raw_index = pinned.text.replace("DATABASE_FILE_INDEX_V2", "", 1).strip()
                index_data = json.loads(raw_index)
                self.part_msg_ids = index_data.get("part_msg_ids", [])

                combined_bytes = b""
                parts_failed = False
                for msg_id in self.part_msg_ids:
                    try:
                        part_msg = await self.client.get_messages(Config.DB_CHANNEL_ID, int(msg_id))
                        if part_msg and part_msg.document:
                            dl_path = await self.client.download_media(
                                part_msg,
                                file_name=f"temp_load_{msg_id}.json"
                            )
                            if dl_path and os.path.exists(dl_path):
                                with open(dl_path, "rb") as pf:
                                    combined_bytes += pf.read()
                                os.remove(dl_path)
                            else:
                                parts_failed = True
                        else:
                            parts_failed = True
                    except Exception as part_err:
                        parts_failed = True
                        print(f"[DB Warning] Failed to load DB part message {msg_id}: {part_err}")

                combined_str = combined_bytes.decode("utf-8", errors="replace") if combined_bytes else ""

                cloud_data = None
                if combined_str.strip() and not parts_failed:
                    try:
                        cloud_data = json.loads(combined_str)
                    except Exception as json_err:
                        print(f"[DB Error] Cloud database JSON is corrupt: {json_err}")

                if cloud_data is not None:
                    self._merge_loaded_data(cloud_data)
                    self._save_local()
                    print(
                        f"[DB Success] Loaded Multi-File Cloud Database across "
                        f"{len(self.part_msg_ids)} file(s)! (Index Msg ID: {self.pinned_msg_id})"
                    )
                    return "loaded"
                if self.part_msg_ids:
                    # Cloud DB exists but could not be read. NEVER overwrite it with an empty/default DB!
                    self.cloud_sync_blocked = True
                    print(
                        "[DB Error] Cloud database could not be loaded. Cloud sync is PAUSED to protect "
                        "your saved data (only local backup is written). Fix the DB Channel and restart."
                    )
                    return "blocked"
                print("[DB Warning] Multi-file index had no parts.")
                return "emptyindex"

            # CASE B: Legacy Single-Message Text Database (V1) -> migrate
            if pinned and pinned.text and pinned.text.startswith(LEGACY_DB_HEADER):
                print("[DB Migration] Found legacy text database (V1). Migrating...")
                self.pinned_msg_id = pinned.id
                raw_json = pinned.text.replace(LEGACY_DB_HEADER, "", 1).strip()
                self._merge_loaded_data(json.loads(raw_json))
                self._save_local()
                return "migrated"

            # CASE C: Fresh Setup
            print("[DB Info] No existing cloud database found.")
            return "fresh"

        except Exception as e:
            # IMPORTANT (v5 fix): any failure here also protects the cloud copy from being overwritten by defaults
            self.cloud_sync_blocked = True
            print(f"[DB Error] Failed to read DB Channel (Ensure Controller Bot is Admin): {e}")
            return "error"

    def _merge_loaded_data(self, loaded: dict):
        """Safely merges loaded JSON data with the current schema without losing new fields."""
        if not isinstance(loaded, dict):
            return
        for key in DATA_KEYS:
            if key in loaded and loaded[key] is not None:
                self.data[key] = loaded[key]
        if "settings" in loaded and isinstance(loaded["settings"], dict):
            self.data["settings"].update(loaded["settings"])
        for key, empty in (("ep_rounds", {}), ("ui_cache", {}), ("sticker_counts", {})):
            if not isinstance(self.data.get(key), dict):
                self.data[key] = empty
        # One-time migration (v5): sticker settings written by an OLDER version (a "every 1 video" interval that was set
        # by accident, drifting counters, old "done" lists) are reset ONCE to the new, safe default "after the last quality".
        if isinstance(loaded.get("settings"), dict) and not loaded["settings"].get("sticker_v5"):
            self._reset_sticker_state()

    def _reset_sticker_state(self):
        st = self.data["settings"]
        st["sticker_v5"] = True
        st["sticker_auto_v4"] = True
        st["sticker_mode"] = "episode"
        st["sticker_interval"] = 0
        st["sticker_quality"] = ""
        st["sticker_expected"] = []
        self.data["sticker_counts"] = {}
        self.data["sticker_done"] = []
        self.data["ep_rounds"] = {}
        for info in self.data.get("animes", {}).values():
            if isinstance(info, dict):
                info["sticker_interval"] = 0
                info["sticker_mode"] = ""
                info["sticker_quality"] = ""
                info["sticker_expected"] = []

    def _save_local(self):
        """Saves a complete backup copy of the database to the local disk (atomic: never half-written)."""
        try:
            tmp = LOCAL_DB_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False)
            os.replace(tmp, LOCAL_DB_FILE)
        except Exception as e:
            print(f"[DB Warning] Local backup write error: {e}")

    # ---- background: reconnect dead clusters, repair, owner alerts
    def _start_background(self):
        if self._mongo_task and not self._mongo_task.done():
            return
        try:
            self._mongo_task = asyncio.get_running_loop().create_task(self._mongo_loop())
        except RuntimeError:
            self._mongo_task = None

    async def _alert(self, text: str):
        if self.alert_cb:
            try:
                await self.alert_cb(text)
            except Exception:
                pass

    async def _mongo_loop(self):
        while True:
            try:
                await asyncio.sleep(45)
                if not store.configured:
                    continue
                back = await store.heal()
                if back:
                    if self.mongo_state == "down":
                        await self._late_attach()
                    else:
                        await store.save(self.data)
                    await self._alert("🟢 **MongoDB cluster wapas online:** " + ", ".join(f"`{n.label}`" for n in back))
                if store.enabled:
                    if self._mongo_alerted:
                        self._mongo_alerted = False
                    if self.mongo_dirty and not self.mongo_hold:
                        await self.save_db()
                elif not self._mongo_alerted:
                    self._mongo_alerted = True
                    await self._alert(
                        "⚠️ **MongoDB abhi reachable nahi hai.**\nBot chalta rahega (local + Telegram backup), "
                        "wapas aate hi sab sync ho jayega."
                    )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"[Mongo Loop Warning] {e}")

    async def _late_attach(self):
        """
        MongoDB came back after we started without it. Everything we did NOT change meanwhile is taken from MongoDB;
        what you changed in the meantime is kept (merged field by field).
        """
        snapshot = await store.load()
        if snapshot is None:
            self.mongo_state = "loaded"
            await store.save(self.data, force=True)
            return
        base, changed = self._base_copy, []
        merged = {}
        for key, snap_val in snapshot.items():
            cur, was = self.data.get(key), base.get(key)
            if cur == was:
                merged[key] = snap_val                       # untouched here -> MongoDB's copy wins
            elif isinstance(cur, dict) and isinstance(snap_val, dict):
                changed.append(key)
                m = dict(snap_val)
                for sk, sv in cur.items():
                    if not isinstance(was, dict) or was.get(sk) != sv:
                        m[sk] = sv                           # changed here -> keep it
                for sk in (was or {}):
                    if sk not in cur:
                        m.pop(sk, None)                      # deleted here -> stays deleted
                merged[key] = m
            elif key == "completed_eps" and isinstance(cur, list) and isinstance(snap_val, list):
                changed.append(key)
                merged[key] = snap_val + [x for x in cur if x not in snap_val]
            else:
                changed.append(key)                          # other lists changed here: keep ours
        self._merge_loaded_data(merged)
        self.mongo_state = "loaded"
        self.mongo_dirty = True
        self._finish_load()
        await store.save(self.data)
        print(f"[DB] MongoDB re-attached (your recent changes kept in: {', '.join(changed) or 'nothing'}).")

    # ---- saving
    def _public_data(self) -> dict:
        """The data as it may leave the server (backups / Telegram): no Mongo URIs, no picture cache."""
        out = dict(self.data)
        out["settings"] = {k: v for k, v in self.data["settings"].items() if k != "mongo_extra"}
        out.pop("ui_cache", None)
        return out

    def _split_json_into_parts(self, full_json_str: str) -> list:
        """
        Splits the serialized JSON database into multiple file chunks if it exceeds MAX_PART_SIZE_BYTES.
        When Part 1 gets full, Part 2 is automatically created.
        """
        encoded = full_json_str.encode("utf-8")
        if len(encoded) <= MAX_PART_SIZE_BYTES:
            return [encoded]

        parts = []
        for i in range(0, len(encoded), MAX_PART_SIZE_BYTES):
            parts.append(encoded[i:i + MAX_PART_SIZE_BYTES])
        return parts

    async def save_db(self, force_tg: bool = False):
        """
        Saves everything:  local disk (right now)  ->  MongoDB (all clusters, only the changed parts)  ->  Telegram backup.

        v6: this returns immediately. MongoDB and Telegram are written by background tasks that merge a burst of saves
        into ONE write, so a slow / unreachable MongoDB or a Telegram FloodWait can no longer freeze commands or buttons.
        Use `await db.flush()` where you really must wait (shutdown, restore).
        """
        if len(self.data.get("completed_eps", [])) > 5000:
            self.data["completed_eps"] = self.data["completed_eps"][-5000:]
        self._save_local()
        self._request_flush(force_tg=force_tg)

    @staticmethod
    def _task_alive(task) -> bool:
        """True when `task` is still running on the CURRENT event loop."""
        try:
            return task is not None and not task.done() and task.get_loop() is asyncio.get_running_loop()
        except RuntimeError:
            return False

    def _mongo_writable(self) -> bool:
        return bool(store.configured) and not self.mongo_hold and self.mongo_state != "down"

    def _request_flush(self, force_tg: bool = False):
        """Asks the background writer to push the newest data to MongoDB / Telegram. Never waits."""
        if not self._mongo_writable() and not self._tg_allowed(force_tg):
            return                                   # nothing to write to: the local file is all there is
        self._flush_wanted = True
        if force_tg:
            self._flush_force_tg = True
        if self._task_alive(self._flush_task):
            return                                   # the writer is busy: it will notice `_flush_wanted` when it is done
        try:
            self._flush_task = asyncio.get_running_loop().create_task(self._flush_runner())
        except RuntimeError:                         # no running event loop (plain sync caller)
            self._flush_task = None

    async def _flush_runner(self):
        """The ONE MongoDB writer. Runs while something new was saved; a burst of 50 saves costs 1-2 writes."""
        try:
            while self._flush_wanted:
                self._flush_wanted = False
                force, self._flush_force_tg = self._flush_force_tg, False
                await self._flush_once(force)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.mongo_dirty = True                  # the 45 s repair loop tries again
            print(f"[DB Save Warning] {e}")

    async def _flush_once(self, force_tg: bool = False):
        if self._mongo_writable():
            try:
                wrote = await store.save(self.data)
                self.mongo_dirty = wrote == 0
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.mongo_dirty = True
                print(f"[Mongo Save Warning] {e}")
        self._tg_note_change(force=force_tg)

    async def flush(self, timeout: float = 20.0, force_tg: bool = False) -> bool:
        """
        Waits (at most `timeout` seconds) until everything saved so far is in MongoDB and - with force_tg - in the
        Telegram backup too. Only for shutdown / restore: normal saves never wait. True = everything was written.
        """
        deadline = time.monotonic() + max(0.1, float(timeout))
        self._save_local()
        ok = True
        if self._mongo_writable():
            self._request_flush()
            task = self._flush_task
            if self._task_alive(task):
                done, _ = await asyncio.wait({task}, timeout=max(0.1, deadline - time.monotonic()))
                ok = bool(done) and not self.mongo_dirty
            else:
                ok = not self.mongo_dirty
        if force_tg and self._tg_allowed(True):
            left = deadline - time.monotonic()
            if left < 0.5:
                return False
            try:
                ok = await asyncio.wait_for(self._tg_run_upload(lock_timeout=left), timeout=left) and ok
            except asyncio.TimeoutError:
                ok = False
        return ok

    # ---- Telegram backup policy
    def _mongo_is_primary(self) -> bool:
        return store.enabled and not self.mongo_hold and self.mongo_state in ("loaded", "fresh")

    @staticmethod
    def _tg_mode() -> str:
        return Config.TG_DB_SYNC if Config.TG_DB_SYNC in ("auto", "always", "off") else "auto"

    def _tg_allowed(self, force: bool = False) -> bool:
        """May the settings be backed up to the Telegram DB channel at all right now?"""
        if not self.client or not Config.DB_CHANNEL_ID or self.cloud_sync_blocked:
            return False
        return force or self._tg_mode() != "off"

    def _tg_gap(self) -> float:
        """Minimum seconds between two Telegram backups: long when MongoDB is the main database, short otherwise."""
        if self._tg_mode() == "auto" and self._mongo_is_primary():
            return float(max(60, Config.TG_DB_SYNC_INTERVAL))
        return TG_MIN_GAP

    def _tg_wait_needed(self) -> float:
        """Seconds the Telegram backup still has to wait (throttle, FloodWait, back-off). 0 = upload now."""
        now = time.time()
        waits = [self._tg_block_until - now]                             # a FloodWait is always respected
        if not self._tg_force:
            waits.append(self._tg_retry_at - now)                        # back-off after a failed upload
            waits.append(self._tg_last + self._tg_gap() - now)           # throttle (long when MongoDB is the main database)
            waits.append(self._tg_dirty_since + TG_MIN_GAP - now)        # let a burst of saves finish first
        return max(0.0, *waits)

    def tg_wait_left(self) -> int:
        """Seconds until a Telegram FloodWait is over (0 = not paused). For the panel."""
        return max(0, int(self._tg_block_until - time.time() + 0.999))

    def tg_backup_state(self) -> str:
        """One short line for the panel / diagnostics: when the Telegram backup last worked, FloodWait pause, last error."""
        if not Config.DB_CHANNEL_ID:
            return "no DB channel set"
        if self.cloud_sync_blocked:
            return "paused (Telegram data was unreadable)"
        if self._tg_last:
            secs = max(0, int(time.time() - self._tg_last))
            ago = f"{secs}s" if secs < 90 else (f"{secs // 60} min" if secs < 5400 else f"{secs // 3600} h")
            parts = [f"last OK {ago} ago"]
        else:
            parts = ["no backup yet since start"]
        left = self.tg_wait_left()
        if left:
            parts.append(f"paused {left}s (FloodWait)")
        elif self.tg_last_error:
            parts.append(f"error: {self.tg_last_error[:50]}")
        elif self._tg_dirty:
            parts.append("changes waiting")
        return " • ".join(parts)

    def _tg_get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._tg_lock is None or self._tg_lock_loop is not loop:
            self._tg_lock, self._tg_lock_loop = asyncio.Lock(), loop
        return self._tg_lock

    def _tg_note_change(self, force: bool = False):
        """Marks the Telegram backup as out of date and makes sure the background uploader is running."""
        if not self._tg_allowed(force):
            return
        if not self._tg_dirty:
            self._tg_dirty = True
            self._tg_dirty_since = time.time()
        if force:
            self._tg_force = True
        self._tg_ensure_runner()
        if force and self._tg_wake is not None:
            self._tg_wake.set()                      # an idle uploader must not sleep through an "upload NOW"

    def _tg_ensure_runner(self):
        if self._task_alive(self._tg_task):
            return
        try:
            self._tg_task = asyncio.get_running_loop().create_task(self._tg_runner())
        except RuntimeError:
            self._tg_task = None

    async def _tg_runner(self):
        """Uploads the Telegram backup whenever it is due. Sleeping here blocks nobody: it is a background task."""
        self._tg_wake = wake = asyncio.Event()       # created here: it belongs to this event loop
        try:
            while self._tg_dirty:
                if not self._tg_allowed(self._tg_force):
                    self._tg_dirty = False           # mode off / no channel / database protected: nothing to do
                    break
                wait = self._tg_wait_needed()
                if wait > 0.05:
                    wake.clear()
                    try:
                        await asyncio.wait_for(wake.wait(), timeout=min(wait, 3600.0))
                    except asyncio.TimeoutError:
                        pass
                    continue                         # look again: it may be clean / forced / switched off by now
                await self._tg_run_upload()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[TG Backup Warning] {e}")
        finally:
            if self._tg_wake is wake:
                self._tg_wake = None

    async def _tg_run_upload(self, lock_timeout: float = None) -> bool:
        """One Telegram upload, never two at the same time. False = not done (busy / FloodWait / failed)."""
        lock = self._tg_get_lock()
        if lock_timeout is None:
            await lock.acquire()
        else:
            try:
                await asyncio.wait_for(lock.acquire(), max(0.1, lock_timeout))
            except asyncio.TimeoutError:
                return False
        try:
            if time.time() < self._tg_block_until:   # Telegram said "wait": do not hammer it
                return False
            self._tg_dirty = False                   # everything saved up to now goes into this upload
            self._tg_force = False
            ok = await self._tg_upload_state()
            if ok:
                self._tg_last = time.time()
                self._tg_fail_n = 0
                self._tg_retry_at = 0.0
                self.tg_last_error = ""
            else:
                self._tg_dirty = True
                if time.time() >= self._tg_block_until:        # a plain failure (a FloodWait has its own timer)
                    self._tg_fail_n += 1
                    self._tg_retry_at = time.time() + min(900.0, 20.0 * 2 ** min(self._tg_fail_n - 1, 5))
                if self._tg_allowed():
                    self._tg_ensure_runner()         # retry later, by itself
            return ok
        finally:
            lock.release()

    async def backup_to_telegram_now(self) -> bool:
        """Panel button: upload the JSON backup to the DB channel right now (False = could not: FloodWait / busy / error)."""
        if not self._tg_allowed(True):
            return False
        return await self._tg_run_upload(lock_timeout=20.0)

    async def _tg_upload_state(self) -> bool:
        """
        Uploads / updates the `.json` part files + pinned index in the Private DB Channel. True = all uploaded.
        Never raises and never sleeps: a FloodWait only pauses the Telegram backup (`_tg_block_until`), the rest of the
        bot keeps running at full speed.
        """
        try:
            await asyncio.wait_for(self._tg_upload_inner(), timeout=TG_UPLOAD_TIMEOUT)
            return True
        except FloodWait as e:
            wait = int(getattr(e, "value", 0) or 0) or 30
            self._tg_block_until = time.time() + wait + 1
            self.tg_last_error = f"FloodWait {wait}s"
            print(f"[DB Cloud Sync] Telegram asks to wait {wait}s - the Telegram backup pauses, the bot keeps running.")
        except asyncio.TimeoutError:
            self.tg_last_error = f"timeout after {TG_UPLOAD_TIMEOUT:g}s"
            print(f"[DB Cloud Sync Warning] Telegram backup took longer than {TG_UPLOAD_TIMEOUT:g}s - will retry.")
        except Exception as e:
            self.tg_last_error = f"{type(e).__name__}: {e}"[:200]
            print(f"[DB Cloud Sync Warning] {e}")
        return False

    async def _tg_upload_inner(self):
        full_json_str = json.dumps(self._public_data(), indent=2, ensure_ascii=False)
        byte_parts = self._split_json_into_parts(full_json_str)
        new_part_msg_ids = list(self.part_msg_ids)

        for idx, part_bytes in enumerate(byte_parts):
            part_num = idx + 1
            temp_filename = f"flyton_db_part{part_num}.json"
            try:
                with open(temp_filename, "wb") as tf:
                    tf.write(part_bytes)

                caption_text = (
                    f"📦 **FlyTon Cloud Database — Part {part_num}/{len(byte_parts)}**\n"
                    f"📊 **Size:** `{len(part_bytes) / 1024:.2f} KB`"
                )

                if idx < len(new_part_msg_ids) and new_part_msg_ids[idx]:
                    msg_id = new_part_msg_ids[idx]
                    try:
                        await self.client.edit_message_media(
                            chat_id=Config.DB_CHANNEL_ID,
                            message_id=msg_id,
                            media=InputMediaDocument(
                                media=temp_filename,
                                caption=caption_text
                            )
                        )
                    except MessageNotModified:
                        pass
                    except FloodWait:
                        raise
                    except Exception:
                        sent_doc = await self.client.send_document(
                            chat_id=Config.DB_CHANNEL_ID,
                            document=temp_filename,
                            caption=caption_text
                        )
                        new_part_msg_ids[idx] = sent_doc.id
                else:
                    sent_doc = await self.client.send_document(
                        chat_id=Config.DB_CHANNEL_ID,
                        document=temp_filename,
                        caption=caption_text
                    )
                    new_part_msg_ids.append(sent_doc.id)
            finally:
                try:
                    if os.path.exists(temp_filename):
                        os.remove(temp_filename)
                except OSError:
                    pass

        extra_ids = [m for m in new_part_msg_ids[len(byte_parts):] if m]
        if extra_ids:
            try:
                await self.client.delete_messages(Config.DB_CHANNEL_ID, extra_ids)
            except FloodWait:
                raise
            except Exception as del_err:
                print(f"[DB Info] Could not delete old DB part messages: {del_err}")
        self.part_msg_ids = new_part_msg_ids[:len(byte_parts)]

        index_payload = INDEX_HEADER + json.dumps(
            {
                "part_msg_ids": self.part_msg_ids,
                "total_parts": len(self.part_msg_ids),
                "animes_count": len(self.data.get("animes", {})),
                "completed_eps_count": len(self.data.get("completed_eps", []))
            },
            indent=2
        )

        if self.pinned_msg_id:
            try:
                await self.client.edit_message_text(
                    chat_id=Config.DB_CHANNEL_ID,
                    message_id=self.pinned_msg_id,
                    text=index_payload
                )
            except MessageNotModified:
                pass
            except FloodWait:
                raise
            except Exception:
                pinned_msg = await self.client.send_message(Config.DB_CHANNEL_ID, index_payload)
                await pinned_msg.pin(disable_notification=True)
                self.pinned_msg_id = pinned_msg.id
        else:
            pinned_msg = await self.client.send_message(Config.DB_CHANNEL_ID, index_payload)
            await pinned_msg.pin(disable_notification=True)
            self.pinned_msg_id = pinned_msg.id

    async def close(self):
        """Shutdown: one last (time-limited) save to MongoDB / Telegram, then stop the background tasks."""
        try:
            await self.flush(timeout=12.0, force_tg=self._tg_dirty and self._tg_allowed())
        except Exception as e:
            print(f"[Shutdown Warning] final database save: {e}")
        for task in (self._mongo_task, self._tg_task, self._flush_task):
            if task and not task.done():
                task.cancel()
        try:
            await store.close()
        except Exception:
            pass


    # =========================================================================
    # 2. MULTI-CHANNEL ANIME MAPPING & PER-ANIME POST PICTURE / THUMBNAIL
    # =========================================================================
    async def add_anime(self, source_id: int, target_id: int, season: str, mode: str, title: str, thumb_msg_id: int = None):
        key = str(source_id)
        existing = self.data["animes"].get(key, {})

        self.data["animes"][key] = {
            "source_id": int(source_id),
            "target_id": int(target_id),
            "season": season.upper().strip(),
            "mode": mode.lower().strip(),
            "title": title.strip(),
            "thumb_msg_id": thumb_msg_id if thumb_msg_id is not None else existing.get("thumb_msg_id"),
            "thumb_file_id": existing.get("thumb_file_id"),
            "post_pic_msg_id": existing.get("post_pic_msg_id") or existing.get("thumb_msg_id"),
            "post_pic_file_id": existing.get("post_pic_file_id") or existing.get("thumb_file_id"),
            "watch_url": existing.get("watch_url", "AUTO"),
            "news_url": existing.get("news_url", ""),
            "backup_url": existing.get("backup_url", ""),
            "audio": existing.get("audio", "Hindi [Dual Audio]"),
            "genres": existing.get("genres", "Action, Adventure, Fantasy"),
            "part_label": existing.get("part_label", ""),
            # Per-anime pro settings (kept when /add_anime is run again)
            "offset": existing.get("offset", 0),
            "qualities": existing.get("qualities", []),
            "video_caption": existing.get("video_caption", ""),
            "post_template": existing.get("post_template", ""),
            "status": existing.get("status", ""),
            "next_ep": existing.get("next_ep", ""),
            "sticker_file_id": existing.get("sticker_file_id"),
            "sticker_msg_id": existing.get("sticker_msg_id"),
            "sticker_interval": existing.get("sticker_interval", 0),
            "sticker_mode": existing.get("sticker_mode", ""),
            "sticker_quality": existing.get("sticker_quality", ""),
            "sticker_expected": existing.get("sticker_expected", [])
        }
        await self.save_db()

    async def del_anime(self, source_id: int) -> bool:
        key = str(source_id)
        if key in self.data["animes"]:
            del self.data["animes"][key]
            # clean everything that belonged to this anime
            self.data.setdefault("sticker_counts", {}).pop(key, None)
            self.data.setdefault("main_posts", {}).pop(f"anime_{key}", None)
            self.data["failed_eps"] = [r for r in self.data.get("failed_eps", []) if str(r.get("source_id")) != key]
            self.data["resume_queue"] = [r for r in self.data.get("resume_queue", []) if str(r.get("source_id")) != key]
            self.data["sticker_done"] = [g for g in self.data.get("sticker_done", []) if not g.startswith(key + "_")]
            self.data["ep_rounds"] = {g: r for g, r in self.data.get("ep_rounds", {}).items() if not g.startswith(key + "_")}
            await self.save_db()
            return True
        return False

    def get_anime(self, source_id: int):
        return self.data["animes"].get(str(source_id))

    def get_all_animes(self) -> dict:
        return self.data["animes"]

    def find_anime_by_query(self, query: str):
        q = query.strip()
        if q in self.data["animes"]:
            return q, self.data["animes"][q]

        q_lower = q.lower()
        for key, info in self.data["animes"].items():
            if info.get("title", "").lower() == q_lower:
                return key, info

        for key, info in self.data["animes"].items():
            if q_lower in info.get("title", "").lower():
                return key, info

        return None, None

    async def set_anime_thumb(self, source_id: int, thumb_msg_id: int, photo_file_id: str = None) -> bool:
        """Sets the rename thumbnail AND also links it as the Main Channel post picture if none is set."""
        key = str(source_id)
        if key in self.data["animes"]:
            self.data["animes"][key]["thumb_msg_id"] = int(thumb_msg_id)
            if photo_file_id:
                self.data["animes"][key]["thumb_file_id"] = photo_file_id
            # Also set as Main Channel Post Picture so posts always have a picture on top
            if not self.data["animes"][key].get("post_pic_msg_id"):
                self.data["animes"][key]["post_pic_msg_id"] = int(thumb_msg_id)
            if photo_file_id and not self.data["animes"][key].get("post_pic_file_id"):
                self.data["animes"][key]["post_pic_file_id"] = photo_file_id
            await self.save_db()
            return True
        return False

    async def del_anime_thumb(self, source_id: int) -> bool:
        key = str(source_id)
        if key in self.data["animes"]:
            self.data["animes"][key]["thumb_msg_id"] = None
            self.data["animes"][key]["thumb_file_id"] = None
            await self.save_db()
            return True
        return False

    def get_anime_thumb(self, source_id: int):
        anime = self.get_anime(source_id)
        if anime and anime.get("thumb_msg_id"):
            return anime["thumb_msg_id"]
        return self.data["settings"].get("default_thumb_id")

    async def set_anime_post_pic(self, source_id: int, pic_msg_id: int = None, pic_file_id: str = None) -> bool:
        """Sets the dedicated Main Channel Post Picture for a specific anime by name/ID."""
        key = str(source_id)
        if key in self.data["animes"]:
            if pic_msg_id is not None:
                self.data["animes"][key]["post_pic_msg_id"] = int(pic_msg_id)
            if pic_file_id is not None:
                self.data["animes"][key]["post_pic_file_id"] = pic_file_id
            await self.save_db()
            return True
        return False

    def get_anime_post_pic(self, source_id: int) -> dict:
        """
        Returns {"msg_id": ..., "file_id": ...} for the Main Channel post picture.
        Falls back to the anime's rename thumbnail or global default post picture if needed.
        """
        anime = self.get_anime(source_id) or {}
        msg_id = (
            anime.get("post_pic_msg_id")
            or anime.get("thumb_msg_id")
            or self.data["settings"].get("default_post_pic_msg_id")
            or self.data["settings"].get("default_thumb_id")
        )
        file_id = (
            anime.get("post_pic_file_id")
            or anime.get("thumb_file_id")
            or self.data["settings"].get("default_post_pic_file_id")
        )
        return {"msg_id": msg_id, "file_id": file_id}

    async def set_default_post_pic(self, pic_msg_id: int = None, pic_file_id: str = None):
        self.data["settings"]["default_post_pic_msg_id"] = int(pic_msg_id) if pic_msg_id else None
        self.data["settings"]["default_post_pic_file_id"] = pic_file_id
        await self.save_db()

    async def set_default_thumb(self, thumb_msg_id):
        self.data["settings"]["default_thumb_id"] = int(thumb_msg_id) if thumb_msg_id else None
        await self.save_db()

    async def set_anime_buttons(self, source_id: int, watch_url: str = None, news_url: str = None, backup_url: str = None) -> bool:
        """Sets per-anime custom button links so each anime points to its own channel/links."""
        key = str(source_id)
        if key not in self.data["animes"]:
            return False
        if watch_url is not None:
            self.data["animes"][key]["watch_url"] = watch_url.strip()
        if news_url is not None:
            self.data["animes"][key]["news_url"] = news_url.strip()
        if backup_url is not None:
            self.data["animes"][key]["backup_url"] = backup_url.strip()
        await self.save_db()
        return True

    async def set_anime_metadata(self, source_id: int, audio: str = None, genres: str = None, part_label: str = None) -> bool:
        """Sets per-anime Audio, Genres, or Part label for Main Channel auto-posts."""
        key = str(source_id)
        if key not in self.data["animes"]:
            return False
        if audio is not None:
            self.data["animes"][key]["audio"] = audio.strip()
        if genres is not None:
            self.data["animes"][key]["genres"] = genres.strip()
        if part_label is not None:
            self.data["animes"][key]["part_label"] = part_label.strip()
        await self.save_db()
        return True

    # =========================================================================
    # 3. MAIN CHANNEL AUTO-POST & 12-HOUR SINGLE-POST AUTO-EDIT TRACKER
    # =========================================================================
    async def set_main_channel(self, channel_id):
        self.data["settings"]["main_channel_id"] = int(channel_id) if str(channel_id).lstrip("-").isdigit() else channel_id
        await self.save_db()

    def get_main_channel(self):
        return self.data["settings"].get("main_channel_id")

    async def set_auto_post(self, enabled: bool):
        self.data["settings"]["auto_post_enabled"] = bool(enabled)
        await self.save_db()

    def get_auto_post(self) -> bool:
        return self.data["settings"].get("auto_post_enabled", True)

    async def set_post_edit_window_hours(self, hours: float):
        self.data["settings"]["post_edit_window_hours"] = max(1.0, float(hours))
        await self.save_db()

    def get_post_edit_window_seconds(self) -> float:
        hours = float(self.data["settings"].get("post_edit_window_hours", 12))
        return hours * 3600.0

    def get_active_anime_main_post(self, source_id: int):
        """
        Checks if there is an active Main Channel post for this anime created within
        the last 12 hours (or configured window).
        If within 12 hours, returns the post record so the bot EDITS it instead of reposting.
        If older than 12 hours, returns None so the bot creates a fresh post.
        """
        key = f"anime_{source_id}"
        record = self.data.get("main_posts", {}).get(key)
        if not record or not record.get("main_msg_id"):
            return None

        now = time.time()
        created_at = float(record.get("created_at", 0))
        window_seconds = self.get_post_edit_window_seconds()

        if (now - created_at) <= window_seconds:
            return record
        return None

    async def save_active_anime_main_post(self, source_id: int, record: dict):
        """Saves or updates the active 12-hour Main Channel post record for a specific anime."""
        if "main_posts" not in self.data:
            self.data["main_posts"] = {}
        key = f"anime_{source_id}"
        self.data["main_posts"][key] = record
        await self.save_db()

    async def clear_active_anime_main_post(self, source_id: int = None):
        """Forces the next episode upload to create a brand new post in the Main Channel."""
        if "main_posts" not in self.data:
            return
        if source_id is not None:
            self.data["main_posts"].pop(f"anime_{source_id}", None)
        else:
            self.data["main_posts"].clear()
        await self.save_db()

    async def set_global_buttons(
        self,
        watch_text: str = None,
        news_text: str = None,
        news_url: str = None,
        backup_text: str = None,
        backup_url: str = None
    ):
        if watch_text is not None:
            self.data["settings"]["watch_btn_text"] = watch_text.strip()
        if news_text is not None:
            self.data["settings"]["news_btn_text"] = news_text.strip()
        if news_url is not None:
            self.data["settings"]["news_btn_url"] = news_url.strip()
        if backup_text is not None:
            self.data["settings"]["backup_btn_text"] = backup_text.strip()
        if backup_url is not None:
            self.data["settings"]["backup_btn_url"] = backup_url.strip()
        await self.save_db()

    def get_global_buttons(self) -> dict:
        s = self.data["settings"]
        return {
            "watch_text": s.get("watch_btn_text", "📤 WATCH & DOWNLOAD 📤"),
            "news_text": s.get("news_btn_text", "• ANIME NEWS •"),
            "news_url": s.get("news_btn_url", "https://t.me/FlyTon_Anime"),
            "backup_text": s.get("backup_btn_text", "• ALL BACKUP •"),
            "backup_url": s.get("backup_btn_url", "https://t.me/FlyTon_Anime")
        }

    async def set_post_caption_template(self, template: str):
        self.data["settings"]["post_caption_template"] = template
        await self.save_db()

    async def reset_post_caption_template(self):
        self.data["settings"]["post_caption_template"] = DEFAULT_POST_TEMPLATE
        await self.save_db()

    def get_post_caption_template(self) -> str:
        return self.data["settings"].get("post_caption_template") or DEFAULT_POST_TEMPLATE

    # =========================================================================
    # 4. TARGET CHANNEL STICKER DIVIDER SETTINGS (/set_sticker)
    # =========================================================================
    async def set_sticker(self, sticker_msg_id: int = None, sticker_file_id: str = None):
        self.data["settings"]["sticker_msg_id"] = int(sticker_msg_id) if sticker_msg_id else None
        self.data["settings"]["sticker_file_id"] = sticker_file_id
        await self.save_db()

    async def del_sticker(self):
        self.data["settings"]["sticker_msg_id"] = None
        self.data["settings"]["sticker_file_id"] = None
        await self.save_db()

    def get_sticker(self, source_id=None) -> dict:
        """
        Everything the sticker engine needs for one anime: the sticker itself, WHEN to send it (mode) and the details.
        An anime's own sticker / mode / interval / qualities override the global ones.
        """
        st = self.data["settings"]
        mode = st.get("sticker_mode") if st.get("sticker_mode") in STICKER_MODES else "episode"
        out = {
            "msg_id": st.get("sticker_msg_id"),
            "file_id": st.get("sticker_file_id"),
            "interval": int(st.get("sticker_interval", 0) or 0),
            "mode": mode,
            "quality": str(st.get("sticker_quality") or ""),
            "expected": list(st.get("sticker_expected") or []),
            "grace": max(0, int(st.get("sticker_grace", 60) or 0)),
            "scope": "global",
            "mode_scope": "global",
        }
        info = self.data["animes"].get(str(source_id)) if source_id is not None else None
        if info:
            if info.get("sticker_file_id") or info.get("sticker_msg_id"):
                out["msg_id"] = info.get("sticker_msg_id")
                out["file_id"] = info.get("sticker_file_id")
                out["scope"] = "anime"
            if info.get("sticker_mode") in STICKER_MODES:
                out["mode"] = info["sticker_mode"]
                out["mode_scope"] = "anime"
            iv = int(info.get("sticker_interval") or 0)
            if iv > 0:
                out["interval"] = iv
            if info.get("sticker_quality"):
                out["quality"] = str(info["sticker_quality"])
            if info.get("sticker_expected"):
                out["expected"] = list(info["sticker_expected"])
        return out

    async def set_sticker_interval(self, interval: int):
        """Global 'every N videos' (mode count). 0 switches to the default mode (after the last quality)."""
        n = max(0, int(interval))
        self.data["settings"]["sticker_interval"] = n
        self.data["settings"]["sticker_mode"] = "count" if n > 0 else "episode"
        await self.save_db()

    async def set_sticker_mode(self, mode: str, source_id=None) -> bool:
        """mode: episode | count | quality | off.  For an anime, '' = use the global mode."""
        mode = (mode or "").lower()
        if source_id in (None, "g"):
            if mode not in STICKER_MODES:
                return False
            self.data["settings"]["sticker_mode"] = mode
            await self.save_db()
            return True
        if mode and mode not in STICKER_MODES:
            return False
        return await self.set_anime_field(int(source_id), "sticker_mode", mode)

    async def set_sticker_quality(self, quality: str, source_id=None) -> bool:
        quality = (quality or "").strip()
        if source_id in (None, "g"):
            self.data["settings"]["sticker_quality"] = quality
            await self.save_db()
            return True
        return await self.set_anime_field(int(source_id), "sticker_quality", quality)

    async def set_sticker_expected(self, qualities: list, source_id=None) -> bool:
        quals = [q for q in dict.fromkeys(str(x).strip() for x in (qualities or [])) if q]
        if source_id in (None, "g"):
            self.data["settings"]["sticker_expected"] = quals
            await self.save_db()
            return True
        return await self.set_anime_field(int(source_id), "sticker_expected", quals)

    async def set_sticker_grace(self, seconds: int):
        self.data["settings"]["sticker_grace"] = max(0, min(900, int(seconds)))
        await self.save_db()

    # ---- per-episode rounds (the heart of the "sticker after the last quality" logic)
    def ep_round_get(self, group: str):
        return self.data.setdefault("ep_rounds", {}).get(group)

    def ep_round_record(self, group: str, quality: str) -> dict:
        """
        Registers one uploaded video of an episode and returns its round: {"q": [...], "sent": bool, "ts": t}.
        A NEW round starts when the episode is seen for the first time, when its sticker was already sent,
        or when the same quality is uploaded again (re-upload).
        """
        rounds = self.data.setdefault("ep_rounds", {})
        cur = rounds.get(group)
        quality = quality or "Unknown"
        if cur is None or cur.get("sent") or quality.lower() in [x.lower() for x in cur.get("q", [])]:
            cur = {"q": [quality], "sent": False, "ts": time.time()}
        else:
            cur["q"].append(quality)
            cur["ts"] = time.time()
        rounds[group] = cur
        if len(rounds) > 300:
            for old in sorted(rounds, key=lambda g: rounds[g].get("ts", 0))[:len(rounds) - 300]:
                rounds.pop(old, None)
        return cur

    def ep_round_mark_sent(self, group: str):
        r = self.data.setdefault("ep_rounds", {}).get(group)
        if r is not None:
            r["sent"] = True

    # =========================================================================
    # 5. LEECH GROUPS & RENAME BOTS MANAGEMENT
    # =========================================================================
    async def add_leech(self, group_id: int, command: str, flag: str = ""):
        group_id = int(group_id)
        clean_cmd = command.strip()
        clean_flag = flag.strip()

        for item in self.data["leech_groups"]:
            if item["group_id"] == group_id and item["command"].lower() == clean_cmd.lower():
                item["flag"] = clean_flag
                await self.save_db()
                return

        self.data["leech_groups"].append({
            "group_id": group_id,
            "command": clean_cmd,
            "flag": clean_flag
        })
        await self.save_db()

    async def del_leech(self, group_id: int) -> bool:
        group_id = int(group_id)
        initial_len = len(self.data["leech_groups"])
        self.data["leech_groups"] = [
            g for g in self.data["leech_groups"] if g["group_id"] != group_id
        ]
        if len(self.data["leech_groups"]) < initial_len:
            await self.save_db()
            return True
        return False

    def get_leech_list(self) -> list:
        return self.data["leech_groups"]

    async def add_rename(self, username: str, command: str = "DIRECT"):
        clean_user = username.strip()
        if not clean_user.startswith("@"):
            clean_user = "@" + clean_user

        for item in self.data["rename_bots"]:
            if item["username"].lower() == clean_user.lower():
                item["username"] = clean_user
                item["command"] = command.strip()
                await self.save_db()
                return

        self.data["rename_bots"].append({
            "username": clean_user,
            "command": command.strip()
        })
        await self.save_db()

    async def del_rename(self, username: str) -> bool:
        clean_user = username.strip()
        if not clean_user.startswith("@"):
            clean_user = "@" + clean_user

        initial_len = len(self.data["rename_bots"])
        self.data["rename_bots"] = [
            b for b in self.data["rename_bots"] if b["username"].lower() != clean_user.lower()
        ]
        if len(self.data["rename_bots"]) < initial_len:
            await self.save_db()
            return True
        return False

    def get_rename_list(self) -> list:
        return self.data["rename_bots"]

    # =========================================================================
    # 6. QUALITY FILTER, DUPLICATE BLOCKER & BRANDING TAGS
    # =========================================================================
    async def set_qualities(self, qualities_list: list):
        self.data["settings"]["allowed_qualities"] = qualities_list
        await self.save_db()

    def get_qualities(self) -> list:
        return self.data["settings"].get("allowed_qualities", ["ALL"])

    def is_quality_allowed(self, quality: str, override=None) -> bool:
        # `override` = this anime's own quality list (empty/None -> use the global list)
        allowed = list(override) if override else self.get_qualities()
        if not allowed or "ALL" in [q.upper() for q in allowed]:
            return True
        return quality.lower() in [q.lower() for q in allowed]

    async def set_dup_check(self, enabled: bool):
        self.data["settings"]["duplicate_check"] = bool(enabled)
        await self.save_db()

    def get_dup_check(self) -> bool:
        return self.data["settings"].get("duplicate_check", True)

    def is_duplicate_ep(self, ep_key: str) -> bool:
        if not self.get_dup_check():
            return False
        return ep_key in self.data.get("completed_eps", [])

    async def mark_ep_completed(self, ep_key: str):
        if "completed_eps" not in self.data:
            self.data["completed_eps"] = []
        if ep_key not in self.data["completed_eps"]:
            self.data["completed_eps"].append(ep_key)
            await self.save_db()

    async def clear_completed_eps(self) -> int:
        count = len(self.data.get("completed_eps", []))
        self.data["completed_eps"] = []
        await self.save_db()
        return count

    async def set_tag(self, tag: str):
        self.data["settings"]["custom_tag"] = tag.strip()
        await self.save_db()

    def get_tag(self) -> str:
        return self.data["settings"].get("custom_tag", Config.DEFAULT_TAG)

    async def set_caption_mode(self, mode: str):
        self.data["settings"]["caption_mode"] = mode.lower().strip()
        await self.save_db()

    def get_caption_mode(self) -> str:
        return self.data["settings"].get("caption_mode", Config.DEFAULT_CAPTION_MODE)

    # --- Rename / Leech bot output type: what the userbot taps on "Choose the output format" -------------------
    def get_rename_output(self) -> str:
        """'video' or 'document' (anything else stored / configured falls back to 'video')."""
        fallback = normalize_output_mode(Config.DEFAULT_RENAME_OUTPUT)
        return normalize_output_mode(self.data["settings"].get("rename_output"), default=fallback)

    async def set_rename_output(self, mode: str):
        self.data["settings"]["rename_output"] = normalize_output_mode(mode, default=self.get_rename_output())
        await self.save_db()

    # =========================================================================
    # 7. PRO SETTINGS: MAIN POST BUTTON COLOURS & CUSTOM VIDEO CAPTION
    # =========================================================================
    async def set_post_btn_colors(self, colors: list):
        cleaned = [c if c in _BTN_COLORS else "red" for c in (str(x).lower() for x in colors[:3])]
        while len(cleaned) < 3:
            cleaned.append("red")
        self.data["settings"]["post_btn_colors"] = cleaned
        await self.save_db()

    def get_post_btn_colors(self) -> list:
        raw = self.data["settings"].get("post_btn_colors") or []
        cleaned = [c if c in _BTN_COLORS else "red" for c in (str(x).lower() for x in list(raw)[:3])]
        while len(cleaned) < 3:
            cleaned.append("red")
        return cleaned

    async def set_video_caption_template(self, template: str):
        self.data["settings"]["video_caption_template"] = template
        await self.save_db()

    async def reset_video_caption_template(self):
        self.data["settings"]["video_caption_template"] = DEFAULT_VIDEO_CAPTION_TEMPLATE
        await self.save_db()

    def get_video_caption_template(self) -> str:
        return self.data["settings"].get("video_caption_template") or DEFAULT_VIDEO_CAPTION_TEMPLATE

    @staticmethod
    def render_video_caption(template: str, filename: str, variables: dict = None) -> str:
        """
        Fills {filename} {title} {season} {episode} {quality} {tag} {ext} into the template.
        Raises on a broken template (so /set_video_caption can warn); upload code catches it.
        """
        values = _SafeDict(variables or {})
        values["filename"] = filename
        values.setdefault("ext", os.path.splitext(filename)[1].lstrip("."))
        return template.format_map(values)

    def build_video_caption(self, filename: str, variables: dict = None, template: str = None) -> str:
        try:
            # Telegram caption limit is 1024 characters
            return self.render_video_caption(template or self.get_video_caption_template(), filename, variables)[:1024]
        except Exception as e:
            print(f"[Caption Template Warning] {e} - using plain file name.")
            return filename


    # =========================================================================
    # 9. PRO CONTROLS (per-anime fields, filters, sudo, logs, stats, failed list, backup/restore)
    # =========================================================================
    _ANIME_EXTRA_FIELDS = {
        "offset", "qualities", "video_caption", "post_template", "status", "next_ep",
        "sticker_file_id", "sticker_msg_id", "sticker_interval", "sticker_mode", "sticker_quality", "sticker_expected"
    }

    async def set_anime_field(self, source_id: int, field: str, value) -> bool:
        key = str(source_id)
        if key not in self.data["animes"] or field not in self._ANIME_EXTRA_FIELDS:
            return False
        self.data["animes"][key][field] = value
        await self.save_db()
        return True

    # ---- per-anime sticker -------------------------------------------------
    async def set_anime_sticker(self, source_id: int, sticker_msg_id: int = None, sticker_file_id: str = None) -> bool:
        key = str(source_id)
        if key not in self.data["animes"]:
            return False
        self.data["animes"][key]["sticker_msg_id"] = int(sticker_msg_id) if sticker_msg_id else None
        self.data["animes"][key]["sticker_file_id"] = sticker_file_id
        await self.save_db()
        return True

    async def del_anime_sticker(self, source_id: int) -> bool:
        key = str(source_id)
        if key not in self.data["animes"]:
            return False
        self.data["animes"][key]["sticker_msg_id"] = None
        self.data["animes"][key]["sticker_file_id"] = None
        await self.save_db()
        return True

    async def set_anime_sticker_interval(self, source_id: int, interval: int) -> bool:
        """0 = use the global interval. A number > 0 switches this anime to 'every N videos'."""
        n = max(0, min(50, int(interval)))
        ok = await self.set_anime_field(source_id, "sticker_interval", n)
        if ok and n > 0:
            await self.set_anime_field(source_id, "sticker_mode", "count")
        return ok

    def sticker_done_has(self, group: str) -> bool:
        return group in self.data.setdefault("sticker_done", [])

    def sticker_done_add(self, group: str):
        lst = self.data.setdefault("sticker_done", [])
        if group not in lst:
            lst.append(group)
            del lst[:-400]

    def completed_qualities_of(self, group: str) -> set:
        """Qualities of one episode that are already uploaded (from the persistent completed list)."""
        prefix = group + "_"
        return {k[len(prefix):] for k in self.data.get("completed_eps", []) if k.startswith(prefix)}

    def get_sticker_count(self, key: str) -> int:
        return int(self.data.setdefault("sticker_counts", {}).get(str(key), 0))

    def set_sticker_count(self, key: str, value: int):
        self.data.setdefault("sticker_counts", {})[str(key)] = int(value)

    # ---- filters -----------------------------------------------------------
    def get_ignore_keywords(self) -> list:
        return list(self.data["settings"].get("ignore_keywords") or [])

    async def set_ignore_keywords(self, words: list):
        self.data["settings"]["ignore_keywords"] = [w.lower() for w in words]
        await self.save_db()

    def get_min_size_mb(self) -> int:
        return int(self.data["settings"].get("min_size_mb", 0) or 0)

    async def set_min_size_mb(self, mb: int):
        self.data["settings"]["min_size_mb"] = max(0, int(mb))
        await self.save_db()

    def get_filename_template(self) -> str:
        return self.data["settings"].get("filename_template", "") or ""

    async def set_filename_template(self, template: str):
        self.data["settings"]["filename_template"] = template.strip()
        await self.save_db()

    # ---- sudo users --------------------------------------------------------
    def get_sudo_users(self) -> list:
        return [int(u) for u in (self.data["settings"].get("sudo_users") or [])]

    async def add_sudo(self, user_id: int):
        users = self.get_sudo_users()
        if int(user_id) not in users:
            users.append(int(user_id))
        self.data["settings"]["sudo_users"] = users
        await self.save_db()

    async def del_sudo(self, user_id: int) -> bool:
        users = self.get_sudo_users()
        if int(user_id) not in users:
            return False
        users.remove(int(user_id))
        self.data["settings"]["sudo_users"] = users
        await self.save_db()
        return True

    # ---- log channel / report / backup ------------------------------------
    def get_log_channel(self):
        return self.data["settings"].get("log_channel_id")

    async def set_log_channel(self, chat_id):
        self.data["settings"]["log_channel_id"] = int(chat_id) if chat_id else None
        await self.save_db()

    def get_log_mode(self) -> str:
        mode = self.data["settings"].get("log_mode", "both")
        return mode if mode in ("owner", "channel", "both") else "both"

    async def set_log_mode(self, mode: str):
        self.data["settings"]["log_mode"] = mode if mode in ("owner", "channel", "both") else "both"
        await self.save_db()

    def get_daily_report(self) -> bool:
        return bool(self.data["settings"].get("daily_report", True))

    async def set_daily_report(self, enabled: bool):
        self.data["settings"]["daily_report"] = bool(enabled)
        await self.save_db()

    def get_report_hour(self) -> int:
        return int(self.data["settings"].get("report_hour", 23)) % 24

    async def set_report_hour(self, hour: int):
        self.data["settings"]["report_hour"] = int(hour) % 24
        await self.save_db()

    def get_auto_backup(self) -> bool:
        return bool(self.data["settings"].get("auto_backup", True))

    async def set_auto_backup(self, enabled: bool):
        self.data["settings"]["auto_backup"] = bool(enabled)
        await self.save_db()

    # ---- quiet hours -------------------------------------------------------
    def get_quiet_hours(self) -> dict:
        q = self.data["settings"].get("quiet_hours") or {}
        return {
            "enabled": bool(q.get("enabled", False)),
            "start": int(q.get("start", 2)) % 24,
            "end": int(q.get("end", 6)) % 24
        }

    async def set_quiet_hours(self, enabled: bool = None, start: int = None, end: int = None):
        q = self.get_quiet_hours()
        if enabled is not None:
            q["enabled"] = bool(enabled)
        if start is not None:
            q["start"] = int(start) % 24
        if end is not None:
            q["end"] = int(end) % 24
        self.data["settings"]["quiet_hours"] = q
        await self.save_db()

    # ---- resume queue (survives restarts) ----------------------------------
    # Only in-memory changes here; the worker saves them in ONE debounced cloud save (not per episode).
    def get_resume_queue(self) -> list:
        return self.data.setdefault("resume_queue", [])

    def resume_add(self, rec: dict):
        lst = self.get_resume_queue()
        if any(r.get("rid") == rec.get("rid") for r in lst):
            return
        lst.append(rec)
        del lst[:-3000]

    def resume_remove(self, rid):
        if not rid:
            return
        lst = self.get_resume_queue()
        lst[:] = [r for r in lst if r.get("rid") != rid]

    def resume_clear(self):
        self.data["resume_queue"] = []

    # ---- failed episodes ---------------------------------------------------
    def get_failed(self) -> list:
        return self.data.setdefault("failed_eps", [])

    async def add_failed(self, record: dict):
        lst = self.get_failed()
        lst[:] = [r for r in lst if not (r.get("source_id") == record.get("source_id") and r.get("msg_id") == record.get("msg_id"))]
        lst.append(record)
        del lst[:-100]
        await self.save_db()

    async def remove_failed(self, source_id: int, msg_id: int) -> bool:
        lst = self.get_failed()
        before = len(lst)
        lst[:] = [r for r in lst if not (r.get("source_id") == int(source_id) and r.get("msg_id") == int(msg_id))]
        if len(lst) != before:
            await self.save_db()
            return True
        return False

    async def clear_failed(self) -> int:
        n = len(self.get_failed())
        self.data["failed_eps"] = []
        await self.save_db()
        return n

    # ---- v5 pro settings ---------------------------------------------------
    def get_tz_offset(self) -> float:
        v = self.data["settings"].get("tz_offset")
        try:
            return float(v) if v is not None else float(Config.TZ_OFFSET_HOURS)
        except (TypeError, ValueError):
            return float(Config.TZ_OFFSET_HOURS)

    async def set_tz_offset(self, hours):
        self.data["settings"]["tz_offset"] = None if hours is None else max(-12.0, min(14.0, float(hours)))
        await self.save_db()

    def get_notify_level(self) -> str:
        v = self.data["settings"].get("notify_level", "all")
        return v if v in NOTIFY_LEVELS else "all"

    async def set_notify_level(self, level: str):
        self.data["settings"]["notify_level"] = level if level in NOTIFY_LEVELS else "all"
        await self.save_db()

    def get_fancy_ui(self) -> bool:
        """Boxed small-caps look of the bot's messages. Panel switch first, then the FANCY_UI env default."""
        v = self.data["settings"].get("fancy_ui")
        return v if isinstance(v, bool) else bool(Config.FANCY_UI)

    async def set_fancy_ui(self, enabled):
        self.data["settings"]["fancy_ui"] = None if enabled is None else bool(enabled)
        await self.save_db()

    def get_progress_bar(self) -> bool:
        return bool(self.data["settings"].get("progress_bar", True))

    async def set_progress_bar(self, enabled: bool):
        self.data["settings"]["progress_bar"] = bool(enabled)
        await self.save_db()

    def get_cooldown(self) -> int:
        v = self.data["settings"].get("cooldown")
        try:
            return max(0, min(300, int(v))) if v is not None else int(Config.QUEUE_COOLDOWN)
        except (TypeError, ValueError):
            return int(Config.QUEUE_COOLDOWN)

    async def set_cooldown(self, seconds):
        self.data["settings"]["cooldown"] = None if seconds is None else max(0, min(300, int(seconds)))
        await self.save_db()

    def get_auto_retry(self) -> int:
        return max(0, min(3, int(self.data["settings"].get("auto_retry", 0) or 0)))

    async def set_auto_retry(self, n: int):
        self.data["settings"]["auto_retry"] = max(0, min(3, int(n)))
        await self.save_db()

    def get_panel_pic(self) -> dict:
        s = self.data["settings"]
        mode = s.get("panel_pic_mode", "auto")
        return {
            "mode": mode if mode in ("auto", "custom", "off") else "auto",
            "file_id": s.get("panel_pic_file_id"),
            "msg_id": s.get("panel_pic_msg_id"),
        }

    async def set_panel_pic(self, mode: str = None, file_id: str = None, msg_id: int = None, clear: bool = False):
        s = self.data["settings"]
        if clear:
            s["panel_pic_file_id"] = None
            s["panel_pic_msg_id"] = None
        if file_id is not None:
            s["panel_pic_file_id"] = file_id
        if msg_id is not None:
            s["panel_pic_msg_id"] = int(msg_id)
        if mode in ("auto", "custom", "off"):
            s["panel_pic_mode"] = mode
        await self.save_db()

    def get_ui_cache(self) -> dict:
        return self.data.setdefault("ui_cache", {})

    def get_mongo_extra(self) -> list:
        return [u for u in (self.data["settings"].get("mongo_extra") or []) if isinstance(u, str)]

    async def set_mongo_extra(self, uris: list):
        self.data["settings"]["mongo_extra"] = list(uris)
        await self.save_db()

    # ---- daily stats -------------------------------------------------------
    def _today(self) -> str:
        tz = timezone(timedelta(hours=self.get_tz_offset()))
        return datetime.now(tz).strftime("%Y-%m-%d")

    def stats_add(self, kind: str, anime_title: str = None):
        st = self.data.setdefault("stats", {})
        today = self._today()
        if st.get("date") != today:
            keep = st.get("last_report")
            st.clear()
            st.update({"date": today, "completed": 0, "failed": 0, "skipped": 0, "by_anime": {}})
            if keep:
                st["last_report"] = keep
        st[kind] = int(st.get(kind, 0)) + 1
        if kind == "completed" and anime_title:
            by = st.setdefault("by_anime", {})
            by[anime_title] = int(by.get(anime_title, 0)) + 1

    def get_stats(self) -> dict:
        return self.data.setdefault("stats", {})

    def stats_mark_reported(self):
        st = self.get_stats()
        today = self._today()
        st.clear()
        st.update({"date": today, "completed": 0, "failed": 0, "skipped": 0, "by_anime": {}, "last_report": today})

    # ---- backup / restore --------------------------------------------------
    def export_json(self) -> str:
        return json.dumps(self._public_data(), indent=2, ensure_ascii=False)

    async def restore_from_dict(self, loaded) -> tuple:
        if not isinstance(loaded, dict):
            return False, "File is not a valid backup (not a JSON object)."
        if not isinstance(loaded.get("animes", {}), dict) or not isinstance(loaded.get("settings", {}), dict):
            return False, "File is not a valid backup (animes/settings malformed)."
        if "animes" not in loaded and "settings" not in loaded:
            return False, "File does not look like a FlyTon database backup."
        loaded = dict(loaded)
        if isinstance(loaded.get("settings"), dict):   # never import Mongo URIs from a file
            loaded["settings"] = {k: v for k, v in loaded["settings"].items() if k != "mongo_extra"}
        loaded.pop("ui_cache", None)
        self._merge_loaded_data(loaded)
        self.cloud_sync_blocked = False  # you explicitly restored, so cloud sync may resume
        self.mongo_hold = False
        await self.save_db()
        await self.flush(timeout=30.0, force_tg=True)   # a restore is the one save we wait for (time-limited)
        return True, f"Animes: {len(self.data['animes'])} • Leech groups: {len(self.data['leech_groups'])} • Rename bots: {len(self.data['rename_bots'])}"


# Global Database Instance
db = Database()
