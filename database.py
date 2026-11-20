import json
import os
import time
import asyncio
from datetime import datetime, timedelta, timezone
from pyrogram.types import InputMediaDocument
from pyrogram.errors import FloodWait, MessageNotModified
from config import Config

# Local backup file and Cloud Multi-File constants
LOCAL_DB_FILE = "db_backup.json"
LEGACY_DB_HEADER = "DATABASE_STORAGE_V1"
INDEX_HEADER = "DATABASE_FILE_INDEX_V2\n"

# Maximum size per JSON file part before rolling over to a new file (350 KB per part)
MAX_PART_SIZE_BYTES = 350 * 1024

DEFAULT_POST_TEMPLATE = (
    "<blockquote><b>➲ {title} ({season})</b></blockquote>\n"
    "╭─────────────────────────\n"
    "◈ <b>Episode:</b> {episode}{part}\n"
    "◈ <b>Audio:</b> {audio}\n"
    "◈ <b>Quality:</b> {quality}\n"
    "◈ <b>Genres:</b> {genres}\n"
    "╰─────────────────────────\n"
    "<blockquote><b>• Main Channel : 『{tag}』</b></blockquote>"
)

# Video caption template used when caption_mode = "custom" (set with /set_video_caption)
DEFAULT_VIDEO_CAPTION_TEMPLATE = "{filename}"
_BTN_COLORS = ("red", "green", "blue", "none")


class _SafeDict(dict):
    """Unknown {variables} stay as literal text instead of crashing the caption."""
    def __missing__(self, key):
        return "{" + key + "}"


