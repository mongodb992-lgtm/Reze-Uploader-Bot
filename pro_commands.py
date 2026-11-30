"""
PRO PANELS & PRO COMMANDS  (v5 - picture panels)

  /start            -> Control Center (picture + buttons)            /panel /menu = same
  /settings         -> Settings (Upload & Queue | Alerts & Logs | Panel & Look)
  /manage /links /pro /failed /status /help /sticker /dbstatus /diag /sticker_test
  plus the old text commands: /pause /resume /qlist /qremove /quiet /ignore_words /min_size /set_filename
  /reset_filename /set_log_channel /log_mode /daily_report /auto_backup /set_offset /backup /restore
  /addsudo /delsudo /sudo_list /add_mongo /cancel

How "send me the value" works: tap a button -> the panel turns into a prompt -> you send the value
(link / text / photo / sticker) -> it is saved and the panel comes back updated. No long commands.

Callback data:  p:<panel>[:arg]  open a panel      t:<name>  toggle        c:<name>  cycle / choose
                s:<name>:<step>  +/- stepper       v:...  sticker settings  i:<kind>[:key]  ask for input
                a:<anime>:<op>   anime action      x:<action>  other actions
"""
import asyncio
import contextlib
import html
import json
import os
import platform
import traceback
import time

from pyrogram import filters
from pyrogram.errors import FloodWait

import fancy
import ui
from buttons import NATIVE_COLORS, build_main_post_markup, next_color, normalize_url, style_mode_label
from config import Config
from database import db
from parser import parser
from rename_flow import OUTPUT_DOCUMENT, OUTPUT_MODES, OUTPUT_VIDEO, parse_output_mode
from storage import store
from ui import bq, board, btn, esc, grid, home_row, onoff, radio_btn, short, toggle_btn
from worker import worker

# user_id -> {"kind", "key", "field", "back", "ts", "cmd", "msg": (chat_id, message_id, is_photo)}
PENDING = {}
PENDING_TTL = 300  # seconds the bot waits for your reply

SAMPLE_POST = {
    "title": "Solo Leveling", "season": "S - 01", "raw_season": "S01", "episode": "05", "part": "",
    "audio": "Hindi [Dual Audio]", "quality": "480p, 720p, 1080p", "genres": "Action, Adventure, Fantasy",
    "tag": "@FlyTon_Anime", "status": "Ongoing", "next_ep": "Friday 8 PM",
}
SAMPLE_VIDEO = {"title": "Solo Leveling", "season": "S01", "episode": "05", "quality": "720p", "tag": "@FlyTon_Anime"}

ANIME_MODES = ["rename_only", "leech_rename", "leech_only"]
NAV_COLORS = ["blue", "green", "red"]


def _tz_label() -> str:
    return f"UTC{db.get_tz_offset():+g}"


def _fmt_dur(seconds) -> str:
    s = max(0, int(seconds or 0))
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, _ = divmod(s, 60)
    return (f"{d}d " if d else "") + (f"{h}h " if h or d else "") + f"{m}m"


# =============================================================================
# LINK VALIDATION (accepts https://..., t.me/..., @username)
# =============================================================================
def _clean_link(raw: str, allow_auto: bool = False, allow_clear: bool = False):
    t = (raw or "").strip()
    if allow_auto and t.upper() == "AUTO":
        return True, "AUTO"
    if allow_clear and t.lower() in ("-", "none", "global", "default", "clear", "reset"):
        return True, ""
    if not t or any(c.isspace() for c in t):
        return False, "Send ONE link without spaces, e.g. <code>https://t.me/YourChannel</code> or <code>@YourChannel</code>."
    if t.startswith("@"):
        if len(t) < 6:
            return False, "That @username looks too short."
        return True, f"https://t.me/{t[1:]}"
    low = t.lower()
    if low.startswith(("http://", "https://", "tg://")):
        return True, t
    if low.startswith(("t.me/", "telegram.me/")):
        return True, "https://" + t
    return False, "I need a link: <code>https://t.me/...</code>, <code>t.me/...</code> or <code>@username</code>."


def _link_label(value: str, empty: str) -> str:
    return esc(value) if value else empty


# =============================================================================
# MONGODB (add / remove a cluster from the bot)
# =============================================================================
async def mongo_add(uri: str):
    """Connects a new cluster, remembers it and mirrors the database into it. Returns (ok, html)."""
    uri = (uri or "").strip()
    ok, info = await store.add_node(uri)
    if not ok:
        return False, f"❌ <b>{esc(info)}</b>"
    extra = db.get_mongo_extra()
    if uri not in extra:
        extra.append(uri)
    if db.mongo_state in ("off", "down"):      # first working MongoDB: start using it now
        db.mongo_state = "fresh"
        db.mongo_hold = False
        db._start_background()
    await db.set_mongo_extra(extra)            # save_db() -> every cluster (also the new one) gets the data
    wrote = 0
    try:
        wrote = await store.save(db.data)
    except Exception as e:
        print(f"[Mongo Add Warning] {e}")
    note = ""
    if not Config.mongo_uris():
        note = ("\n⚠️ <b>Also add this link in Render</b> as <code>MONGO_URI</code> - clusters added only from the bot "
                "are forgotten after a restart when no <code>MONGO_URI</code> exists.")
    return True, f"✅ <b>MongoDB cluster added:</b> <code>{esc(info)}</code>\nData copied to <code>{wrote}</code> cluster(s).{note}"


async def mongo_remove(idx) -> bool:
    node = next((n for n in store.nodes if n.idx == int(idx)), None)
    if node is None or not node.extra:
        return False
    uri = node.uri
    if not await store.remove_node(int(idx)):
        return False
    await db.set_mongo_extra([u for u in db.get_mongo_extra() if u != uri])
    return True


# =============================================================================
# SETTING APPLIERS (used by the "send me the value" flow AND by text commands)
# =============================================================================
async def apply_setting(p: dict, raw: str):
    """Returns (ok: bool, html_message: str). Saves the value when ok."""
    kind = p["kind"]
    raw = (raw or "").strip()

    if kind == "link":
        return await _apply_link(p, raw)

    if kind == "names":
        segs = [s.strip() for s in raw.split("|")]
        if len(segs) != 3 or not all(segs):
            return False, "⚠️ Send exactly 3 names separated by <code>|</code>:\n<code>📤 WATCH & DOWNLOAD 📤 | • ANIME NEWS • | • ALL BACKUP •</code>"
        await db.set_global_buttons(watch_text=segs[0], news_text=segs[1], backup_text=segs[2])
        return True, "✅ <b>Button names saved</b>\n" + bq("\n".join(f"{i}️⃣ <code>{esc(s)}</code>" for i, s in enumerate(segs, 1)))

    if kind == "ignore":
        if raw.lower() in ("-", "off", "none", "clear"):
            await db.set_ignore_keywords([])
            return True, "✅ <b>Ignore words cleared</b> - nothing is skipped by name now."
        words = [w.strip().lower() for w in raw.replace(",", " ").split() if w.strip()]
        if not words:
            return False, "⚠️ Send words separated by space, e.g. <code>sample trailer promo</code> (or <code>off</code>)."
        await db.set_ignore_keywords(words)
        return True, f"✅ <b>Ignore words saved:</b> <code>{esc(', '.join(words))}</code>\nFiles containing these in name/caption are skipped."

    if kind == "filename":
        if raw.lower() in ("-", "reset", "default", "off"):
            await db.set_filename_template("")
            return True, "♻️ <b>File name format reset</b> to default: <code>[S01E01] Title [480p] @Tag.mkv</code>"
        try:
            sample = parser.build_clean_filename(
                "Solo Leveling Ep 05 720p.mkv", "Solo Leveling", "S01", "@FlyTon_Anime",
                "Solo Leveling Ep 05 720p.mkv", name_template=raw
            )["file_name"]
        except Exception as e:
            return False, f"❌ <b>Invalid format:</b> <code>{esc(e)}</code>"
        await db.set_filename_template(raw)
        return True, f"✅ <b>File name format saved</b>\n<b>Example:</b> <code>{esc(sample)}</code>"

    if kind == "sticker":
        key = p.get("key")
        if raw.lower() in ("-", "off", "none", "remove", "clear"):
            if key in (None, "g"):
                await db.del_sticker()
                return True, "🗑 <b>Global sticker removed.</b>"
            await db.del_anime_sticker(int(key))
            return True, "🗑 <b>This anime's sticker removed.</b> It uses the global sticker (if any) again."
        return False, "⚠️ I need a <b>sticker</b>, not text. Send a sticker (or <code>-</code> to remove)."

    if kind == "logch":
        if raw.lower() in ("-", "off", "none", "remove"):
            await db.set_log_channel(None)
            return True, "✅ <b>Log channel removed.</b> Notifications come to your DM again."
        target = int(raw) if raw.lstrip("-").isdigit() else raw
        try:
            chat = await worker.bot_app.get_chat(target)
            await worker.bot_app.send_message(chat.id, "✅ Log channel connected. Upload / failure logs will appear here.")
        except Exception as e:
            return False, f"❌ <b>Could not use that channel:</b> <code>{esc(e)}</code>\nMake the Controller Bot an <b>Admin</b> there, then send the ID/@username again."
        await db.set_log_channel(chat.id)
        return True, f"✅ <b>Log channel set:</b> <code>{chat.id}</code> (mode: <code>{esc(db.get_log_mode())}</code>)"

    if kind == "tag":
        if not raw or raw == "-":
            return False, "⚠️ Send the tag, e.g. <code>@FlyTon_Anime</code>."
        await db.set_tag(raw)
        return True, f"✅ <b>Branding tag:</b> <code>{esc(raw)}</code>"

    if kind == "gvcap":
        if raw.lower() in ("-", "off", "clear", "reset"):
            await db.reset_video_caption_template()
            await db.set_caption_mode("clean")
            return True, "♻️ <b>Video caption reset</b> (mode: clean - plain file name)."
        try:
            preview = db.render_video_caption(raw, f"[S01E05] Solo Leveling [720p] {db.get_tag()}.mkv", dict(SAMPLE_VIDEO, tag=db.get_tag()))
        except Exception as e:
            return False, f"❌ <b>Invalid template:</b> <code>{esc(e)}</code>"
        await db.set_video_caption_template(raw)
        await db.set_caption_mode("custom")
        return True, f"✅ <b>Video caption saved</b> (mode: custom)\n<b>Preview:</b>\n<code>{esc(preview)}</code>"

    if kind == "gpcap":
        if raw.lower() in ("-", "off", "clear", "reset"):
            await db.reset_post_caption_template()
            return True, "♻️ <b>Main post caption reset</b> to the default quote-box template."
        try:
            preview = raw.format(**{k: html.escape(v) for k, v in dict(SAMPLE_POST, tag=db.get_tag()).items()})
        except Exception as e:
            return False, f"❌ <b>Invalid template:</b> <code>{esc(e)}</code>"
        await db.set_post_caption_template(raw)
        return True, f"✅ <b>Main post caption saved</b>\n<b>Preview:</b>\n{fancy.raw(preview)}"

    if kind == "mongo":
        return await mongo_add(raw)

    if kind in ("sudo_add", "sudo_del"):
        if not raw.lstrip("-").isdigit():
            return False, "⚠️ Send the numeric Telegram user ID, e.g. <code>123456789</code>."
        uid = int(raw)
        if kind == "sudo_add":
            await db.add_sudo(uid)
            return True, f"✅ <b>Sudo added:</b> <code>{uid}</code>\nThey can use the panel and all commands except sudo management."
        removed = await db.del_sudo(uid)
        return (True, "🗑 <b>Sudo removed.</b>") if removed else (False, "⚠️ That user is not a sudo.")

    if kind == "panelpic":
        if raw.lower() in ("-", "off", "auto", "reset", "clear"):
            await db.set_panel_pic(mode="auto", clear=True)
            return True, "♻️ <b>Panel picture:</b> back to the built-in banners."
        return False, "⚠️ I need a <b>photo</b>. Send a photo (or <code>-</code> to use the built-in banners)."

    key = p.get("key")
    anime = db.get_anime(int(key)) if key not in (None, "g") else None
    if kind in ("vcap", "pcap", "status", "offset", "title", "season", "info") and not anime:
        return False, "❌ Anime not found."

    if kind == "vcap":
        if raw.lower() in ("-", "off", "clear", "reset"):
            await db.set_anime_field(int(key), "video_caption", "")
            return True, "♻️ <b>Video caption cleared</b> - this anime uses the global caption again."
        try:
            preview = db.render_video_caption(raw, "[S01E05] Solo Leveling [720p] @FlyTon_Anime.mkv", SAMPLE_VIDEO)
        except Exception as e:
            return False, f"❌ <b>Invalid template:</b> <code>{esc(e)}</code>"
        await db.set_anime_field(int(key), "video_caption", raw)
        return True, f"✅ <b>Video caption saved for {esc(anime['title'])}</b>\n<b>Preview:</b>\n<code>{esc(preview)}</code>"

    if kind == "pcap":
        if raw.lower() in ("-", "off", "clear", "reset"):
            await db.set_anime_field(int(key), "post_template", "")
            return True, "♻️ <b>Post caption cleared</b> - this anime uses the global post caption again."
        try:
            preview = raw.format(**{k: html.escape(v) for k, v in SAMPLE_POST.items()})
        except Exception as e:
            return False, f"❌ <b>Invalid template:</b> <code>{esc(e)}</code>"
        await db.set_anime_field(int(key), "post_template", raw)
        return True, f"✅ <b>Post caption saved for {esc(anime['title'])}</b>\n<b>Preview:</b>\n{fancy.raw(preview)}"

    if kind == "status":
        if raw.lower() in ("-", "off", "clear", "reset"):
            await db.set_anime_field(int(key), "status", "")
            await db.set_anime_field(int(key), "next_ep", "")
            return True, "♻️ <b>Status cleared.</b>"
        segs = [s.strip() for s in raw.split("|")]
        await db.set_anime_field(int(key), "status", segs[0])
        await db.set_anime_field(int(key), "next_ep", segs[1] if len(segs) > 1 else "")
        return True, (
            f"✅ <b>Status saved:</b> <code>{esc(segs[0])}</code> • Next: <code>{esc(segs[1] if len(segs) > 1 else '-')}</code>\n"
            "Use <code>{status}</code> and <code>{next_ep}</code> in your post caption to show them."
        )

    if kind == "offset":
        try:
            val = 0 if raw in ("-", "") else int(raw)
            if not -999 <= val <= 999:
                raise ValueError
        except ValueError:
            return False, "⚠️ Send a whole number between -999 and 999, e.g. <code>-24</code>."
        await db.set_anime_field(int(key), "offset", val)
        return True, f"✅ <b>Episode offset for {esc(anime['title'])}:</b> <code>{val:+d}</code>\nSource Ep 25 → saved as Ep {25 + val if 25 + val >= 1 else 25}."

    if kind == "title":
        if not raw or raw == "-":
            return False, "⚠️ Send the new anime title."
        anime["title"] = raw[:80]
        await db.save_db()
        return True, f"✅ <b>Title changed:</b> <code>{esc(anime['title'])}</code>"

    if kind == "season":
        val = raw.upper().replace(" ", "")
        if not val or len(val) > 8 or val == "-":
            return False, "⚠️ Send a season like <code>S01</code> or <code>S2</code>."
        anime["season"] = val
        await db.save_db()
        return True, f"✅ <b>Default season:</b> <code>{esc(val)}</code> (used when a file name has no season)."

    if kind == "info":
        segs = [s.strip() for s in raw.split("|")]
        if not segs or not segs[0]:
            return False, "⚠️ Send <code>Audio | Genres | Part</code> (Part is optional), e.g. <code>Hindi [Dual Audio] | Action, Fantasy | Part 2</code>"
        await db.set_anime_metadata(
            int(key), audio=segs[0] or None, genres=(segs[1] if len(segs) > 1 and segs[1] else None),
            part_label=(segs[2] if len(segs) > 2 else None)
        )
        upd = db.get_anime(int(key))
        return True, (f"✅ <b>Post details saved</b>\n🔊 <code>{esc(upd.get('audio'))}</code> • 🎭 <code>{esc(upd.get('genres'))}</code>"
                      f" • 🏷 <code>{esc(upd.get('part_label') or '-')}</code>")

    return False, "❌ Unknown setting."