class Database:
    def __init__(self):
        self.client = None
        self.pinned_msg_id = None
        self.part_msg_ids = []  # Tracks message IDs of flyton_db_part1.json, part2.json, etc.
        self.cloud_sync_blocked = False  # True when the cloud DB could not be read (protects it from being overwritten)
        self._lock = asyncio.Lock()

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
            "sticker_done": [],   # Episodes that already got their divider sticker (AUTO mode)
            "settings": {
                "custom_tag": Config.DEFAULT_TAG,
                "caption_mode": Config.DEFAULT_CAPTION_MODE,
                "allowed_qualities": ["ALL"],
                "duplicate_check": True,
                "default_thumb_id": None,
                "default_post_pic_msg_id": None,
                "default_post_pic_file_id": None,
                # Sticker Divider Settings (After every 3 uploaded videos)
                "sticker_msg_id": None,
                "sticker_file_id": None,
                "sticker_interval": 0,        # 0 = AUTO: one sticker after the LAST quality of every episode
                "sticker_auto_v4": True,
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
                "filename_template": ""
            }
        }

    # =========================================================================
    # 1. MULTI-FILE CLOUD DATABASE INITIALIZATION & AUTO-MIGRATION
    # =========================================================================
    async def init_db(self, bot_client):
        """
        Loads the database from the Private DB Channel on startup.
        Supports multi-file JSON documents (flyton_db_part1.json, part2.json, ...)
        and automatically migrates legacy text-based DATABASE_STORAGE_V1 data.
        """
        self.client = bot_client

        # Step 1: Load local disk backup first if present
        if os.path.exists(LOCAL_DB_FILE):
            try:
                with open(LOCAL_DB_FILE, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    self._merge_loaded_data(loaded)
            except Exception as e:
                print(f"[DB Warning] Local backup file read error: {e}")

        if not Config.DB_CHANNEL_ID:
            print("[DB Warning] DB_CHANNEL_ID is not configured! Operating with local disk storage only.")
            return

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
                elif self.part_msg_ids:
                    # Cloud DB exists but could not be read. NEVER overwrite it with an empty/default DB!
                    self.cloud_sync_blocked = True
                    print(
                        "[DB Error] Cloud database could not be loaded. Cloud sync is PAUSED to protect "
                        "your saved data (only local backup is written). Fix the DB Channel and restart."
                    )
                else:
                    print("[DB Warning] Multi-file index had no parts, syncing current state to cloud...")
                    await self.save_db()

            # CASE B: Legacy Single-Message Text Database (V1) -> Auto-Migrate to V2 Files!
            elif pinned and pinned.text and pinned.text.startswith(LEGACY_DB_HEADER):
                print("[DB Migration] Found legacy text database (V1). Migrating to Multi-File JSON storage (V2)...")
                self.pinned_msg_id = pinned.id
                raw_json = pinned.text.replace(LEGACY_DB_HEADER, "", 1).strip()
                cloud_data = json.loads(raw_json)
                self._merge_loaded_data(cloud_data)
                self._save_local()
                await self.save_db()
                print("[DB Migration Success] Legacy database successfully upgraded to Multi-File JSON storage!")

            # CASE C: Fresh Setup
            else:
                print("[DB Info] No existing cloud database found. Creating initial Multi-File Cloud Database...")
                await self.save_db()

        except Exception as e:
            print(f"[DB Error] Failed to access DB Channel (Ensure Controller Bot is Admin): {e}")

    def _merge_loaded_data(self, loaded: dict):
        """Safely merges loaded JSON data with the current schema without losing new fields."""
        if not isinstance(loaded, dict):
            return
        for key in ["animes", "leech_groups", "rename_bots", "completed_eps", "main_posts", "failed_eps", "stats", "sticker_counts", "resume_queue", "sticker_done"]:
            if key in loaded:
                self.data[key] = loaded[key]
        if "settings" in loaded and isinstance(loaded["settings"], dict):
            self.data["settings"].update(loaded["settings"])
        # One-time migration: the old "every N videos" counters drift after a skip / failure / restart,
        # which showed the sticker after the wrong video. Reset everything to AUTO (per-episode) once.
        if not self.data["settings"].get("sticker_auto_v4"):
            self.data["settings"]["sticker_interval"] = 0
            self.data["settings"]["sticker_auto_v4"] = True
            self.data["sticker_counts"] = {}
            for info in self.data.get("animes", {}).values():
                if isinstance(info, dict):
                    info["sticker_interval"] = 0

    def _save_local(self):
        """Saves a complete backup copy of the database to the local disk."""
        try:
            with open(LOCAL_DB_FILE, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=2, ensure_ascii=False)
        except Exception as e:
            print(f"[DB Warning] Local backup write error: {e}")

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

    async def save_db(self):
        """
        Saves the database locally and uploads/updates `.json` part files in the Private DB Channel.
        Automatically creates additional `.json` files when a file reaches capacity.
        """
        async with self._lock:
            if len(self.data.get("completed_eps", [])) > 5000:
                self.data["completed_eps"] = self.data["completed_eps"][-5000:]

            self._save_local()

            if not self.client or not Config.DB_CHANNEL_ID:
                return

            if self.cloud_sync_blocked:
                return

            full_json_str = json.dumps(self.data, indent=2, ensure_ascii=False)
            byte_parts = self._split_json_into_parts(full_json_str)
            new_part_msg_ids = list(self.part_msg_ids)

            try:
                for idx, part_bytes in enumerate(byte_parts):
                    part_num = idx + 1
                    temp_filename = f"flyton_db_part{part_num}.json"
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

                    if os.path.exists(temp_filename):
                        os.remove(temp_filename)

                extra_ids = [m for m in new_part_msg_ids[len(byte_parts):] if m]
                if extra_ids:
                    try:
                        await self.client.delete_messages(Config.DB_CHANNEL_ID, extra_ids)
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
                    except Exception:
                        pinned_msg = await self.client.send_message(Config.DB_CHANNEL_ID, index_payload)
                        await pinned_msg.pin(disable_notification=True)
                        self.pinned_msg_id = pinned_msg.id
                else:
                    pinned_msg = await self.client.send_message(Config.DB_CHANNEL_ID, index_payload)
                    await pinned_msg.pin(disable_notification=True)
                    self.pinned_msg_id = pinned_msg.id

            except FloodWait as e:
                await asyncio.sleep(e.value)
            except Exception as e:
                print(f"[DB Cloud Sync Warning] {e}")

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
            "sticker_interval": existing.get("sticker_interval", 0)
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
        """Global sticker, overridden by the anime's own sticker / interval when `source_id` is given."""
        st = self.data["settings"]
        out = {
            "msg_id": st.get("sticker_msg_id"),
            "file_id": st.get("sticker_file_id"),
            "interval": int(st.get("sticker_interval", 3)),
            "scope": "global"
        }
        info = self.data["animes"].get(str(source_id)) if source_id is not None else None
        if info:
            if info.get("sticker_file_id") or info.get("sticker_msg_id"):
                out["msg_id"] = info.get("sticker_msg_id")
                out["file_id"] = info.get("sticker_file_id")
                out["scope"] = "anime"
            iv = int(info.get("sticker_interval") or 0)
            if iv > 0:
                out["interval"] = iv
        return out

    async def set_sticker_interval(self, interval: int):
        self.data["settings"]["sticker_interval"] = max(0, int(interval))  # 0 = auto (number of qualities)
        await self.save_db()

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
        "sticker_file_id", "sticker_msg_id", "sticker_interval"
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
        """0 = use the global interval."""
        return await self.set_anime_field(source_id, "sticker_interval", max(0, min(50, int(interval))))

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

    # ---- daily stats -------------------------------------------------------
    def _today(self) -> str:
        tz = timezone(timedelta(hours=Config.TZ_OFFSET_HOURS))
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
        return json.dumps(self.data, indent=2, ensure_ascii=False)

    async def restore_from_dict(self, loaded) -> tuple:
        if not isinstance(loaded, dict):
            return False, "File is not a valid backup (not a JSON object)."
        if not isinstance(loaded.get("animes", {}), dict) or not isinstance(loaded.get("settings", {}), dict):
            return False, "File is not a valid backup (animes/settings malformed)."
        if "animes" not in loaded and "settings" not in loaded:
            return False, "File does not look like a FlyTon database backup."
        self._merge_loaded_data(loaded)
        self.cloud_sync_blocked = False  # you explicitly restored, so cloud sync may resume
        await self.save_db()
        return True, f"Animes: {len(self.data['animes'])} • Leech groups: {len(self.data['leech_groups'])} • Rename bots: {len(self.data['rename_bots'])}"


# Global Database Instance
db = Database()