async def _apply_link(p: dict, raw: str):
    key, field = p["key"], p["field"]
    is_global = key == "g"
    names = ["news", "backup"] if is_global else ["watch", "news", "backup"]
    updates = {}

    if field == "all":
        tokens = raw.replace("\n", " ").split()
        if not tokens or len(tokens) > len(names):
            order = " ".join(n.upper() for n in names)
            return False, f"⚠️ Send {len(names)} links in this order: <b>{order}</b> (space or new line). Use <code>-</code> to skip one."
        for n, tok in zip(names, tokens):
            if tok == "-":
                continue
            ok, val = _clean_link(tok, allow_auto=(n == "watch"), allow_clear=False)
            if not ok:
                return False, f"❌ <b>{n.title()} link:</b> {val}"
            updates[n] = val
    else:
        ok, val = _clean_link(raw, allow_auto=(field == "watch" and not is_global), allow_clear=not is_global)
        if not ok:
            return False, f"❌ {val}"
        updates[field] = val

    if not updates:
        return False, "⚠️ Nothing to save."

    if is_global:
        await db.set_global_buttons(news_url=updates.get("news"), backup_url=updates.get("backup"))
    else:
        if not db.get_anime(int(key)):
            return False, "❌ Anime not found."
        if "watch" in updates and updates["watch"] == "":
            updates["watch"] = "AUTO"
        await db.set_anime_buttons(
            int(key), watch_url=updates.get("watch"), news_url=updates.get("news"), backup_url=updates.get("backup")
        )
    lines = [f"• <b>{n.title()}:</b> <code>{esc(v or 'Global / AUTO')}</code>" for n, v in updates.items()]
    return True, "✅ <b>Link saved</b>\n" + bq("\n".join(lines))


# =============================================================================
# SMALL STATE HELPERS
# =============================================================================
def _engine_line() -> str:
    if worker.paused:
        return "⏸ <b>PAUSED</b>"
    if worker.is_processing:
        return f"🟢 <b>ACTIVE</b> • {max(1, len(worker.active_tasks_by_anime))} parallel"
    return "💤 <b>IDLE</b>"


def _db_line() -> str:
    nodes = store.status()
    if nodes:
        ok = sum(1 for n in nodes if n["ok"])
        return f"MongoDB {ok}/{len(nodes)} online ✅" if ok else "MongoDB OFFLINE ⚠️"
    if Config.mongo_uris() and not store.available:
        return "pymongo missing ⚠️"
    return "Telegram only (add MONGO_URI)"


def _auto_n(source_id=None) -> int:
    try:
        return int(worker._auto_sticker_interval(source_id))
    except Exception:
        return 3


def _mode_text(st: dict, source_id=None) -> str:
    mode = st.get("mode")
    if mode == "episode":
        return "after the LAST quality of each episode"
    if mode == "count":
        return f"after every {st.get('interval') or _auto_n(source_id)} video(s)"
    if mode == "quality":
        return f"right after {st.get('quality') or '…'} is uploaded"
    return "OFF"


def sticker_line(source_id=None) -> str:
    """One readable line: which sticker + when it is sent (Home, Anime panel)."""
    st = db.get_sticker(source_id)
    if not (st.get("msg_id") or st.get("file_id")):
        return "not set ❌"
    who = "own ✅" if st.get("scope") == "anime" else "global ✅"
    return f"{who} • {_mode_text(st, source_id)}"


def _nc(i: int) -> str:
    return NAV_COLORS[i % len(NAV_COLORS)]


def _anime_or_none(key):
    try:
        return db.get_anime(int(key))
    except (TypeError, ValueError):
        return None


def _missing(back: str, banner: str = "anime"):
    return banner, [bq("❌ <b>Anime not found.</b> It may have been removed.")], board(home_row(back))


# =============================================================================
# PANELS  ->  (banner, text blocks, keyboard)
# =============================================================================
def p_home():
    animes = db.get_all_animes()
    main_ch = db.get_main_channel()
    text = [
        bq(f"🖥 <b>Engine:</b> {_engine_line()}\n"
           f"📥 <b>Queue:</b> <code>{worker.queue.qsize()}</code> • ✅ <code>{worker.total_completed}</code> • ❌ <code>{worker.total_failed}</code>"),
        bq(f"╭ 🎬 <b>Anime:</b> <code>{len(animes)}</code> • ⚡ <b>Leech:</b> <code>{len(db.get_leech_list())}</code> • "
           f"🤖 <b>Rename:</b> <code>{len(db.get_rename_list())}</code>\n"
           f"├ 📢 <b>Main post:</b> {onoff(bool(main_ch) and db.get_auto_post())}\n"
           f"├ ✨ <b>Sticker:</b> <code>{esc(sticker_line())}</code>\n"
           f"╰ 🗄 <b>Database:</b> <code>{esc(_db_line())}</code>"),
        bq("👇 <b>Pick a module</b>"),
    ]
    paused = worker.paused
    markup = board(
        [btn("📊 Live Status", "p:status", "blue"), btn("🎬 Anime Manager", "p:animes", "green")],
        [btn("📢 Main Post", "p:post", "red"), btn("✨ Sticker Center", "p:sticker", "blue")],
        [btn("⚡ Leech & Rename", "p:leech", "green"), btn("🎞 Filters/Rules", "p:filters", "blue")],
        [btn("⚙️ Settings", "p:settings", "green"), btn("🧰 Pro Tools", "p:tools", "red")],
        [btn("🗄 Database", "p:database", "blue"), btn("📖 Help", "p:help:0", "green")],
        [btn("▶️ Resume Queue" if paused else "⏸ Pause Queue", "t:pause", "green" if paused else "red"),
         btn("🔄 Refresh", "p:home", "blue")],
    )
    return "home", text, markup


def p_status():
    s = worker.status_snapshot()
    text = [
        bq(f"⚙️ <b>Engine:</b> {_engine_line()}\n🔄 <b>Now:</b> <code>{esc(short(s['task'], 60))}</code>"),
        bq(f"╭ 📥 <b>Queue:</b> <code>{s['queue']}</code> waiting\n"
           f"├ ✅ <code>{s['done']}</code> done • ❌ <code>{s['failed']}</code> failed • ⏭ <code>{s['skipped']}</code> skipped\n"
           f"├ ⏱ <b>Uptime:</b> <code>{_fmt_dur(s['uptime'])}</code>\n"
           f"╰ 🗄 <b>DB:</b> <code>{esc(_db_line())}</code>"),
    ]
    per = [a for a in s["per_anime"] if a["waiting"] or a["now"]]
    if per:
        rows = []
        for a in per[:5]:
            now = f" ▶ {short(a['now'], 22)}" if a["now"] else ""
            rows.append(f"• <b>{esc(short(a['title'], 18))}</b>: <code>{a['waiting']}</code> waiting{esc(now)}")
        text.append(bq("\n".join(rows)))
    paused = worker.paused
    markup = board(
        [btn("🔄 Refresh", "p:status", "blue"),
         btn("▶️ Resume" if paused else "⏸ Pause", "t:pause", "green" if paused else "red")],
        [btn("📋 Queue List", "p:queue", "green"), btn(f"❌ Failed ({len(db.get_failed())})", "p:failed", "red")],
        [btn("🧹 Clear Queue", "x:clrq", "red"), btn("✨ Sticker Log", "p:sdec", "blue")],
        home_row(),
    )
    return "status", text, markup


def p_queue():
    items = worker.list_pending()
    if not items:
        return "queue", [bq("📭 <b>Queue is empty.</b>\nNew episodes from your source channels appear here.")], board(
            [btn("🔄 Refresh", "p:queue", "blue"), btn("❌ Failed", "p:failed", "red")], home_row("p:status", "🔙 Status"))
    lines = []
    for i, (sid, t) in enumerate(items[:8], 1):
        p = t.get("parsed", {})
        lines.append(f"<b>{i}.</b> <code>{esc(short(p.get('file_name', '?'), 34))}</code> [{esc(p.get('quality', ''))}]")
    more = f"\n…and {len(items) - 8} more" if len(items) > 8 else ""
    text = [bq(f"📋 <b>PENDING QUEUE ({len(items)})</b>"), bq("\n".join(lines) + more), bq("Tap a number to remove that episode.")]
    nums = [btn(f"🗑 {i}", f"x:qrm:{i}", "red", 4) for i in range(1, min(8, len(items)) + 1)]
    markup = board(
        *grid(nums, 4),
        [btn("🔄 Refresh", "p:queue", "blue"), btn("🧹 Clear All", "x:clrq", "red")],
        home_row("p:status", "🔙 Status"),
    )
    return "queue", text, markup


def p_failed():
    items = db.get_failed()
    if not items:
        return "queue", [bq("✅ <b>No failed episodes.</b> Everything uploaded fine!")], board(home_row("p:status", "🔙 Status"))
    lines = []
    for i, r in enumerate(items[-6:], 1):
        lines.append(f"<b>{i}.</b> <code>{esc(short(r.get('file_name', '?'), 32))}</code>\n"
                     f"   ╰ {esc(short(r.get('anime', ''), 16))} • <i>{esc(short(r.get('reason', ''), 34))}</i>")
    text = [bq(f"❌ <b>FAILED EPISODES ({len(items)})</b>"), bq("\n".join(lines))]
    markup = board(
        [btn("🔁 Retry All", "x:retry", "green"), btn("🗑 Clear List", "x:clrfail", "red")],
        home_row("p:status", "🔙 Status"),
    )
    return "queue", text, markup


def p_animes(page="0"):
    animes = list(db.get_all_animes().items())
    per = 8
    pages = max(1, (len(animes) + per - 1) // per)
    try:
        page = max(0, min(pages - 1, int(page)))
    except (TypeError, ValueError):
        page = 0
    if not animes:
        return "anime", [bq("📭 <b>No anime linked yet.</b>\nTap <b>Add Anime</b> and send:\n"
                            "<code>@SourceChannel -100TargetID S01 rename_only Solo Leveling</code>")], board(
            [btn("➕ Add Anime", "i:cmd:add_anime", "green", 1)], home_row())
    chunk = animes[page * per:(page + 1) * per]
    lines = [f"<b>{page * per + i}.</b> {esc(short(info.get('title', '?'), 24))} <code>{esc(info.get('season', ''))}</code> • "
             f"<code>{esc(info.get('mode', ''))}</code>" for i, (_, info) in enumerate(chunk, 1)]
    text = [bq(f"🎬 <b>ANIME CHANNELS ({len(animes)})</b>"), bq("\n".join(lines)), bq("👇 <b>Pick one to edit its own settings</b>")]
    btns = [btn(f"🎬 {short(info.get('title', '?'), 13)}", f"p:anime:{key}", _nc(i)) for i, (key, info) in enumerate(chunk)]
    rows = grid(btns, 2)
    if pages > 1:
        rows.append([btn("◀️", f"p:animes:{page - 1}" if page > 0 else "x:noop", "blue", 3),
                     btn(f"📄 {page + 1}/{pages}", "x:noop", "none", 3),
                     btn("▶️", f"p:animes:{page + 1}" if page < pages - 1 else "x:noop", "blue", 3)])
    rows.append([btn("➕ Add Anime", "i:cmd:add_anime", "green"), btn("🔗 Button Links", "p:alist", "red")])
    rows.append(home_row())
    return "anime", text, board(*rows)


def p_anime(key):
    info = _anime_or_none(key)
    if not info:
        return _missing("p:animes", "anime")
    quals = list(info.get("qualities") or [])
    offset = int(info.get("offset") or 0)
    has_pic = bool(info.get("post_pic_file_id") or info.get("post_pic_msg_id"))
    has_thumb = bool(info.get("thumb_file_id") or info.get("thumb_msg_id"))
    q_text = ", ".join(quals) if quals else "Global → " + ", ".join(db.get_qualities())
    text = [
        bq(f"🎬 <b>{esc(short(info['title'], 36))}</b> <code>{esc(info.get('season', ''))}</code> • <code>{esc(info.get('mode', ''))}</code>"),
        bq(f"╭ 🎞 <b>Quality:</b> <code>{esc(q_text)}</code>\n"
           f"├ 🔢 <b>Offset:</b> <code>{offset:+d}</code> • 📌 <code>{esc(short(info.get('status') or '-', 14))}</code> → <code>{esc(short(info.get('next_ep') or '-', 14))}</code>\n"
           f"├ 💬 <b>Video cap:</b> <code>{'custom ✅' if info.get('video_caption') else 'global'}</code> • 📝 <b>Post cap:</b> <code>{'custom ✅' if info.get('post_template') else 'global'}</code>\n"
           f"├ 🖼 <b>Pic:</b> {'✅' if has_pic else '❌'} • 🎴 <b>Thumb:</b> {'✅' if has_thumb else '❌'} • 🔗 <code>{esc(short(info.get('watch_url') or 'AUTO', 16))}</code>\n"
           f"╰ ✨ <b>Sticker:</b> <code>{esc(sticker_line(int(key)))}</code>"),
    ]

    def qb(q):
        return radio_btn(q, q.lower() in [x.lower() for x in quals], f"a:{key}:q:{q}", 3)

    markup = board(
        [qb("480p"), qb("720p"), qb("1080p")],
        [radio_btn("🌐 Use Global Quality Filter", not quals, f"a:{key}:q:ALL", 1)],
        [btn("➖10", f"a:{key}:off:-10", "red", 5), btn("➖1", f"a:{key}:off:-1", "red", 5),
         btn(f"🔢 {offset:+d}", f"i:offset:{key}", "none", 5),
         btn("➕1", f"a:{key}:off:1", "green", 5), btn("➕10", f"a:{key}:off:10", "green", 5)],
        [btn(f"⚙️ Mode: {info.get('mode', '')}", f"a:{key}:mode", "blue", 1)],
        [btn("💬 Video Caption", f"i:vcap:{key}", "blue"), btn("📝 Post Caption", f"i:pcap:{key}", "blue")],
        [btn("📌 Status / Next", f"i:status:{key}", "green"), btn("🎭 Audio/Genres", f"i:info:{key}", "green")],
        [btn("🖼 Post Picture", f"i:pic:{key}", "red"), btn("🎴 Thumbnail", f"i:thumb:{key}", "red")],
        [btn("🔗 Button Links", f"p:alinks:{key}", "blue"), btn("✨ Sticker", f"p:ast:{key}", "green")],
        [btn("✏️ Title", f"i:title:{key}", "none"), btn("🔢 Season", f"i:season:{key}", "none")],
        [btn("🗑 Remove Anime", f"a:{key}:del", "red"), btn("🔙 Anime List", "p:animes", "blue")],
    )
    return "anime", text, markup


def _pick_anime(banner: str, title: str, hint: str, prefix: str, back: str):
    animes = db.get_all_animes()
    if not animes:
        return banner, [bq("📭 <b>No anime linked yet.</b>")], board(home_row(back))
    btns = [btn(f"🎬 {short(info.get('title', '?'), 13)}", f"{prefix}:{key}", _nc(i)) for i, (key, info) in enumerate(animes.items())]
    return banner, [bq(title), bq(hint)], board(*grid(btns[:16], 2), home_row(back))


def p_alist():
    return _pick_anime("post", "🔗 <b>BUTTON LINKS - PICK AN ANIME</b>", "Set its own Watch / News / Backup links.", "p:alinks", "p:links")


def p_aslist():
    return _pick_anime("sticker", "✨ <b>STICKER - PICK AN ANIME</b>", "Give it its own sticker or its own rule.", "p:ast", "p:sticker")


# ---------------------------------------------------------------- sticker
def _sticker_controls(key=None) -> list:
    """Mode radio + the extra row of the chosen mode. key=None -> global, else one anime."""
    suf = f":{key}" if key else ""
    sid = int(key) if key else None
    st = db.get_sticker(sid)
    cur = st["mode"] if (not key or st.get("mode_scope") == "anime") else ""
    opts = [("episode", "🎞 Each Episode"), ("count", "🔢 Every N Videos"), ("quality", "🎯 After Quality"), ("off", "🚫 Off")]
    if key:
        opts.insert(0, ("", "🌐 Global Rule"))
    rows = grid([radio_btn(lbl, cur == m, f"v:mode:{m or 'global'}{suf}") for m, lbl in opts], 2)
    if cur == "count":
        n = st.get("interval") or _auto_n(sid)
        rows.append([btn("➖", f"v:n:-1{suf}", "red", 3), btn(f"🔢 Every {n}", "x:noop", "none", 3), btn("➕", f"v:n:1{suf}", "green", 3)])
    elif cur == "quality":
        rows.append([radio_btn(q, st.get("quality", "").lower() == q.lower(), f"v:q:{q}{suf}", 3) for q in ("480p", "720p", "1080p")])
    elif cur == "episode":
        exp = [x.lower() for x in st.get("expected") or []]
        rows.append([radio_btn("Auto", not exp, f"v:exp:ALL{suf}", 4)] +
                    [radio_btn(q, q.lower() in exp, f"v:exp:{q}{suf}", 4) for q in ("480p", "720p", "1080p")])
    return rows


def p_sticker():
    st = db.get_sticker()
    has = bool(st.get("msg_id") or st.get("file_id"))
    exp = ", ".join(st["expected"]) if st.get("expected") else "auto (your quality filter)"
    text = [
        bq(f"╭ 🖼 <b>Sticker:</b> <code>{'set ✅' if has else 'NOT SET ❌ - tap Set Sticker'}</code>\n"
           f"├ 📌 <b>When:</b> <code>{esc(_mode_text(st))}</code>\n"
           f"├ 🎯 <b>Complete set:</b> <code>{esc(exp)}</code>\n"
           f"╰ ⏱ <b>Wait for next quality:</b> <code>{st['grace']}s</code>"),
        bq("💡 <b>Each Episode</b> = one sticker after the last quality (480p+720p+1080p) of every episode - best choice."),
    ]
    g = st["grace"]
    markup = board(
        *_sticker_controls(None),
        [btn("➖15s", "v:gr:-15", "red", 3), btn(f"⏱ Wait {g}s", "x:noop", "none", 3), btn("➕15s", "v:gr:15", "green", 3)],
        [btn("✨ Set Sticker", "i:sticker:g", "red"), btn("🗑 Remove", "v:del", "none")],
        [btn("🧪 Test Send", "v:test", "green"), btn("📜 Decisions", "p:sdec", "blue")],
        [btn("🎬 Per-Anime Sticker", "p:aslist", "blue", 1)],
        home_row(),
    )
    return "sticker", text, markup


def p_ast(key):
    info = _anime_or_none(key)
    if not info:
        return _missing("p:aslist", "sticker")
    st = db.get_sticker(int(key))
    own = st.get("scope") == "anime"
    has = bool(st.get("msg_id") or st.get("file_id"))
    text = [
        bq(f"✨ <b>{esc(short(info['title'], 34))}</b>"),
        bq(f"╭ 🖼 <b>Sticker:</b> <code>{'own ✅' if own else ('global ✅' if has else 'not set ❌')}</code>\n"
           f"├ 📌 <b>When:</b> <code>{esc(_mode_text(st, int(key)))}</code> ({'own rule' if st.get('mode_scope') == 'anime' else 'global rule'})\n"
           f"╰ 🎯 <b>Complete set:</b> <code>{esc(', '.join(st['expected']) if st.get('expected') else 'auto')}</code>"),
    ]
    markup = board(
        *_sticker_controls(key),
        [btn("✨ Set Own Sticker", f"i:sticker:{key}", "red"), btn("🗑 Remove", f"v:del:{key}", "none")],
        [btn("🧪 Test Send", f"v:test:{key}", "green"), btn("📜 Decisions", "p:sdec", "blue")],
        home_row(f"p:anime:{key}", "🔙 Anime"),
    )
    return "sticker", text, markup


def p_sdec():
    log = list(getattr(worker, "sticker_log", []))[-6:]
    if not log:
        body = "No decisions yet. After the next upload the bot writes here WHY it did or did not send the sticker."
    else:
        icon = {"send": "✅ SEND", "skip": "⏭ SKIP", "wait": "⏳ WAIT"}
        rows = []
        for e in reversed(log):
            rows.append(f"<code>{esc(e['t'])}</code> <b>{esc(short(e['anime'], 14))}</b> {esc(e['ep'])} {esc(e['q'])} → {icon.get(e['act'], e['act'])}\n"
                        f"   ╰ <i>{esc(short(e['why'], 46))}</i>")
        body = "\n".join(rows)
    text = [bq("📜 <b>STICKER DECISIONS</b> (newest first)"), bq(body)]
    return "sticker", text, board([btn("🔄 Refresh", "p:sdec", "blue"), btn("🧪 Test Send", "v:test", "green")], home_row("p:sticker", "🔙 Sticker"))


# ---------------------------------------------------------------- main post / links
def p_post():
    g = db.get_global_buttons()
    colors = db.get_post_btn_colors()
    main_ch = db.get_main_channel()
    win = db.get_post_edit_window_seconds() / 3600.0
    text = [
        bq(f"╭ 📢 <b>Main channel:</b> <code>{esc(main_ch) if main_ch else 'not set ❌'}</code>\n"
           f"├ 🚀 <b>Auto-post:</b> {onoff(db.get_auto_post())} • ⏱ <b>Edit window:</b> <code>{win:g}h</code>\n"
           f"├ 🔘 <code>{esc(short(g['watch_text'], 24))}</code>\n"
           f"├ 🔘 <code>{esc(short(g['news_text'], 24))}</code> • <code>{esc(short(g['backup_text'], 24))}</code>\n"
           f"╰ 🧾 <b>Caption:</b> <code>{'custom ✅' if db.data['settings'].get('post_caption_template') else 'default'}</code> • 🖌 <code>{'native colours' if NATIVE_COLORS else 'emoji colours'}</code>"),
        bq("💡 Tap <b>1 / 2 / 3</b> to change that button's colour (red → green → blue → none)."),
    ]
    ap = db.get_auto_post()
    markup = board(
        [btn("📢 Set Main Channel", "i:cmd:set_main_channel", "blue"), toggle_btn("🚀 Auto-Post", ap, "t:autopost")],
        [btn("➖", "s:win:-1", "red", 3), btn(f"⏱ {win:g}h Edit", "x:noop", "none", 3), btn("➕", "s:win:1", "green", 3)],
        [btn("1️⃣ Watch", "c:btn:0", colors[0], 3), btn("2️⃣ News", "c:btn:1", colors[1], 3), btn("3️⃣ Backup", "c:btn:2", colors[2], 3)],
        [btn("🏷 Button Names", "i:names", "blue"), btn("🔗 Links", "p:links", "green")],
        [btn("📝 Post Caption", "i:gpcap", "blue"), btn("♻️ Default Caption", "x:rstpcap", "none")],
        [btn("👁 Preview Post", "x:preview", "red"), btn("🔄 Fresh Post", "x:resetpost", "green")],
        home_row(),
    )
    return "post", text, markup


def p_links():
    g = db.get_global_buttons()
    text = [
        bq(f"╭ 📤 <b>Watch button:</b> <code>{esc(short(g['watch_text'], 26))}</code> → AUTO (the uploaded episode)\n"
           f"├ 📰 <b>News (global):</b> <code>{esc(short(g['news_url'], 34))}</code>\n"
           f"╰ 🛡 <b>Backup (global):</b> <code>{esc(short(g['backup_url'], 34))}</code>"),
        bq("👇 Tap what you want to change, then just <b>send the link</b> in chat. No commands, no <code>|</code>."),
    ]
    markup = board(
        [btn("⚡ Set Both Global Links At Once", "i:link:g:all", "red", 1)],
        [btn("📰 News Link", "i:link:g:news", "blue"), btn("🛡 Backup Link", "i:link:g:backup", "green")],
        [btn("🎬 Per-Anime Links", "p:alist", "red"), btn("🏷 Button Names", "i:names", "blue")],
        [btn("👁 Preview Post", "x:preview", "green"), btn("🔙 Main Post", "p:post", "blue")],
    )
    return "post", text, markup


def p_alinks(key):
    info = _anime_or_none(key)
    if not info:
        return _missing("p:alist", "post")
    g = db.get_global_buttons()
    text = [
        bq(f"🔗 <b>Links for {esc(short(info['title'], 30))}</b>"),
        bq(f"╭ 📤 <b>Watch:</b> <code>{esc(short(info.get('watch_url') or 'AUTO', 36))}</code>\n"
           f"├ 📰 <b>News:</b> <code>{_link_label(short(info.get('news_url') or '', 36), 'Global → ' + esc(short(g['news_url'], 24)))}</code>\n"
           f"╰ 🛡 <b>Backup:</b> <code>{_link_label(short(info.get('backup_url') or '', 36), 'Global → ' + esc(short(g['backup_url'], 24)))}</code>"),
        bq("Tap a button and <b>send the link</b>. Send <code>-</code> to go back to AUTO / Global."),
    ]
    markup = board(
        [btn("⚡ Set All 3 At Once", f"i:link:{key}:all", "red", 1)],
        [btn("📤 Watch", f"i:link:{key}:watch", "red", 3), btn("📰 News", f"i:link:{key}:news", "blue", 3),
         btn("🛡 Backup", f"i:link:{key}:backup", "green", 3)],
        [btn("♻️ Reset (AUTO + Global)", f"a:{key}:lreset", "red", 1)],
        home_row(f"p:anime:{key}", "🔙 Anime"),
    )
    return "post", text, markup


# ---------------------------------------------------------------- leech & rename
def p_leech():
    groups, bots = db.get_leech_list(), db.get_rename_list()
    out_mode = db.get_rename_output()
    g_lines = [f"• <b>L{i}</b> <code>{g['group_id']}</code> <code>{esc(g['command'])} {esc(g.get('flag', ''))}</code>" for i, g in enumerate(groups[:6], 1)]
    b_lines = [f"• <b>R{i}</b> <code>{esc(b['username'])}</code> <code>{esc(b['command'])}</code>" for i, b in enumerate(bots[:6], 1)]
    text = [
        # first on purpose: if the text ever has to be shortened, whole blocks are dropped from the END
        bq(f"🎬 <b>Output type:</b> <code>{esc(out_mode)}</code> - when a Rename / Leech bot asks "
           "<i>Document or Video?</i> the 2nd ID taps this one"),
        bq("⚡ <b>Leech groups</b> (public groups the 2nd ID uses)\n" + ("\n".join(g_lines) if g_lines else "none yet - tap Add Leech")),
        bq("🤖 <b>Rename bots</b> (parallel pool)\n" + ("\n".join(b_lines) if b_lines else "none yet - tap Add Rename")),
    ]
    dels = [btn(f"🗑 L{i}", f"x:dl:{g['group_id']}", "red", 4) for i, g in enumerate(groups[:6], 1)]
    dels += [btn(f"🗑 R{i}", f"x:dr:{i - 1}", "red", 4) for i, b in enumerate(bots[:6], 1)]
    markup = board(
        [btn("➕ Add Leech Group", "i:cmd:add_leech", "green"), btn("➕ Add Rename Bot", "i:cmd:add_rename", "blue")],
        [radio_btn("🎬 Video", out_mode == OUTPUT_VIDEO, f"c:outmode:{OUTPUT_VIDEO}"),
         radio_btn("📄 Document", out_mode == OUTPUT_DOCUMENT, f"c:outmode:{OUTPUT_DOCUMENT}")],
        *grid(dels, 4),
        home_row(),
    )
    return "leech", text, markup


# ---------------------------------------------------------------- filters & rules
def p_filters():
    quals = db.get_qualities()
    all_q = (not quals) or "ALL" in [q.upper() for q in quals]
    words = db.get_ignore_keywords()
    min_mb = db.get_min_size_mb()
    fname = db.get_filename_template()
    text = [
        bq(f"╭ 🎞 <b>Quality:</b> <code>{'ALL' if all_q else esc(', '.join(quals))}</code>\n"
           f"├ 🛡 <b>Duplicate blocker:</b> {onoff(db.get_dup_check())}\n"
           f"├ 🚫 <b>Ignore:</b> <code>{esc(short(', '.join(words), 30)) if words else 'none'}</code> • 📏 <b>Min:</b> <code>{str(min_mb) + ' MB' if min_mb else 'off'}</code>\n"
           f"├ 🏷 <b>Tag:</b> <code>{esc(db.get_tag())}</code> • 📝 <b>Caption:</b> <code>{esc(db.get_caption_mode())}</code>\n"
           f"╰ 🧾 <b>File name:</b> <code>{esc(short(fname, 34)) if fname else 'default'}</code>"),
    ]

    def qb(q):
        return radio_btn(q, (not all_q) and q.lower() in [x.lower() for x in quals], f"c:gq:{q}", 4)

    markup = board(
        [qb("480p"), qb("720p"), qb("1080p"), radio_btn("🌐 All", all_q, "c:gq:ALL", 4)],
        [toggle_btn("🛡 Dup Blocker", db.get_dup_check(), "t:dup"), btn("🧹 Clear Dups", "x:cleardups", "red")],
        [btn("🚫 Ignore Words", "i:ignore", "blue"), btn("🏷 Branding Tag", "i:tag", "blue")],
        [btn("➖10", "s:min:-10", "red", 3), btn(f"📏 {str(min_mb) + ' MB' if min_mb else 'Off'}", "x:noop", "none", 3), btn("➕10", "s:min:10", "green", 3)],
        [btn(f"📝 Caption: {db.get_caption_mode()}", "c:capmode", "green"), btn("💬 Video Caption", "i:gvcap", "blue")],
        [btn("🧾 File Name Format", "i:filename", "blue"), btn("♻️ Reset Format", "x:rstfname", "none")],
        [btn("🧪 Test Parser", "i:cmd:test_parse", "green"), btn("🏠 Home", "p:home", "blue")],
    )
    return "filters", text, markup


# ---------------------------------------------------------------- settings
def p_settings():
    q = db.get_quiet_hours()
    text = [
        bq(f"╭ ⏯ <b>Queue:</b> {'⏸ PAUSED' if worker.paused else '▶️ RUNNING'} • ⏱ gap <code>{db.get_cooldown()}s</code> • 🔁 retry <code>{db.get_auto_retry()}x</code>\n"
           f"├ 🔔 <b>Alerts:</b> <code>{esc(db.get_notify_level())}</code> • 📡 log <code>{esc(db.get_log_mode())}</code> → <code>{db.get_log_channel() or 'owner DM'}</code>\n"
           f"├ 📊 <b>Report:</b> {onoff(db.get_daily_report())} <code>{db.get_report_hour():02d}:00</code> • 💾 <b>Backup:</b> {onoff(db.get_auto_backup())}\n"
           f"├ 🌙 <b>Quiet:</b> {onoff(q['enabled'])} <code>{q['start']:02d}:00-{q['end']:02d}:00</code> • 🌍 <code>{_tz_label()}</code>\n"
           f"╰ 🖼 <b>Pictures:</b> <code>{esc(ui.pic_mode())}</code> • 👥 <b>Sudo:</b> <code>{len(db.get_sudo_users())}</code>"),
        bq("👇 <b>Choose a settings page</b>"),
    ]
    markup = board(
        [btn("📤 Upload & Queue", "p:st_up", "blue"), btn("🔔 Alerts & Logs", "p:st_al", "green")],
        [btn("🎨 Panel & Look", "p:st_ui", "red"), btn("📢 Main Post", "p:post", "blue")],
        [btn("🎞 Filters/Rules", "p:filters", "green"), btn("🗄 Database", "p:database", "blue")],
        [btn("✨ Sticker Center", "p:sticker", "red"), btn("🧰 Pro Tools", "p:tools", "green")],
        home_row(),
    )
    return "settings", text, markup


def p_st_up():
    min_mb = db.get_min_size_mb()
    retry = db.get_auto_retry()
    text = [
        bq(f"╭ ⏯ <b>Queue:</b> {'⏸ PAUSED' if worker.paused else '▶️ RUNNING'} • pending <code>{worker.queue.qsize()}</code>\n"
           f"├ ⏱ <b>Gap between uploads:</b> <code>{db.get_cooldown()}s</code>\n"
           f"├ 🔁 <b>Auto-retry:</b> <code>{retry}x</code> • 📊 <b>Progress bar:</b> {onoff(db.get_progress_bar())}\n"
           f"╰ 📏 <b>Min file size:</b> <code>{str(min_mb) + ' MB' if min_mb else 'off'}</code> • 🛡 <b>Dup blocker:</b> {onoff(db.get_dup_check())}"),
    ]
    paused = worker.paused
    markup = board(
        [btn("▶️ Resume Queue" if paused else "⏸ Pause Queue", "t:pause", "green" if paused else "red"), btn("📋 Queue List", "p:queue", "blue")],
        [btn("➖5s", "s:cool:-5", "red", 3), btn(f"⏱ Gap {db.get_cooldown()}s", "x:noop", "none", 3), btn("➕5s", "s:cool:5", "green", 3)],
        [btn(f"🔁 Retry: {retry}x", "c:retry", "blue"), toggle_btn("📊 Progress", db.get_progress_bar(), "t:progress")],
        [btn("➖10", "s:min:-10", "red", 3), btn(f"📏 {str(min_mb) + ' MB' if min_mb else 'Off'}", "x:noop", "none", 3), btn("➕10", "s:min:10", "green", 3)],
        [btn("🚫 Ignore Words", "i:ignore", "blue"), btn("🧾 File Name", "i:filename", "blue")],
        [toggle_btn("🛡 Dup Blocker", db.get_dup_check(), "t:dup"), btn(f"📝 Caption: {db.get_caption_mode()}", "c:capmode", "green")],
        [btn(f"🎬 Rename Output: {db.get_rename_output().title()}", "c:outmode", "blue", 1)],
        home_row("p:settings", "🔙 Settings"),
    )
    return "settings", text, markup


def p_st_al():
    q = db.get_quiet_hours()
    chan = db.get_log_channel()
    text = [
        bq(f"╭ 🔔 <b>Alerts:</b> <code>{esc(db.get_notify_level())}</code> (all / important / errors)\n"
           f"├ 📡 <b>Log mode:</b> <code>{esc(db.get_log_mode())}</code> → <code>{chan if chan else 'owner DM'}</code>\n"
           f"├ 📊 <b>Daily report:</b> {onoff(db.get_daily_report())} at <code>{db.get_report_hour():02d}:00</code> ({_tz_label()})\n"
           f"├ 💾 <b>Auto-backup:</b> {onoff(db.get_auto_backup())} (sent with the report)\n"
           f"╰ 🌙 <b>Quiet hours:</b> {onoff(q['enabled'])} <code>{q['start']:02d}:00 - {q['end']:02d}:00</code> (no new uploads)"),
    ]
    markup = board(
        [btn(f"🔔 Alerts: {db.get_notify_level()}", "c:notify", "blue"), btn(f"📡 Log: {db.get_log_mode()}", "c:logmode", "green")],
        [btn("📋 Log Channel", "i:logch", "blue"), toggle_btn("📊 Report", db.get_daily_report(), "t:report")],
        [btn("➖", "s:rh:-1", "red", 3), btn(f"🕙 {db.get_report_hour():02d}:00", "x:noop", "none", 3), btn("➕", "s:rh:1", "green", 3)],
        [toggle_btn("💾 Auto-Backup", db.get_auto_backup(), "t:abk"), toggle_btn("🌙 Quiet", q["enabled"], "t:quiet")],
        [btn("➖", "s:qs:-1", "red", 3), btn(f"From {q['start']:02d}:00", "x:noop", "none", 3), btn("➕", "s:qs:1", "green", 3)],
        [btn("➖", "s:qe:-1", "red", 3), btn(f"To {q['end']:02d}:00", "x:noop", "none", 3), btn("➕", "s:qe:1", "green", 3)],
        home_row("p:settings", "🔙 Settings"),
    )
    return "settings", text, markup


def p_st_ui():
    pp = db.get_panel_pic()
    colors = db.get_post_btn_colors()
    text = [
        bq(f"╭ 🖼 <b>Panel pictures:</b> <code>{esc(pp['mode'])}</code> (auto = built-in banners • custom = your photo • off = text only)\n"
           f"├ 📷 <b>Your photo:</b> <code>{'saved ✅' if pp.get('file_id') else 'none'}</code>\n"
           f"├ ✨ <b>New design:</b> <code>{'ON' if db.get_fancy_ui() else 'OFF'}</code> (boxes + small caps everywhere)\n"
           f"├ 🌍 <b>Time zone:</b> <code>{_tz_label()}</code> (reports, quiet hours)\n"
           f"╰ 🖌 <b>Colour engine:</b> <code>{esc(style_mode_label())}</code>"),
        bq("🔘 <b>Main post buttons</b> - tap to change colour:"),
    ]
    markup = board(
        [btn(f"🖼 Pictures: {pp['mode']}", "c:picmode", "blue"), btn("📷 My Panel Photo", "i:panelpic", "green")],
        [toggle_btn("✨ New Design", db.get_fancy_ui(), "t:fancy", 1)],
        [btn("1️⃣ Watch", "c:btn:0", colors[0], 3), btn("2️⃣ News", "c:btn:1", colors[1], 3), btn("3️⃣ Backup", "c:btn:2", colors[2], 3)],
        [btn("➖", "s:tz:-0.5", "red", 3), btn(f"🌍 {_tz_label()}", "x:noop", "none", 3), btn("➕", "s:tz:0.5", "green", 3)],
        [btn("👁 Preview Post", "x:preview", "red"), btn("📢 Main Post", "p:post", "blue")],
        home_row("p:settings", "🔙 Settings"),
    )
    return "settings", text, markup


# ---------------------------------------------------------------- tools / sudo
def p_tools():
    text = [
        bq(f"╭ 💾 <b>Backup:</b> sends the whole database as a .json file\n"
           f"├ 👥 <b>Sudo users:</b> <code>{len(db.get_sudo_users())}</code> • ❌ <b>Failed:</b> <code>{len(db.get_failed())}</code>\n"
           f"├ 📦 <b>Batch:</b> queue OLD episodes from a source channel\n"
           f"╰ 🩺 <b>Diagnostics:</b> versions, database and sticker health"),
        bq("To restore: send the .json file, reply to it with <code>/restore</code>."),
    ]
    markup = board(
        [btn("💾 Backup File", "x:bknow", "blue"), btn("♻️ Restore Help", "x:rshelp", "green")],
        [btn("👥 Sudo Users", "p:sudo", "red"), btn("📦 Batch Old Eps", "i:cmd:batch", "blue")],
        [btn("🧪 Test Parser", "i:cmd:test_parse", "green"), btn("👁 Preview Post", "x:preview", "red")],
        [btn("🩺 Diagnostics", "x:diag", "blue"), btn("🔄 Fresh Post", "x:resetpost", "green")],
        [btn("🧹 Clear Dups", "x:cleardups", "red"), btn(f"❌ Failed ({len(db.get_failed())})", "p:failed", "red")],
        home_row(),
    )
    return "tools", text, markup


def p_sudo():
    users = db.get_sudo_users()
    body = "\n".join(f"• <code>{u}</code>" for u in users) if users else "none yet"
    text = [bq(f"👥 <b>SUDO USERS</b> (owner: <code>{Config.OWNER_ID}</code>)\n{body}"),
            bq("Sudo users can use the panel and every command - except adding / removing sudo users.")]
    rm = [btn(f"🗑 {u}", f"x:sudorm:{u}", "red", 2) for u in users[:8]]
    markup = board([btn("➕ Add Sudo", "i:sudo_add", "green", 1)], *grid(rm, 2), home_row("p:tools", "🔙 Tools"))
    return "tools", text, markup


# ---------------------------------------------------------------- database
async def p_database():
    try:
        await asyncio.wait_for(store.refresh_usage(), timeout=6)
    except Exception:
        pass
    nodes = store.status()
    mode = Config.TG_DB_SYNC if Config.TG_DB_SYNC in ("auto", "always", "off") else "auto"
    lines = []
    for n in nodes:
        if n["ok"]:
            used = f"{n['used_kb'] / 1024:.1f} MB" if n.get("used_kb") else "ok"
            lines.append(f"✅ <code>{esc(n['label'])}</code> • {used} • v{n['ver']}")
        else:
            why = "FULL" if n["full"] else "down"
            lines.append(f"❌ <code>{esc(n['label'])}</code> • {why}: <i>{esc(short(n['err'], 34))}</i>")
    if not nodes:
        lines = ["No MongoDB yet.", "Add <code>MONGO_URI</code> in Render or tap <b>Add Mongo URI</b>."]
        if Config.mongo_uris() and not store.available:
            lines = ["⚠️ <code>pymongo</code> is not installed. Add it to requirements.txt and redeploy."]
    every = f" every {Config.TG_DB_SYNC_INTERVAL // 60} min" if mode == "auto" else ""
    state = {"loaded": "MongoDB (loaded)", "fresh": "MongoDB (new)", "down": "MongoDB DOWN → local/Telegram", "off": "Telegram only"}.get(db.mongo_state, db.mongo_state)
    text = [
        bq(f"╭ 🗄 <b>Storage:</b> <code>{esc(state)}</code>\n"
           f"├ 📥 <b>Loaded from:</b> <code>{esc(db.loaded_from)}</code>\n"
           f"├ ☁️ <b>Telegram backup:</b> <code>{esc(mode)}{every}</code>\n"
           f"╰ 🕒 <b>Last backup:</b> <code>{esc(db.tg_backup_state())}</code>"
           + ("\n⚠️ <b>Writes on hold</b> (Telegram data unreadable)" if db.mongo_hold else "")),
        bq("🍃 <b>MongoDB clusters</b>\n" + "\n".join(lines)),
        bq("Every change is copied to ALL clusters. A full / dead one is skipped automatically."),
    ]
    rm = [btn(f"🗑 Remove #{n['idx']}", f"x:mrm:{n['idx']}", "red", 3) for n in nodes if n["extra"]]
    markup = board(
        [btn("➕ Add Mongo URI", "i:mongo", "green"), btn("🔄 Reconnect", "x:mre", "blue")],
        *grid(rm, 3),
        [btn("☁️ Telegram Backup", "x:tgbk", "blue"), btn("💾 Export JSON", "x:bknow", "red")],
        [btn("🔄 Refresh", "p:database", "green"), btn("🏠 Home", "p:home", "blue")],
    )
    return "database", text, markup


# ---------------------------------------------------------------- help
HELP_PAGES = [
    ("🎬 Anime & Pictures", (
        "🔹 <b>Panel:</b> Anime Manager → pick an anime → everything is a button.\n"
        "🔹 <b>Add:</b> <code>/add_anime [source] [target] [season] [mode] [Title]</code>\n"
        "   modes: <code>rename_only</code> • <code>leech_rename</code> • <code>leech_only</code>\n"
        "🔹 <b>Post picture / thumbnail:</b> anime panel → 🖼 / 🎴 → send the photo\n"
        "🔹 <b>Remove:</b> anime panel → 🗑 (the 2nd ID also leaves the channel)")),
    ("📢 Main Post & Sticker", (
        "🔹 <b>Main channel:</b> Main Post → 📢 Set Main Channel (bot must be admin)\n"
        "🔹 <b>Button colours:</b> tap 1 / 2 / 3 in Main Post\n"
        "🔹 <b>Sticker:</b> Sticker Center → ✨ Set Sticker, then choose <b>Each Episode</b>\n"
        "🔹 <b>Why / why not?</b> Sticker Center → 📜 Decisions shows every decision\n"
        "🔹 <b>Own sticker per anime:</b> Sticker Center → 🎬 Per-Anime")),
    ("🖼 Thumb & Batch", (
        "🔹 <b>Thumbnail:</b> anime panel → 🎴 Thumbnail → send a photo\n"
        "🔹 <b>Old episodes:</b> Pro Tools → 📦 Batch → send <code>@source 100 125</code>\n"
        "🔹 <b>Queue:</b> Live Status → 📋 Queue List (remove one / clear / retry failed)")),
    ("⚡ Leech & Rename", (
        "🔹 <b>Leech group:</b> Leech & Rename → ➕ → <code>@Group /leech -n</code>\n"
        "🔹 <b>Rename bot:</b> Leech & Rename → ➕ → <code>@RenameBot DIRECT</code>\n"
        "🔹 <b>Button bots</b> (like 4gb Rename Bot): the 2nd ID taps <b>Rename</b> → sends the new name → "
        "taps <b>Document / Video</b> by itself\n"
        "🔹 <b>Document or Video?</b> Leech & Rename → 🎬 Video / 📄 Document • or <code>/rename_mode video</code>\n"
        "🔹 <b>Remove:</b> the 🗑 L1 / R1 buttons in the same panel")),
    ("🎞 Filters & Tags", (
        "🔹 <b>Quality:</b> Filters → tap 480p / 720p / 1080p (or All)\n"
        "🔹 <b>Duplicates:</b> Dup Blocker ON/OFF • Clear Dups\n"
        "🔹 <b>Ignore words / min size / tag / file name:</b> all in Filters\n"
        "🔹 <b>Episode wrong?</b> anime panel → 🔢 offset")),
    ("⚙️ Settings", (
        "🔹 <b>Upload & Queue:</b> pause, gap, auto-retry, progress bar\n"
        "🔹 <b>Alerts & Logs:</b> alert level, log channel, daily report, quiet hours\n"
        "🔹 <b>Panel & Look:</b> pictures auto / custom / off, button colours, time zone")),
    ("🗄 Database (MongoDB)", (
        "🔹 <b>Why:</b> MongoDB keeps all settings safe; Telegram is only a slow backup.\n"
        "🔹 <b>Add:</b> Render → Environment → <code>MONGO_URI</code>, <code>MONGO_URI_2</code> ...\n"
        "🔹 <b>Or:</b> Database → ➕ Add Mongo URI (send the link)\n"
        "🔹 <b>Full / down:</b> skipped automatically, repaired when back\n"
        "🔹 <b>Check:</b> /dbstatus • /diag")),
]


def p_help(n="0"):
    try:
        n = int(n)
    except (TypeError, ValueError):
        n = 0
    if n <= 0 or n > len(HELP_PAGES):
        text = [bq("📖 <b>HELP CENTER</b>\n" + "\n".join(f"{i}. {t}" for i, (t, _) in enumerate(HELP_PAGES, 1))),
                bq("👇 Tap a topic. Everything can be done with buttons - commands are optional.")]
        btns = [btn(t, f"p:help:{i}", _nc(i)) for i, (t, _) in enumerate(HELP_PAGES, 1)]
        return "help", text, board(*grid(btns, 2), [btn("🩺 Diagnostics", "x:diag", "red"), btn("🏠 Home", "p:home", "blue")])
    title, body = HELP_PAGES[n - 1]
    text = [bq(f"<b>{esc(title)}</b>"), bq(body)]
    nav = [btn("◀️", f"p:help:{n - 1}" if n > 1 else "p:help:0", "blue", 3), btn("📖 Topics", "p:help:0", "green", 3),
           btn("▶️", f"p:help:{n + 1}" if n < len(HELP_PAGES) else "p:help:0", "blue", 3)]
    return "help", text, board(nav, [btn("🏠 Home", "p:home", "blue", 1)])


PANELS = {
    "home": p_home, "status": p_status, "queue": p_queue, "failed": p_failed, "animes": p_animes, "anime": p_anime,
    "alist": p_alist, "aslist": p_aslist, "sticker": p_sticker, "ast": p_ast, "sdec": p_sdec, "post": p_post,
    "links": p_links, "alinks": p_alinks, "leech": p_leech, "filters": p_filters, "settings": p_settings,
    "st_up": p_st_up, "st_al": p_st_al, "st_ui": p_st_ui, "tools": p_tools, "sudo": p_sudo, "database": p_database,
    "help": p_help,
}


async def build_panel(name: str, *args):
    """name + args -> (banner, text blocks, keyboard). Unknown names open the Control Center."""
    func = PANELS.get(name) or p_home
    try:
        out = func(*args)
    except TypeError:
        out = func()
    if asyncio.iscoroutine(out):
        out = await out
    return out


async def build_from_cb(cb: str):
    """'p:anime:123' -> that panel."""
    parts = (cb or "p:home").split(":")
    if parts[0] != "p":
        return await build_panel("home")
    return await build_panel(parts[1] if len(parts) > 1 else "home", *parts[2:])


def banner_of(cb: str) -> str:
    """Picture used by the prompt screen of an input flow (same picture as the panel it came from)."""
    parts = (cb or "p:home").split(":")
    if parts[0] == "p" and len(parts) > 1:
        return {
            "home": "home", "status": "status", "queue": "queue", "failed": "queue", "animes": "anime", "anime": "anime",
            "alist": "post", "aslist": "sticker", "sticker": "sticker", "ast": "sticker", "sdec": "sticker", "post": "post",
            "links": "post", "alinks": "post", "leech": "leech", "filters": "filters", "settings": "settings",
            "st_up": "settings", "st_al": "settings", "st_ui": "settings", "tools": "tools", "sudo": "tools",
            "database": "database", "help": "help",
        }.get(parts[1], "home")
    return "home"


def preview_post():
    """Sample Main Channel post (caption + coloured buttons) built from the current settings."""
    g = db.get_global_buttons()
    try:
        caption = db.get_post_caption_template().format(**{k: html.escape(v) for k, v in dict(SAMPLE_POST, tag=db.get_tag()).items()})
    except Exception as e:
        caption = f"⚠️ Caption template error: {esc(e)}"
    markup = build_main_post_markup(
        g["watch_text"], "https://t.me/FlyTon_Anime",
        g["news_text"], normalize_url(g["news_url"]),
        g["backup_text"], normalize_url(g["backup_url"]),
        db.get_post_btn_colors()
    )
    return caption, markup


def queue_list_text() -> str:
    items = worker.list_pending()
    if not items:
        return bq("📭 <b>Queue is empty.</b>")
    lines = []
    for i, (_, t) in enumerate(items[:25], 1):
        p = t.get("parsed", {})
        lines.append(f"<b>{i}.</b> <code>{esc(p.get('file_name', '?'))}</code> [{esc(p.get('quality', ''))}]")
    more = f"\n…and {len(items) - 25} more" if len(items) > 25 else ""
    return bq(f"📋 <b>PENDING QUEUE ({len(items)})</b>") + "\n" + bq("\n".join(lines) + more) + "\n" + bq("Remove one: <code>/qremove 3</code>")


# =============================================================================
# PANEL BOOKKEEPING  (which panel is shown in which message)
# =============================================================================
CMD_FUNCS = {}          # name -> existing command handler (filled by commands.py) used by the input wizards
USER_APP = None
CUR = {}                # (chat_id, message_id) -> callback string of the panel shown there
CONFIRM = {}            # (user_id, token) -> expiry (double-tap confirmation for dangerous buttons)

DEFAULT_PANEL = {
    "pause": "p:status", "autopost": "p:post", "dup": "p:filters", "report": "p:st_al", "abk": "p:st_al",
    "quiet": "p:st_al", "progress": "p:st_up", "capmode": "p:filters", "notify": "p:st_al", "logmode": "p:st_al",
    "picmode": "p:st_ui", "fancy": "p:st_ui", "btn": "p:st_ui", "retry": "p:st_up", "gq": "p:filters", "win": "p:post", "rh": "p:st_al",
    "qs": "p:st_al", "qe": "p:st_al", "min": "p:filters", "cool": "p:st_up", "tz": "p:st_ui", "outmode": "p:leech",
}


def _uid(obj) -> int:
    u = getattr(obj, "from_user", None)
    return int(u.id) if u else 0


def _cur(query, default: str = "p:home") -> str:
    m = query.message
    return CUR.get((m.chat.id, m.id), default)


def _remember(msg, cb: str):
    if msg is None:
        return
    CUR[(msg.chat.id, msg.id)] = cb
    if len(CUR) > 800:
        for k in list(CUR)[:200]:
            CUR.pop(k, None)


async def _render(client, target, cb: str):
    """Shows panel `cb` ('p:anime:123'): edits the tapped message or sends a new one (command)."""
    res = await ui.show(client, target, await build_from_cb(cb))
    _remember(res, cb)
    return res


async def _render_ref(client, ref, cb: str):
    res = await ui.edit(client, ref, await build_from_cb(cb))
    _remember(res, cb)
    return res


async def open_panel(client, message, cb: str = "p:home"):
    """Used by /start, /help, /settings ... (commands.py): sends a fresh picture panel."""
    return await _render(client, message, cb)


def _confirm(uid: int, token: str):
    """First tap -> returns a hint text; second tap within 8 seconds -> None (= confirmed)."""
    now = time.time()
    for k in [k for k, v in CONFIRM.items() if v < now]:
        CONFIRM.pop(k, None)
    if CONFIRM.pop((uid, token), 0) > now:
        return None
    CONFIRM[(uid, token)] = now + 8
    return "⚠️ Tap the same button again within 8 seconds to confirm"


def _sorted_q(quals) -> list:
    return sorted(dict.fromkeys(quals), key=lambda q: int("".join(c for c in q if c.isdigit()) or 0))


class _CmdMessage:
    """Looks like the real Message but says it is '/<cmd> <args>' (optionally replying to another message)."""

    def __init__(self, real, text: str, reply=None):
        self.__dict__["_real"] = real
        self.__dict__["text"] = text
        self.__dict__["reply_to_message"] = reply if reply is not None else getattr(real, "reply_to_message", None)

    def __getattr__(self, name):
        return getattr(self.__dict__["_real"], name)


async def _run_cmd(client, message, name: str, args: str, reply=None):
    fn = CMD_FUNCS.get(name)
    if fn is None:
        return False, f"❌ <code>/{esc(name)}</code> is not available (update commands.py too)."
    await fn(client, _CmdMessage(message, f"/{name} {args}".strip(), reply))
    return True, ""


async def _send_backup(client, chat_id, caption: str):
    path = f"flyton_backup_{int(time.time())}.json"
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(db.export_json())
        await client.send_document(chat_id, path, caption=caption)
    finally:
        if os.path.exists(path):
            os.remove(path)


def diag_text() -> str:
    """Health report: versions, database, Mongo clusters, sticker engine, queue (the /diag command and button)."""
    try:
        import pyrogram
        pv = getattr(pyrogram, "__version__", "?")
    except Exception:
        pv = "?"
    nodes = store.status()
    node_lines = []
    for n in nodes:
        node_lines.append(f"{'✅' if n['ok'] else '❌'} {esc(n['label'])} • {'FULL' if n['full'] else ('ok' if n['ok'] else esc(short(n['err'], 40)))} • v{n['ver']}")
    log = list(getattr(worker, "sticker_log", []))[-3:]
    log_lines = [f"{esc(e['t'])} {esc(short(e['anime'], 14))} {esc(e['ep'])} {esc(e['q'])} → {esc(e['act'].upper())}: {esc(short(e['why'], 40))}" for e in log]
    checks = [
        f"{'✅' if Config.DB_CHANNEL_ID else '⚠️'} DB_CHANNEL_ID {'set' if Config.DB_CHANNEL_ID else 'missing (thumbnails / stickers need it)'}",
        f"{'✅' if getattr(worker, 'user_app', None) else '⚠️'} 2nd ID (userbot) {'connected' if getattr(worker, 'user_app', None) else 'not connected'}",
        f"{'✅' if worker.bot_app else '⚠️'} Controller bot {'connected' if worker.bot_app else 'not connected'}",
        f"{'✅' if store.available else '⚠️'} pymongo {'installed' if store.available else 'NOT installed'}",
        f"{'✅' if ui.BANNERS else '⚠️'} panel pictures {len(ui.BANNERS)} loaded (mode {esc(ui.pic_mode())})",
    ]
    return (
        bq("🩺 <b>DIAGNOSTICS</b>")
        + "\n" + bq(f"🐍 Python <code>{platform.python_version()}</code> • pyrogram <code>{esc(pv)}</code>\n🖌 {esc(style_mode_label())}")
        + "\n" + bq("\n".join(checks))
        + "\n" + bq(f"🗄 <b>Database:</b> state <code>{esc(db.mongo_state)}</code> • loaded from <code>{esc(db.loaded_from)}</code>"
                    f" • hold <code>{db.mongo_hold}</code> • cloud-blocked <code>{getattr(db, 'cloud_sync_blocked', False)}</code>\n"
                    f"☁️ Telegram backup: {esc(db.tg_backup_state())}\n"
                    + ("\n".join(node_lines) if node_lines else "no MongoDB clusters"))
        + "\n" + bq(f"✨ <b>Sticker:</b> <code>{esc(sticker_line())}</code>\n" + ("\n".join(log_lines) if log_lines else "no decisions yet"))
        + "\n" + bq(f"📥 <b>Queue:</b> <code>{worker.queue.qsize()}</code> • ✅ <code>{worker.total_completed}</code> • ❌ <code>{worker.total_failed}</code>"
                    f" • 🎬 anime <code>{len(db.get_all_animes())}</code> • ⏱ <code>{_fmt_dur(time.time() - getattr(worker, 'started_at', time.time()))}</code>")
    )


# =============================================================================
# INPUT PROMPTS  ("send me the value")
# =============================================================================
PHOTO_KINDS = ("pic", "thumb", "panelpic")

PROMPTS = {
    "names": "🏷 Send the 3 button names, separated by <code>|</code>:\n<code>📤 WATCH & DOWNLOAD 📤 | • ANIME NEWS • | • ALL BACKUP •</code>",
    "ignore": "🚫 Send the words to skip, separated by space.\nExample: <code>sample trailer promo</code>\nSend <code>off</code> to clear.",
    "filename": ("🧾 Send your file name format.\nVariables: <code>{badge}</code> <code>{season}</code> <code>{episode}</code> "
                 "<code>{title}</code> <code>{quality}</code> <code>{tag}</code> <code>{ext}</code>\n"
                 "Example: <code>{title} - {season}E{episode} [{quality}] {tag}</code>\nSend <code>-</code> for the default."),
    "logch": "📋 Send the log channel <b>ID</b> (-100…) or @username. The bot must be Admin there.\nSend <code>off</code> to remove it.",
    "tag": "🏷 Send your branding tag, e.g. <code>@FlyTon_Anime</code>.",
    "gvcap": ("💬 Send the <b>video caption</b> for every upload.\nVariables: <code>{filename}</code> <code>{title}</code> <code>{season}</code> "
              "<code>{episode}</code> <code>{quality}</code> <code>{tag}</code> <code>{ext}</code>\nSend <code>-</code> to reset."),
    "gpcap": ("📝 Send the <b>Main Channel post caption</b> (HTML allowed).\nVariables: <code>{title} {season} {episode} {part} {audio} "
              "{quality} {genres} {tag} {status} {next_ep}</code>\nSend <code>-</code> to reset to the default."),
    "vcap": ("💬 Send the video caption for THIS anime. Variables: <code>{filename}</code> <code>{title}</code> <code>{season}</code> "
             "<code>{episode}</code> <code>{quality}</code> <code>{tag}</code> <code>{ext}</code>\nSend <code>-</code> to use the global caption."),
    "pcap": ("📝 Send the Main-Channel post caption (HTML) for THIS anime. Variables: <code>{title} {season} {episode} {part} {audio} "
             "{quality} {genres} {tag} {status} {next_ep}</code>\nSend <code>-</code> to use the global caption."),
    "status": "📌 Send <code>Status | Next episode info</code>, e.g. <code>Ongoing | Every Friday 8 PM</code>\nSend <code>-</code> to clear.",
    "offset": "🔢 Send the episode offset (whole number).\nSource Ep 25 should be Ep 1 → send <code>-24</code>. Send <code>0</code> to turn it off.",
    "title": "✏️ Send the new title of this anime.",
    "season": "🔢 Send the default season, e.g. <code>S01</code> or <code>S2</code>.",
    "info": "🎭 Send <code>Audio | Genres | Part</code> (Part optional).\nExample: <code>Hindi [Dual Audio] | Action, Fantasy | Part 2</code>",
    "sticker": "✨ Now <b>send me the sticker</b> (any sticker).\nSend <code>-</code> to remove the current sticker.",
    "mongo": ("🍃 Send your <b>MongoDB link</b>:\n<code>mongodb+srv://user:password@cluster0.xxxx.mongodb.net/</code>\n"
              "I delete your message right after reading it. Free Atlas cluster: mongodb.com → Connect → Drivers."),
    "sudo_add": "👥 Send the numeric Telegram <b>user ID</b> of the new sudo user.",
    "sudo_del": "👥 Send the user ID to remove from sudo.",
    "panelpic": "📷 Send ONE <b>photo</b>: it becomes the picture of every panel.\nSend <code>-</code> to go back to the built-in banners.",
    "pic": "🖼 Send the <b>Main Channel post picture</b> for this anime (a photo).",
    "thumb": "🎴 Send the <b>thumbnail / poster</b> for this anime (a photo).",
}
CMD_PROMPTS = {
    "add_anime": ("🎬 Send: <code>[source] [target] [season] [mode] [Title]</code>\n"
                  "Example: <code>@SourceChan -100987654321 S01 rename_only Solo Leveling</code>\n"
                  "modes: <code>rename_only</code> • <code>leech_rename</code> • <code>leech_only</code>"),
    "add_leech": "⚡ Send: <code>[group link/id] [command] [flag]</code>\nExample: <code>@PublicLeechGroup /leech -n</code>",
    "add_rename": "🤖 Send: <code>[@BotUsername] [DIRECT or command]</code>\nExample: <code>@RenameBot DIRECT</code>",
    "set_main_channel": "📢 Send the Main Channel <b>@username</b> or ID (the bot must be Admin there).\nExample: <code>@FlyTon_Anime</code>",
    "batch": "📦 Send: <code>[source channel] [start msg id] [end msg id]</code>\nExample: <code>@SourceChan 100 125</code>",
    "test_parse": "🧪 Send a sample file name, e.g. <code>Solo Leveling Ep 05 720p.mkv</code>",
}
LINK_PROMPTS = {
    "news": "📰 Send the <b>News</b> link (https://t.me/… or @username).",
    "backup": "🛡 Send the <b>Backup</b> link (https://t.me/… or @username).",
    "watch": "📤 Send the <b>Watch</b> link, or <code>-</code> for AUTO (the uploaded episode).",
}


def _prompt_for(p: dict) -> str:
    kind = p["kind"]
    if kind == "cmd":
        return CMD_PROMPTS.get(p.get("cmd"), "Send the value.")
    if kind == "link":
        if p["field"] == "all":
            if p["key"] == "g":
                return "⚡ Send <b>NEWS</b> and <b>BACKUP</b> links together (space or new line):\n<code>https://t.me/News https://t.me/Backup</code>\nUse <code>-</code> to skip one."
            return ("⚡ Send <b>WATCH NEWS BACKUP</b> links together (space or new line):\n"
                    "<code>AUTO https://t.me/News https://t.me/Backup</code>\nUse <code>-</code> to skip one.")
        return LINK_PROMPTS.get(p["field"], "Send the link.")
    text = PROMPTS.get(kind, "Send the value.")
    key = p.get("key")
    if key not in (None, "g") and kind in ("vcap", "pcap", "status", "offset", "title", "season", "info", "sticker", "pic", "thumb"):
        info = db.get_anime(int(key))
        if info:
            text = f"🎬 <b>{esc(short(info['title'], 30))}</b>\n" + text
    return text


def _cancel_markup():
    return board([btn("❌ Cancel", "x:cancel", "red", 1)])


async def _begin(client, query, kind: str, key=None, field=None, cmd=None):
    """Turns the tapped panel into a prompt and starts waiting for the value."""
    uid = _uid(query)
    back = _cur(query)
    p = {"kind": kind, "key": key, "field": field, "cmd": cmd, "back": back, "ts": time.time(), "msg": None}
    panel = (banner_of(back), [bq(_prompt_for(p) + "\n\n⌛ <i>I'm waiting for your message (5 min).</i>")], _cancel_markup())
    res = await ui.show(client, query, panel)
    if res is not None:
        p["msg"] = (res.chat.id, res.id, getattr(res, "photo", None) is not None)
        _remember(res, "x:prompt")
    PENDING[uid] = p


async def _finish_input(client, p: dict, chat_id: int):
    """After a value was saved: the prompt turns back into the (updated) panel it came from."""
    cb = _legacy(p.get("back") or "") or "p:home"      # old PENDING entries carry old callback names (am_open:KEY)
    if not cb.startswith("p:"):
        cb = "p:home"
    ref = p.get("msg")
    try:
        if ref:
            await _render_ref(client, ui.msg_ref(ref[0], ref[1], ref[2]), cb)
        else:
            res = await ui.send(client, chat_id, await build_from_cb(cb))
            _remember(res, cb)
    except ui.PanelBusy as e:       # the value is already saved; the panel simply refreshes on your next tap
        print(f"[Panel Info] panel not refreshed after input (Telegram busy): {e}")


# =============================================================================
# CALLBACK ROUTER
# =============================================================================
_NEW_HEADS = ("p:", "t:", "c:", "s:", "v:", "i:", "a:", "x:")
_LEGACY_PREFIXES = ("lk_", "am_", "fl_", "pc_", "ui_", "btn_", "help_", "tg_", "cyc_", "win_", "int_")
_LEGACY_MAP = {
    "ui_home": "p:home", "btn_home": "p:home", "ui_status": "p:status", "btn_status": "p:status",
    "ui_animes": "p:animes", "btn_animes": "p:animes", "ui_mainpost": "p:post", "ui_leech": "p:leech",
    "btn_leech": "p:leech", "ui_rename": "p:leech", "btn_rename": "p:leech", "ui_settings": "p:settings",
    "ui_preview": "x:preview", "ui_clear_q": "x:clrq", "ui_help_main": "p:help:0", "help_anime": "p:help:1",
    "help_mainpost": "p:help:2", "help_thumb": "p:help:3", "help_leech": "p:help:4", "help_filter": "p:help:5",
    "help_settings": "p:help:6", "pc_home": "p:settings", "pc_cancel": "x:cancel", "pc_noop": "x:noop", "noop": "x:noop",
    "pc_pause": "t:pause", "pc_quiet": "t:quiet", "pc_report": "t:report", "pc_abk": "t:abk", "pc_logmode": "c:logmode",
    "pc_qlist": "p:queue", "pc_bknow": "x:bknow", "lk_home": "p:links", "lk_a": "p:alist", "lk_prev": "x:preview",
    "lk_names": "i:names", "am_list": "p:animes", "fl_home": "p:failed", "fl_retry": "x:retry", "fl_clear": "x:clrfail",
    "tg_autopost": "t:autopost", "tg_dup": "t:dup", "cyc_capmode": "c:capmode", "win_dec": "s:win:-1", "win_inc": "s:win:1",
    "int_dec": "p:sticker", "int_inc": "p:sticker",
}


def _legacy(data: str):
    """Old callback names (from messages sent by an older version) -> new ones. None = not ours."""
    if data.startswith(_NEW_HEADS):
        return data
    if data in _LEGACY_MAP:
        return _LEGACY_MAP[data]
    if data.startswith("am_open:"):
        return "p:anime:" + data.split(":", 1)[1]
    if data.startswith("cyc_btn_"):
        return "c:btn:" + data[-1]
    for old, new in (("pc_rh:", "s:rh:"), ("pc_qs:", "s:qs:"), ("pc_qe:", "s:qe:"), ("pc_min:", "s:min:")):
        if data.startswith(old):
            return new + data[len(old):]
    if data.startswith(_LEGACY_PREFIXES):
        return "p:home"        # an old button of a panel that no longer exists -> open the new Control Center
    return None


async def _toggle(client, query, name: str):
    toast = ""
    if name == "pause":
        worker.paused = not worker.paused
        toast = "⏸ Queue paused" if worker.paused else "▶️ Queue resumed"
    elif name == "autopost":
        await db.set_auto_post(not db.get_auto_post())
        toast = f"🚀 Auto-post {'ON' if db.get_auto_post() else 'OFF'}"
    elif name == "dup":
        await db.set_dup_check(not db.get_dup_check())
        toast = f"🛡 Duplicate blocker {'ON' if db.get_dup_check() else 'OFF'}"
    elif name == "report":
        await db.set_daily_report(not db.get_daily_report())
        toast = f"📊 Daily report {'ON' if db.get_daily_report() else 'OFF'}"
    elif name == "abk":
        await db.set_auto_backup(not db.get_auto_backup())
        toast = f"💾 Auto-backup {'ON' if db.get_auto_backup() else 'OFF'}"
    elif name == "quiet":
        await db.set_quiet_hours(enabled=not db.get_quiet_hours()["enabled"])
        toast = f"🌙 Quiet hours {'ON' if db.get_quiet_hours()['enabled'] else 'OFF'}"
    elif name == "progress":
        await db.set_progress_bar(not db.get_progress_bar())
        toast = f"📊 Progress bar {'ON' if db.get_progress_bar() else 'OFF'}"
    elif name == "fancy":
        await db.set_fancy_ui(not db.get_fancy_ui())
        toast = f"✨ New design {'ON' if db.get_fancy_ui() else 'OFF'}"
    else:
        return None
    await _render(client, query, _cur(query, DEFAULT_PANEL.get(name, "p:home")))
    return toast


def _cycle(options, current):
    options = list(options)
    return options[(options.index(current) + 1) % len(options)] if current in options else options[0]


async def _choose(client, query, parts):
    name = parts[0]
    toast = ""
    if name == "capmode":
        new = _cycle(("clean", "empty", "custom"), db.get_caption_mode())
        await db.set_caption_mode(new)
        toast = f"📝 Caption mode: {new}"
    elif name == "outmode":
        # c:outmode:video / c:outmode:document -> set it   |   c:outmode (no value) -> flip to the other one
        # (an unknown value, e.g. from a very old message, changes nothing)
        if len(parts) > 1:
            new = parse_output_mode(parts[1]) or db.get_rename_output()
        else:
            new = _cycle(OUTPUT_MODES, db.get_rename_output())
        await db.set_rename_output(new)
        toast = f"🎬 Rename output: {new}"
    elif name == "notify":
        new = _cycle(("all", "important", "errors"), db.get_notify_level())
        await db.set_notify_level(new)
        toast = f"🔔 Alerts: {new}"
    elif name == "logmode":
        new = _cycle(("owner", "channel", "both"), db.get_log_mode())
        await db.set_log_mode(new)
        toast = f"📡 Log mode: {new}"
    elif name == "picmode":
        order = ["auto", "custom", "off"] if db.get_panel_pic().get("file_id") else ["auto", "off"]
        new = _cycle(order, db.get_panel_pic()["mode"])
        await db.set_panel_pic(mode=new)
        toast = f"🖼 Pictures: {new}"
    elif name == "retry":
        new = (db.get_auto_retry() + 1) % 4
        await db.set_auto_retry(new)
        toast = f"🔁 Auto-retry: {new}x"
    elif name == "btn":
        idx = int(parts[1])
        colors = db.get_post_btn_colors()
        colors[idx] = next_color(colors[idx])
        await db.set_post_btn_colors(colors)
        toast = f"🎨 Button {idx + 1}: {colors[idx]}"
    elif name == "gq":
        q = parts[1]
        quals = db.get_qualities()
        all_q = (not quals) or "ALL" in [x.upper() for x in quals]
        if q == "ALL":
            new = ["ALL"]
        else:
            cur = [] if all_q else list(quals)
            if q.lower() in [x.lower() for x in cur]:
                cur = [x for x in cur if x.lower() != q.lower()]
            else:
                cur.append(q)
            new = _sorted_q(cur) or ["ALL"]
        await db.set_qualities(new)
        toast = "🎞 Quality: " + ", ".join(new)
    else:
        return None
    await _render(client, query, _cur(query, DEFAULT_PANEL.get(name, "p:home")))
    return toast


async def _step(client, query, name: str, raw: str):
    delta = float(raw)
    toast = ""
    if name == "win":
        hours = max(1, min(48, round(db.get_post_edit_window_seconds() / 3600.0 + delta)))
        await db.set_post_edit_window_hours(hours)
        toast = f"⏱ Edit window: {hours}h"
    elif name == "rh":
        await db.set_report_hour((db.get_report_hour() + int(delta)) % 24)
        toast = f"🕙 Report at {db.get_report_hour():02d}:00"
    elif name == "qs":
        await db.set_quiet_hours(start=(db.get_quiet_hours()["start"] + int(delta)) % 24)
        toast = f"🌙 Quiet from {db.get_quiet_hours()['start']:02d}:00"
    elif name == "qe":
        await db.set_quiet_hours(end=(db.get_quiet_hours()["end"] + int(delta)) % 24)
        toast = f"🌙 Quiet until {db.get_quiet_hours()['end']:02d}:00"
    elif name == "min":
        mb = max(0, min(5000, db.get_min_size_mb() + int(delta)))
        await db.set_min_size_mb(mb)
        toast = f"📏 Min size: {mb} MB" if mb else "📏 Min size: off"
    elif name == "cool":
        sec = max(0, min(300, db.get_cooldown() + int(delta)))
        await db.set_cooldown(sec)
        toast = f"⏱ Gap between uploads: {sec}s"
    elif name == "tz":
        await db.set_tz_offset(db.get_tz_offset() + delta)
        toast = f"🌍 Time zone: {_tz_label()}"
    else:
        return None
    await _render(client, query, _cur(query, DEFAULT_PANEL.get(name, "p:home")))
    return toast


async def _sticker_op(client, query, parts):
    op = parts[0]
    uid = _uid(query)
    toast = ""

    def split_key(args):
        return (args[0], args[1] if len(args) > 1 else None) if args else ("", None)

    if op == "mode":
        mode, key = split_key(parts[1:])
        if key is None:
            if mode == "count":
                cur = db.get_sticker()["interval"] or _auto_n()
                await db.set_sticker_interval(cur)          # also switches the mode to "count"
            else:
                await db.set_sticker_mode(mode)
        else:
            if mode == "global":
                await db.set_sticker_mode("", key)
            elif mode == "count":
                n = db.get_sticker(int(key))["interval"] or _auto_n(int(key))
                await db.set_anime_sticker_interval(int(key), n)
            else:
                await db.set_sticker_mode(mode, key)
        toast = f"✨ Sticker rule: {mode}"
    elif op == "n":
        raw, key = split_key(parts[1:])
        delta = int(raw)
        sid = int(key) if key else None
        cur = db.get_sticker(sid)["interval"] or _auto_n(sid)
        new = max(1, min(50, cur + delta))
        if key:
            await db.set_anime_sticker_interval(int(key), new)
        else:
            await db.set_sticker_interval(new)
        toast = f"🔢 Sticker after every {new} video(s)"
    elif op == "q":
        q, key = split_key(parts[1:])
        await db.set_sticker_quality(q, key)
        toast = f"🎯 Sticker after {q}"
    elif op == "exp":
        q, key = split_key(parts[1:])
        if key:
            own = list((db.get_anime(int(key)) or {}).get("sticker_expected") or [])
        else:
            own = list(db.data["settings"].get("sticker_expected") or [])
        if q == "ALL":
            own = []
        elif q.lower() in [x.lower() for x in own]:
            own = [x for x in own if x.lower() != q.lower()]
        else:
            own.append(q)
        await db.set_sticker_expected(_sorted_q(own), key)
        toast = "🎯 Complete set: " + (", ".join(_sorted_q(own)) or "auto")
    elif op == "gr":
        await db.set_sticker_grace(db.get_sticker()["grace"] + int(parts[1]))
        toast = f"⏱ Wait: {db.get_sticker()['grace']}s"
    elif op == "test":
        key = parts[1] if len(parts) > 1 else None
        res = await worker.send_sticker_test(query.message.chat.id, int(key) if key else None)
        return res
    elif op == "del":
        key = parts[1] if len(parts) > 1 else None
        if _confirm(uid, f"sdel:{key}") is None:
            if key:
                await db.del_anime_sticker(int(key))
            else:
                await db.del_sticker()
            toast = "🗑 Sticker removed"
        else:
            return "⚠️ Tap Remove again within 8 seconds to confirm"
    else:
        return None
    key_in_cb = parts[-1] if op in ("mode", "n", "q", "exp") and len(parts) > 2 else (parts[1] if op == "del" and len(parts) > 1 else None)
    default = f"p:ast:{key_in_cb}" if key_in_cb else "p:sticker"
    await _render(client, query, _cur(query, default))
    return toast


async def _input(client, query, parts):
    kind = parts[0]
    uid = _uid(query)
    if kind in ("sudo_add", "sudo_del") and uid != Config.OWNER_ID:
        return "🔒 Only the owner can manage sudo users."
    if kind == "cmd":
        name = parts[1] if len(parts) > 1 else ""
        if name not in CMD_FUNCS:
            return "!This button needs the new commands.py as well (upload it and redeploy)."
        await _begin(client, query, "cmd", cmd=name)
        return ""
    key = field = None
    if kind == "link":
        key, field = parts[1], parts[2]
    elif len(parts) > 1:
        key = parts[1]
    if kind not in PROMPTS and kind != "link":
        return None
    if key not in (None, "g") and kind in ("vcap", "pcap", "status", "offset", "title", "season", "info", "sticker", "pic", "thumb", "link"):
        if not _anime_or_none(key):
            await _render(client, query, "p:animes")
            return "❌ Anime not found"
    await _begin(client, query, kind, key=key, field=field)
    return ""


async def _anime_op(client, query, parts):
    key, op = parts[0], parts[1]
    arg = parts[2] if len(parts) > 2 else ""
    uid = _uid(query)
    info = _anime_or_none(key)
    if not info:
        await _render(client, query, "p:animes")
        return "❌ Anime not found"
    toast = ""
    back = f"p:anime:{key}"
    if op == "q":
        quals = list(info.get("qualities") or [])
        if arg == "ALL":
            quals = []
        elif arg.lower() in [x.lower() for x in quals]:
            quals = [x for x in quals if x.lower() != arg.lower()]
        else:
            quals.append(arg)
        quals = _sorted_q(quals)
        await db.set_anime_field(int(key), "qualities", quals)
        toast = "🎞 " + (", ".join(quals) if quals else "uses the global quality filter")
    elif op == "off":
        new = max(-999, min(999, int(info.get("offset") or 0) + int(arg)))
        await db.set_anime_field(int(key), "offset", new)
        toast = f"🔢 Offset {new:+d}"
    elif op == "mode":
        new = _cycle(ANIME_MODES, info.get("mode"))
        info["mode"] = new
        await db.save_db()
        toast = f"⚙️ Mode: {new}"
    elif op == "lreset":
        await db.set_anime_buttons(int(key), watch_url="AUTO", news_url="", backup_url="")
        toast = "♻️ Links reset (AUTO + Global)"
        back = f"p:alinks:{key}"
    elif op == "del":
        hint = _confirm(uid, f"del:{key}")
        if hint:
            return hint
        ok, why = await _run_cmd(client, query.message, "del_anime", key)
        if not ok:
            await db.del_anime(int(key))
            worker.drop_anime_pending(int(key))
            try:
                await USER_APP.leave_chat(int(key))
            except Exception:
                pass
        toast = "🗑 Anime removed"
        back = "p:animes"
    else:
        return None
    await _render(client, query, back)
    return toast


async def _action(client, query, parts):
    name = parts[0]
    arg = parts[1] if len(parts) > 1 else ""
    uid = _uid(query)
    chat_id = query.message.chat.id

    async def again(default="p:home"):
        await _render(client, query, _cur(query, default))

    if name == "noop":
        return ""
    if name == "cancel":
        p = PENDING.pop(uid, None)
        await _render(client, query, (p or {}).get("back") or "p:home")
        return "Cancelled"
    if name == "prompt":
        return ""
    if name == "retry":
        queued, skipped = await worker.retry_failed()
        await again("p:failed")
        return f"🔁 Queued {queued} • skipped {skipped}"
    if name == "clrfail":
        hint = _confirm(uid, "clrfail")
        if hint:
            return hint
        n = await db.clear_failed()
        await again("p:failed")
        return f"🗑 Cleared {n} failed item(s)"
    if name == "clrq":
        hint = _confirm(uid, "clrq")
        if hint:
            return hint
        n = worker.clear_pending_queue()
        await again("p:status")
        return f"🧹 Removed {n} waiting episode(s)"
    if name == "qrm":
        t = worker.remove_pending(int(arg))
        await again("p:queue")
        return f"🗑 Removed #{arg}" if t else "⚠️ No such item"
    if name == "bknow":
        await _send_backup(client, chat_id, "💾 Database backup. Reply to this file with /restore to bring it back.")
        return "💾 Backup file sent"
    if name == "rshelp":
        return "!To restore: send the backup .json file to this chat, then reply to that file with /restore. A safety copy of the current database is sent first."
    if name == "tgbk":
        ok = await db.backup_to_telegram_now()
        await again("p:database")
        if ok:
            return "☁️ Telegram backup done ✅"
        left = db.tg_wait_left()
        if left:
            return f"⏳ Telegram asked to wait {left}s (FloodWait). The backup continues by itself after that."
        if not Config.DB_CHANNEL_ID:
            return "⚠️ DB_CHANNEL_ID is not set"
        return "⚠️ Telegram backup failed: " + (db.tg_last_error or "DB channel / bot admin?")[:120]
    if name == "mrm":
        hint = _confirm(uid, f"mrm:{arg}")
        if hint:
            return hint
        ok = await mongo_remove(arg)
        await again("p:database")
        return "🗑 Cluster removed" if ok else "⚠️ Only clusters added from the bot can be removed here (env ones: edit Render)"
    if name == "mre":
        if not store.nodes:
            return "No MongoDB cluster configured yet"
        for n in store.nodes:
            n.retry_at = 0.0
        back = await store.heal()
        await again("p:database")
        return f"🔄 {len(store.healthy)}/{len(store.nodes)} cluster online" + (f" • {len(back)} came back" if back else "")
    if name == "dl":
        hint = _confirm(uid, f"dl:{arg}")
        if hint:
            return hint
        removed = await db.del_leech(int(arg))
        await again("p:leech")
        return "🗑 Leech group removed" if removed else "⚠️ Not found"
    if name == "dr":
        bots = db.get_rename_list()
        idx = int(arg)
        if not 0 <= idx < len(bots):
            await again("p:leech")
            return "⚠️ Not found"
        hint = _confirm(uid, f"dr:{bots[idx]['username']}")
        if hint:
            return hint
        await db.del_rename(bots[idx]["username"])
        await again("p:leech")
        return "🗑 Rename bot removed"
    if name == "cleardups":
        hint = _confirm(uid, "cleardups")
        if hint:
            return hint
        n = await db.clear_completed_eps()
        await again("p:filters")
        return f"🧹 Cleared {n} entries"
    if name == "resetpost":
        await db.clear_active_anime_main_post()
        return "🔄 Next upload of every anime creates a fresh Main Channel post"
    if name == "preview":
        caption, markup = preview_post()
        await ui.reply(query.message, fancy.raw(caption), markup)      # exact copy of the channel post
        return "👁 Preview sent below"
    if name == "diag":
        await ui.reply(query.message, diag_text())
        return "🩺 Report sent below"
    if name == "rstpcap":
        await db.reset_post_caption_template()
        await again("p:post")
        return "♻️ Post caption reset to default"
    if name == "rstfname":
        await db.set_filename_template("")
        await again("p:filters")
        return "♻️ File name format reset"
    if name == "sudorm":
        if uid != Config.OWNER_ID:
            return "🔒 Only the owner can manage sudo users."
        hint = _confirm(uid, f"sudorm:{arg}")
        if hint:
            return hint
        await db.del_sudo(int(arg))
        await again("p:sudo")
        return "🗑 Sudo removed"
    return None


async def route(client, query, data: str):
    """Returns the toast text ('' = silent) when the callback was ours, None when it was not."""
    data = _legacy(data)
    if data is None:
        return None
    parts = data.split(":")
    head = parts[0]
    if head == "p":
        PENDING.pop(_uid(query), None)        # leaving a prompt screen = cancel
        if parts[1:2] == ["sudo"] and _uid(query) != Config.OWNER_ID:
            return "🔒 Only the owner can manage sudo users."
        await _render(client, query, data)
        return ""
    if head == "t":
        return await _toggle(client, query, parts[1])
    if head == "c":
        return await _choose(client, query, parts[1:])
    if head == "s":
        return await _step(client, query, parts[1], parts[2])
    if head == "v":
        return await _sticker_op(client, query, parts[1:])
    if head == "i":
        return await _input(client, query, parts[1:])
    if head == "a":
        return await _anime_op(client, query, parts[1:])
    if head == "x":
        return await _action(client, query, parts[1:])
    return None


# =============================================================================
# TAP RUNNER  (every button tap: answered at once, one tap at a time per panel, time-limited)
# =============================================================================
TAP_ACK_AFTER = 2.5     # seconds: a slower action gets a "working" toast so the button never looks dead
TAP_MAX_TIME = 90.0     # one tap may never run longer than this (a stuck action must not hold a worker for ever)
TAP_WAIT = 12.0         # a second tap on the same panel waits at most this long for the first one to finish
TAP_ANSWER_TIMEOUT = 8.0   # query.answer() itself may never hang a handler


class _TapBusy(Exception):
    """The previous tap on this panel is still running and did not finish in time."""


class _TapGate:
    """One tap at a time per panel message. The next tap WAITS a little (it is not lost); idle locks are dropped."""

    def __init__(self):
        self._slots = {}        # panel key -> [asyncio.Lock, number of taps using it]

    @contextlib.asynccontextmanager
    async def hold(self, key, wait: float):
        slot = self._slots.get(key)
        if slot is None:
            slot = self._slots[key] = [asyncio.Lock(), 0]
        slot[1] += 1
        try:
            try:
                await asyncio.wait_for(slot[0].acquire(), wait)
            except asyncio.TimeoutError:
                raise _TapBusy() from None
            try:
                yield
            finally:
                slot[0].release()
        finally:
            slot[1] -= 1
            if slot[1] <= 0 and self._slots.get(key) is slot:
                del self._slots[key]


_TAPS = _TapGate()
_TAP_JOBS = set()       # strong references: asyncio only keeps weak ones, a detached tap must not vanish half-way


def _keep(coro):
    job = asyncio.ensure_future(coro)
    _TAP_JOBS.add(job)
    job.add_done_callback(_TAP_JOBS.discard)
    return job


def _tap_key(query):
    m = getattr(query, "message", None)
    if m is not None:
        return (m.chat.id, m.id)
    return ("inline", getattr(query, "inline_message_id", None) or getattr(query, "id", None))


def _busy_toast(seconds: int = 0) -> str:
    wait = f"asks to wait {seconds}s" if seconds else "is slow right now"
    return f"⏳ Telegram {wait}. Your change is saved - tap again in a moment to refresh the panel."


async def _run_tap(client, query, data: str):
    """Runs one tap and returns its toast ('' = silent, None = not ours). It never raises: an error becomes a toast."""
    try:
        async with _TAPS.hold(_tap_key(query), TAP_WAIT):
            return await asyncio.wait_for(route(client, query, data), TAP_MAX_TIME)
    except _TapBusy:
        return "⏳ The previous action on this panel is still running. Wait a moment and tap again."
    except ui.PanelBusy as e:
        return _busy_toast(e.seconds)
    except FloodWait as e:
        return _busy_toast(int(getattr(e, "value", 0) or 0))
    except (asyncio.TimeoutError, TimeoutError):
        return "⚠️ That action took too long and was stopped. Check the panel and try again."
    except Exception as e:
        if "MESSAGE_NOT_MODIFIED" in str(e).upper().replace(" ", "_"):
            return ""
        print(f"[Pro Callback Error] {data}: {e}\n{traceback.format_exc()}")
        return f"⚠️ {type(e).__name__}: {str(e)[:120]}"


async def _answer(query, text: str = "", alert: bool = False):
    """query.answer() that can neither raise nor hang (a late or double answer is simply ignored)."""
    try:
        await asyncio.wait_for(query.answer(text[:190], show_alert=alert), TAP_ANSWER_TIMEOUT)
    except Exception:
        pass


async def _late_notice(client, query, text: str):
    try:
        await ui.reply(query.message, bq(esc(text[:600])))
    except Exception:
        pass


def _tap_finished(client, query, job):
    """A tap that was answered with "Working..." has finished: an error / alert text must still reach the owner."""
    try:
        toast = job.result()
    except BaseException:
        return                                  # cancelled (shutdown)
    if toast and toast.startswith(("!", "⚠️", "⏳")):
        _keep(_late_notice(client, query, toast.lstrip("!")))


# =============================================================================
# HANDLERS
# =============================================================================
def register_pro_handlers(bot_app, user_app, owner_filter, cmd_funcs=None):
    global USER_APP
    USER_APP = user_app
    CMD_FUNCS.clear()
    CMD_FUNCS.update(cmd_funcs or {})

    def _is_owner(obj) -> bool:
        return _uid(obj) == Config.OWNER_ID

    # ------------------------------------------------------------------ buttons
    @bot_app.on_callback_query(owner_filter, group=-3)
    async def pro_callback(client, query):
        data = query.data or ""
        if _legacy(data) is None:
            return                              # not one of ours: other handlers may use it
        job = _keep(_run_tap(client, query, data))
        try:
            toast = await asyncio.wait_for(asyncio.shield(job), TAP_ACK_AFTER)
        except asyncio.TimeoutError:
            # Still busy after a few seconds: stop the spinner NOW. The tap keeps running on its own
            # (this handler is free again); only an error / alert text is sent afterwards.
            job.add_done_callback(lambda t: _tap_finished(client, query, t))
            await _answer(query, "⏳ Working...")
        else:
            if toast is None:
                return                          # route() did not know it: the old (group 0) router may use it
            await _answer(query, toast.lstrip("!"), alert=toast.startswith("!"))
        query.stop_propagation()                # the old (group 0) router must not touch it again

    # ------------------------------------------------------------------ "send me the value" capture
    @bot_app.on_message(filters.private & filters.text & owner_filter & ~filters.regex(r"^/"), group=1)
    async def pending_input_handler(client, message):
        uid = _uid(message)
        p = PENDING.get(uid)
        if not p:
            return
        if time.time() - p["ts"] > PENDING_TTL:
            PENDING.pop(uid, None)
            return await ui.reply(message, bq("⌛ <b>Timed out.</b> Open the panel again."))
        kind = p["kind"]
        raw = message.text or ""
        if kind in PHOTO_KINDS and kind != "panelpic" or (kind == "panelpic" and raw.strip() != "-"):
            p["ts"] = time.time()
            return await ui.reply(message, bq("📷 I need a <b>photo</b> here. Send a photo, or tap Cancel."), _cancel_markup())
        if kind == "cmd":
            ok, reply = await _run_cmd(client, message, p["cmd"], raw)
        else:
            try:
                ok, reply = await apply_setting(p, raw)
            except Exception as e:
                ok, reply = False, f"❌ <b>Error:</b> <code>{esc(e)}</code>"
        if kind == "mongo":                      # the message contains the database password
            try:
                await message.delete()
            except Exception:
                pass
        if ok:
            PENDING.pop(uid, None)
            if reply:
                await ui.reply(message, reply)
            await _finish_input(client, p, message.chat.id)
        else:
            p["ts"] = time.time()                # keep waiting so you can just send it again
            await ui.reply(message, reply + "\n\n<i>Send it again, or tap Cancel.</i>", _cancel_markup())

    @bot_app.on_message(filters.private & filters.sticker & owner_filter, group=1)
    async def pending_sticker_handler(client, message):
        """After tapping '✨ Set Sticker' the next sticker you send is saved for that anime (or globally)."""
        uid = _uid(message)
        p = PENDING.get(uid)
        if not p or p.get("kind") != "sticker":
            return
        if time.time() - p["ts"] > PENDING_TTL:
            PENDING.pop(uid, None)
            return await ui.reply(message, bq("⌛ <b>Timed out.</b> Open the panel again."))
        key = p.get("key")
        file_id = message.sticker.file_id
        msg_id = None
        if Config.DB_CHANNEL_ID:
            try:
                copied = await client.copy_message(chat_id=Config.DB_CHANNEL_ID, from_chat_id=message.chat.id, message_id=message.id)
                msg_id = copied.id
            except Exception as e:
                print(f"[Sticker Save Info] {e}")
        if key in (None, "g"):
            await db.set_sticker(sticker_msg_id=msg_id, sticker_file_id=file_id)
            who = "all anime without their own sticker"
        else:
            ok = await db.set_anime_sticker(int(key), sticker_msg_id=msg_id, sticker_file_id=file_id)
            if not ok:
                PENDING.pop(uid, None)
                return await ui.reply(message, bq("❌ Anime not found."))
            who = db.get_anime(int(key))["title"]
        PENDING.pop(uid, None)
        await ui.reply(message, bq(f"✅ <b>Sticker saved for:</b> <code>{esc(who)}</code>\n✨ <code>{esc(sticker_line(None if key in (None, 'g') else int(key)))}</code>"))
        await _finish_input(client, p, message.chat.id)

    @bot_app.on_message(filters.private & filters.photo & owner_filter, group=1)
    async def pending_photo_handler(client, message):
        """Photo flows: anime post picture, anime thumbnail, panel picture."""
        uid = _uid(message)
        p = PENDING.get(uid)
        if not p or p.get("kind") not in PHOTO_KINDS:
            return
        if time.time() - p["ts"] > PENDING_TTL:
            PENDING.pop(uid, None)
            return await ui.reply(message, bq("⌛ <b>Timed out.</b> Open the panel again."))
        kind, key = p["kind"], p.get("key")
        reply = ""
        if kind == "panelpic":
            msg_id = None
            if Config.DB_CHANNEL_ID:
                try:
                    copied = await client.copy_message(chat_id=Config.DB_CHANNEL_ID, from_chat_id=message.chat.id, message_id=message.id)
                    msg_id = copied.id
                except Exception as e:
                    print(f"[Panel Photo Save Info] {e}")
            await db.set_panel_pic(mode="custom", file_id=message.photo.file_id, msg_id=msg_id)
            reply = "✅ <b>Panel photo saved.</b> Every panel shows it now (Settings → Panel & Look → Pictures to switch back)."
        else:
            ok, why = await _run_cmd(client, message, "set_post_pic" if kind == "pic" else "set_thumb", str(key), reply=message)
            if not ok:
                PENDING.pop(uid, None)
                return await ui.reply(message, why)
        PENDING.pop(uid, None)
        if reply:
            await ui.reply(message, reply)
        await _finish_input(client, p, message.chat.id)

    @bot_app.on_message(filters.command("cancel") & owner_filter)
    async def cancel_cmd(client, message):
        PENDING.pop(_uid(message), None)
        await ui.reply(message, bq("❌ Cancelled."))

    # ------------------------------------------------------------------ panel commands
    for names, cb in (
        (["panel", "menu"], "p:home"), (["links", "buttons"], "p:links"), (["manage"], "p:animes"),
        (["pro", "settings"], "p:settings"), (["failed"], "p:failed"), (["sticker"], "p:sticker"),
        (["dbstatus", "database"], "p:database"), (["help"], "p:help:0"), (["status"], "p:status"),
        (["anime_list"], "p:animes"),
    ):
        def _make(target):
            async def _cmd(client, message):
                await _render(client, message, target)
            return _cmd
        bot_app.on_message(filters.command(names) & owner_filter)(_make(cb))

    @bot_app.on_message(filters.command("diag") & owner_filter)
    async def diag_cmd(client, message):
        await ui.reply(message, diag_text())

    @bot_app.on_message(filters.command("sticker_test") & owner_filter)
    async def sticker_test_cmd(client, message):
        res = await worker.send_sticker_test(message.chat.id, None)
        await ui.reply(message, bq(f"🧪 {esc(res)}"))

    @bot_app.on_message(filters.command("add_mongo") & owner_filter)
    async def add_mongo_cmd(client, message):
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2:
            return await ui.reply(message, bq("🍃 <b>Usage:</b> <code>/add_mongo mongodb+srv://user:pass@cluster.mongodb.net/</code>\nBetter: Database panel → ➕ Add Mongo URI."))
        ok, reply = await mongo_add(parts[1])
        try:
            await message.delete()               # it contains the password
        except Exception:
            pass
        await ui.reply(message, reply)

    @bot_app.on_message(filters.command("retry") & owner_filter)
    async def retry_cmd(client, message):
        queued, skipped = await worker.retry_failed()
        await ui.reply(message, bq(f"🔁 <b>Retry:</b> queued <code>{queued}</code> • skipped <code>{skipped}</code>"))

    # ------------------------------------------------------------------ queue control
    @bot_app.on_message(filters.command("pause") & owner_filter)
    async def pause_cmd(client, message):
        worker.paused = True
        await ui.reply(message, bq("⏸ <b>Queue paused.</b> Running uploads finish; nothing new starts. <code>/resume</code> to continue."))

    @bot_app.on_message(filters.command("resume") & owner_filter)
    async def resume_cmd(client, message):
        worker.paused = False
        await ui.reply(message, bq("▶️ <b>Queue resumed.</b>"))

    @bot_app.on_message(filters.command("qlist") & owner_filter)
    async def qlist_cmd(client, message):
        await ui.reply(message, queue_list_text())

    @bot_app.on_message(filters.command("qremove") & owner_filter)
    async def qremove_cmd(client, message):
        parts = message.text.split()
        if len(parts) < 2 or not parts[1].isdigit():
            return await ui.reply(message, bq("🗑 <b>Usage:</b> <code>/qremove 3</code> (number from <code>/qlist</code>)"))
        t = worker.remove_pending(int(parts[1]))
        if not t:
            return await ui.reply(message, bq("⚠️ No such item in the queue."))
        await ui.reply(message, bq(f"🗑 <b>Removed:</b> <code>{esc(t['parsed'].get('file_name', ''))}</code>"))

    @bot_app.on_message(filters.command("quiet") & owner_filter)
    async def quiet_cmd(client, message):
        parts = message.text.split()[1:]
        q = db.get_quiet_hours()
        usage = (f"🌙 <b>Quiet hours:</b> <code>{onoff(q['enabled'])} {q['start']:02d}:00–{q['end']:02d}:00 ({_tz_label()})</code>\n"
                 "<b>Usage:</b> <code>/quiet 2 6</code> (no uploads 02:00–06:00) • <code>/quiet off</code> • <code>/quiet on</code>")
        if not parts:
            return await ui.reply(message, bq(usage))
        if parts[0].lower() in ("off", "on"):
            await db.set_quiet_hours(enabled=(parts[0].lower() == "on"))
        elif len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit() and int(parts[0]) < 24 and int(parts[1]) < 24:
            await db.set_quiet_hours(enabled=True, start=int(parts[0]), end=int(parts[1]))
        else:
            return await ui.reply(message, bq(usage))
        q = db.get_quiet_hours()
        await ui.reply(message, bq(f"✅ <b>Quiet hours:</b> <code>{onoff(q['enabled'])} {q['start']:02d}:00–{q['end']:02d}:00 ({_tz_label()})</code>"))

    # ------------------------------------------------------------------ simple "setting via text" commands
    async def _text_setting(message, kind, empty_usage):
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2:
            return await ui.reply(message, bq(empty_usage))
        ok, reply = await apply_setting({"kind": kind, "key": None, "field": None}, parts[1])
        await ui.reply(message, reply)

    @bot_app.on_message(filters.command("ignore_words") & owner_filter)
    async def ignore_words_cmd(client, message):
        cur = ", ".join(db.get_ignore_keywords()) or "none"
        await _text_setting(message, "ignore", f"🚫 <b>Ignore words:</b> <code>{esc(cur)}</code>\n<b>Usage:</b> <code>/ignore_words sample trailer promo</code> • <code>/ignore_words off</code>")

    @bot_app.on_message(filters.command("set_filename") & owner_filter)
    async def set_filename_cmd(client, message):
        await _text_setting(message, "filename", (
            f"📝 <b>File name format:</b> <code>{esc(db.get_filename_template()) or 'default'}</code>\n"
            "<b>Variables:</b> <code>{badge}</code> <code>{season}</code> <code>{episode}</code> <code>{title}</code> <code>{quality}</code> <code>{tag}</code> <code>{ext}</code>\n"
            "<b>Example:</b> <code>/set_filename {title} - {season}E{episode} [{quality}] {tag}</code>"))

    @bot_app.on_message(filters.command("reset_filename") & owner_filter)
    async def reset_filename_cmd(client, message):
        ok, reply = await apply_setting({"kind": "filename"}, "-")
        await ui.reply(message, reply)

    @bot_app.on_message(filters.command("set_log_channel") & owner_filter)
    async def set_log_channel_cmd(client, message):
        await _text_setting(message, "logch", (
            f"📋 <b>Log channel:</b> <code>{db.get_log_channel() or 'not set'}</code>\n"
            "<b>Usage:</b> <code>/set_log_channel -1001234567890</code> • <code>/set_log_channel off</code>"))

    @bot_app.on_message(filters.command("log_mode") & owner_filter)
    async def log_mode_cmd(client, message):
        parts = message.text.split()
        if len(parts) < 2 or parts[1].lower() not in ("owner", "channel", "both"):
            return await ui.reply(message, bq(f"📡 <b>Log mode:</b> <code>{esc(db.get_log_mode())}</code>\n<b>Usage:</b> <code>/log_mode owner</code> | <code>channel</code> | <code>both</code>"))
        await db.set_log_mode(parts[1].lower())
        await ui.reply(message, bq(f"✅ <b>Log mode:</b> <code>{parts[1].lower()}</code>"))

    @bot_app.on_message(filters.command("min_size") & owner_filter)
    async def min_size_cmd(client, message):
        parts = message.text.split()
        if len(parts) < 2 or not parts[1].isdigit():
            return await ui.reply(message, bq(f"📏 <b>Min file size:</b> <code>{db.get_min_size_mb()} MB</code>\n<b>Usage:</b> <code>/min_size 50</code> (MB) • <code>/min_size 0</code> = off"))
        await db.set_min_size_mb(int(parts[1]))
        await ui.reply(message, bq(f"✅ <b>Min file size:</b> <code>{int(parts[1])} MB</code> (smaller files are skipped)"))

    @bot_app.on_message(filters.command("daily_report") & owner_filter)
    async def daily_report_cmd(client, message):
        parts = message.text.split()
        usage = (f"📊 <b>Daily report:</b> <code>{onoff(db.get_daily_report())} @ {db.get_report_hour():02d}:00 ({_tz_label()})</code>\n"
                 "<b>Usage:</b> <code>/daily_report on</code> • <code>off</code> • <code>/daily_report 22</code> (hour 0-23)")
        if len(parts) < 2:
            return await ui.reply(message, bq(usage))
        arg = parts[1].lower()
        if arg in ("on", "off"):
            await db.set_daily_report(arg == "on")
        elif arg.isdigit() and int(arg) < 24:
            await db.set_report_hour(int(arg))
            await db.set_daily_report(True)
        else:
            return await ui.reply(message, bq(usage))
        await ui.reply(message, bq(f"✅ <b>Daily report:</b> <code>{onoff(db.get_daily_report())} @ {db.get_report_hour():02d}:00</code>"))

    @bot_app.on_message(filters.command("auto_backup") & owner_filter)
    async def auto_backup_cmd(client, message):
        parts = message.text.split()
        if len(parts) < 2 or parts[1].lower() not in ("on", "off"):
            return await ui.reply(message, bq(f"💾 <b>Auto-backup:</b> <code>{onoff(db.get_auto_backup())}</code> (sent with the daily report)\n<b>Usage:</b> <code>/auto_backup on</code> | <code>off</code>"))
        await db.set_auto_backup(parts[1].lower() == "on")
        await ui.reply(message, bq(f"✅ <b>Auto-backup:</b> <code>{onoff(db.get_auto_backup())}</code>"))

    @bot_app.on_message(filters.command("set_offset") & owner_filter)
    async def set_offset_cmd(client, message):
        raw = message.text.split(maxsplit=1)
        if len(raw) < 2 or "|" not in raw[1]:
            return await ui.reply(message, bq(
                "🔢 <b>Episode offset</b> (when a source numbers episodes continuously)\n"
                "<b>Usage:</b> <code>/set_offset Solo Leveling | -24</code>\nSource Ep 25 → Ep 1. Use <code>0</code> to turn off."))
        name, _, val = raw[1].rpartition("|")
        key, info = db.find_anime_by_query(name.strip())
        if not info:
            return await ui.reply(message, bq(f"❌ <b>Anime not found:</b> <code>{esc(name.strip())}</code>"))
        ok, reply = await apply_setting({"kind": "offset", "key": key}, val.strip())
        await ui.reply(message, reply)

    # ------------------------------------------------------------------ backup / restore
    @bot_app.on_message(filters.command("backup") & owner_filter)
    async def backup_cmd(client, message):
        await _send_backup(client, message.chat.id, "💾 Database backup. Reply to this file with /restore to bring it back.")

    @bot_app.on_message(filters.command("restore") & owner_filter)
    async def restore_cmd(client, message):
        rep = message.reply_to_message
        if not rep or not getattr(rep, "document", None):
            return await ui.reply(message, bq("♻️ <b>Restore:</b> reply to a backup <code>.json</code> file with <code>/restore</code>"))
        path = None
        try:
            await _send_backup(client, message.chat.id, "⚠️ Safety copy of the CURRENT database (before restore)")
            path = await client.download_media(rep, file_name=f"restore_{int(time.time())}.json")
            with open(path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            ok, info = await db.restore_from_dict(loaded)
        except Exception as e:
            ok, info = False, f"{e}"
        finally:
            if path and os.path.exists(path):
                os.remove(path)
        if ok:
            await ui.reply(message, bq(f"✅ <b>Database restored!</b>\n{esc(info)}"))
        else:
            await ui.reply(message, bq(f"❌ <b>Restore failed:</b> <code>{esc(info)}</code>"))

    # ------------------------------------------------------------------ sudo users (owner only)
    @bot_app.on_message(filters.command("addsudo") & owner_filter)
    async def addsudo_cmd(client, message):
        if not _is_owner(message):
            return await ui.reply(message, bq("🔒 Only the owner can add sudo users."))
        parts = message.text.split()
        if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
            return await ui.reply(message, bq("👥 <b>Usage:</b> <code>/addsudo 123456789</code> (their Telegram user ID)"))
        await db.add_sudo(int(parts[1]))
        await ui.reply(message, bq(f"✅ <b>Sudo added:</b> <code>{int(parts[1])}</code>\nThey can use all commands except sudo management."))

    @bot_app.on_message(filters.command("delsudo") & owner_filter)
    async def delsudo_cmd(client, message):
        if not _is_owner(message):
            return await ui.reply(message, bq("🔒 Only the owner can remove sudo users."))
        parts = message.text.split()
        if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
            return await ui.reply(message, bq("👥 <b>Usage:</b> <code>/delsudo 123456789</code>"))
        removed = await db.del_sudo(int(parts[1]))
        await ui.reply(message, bq("🗑 <b>Sudo removed.</b>" if removed else "⚠️ That user is not a sudo."))

    @bot_app.on_message(filters.command("sudo_list") & owner_filter)
    async def sudo_list_cmd(client, message):
        users = db.get_sudo_users()
        body = "\n".join(f"• <code>{u}</code>" for u in users) if users else "none"
        await ui.reply(message, bq(f"👥 <b>Sudo users</b> (owner: <code>{Config.OWNER_ID}</code>)\n{body}"))
