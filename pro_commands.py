"""
PRO COMMANDS & PANELS  (new file - everything here is additive)

  /links    -> Button Links Manager  (set Watch / News / Backup links just by SENDING the link)
  /manage   -> Anime Manager         (per-anime quality, episode offset, captions, status, links)
  /pro      -> Pro Center            (pause, quiet hours, filters, log channel, report, backup ...)
  /failed   -> Failed episodes       (+ /retry)
  plus: /pause /resume /quiet /ignore_words /min_size /set_log_channel /log_mode /daily_report
        /auto_backup /backup /restore /addsudo /delsudo /sudo_list /set_filename /reset_filename
        /set_offset /qlist /qremove /cancel

How the "easy link" flow works: tap a button -> the bot says "send the link now" -> you send it
(or @username / t.me link) -> saved. No long commands with "|" needed.
"""
import html
import json
import os
import time

from pyrogram import filters
from pyrogram.enums import ParseMode
from pyrogram.types import InlineKeyboardMarkup

from buttons import build_main_post_markup, make_button, normalize_url
from config import Config
from database import db
from parser import parser
from worker import worker

# user_id -> {"kind":..., "key":..., "field":..., "back": callback_data, "ts": time}
PENDING = {}
PENDING_TTL = 300  # seconds the bot waits for your reply

CB_PREFIXES = ("lk_", "am_", "fl_", "pc_")

SAMPLE_POST = {
    "title": "Solo Leveling", "season": "S - 01", "raw_season": "S01", "episode": "05", "part": "",
    "audio": "Hindi [Dual Audio]", "quality": "480p, 720p, 1080p", "genres": "Action, Adventure, Fantasy",
    "tag": "@FlyTon_Anime", "status": "Ongoing", "next_ep": "Friday 8 PM",
}
SAMPLE_VIDEO = {"title": "Solo Leveling", "season": "S01", "episode": "05", "quality": "720p", "tag": "@FlyTon_Anime"}


def _esc(val) -> str:
    return html.escape(str(val if val is not None else ""))


def _bq(text: str) -> str:
    return f"<blockquote>{text}</blockquote>"


def _on_off(flag) -> str:
    return "ON 🟢" if flag else "OFF 🔴"


def _tz_label() -> str:
    return f"UTC{Config.TZ_OFFSET_HOURS:+g}"


def _back_markup(cb: str, label: str = "🔙 Back"):
    return InlineKeyboardMarkup([[make_button(label, "blue", callback_data=cb)]])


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
    return _esc(value) if value else empty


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
        return True, "✅ <b>Button names saved</b>\n" + _bq("\n".join(f"{i}️⃣ <code>{_esc(s)}</code>" for i, s in enumerate(segs, 1)))

    if kind == "ignore":
        if raw.lower() in ("-", "off", "none", "clear"):
            await db.set_ignore_keywords([])
            return True, "✅ <b>Ignore words cleared</b> - nothing is skipped by name now."
        words = [w.strip().lower() for w in raw.replace(",", " ").split() if w.strip()]
        if not words:
            return False, "⚠️ Send words separated by space, e.g. <code>sample trailer promo</code> (or <code>off</code>)."
        await db.set_ignore_keywords(words)
        return True, f"✅ <b>Ignore words saved:</b> <code>{_esc(', '.join(words))}</code>\nFiles containing these in name/caption are skipped."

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
            return False, f"❌ <b>Invalid format:</b> <code>{_esc(e)}</code>"
        await db.set_filename_template(raw)
        return True, f"✅ <b>File name format saved</b>\n<b>Example:</b> <code>{_esc(sample)}</code>"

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
            return False, f"❌ <b>Could not use that channel:</b> <code>{_esc(e)}</code>\nMake the Controller Bot an <b>Admin</b> there, then send the ID/@username again."
        await db.set_log_channel(chat.id)
        return True, f"✅ <b>Log channel set:</b> <code>{chat.id}</code> (mode: <code>{_esc(db.get_log_mode())}</code>)"

    key = p.get("key")
    anime = db.get_anime(int(key)) if key not in (None, "g") else None
    if kind in ("vcap", "pcap", "status", "offset") and not anime:
        return False, "❌ Anime not found."

    if kind == "vcap":
        if raw.lower() in ("-", "off", "clear", "reset"):
            await db.set_anime_field(int(key), "video_caption", "")
            return True, "♻️ <b>Video caption cleared</b> - this anime uses the global caption again."
        try:
            preview = db.render_video_caption(raw, "[S01E05] Solo Leveling [720p] @FlyTon_Anime.mkv", SAMPLE_VIDEO)
        except Exception as e:
            return False, f"❌ <b>Invalid template:</b> <code>{_esc(e)}</code>"
        await db.set_anime_field(int(key), "video_caption", raw)
        return True, f"✅ <b>Video caption saved for {_esc(anime['title'])}</b>\n<b>Preview:</b>\n<code>{_esc(preview)}</code>"

    if kind == "pcap":
        if raw.lower() in ("-", "off", "clear", "reset"):
            await db.set_anime_field(int(key), "post_template", "")
            return True, "♻️ <b>Post caption cleared</b> - this anime uses the global post caption again."
        try:
            preview = raw.format(**{k: html.escape(v) for k, v in SAMPLE_POST.items()})
        except Exception as e:
            return False, f"❌ <b>Invalid template:</b> <code>{_esc(e)}</code>"
        await db.set_anime_field(int(key), "post_template", raw)
        return True, f"✅ <b>Post caption saved for {_esc(anime['title'])}</b>\n<b>Preview:</b>\n{preview}"

    if kind == "status":
        if raw.lower() in ("-", "off", "clear", "reset"):
            await db.set_anime_field(int(key), "status", "")
            await db.set_anime_field(int(key), "next_ep", "")
            return True, "♻️ <b>Status cleared.</b>"
        segs = [s.strip() for s in raw.split("|")]
        await db.set_anime_field(int(key), "status", segs[0])
        await db.set_anime_field(int(key), "next_ep", segs[1] if len(segs) > 1 else "")
        return True, (
            f"✅ <b>Status saved:</b> <code>{_esc(segs[0])}</code> • Next: <code>{_esc(segs[1] if len(segs) > 1 else '-')}</code>\n"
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
        return True, f"✅ <b>Episode offset for {_esc(anime['title'])}:</b> <code>{val:+d}</code>\nSource Ep 25 → saved as Ep {25 + val if 25 + val >= 1 else 25}."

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
    lines = [f"• <b>{n.title()}:</b> <code>{_esc(v or 'Global / AUTO')}</code>" for n, v in updates.items()]
    return True, "✅ <b>Link saved</b>\n" + _bq("\n".join(lines))


# =============================================================================
# PANEL BUILDERS  ->  (text, InlineKeyboardMarkup)
# =============================================================================
def links_home():
    g = db.get_global_buttons()
    text = (
        _bq("🔗 <b>𝐁𝐔𝐓𝐓𝐎𝐍 𝐋𝐈𝐍𝐊𝐒 𝐌𝐀𝐍𝐀𝐆𝐄𝐑</b>") + "\n" +
        _bq(
            f"╭ 📤 <b>Watch button:</b> <code>{_esc(g['watch_text'])}</code> → AUTO (links to the uploaded episode)\n"
            f"├ 📰 <b>News (global):</b> <code>{_esc(g['news_url'])}</code>\n"
            f"╰ 🛡 <b>Backup (global):</b> <code>{_esc(g['backup_url'])}</code>"
        ) + "\n" +
        _bq("👇 Tap what you want to change, then just <b>send the link</b> in chat. No commands, no <code>|</code>.")
    )
    kb = InlineKeyboardMarkup([
        [make_button("⚡ Set Both Global Links At Once", "red", callback_data="lk_set:g:all")],
        [make_button("📰 News Link", "blue", callback_data="lk_set:g:news"),
         make_button("🛡 Backup Link", "green", callback_data="lk_set:g:backup")],
        [make_button("🎬 Per-Anime Links", "red", callback_data="lk_a"),
         make_button("🏷 Button Names", "blue", callback_data="lk_names")],
        [make_button("👁 Preview Post", "green", callback_data="lk_prev"),
         make_button("🔙 Dashboard", "blue", callback_data="ui_home")],
    ])
    return text, kb


def links_anime_list():
    animes = db.get_all_animes()
    if not animes:
        return _bq("📭 <b>No anime linked yet.</b> Use <code>/add_anime</code> first."), _back_markup("lk_home")
    rows = [[make_button(f"🎬 {info['title']}", "blue", callback_data=f"lk_an:{key}")] for key, info in animes.items()]
    rows.append([make_button("🔙 Back", "green", callback_data="lk_home")])
    return _bq("🎬 <b>Choose an anime to set its 3 button links:</b>"), InlineKeyboardMarkup(rows)


def links_anime(key: str):
    info = db.get_anime(int(key))
    if not info:
        return _bq("❌ Anime not found."), _back_markup("lk_a")
    g = db.get_global_buttons()
    watch = info.get("watch_url") or "AUTO"
    text = (
        _bq(f"🔗 <b>Links for {_esc(info['title'])}</b>") + "\n" +
        _bq(
            f"╭ 📤 <b>Watch:</b> <code>{_esc(watch)}</code>\n"
            f"├ 📰 <b>News:</b> <code>{_link_label(info.get('news_url'), 'Global → ' + g['news_url'])}</code>\n"
            f"╰ 🛡 <b>Backup:</b> <code>{_link_label(info.get('backup_url'), 'Global → ' + g['backup_url'])}</code>"
        ) + "\n" +
        _bq("Tap a button and <b>send the link</b>. Send <code>-</code> to go back to AUTO / Global.")
    )
    kb = InlineKeyboardMarkup([
        [make_button("⚡ Set All 3 At Once", "red", callback_data=f"lk_set:{key}:all")],
        [make_button("📤 Watch", "red", callback_data=f"lk_set:{key}:watch"),
         make_button("📰 News", "blue", callback_data=f"lk_set:{key}:news"),
         make_button("🛡 Backup", "green", callback_data=f"lk_set:{key}:backup")],
        [make_button("♻️ Reset (AUTO + Global)", "red", callback_data=f"lk_reset:{key}")],
        [make_button("🔙 Back", "blue", callback_data="lk_a")],
    ])
    return text, kb


def sticker_line(source_id=None) -> str:
    """One readable line: which sticker + how often (used by the Anime Manager and Pro Center)."""
    st = db.get_sticker(source_id)
    has = bool(st.get("msg_id") or st.get("file_id"))
    if not has:
        return "Not set ❌"
    iv = int(st.get("interval") or 0)
    if iv <= 0:
        iv = worker._auto_sticker_interval(source_id)
        every = f"Auto = after the last of {iv} qualities of each episode"
    else:
        every = f"every {iv} video(s)"
    scope = "this anime ✅" if st.get("scope") == "anime" else "global sticker"
    return f"{scope} • {every}"


def manage_list():
    animes = db.get_all_animes()
    if not animes:
        return _bq("📭 <b>No anime linked yet.</b> Use <code>/add_anime</code> first."), _back_markup("pc_home")
    rows = [[make_button(f"🎬 {info['title']} ({info.get('season', '')})", "blue", callback_data=f"am_open:{key}")]
            for key, info in animes.items()]
    rows.append([make_button("🔙 Pro Center", "green", callback_data="pc_home")])
    return _bq("🎬 <b>𝐀𝐍𝐈𝐌𝐄 𝐌𝐀𝐍𝐀𝐆𝐄𝐑</b>\nPick an anime to edit its own settings:"), InlineKeyboardMarkup(rows)


def manage_anime(key: str):
    info = db.get_anime(int(key))
    if not info:
        return _bq("❌ Anime not found."), _back_markup("am_list")
    quals = info.get("qualities") or []
    offset = int(info.get("offset") or 0)
    status = info.get("status") or "-"
    nxt = info.get("next_ep") or "-"
    text = (
        _bq(f"🎬 <b>{_esc(info['title'])}</b> (<code>{_esc(info.get('season', ''))}</code>) • <code>{_esc(info.get('mode', ''))}</code>") + "\n" +
        _bq(
            f"╭ 🎞 <b>Quality filter:</b> <code>{_esc(', '.join(quals)) if quals else 'Global → ' + _esc(', '.join(db.get_qualities()))}</code>\n"
            f"├ 🔢 <b>Episode offset:</b> <code>{offset:+d}</code>\n"
            f"├ 📌 <b>Status:</b> <code>{_esc(status)}</code> • <b>Next:</b> <code>{_esc(nxt)}</code>\n"
            f"├ 💬 <b>Video caption:</b> <code>{'Custom ✅' if info.get('video_caption') else 'Global'}</code>\n"
            f"├ 📝 <b>Post caption:</b> <code>{'Custom ✅' if info.get('post_template') else 'Global'}</code>\n"
            f"├ ✨ <b>Sticker:</b> <code>{_esc(sticker_line(int(key)))}</code>\n"
            f"╰ 🔗 <b>Links:</b> Watch <code>{_esc(info.get('watch_url') or 'AUTO')}</code>"
        )
    )

    def qb(q):
        on = q.lower() in [x.lower() for x in quals]
        return make_button(("✅ " if on else "▫️ ") + q, "green" if on else "none", callback_data=f"am_q:{key}:{q}")

    kb = InlineKeyboardMarkup([
        [qb("480p"), qb("720p"), qb("1080p"),
         make_button("🌐 Global" if quals else "🌐 Global ✔", "blue", callback_data=f"am_q:{key}:ALL")],
        [make_button("➖10", "red", callback_data=f"am_off:{key}:-10"),
         make_button("➖1", "red", callback_data=f"am_off:{key}:-1"),
         make_button(f"🔢 {offset:+d}", "none", callback_data=f"am_in:{key}:offset"),
         make_button("➕1", "green", callback_data=f"am_off:{key}:1"),
         make_button("➕10", "green", callback_data=f"am_off:{key}:10")],
        [make_button("💬 Video Caption", "blue", callback_data=f"am_in:{key}:vcap"),
         make_button("📝 Post Caption", "blue", callback_data=f"am_in:{key}:pcap")],
        [make_button("📌 Status / Next Ep", "green", callback_data=f"am_in:{key}:status"),
         make_button("🔗 Button Links", "red", callback_data=f"lk_an:{key}")],
        [make_button("✨ Set Sticker (this anime)", "red", callback_data=f"am_in:{key}:sticker"),
         make_button("🗑 Sticker", "none", callback_data=f"am_sdel:{key}")],
        [make_button("➖", "red", callback_data=f"am_siv:{key}:-1"),
         make_button(f"✨ Every {int(info.get('sticker_interval') or 0) or 'Global'}", "none", callback_data=f"am_siv:{key}:0"),
         make_button("➕", "green", callback_data=f"am_siv:{key}:1")],
        [make_button("🔙 Anime List", "blue", callback_data="am_list")],
    ])
    return text, kb


def failed_panel():
    items = db.get_failed()
    if not items:
        return _bq("✅ <b>No failed episodes.</b> Everything uploaded fine!"), _back_markup("pc_home", "🔙 Pro Center")
    lines = []
    for i, r in enumerate(items[-10:], 1):
        lines.append(f"<b>{i}.</b> <code>{_esc(r.get('file_name', '?'))}</code>\n   ╰ {_esc(r.get('anime', ''))} • {_esc(r.get('time', ''))} • <i>{_esc(r.get('reason', ''))}</i>")
    text = _bq(f"❌ <b>𝐅𝐀𝐈𝐋𝐄𝐃 𝐄𝐏𝐈𝐒𝐎𝐃𝐄𝐒 ({len(items)})</b>") + "\n" + _bq("\n".join(lines))
    kb = InlineKeyboardMarkup([
        [make_button("🔁 Retry All", "green", callback_data="fl_retry"),
         make_button("🗑 Clear List", "red", callback_data="fl_clear")],
        [make_button("🔙 Pro Center", "blue", callback_data="pc_home")],
    ])
    return text, kb


def pro_center():
    q = db.get_quiet_hours()
    words = db.get_ignore_keywords()
    chan = db.get_log_channel()
    min_mb = db.get_min_size_mb()
    text = (
        _bq("🚀 <b>𝐏𝐑𝐎 𝐂𝐄𝐍𝐓𝐄𝐑</b> 🚀") + "\n" +
        _bq(
            f"╭ ⏯ <b>Queue:</b> <code>{'⏸ PAUSED' if worker.paused else '▶️ RUNNING'}</code> • Pending <code>{worker.queue.qsize()}</code>\n"
            f"├ 🌙 <b>Quiet hours:</b> <code>{_on_off(q['enabled'])} {q['start']:02d}:00–{q['end']:02d}:00 ({_tz_label()})</code>\n"
            f"├ 🚫 <b>Ignore words:</b> <code>{_esc(', '.join(words)) if words else 'none'}</code>\n"
            f"├ 📏 <b>Min file size:</b> <code>{str(min_mb) + ' MB' if min_mb else 'off'}</code>\n"
            f"├ 📋 <b>Log:</b> <code>{_esc(db.get_log_mode())}</code> → <code>{chan if chan else 'owner DM'}</code>\n"
            f"├ 📊 <b>Daily report:</b> <code>{_on_off(db.get_daily_report())} @ {db.get_report_hour():02d}:00</code> • 💾 Auto-backup <code>{_on_off(db.get_auto_backup())}</code>\n"
            f"├ 📝 <b>File name format:</b> <code>{_esc(db.get_filename_template()) or 'default'}</code>\n"
            f"├ ✨ <b>Global sticker:</b> <code>{_esc(sticker_line(None))}</code>\n"
            f"├ 👥 <b>Sudo users:</b> <code>{len(db.get_sudo_users())}</code>\n"
            f"╰ ❌ <b>Failed episodes:</b> <code>{len(db.get_failed())}</code>"
        )
    )
    paused = worker.paused
    kb = InlineKeyboardMarkup([
        [make_button("▶️ Resume Queue" if paused else "⏸ Pause Queue", "green" if paused else "red", callback_data="pc_pause"),
         make_button("📋 Queue List", "blue", callback_data="pc_qlist")],
        [make_button(f"📊 Daily Report {'ON' if db.get_daily_report() else 'OFF'}", "green" if db.get_daily_report() else "red", callback_data="pc_report"),
         make_button(f"💾 Auto-Backup {'ON' if db.get_auto_backup() else 'OFF'}", "green" if db.get_auto_backup() else "red", callback_data="pc_abk")],
        [make_button("➖", "red", callback_data="pc_rh:-1"),
         make_button(f"🕙 Report at {db.get_report_hour():02d}:00", "none", callback_data="pc_noop"),
         make_button("➕", "green", callback_data="pc_rh:1")],
        [make_button(f"🌙 Quiet Hours {'ON' if q['enabled'] else 'OFF'}", "green" if q["enabled"] else "red", callback_data="pc_quiet")],
        [make_button("➖", "red", callback_data="pc_qs:-1"),
         make_button(f"From {q['start']:02d}:00", "none", callback_data="pc_noop"),
         make_button("➕", "green", callback_data="pc_qs:1"),
         make_button("➖", "red", callback_data="pc_qe:-1"),
         make_button(f"To {q['end']:02d}:00", "none", callback_data="pc_noop"),
         make_button("➕", "green", callback_data="pc_qe:1")],
        [make_button("➖10", "red", callback_data="pc_min:-10"),
         make_button(f"📏 Min {min_mb} MB" if min_mb else "📏 Min size: off", "none", callback_data="pc_noop"),
         make_button("➕10", "green", callback_data="pc_min:10")],
        [make_button("🚫 Ignore Words", "blue", callback_data="pc_in:ignore"),
         make_button("📝 File Name Format", "blue", callback_data="pc_in:filename")],
        [make_button("📋 Log Channel", "blue", callback_data="pc_in:logch"),
         make_button(f"📡 Log Mode: {db.get_log_mode()}", "green", callback_data="pc_logmode")],
        [make_button(f"❌ Failed ({len(db.get_failed())})", "red", callback_data="fl_home"),
         make_button("🎬 Anime Manager", "green", callback_data="am_list")],
        [make_button("🔗 Button Links", "red", callback_data="lk_home"),
         make_button("💾 Backup Now", "blue", callback_data="pc_bknow")],
        [make_button("✨ Global Sticker", "green", callback_data="am_in:g:sticker")],
        [make_button("🔙 Dashboard", "green", callback_data="ui_home")],
    ])
    return text, kb


def queue_list_text() -> str:
    items = worker.list_pending()
    if not items:
        return _bq("📭 <b>Queue is empty.</b>")
    lines = []
    for i, (_, t) in enumerate(items[:25], 1):
        p = t.get("parsed", {})
        lines.append(f"<b>{i}.</b> <code>{_esc(p.get('file_name', '?'))}</code> [{_esc(p.get('quality', ''))}]")
    more = f"\n…and {len(items) - 25} more" if len(items) > 25 else ""
    return _bq(f"📋 <b>𝐏𝐄𝐍𝐃𝐈𝐍𝐆 𝐐𝐔𝐄𝐔𝐄 ({len(items)})</b>") + "\n" + _bq("\n".join(lines) + more) + "\n" + _bq("Remove one: <code>/qremove 3</code>")


# =============================================================================
# REGISTRATION
# =============================================================================
def register_pro_handlers(bot_app, user_app, owner_filter):
    def _uid(obj) -> int:
        u = getattr(obj, "from_user", None)
        return int(u.id) if u else 0

    def _is_owner(obj) -> bool:
        return _uid(obj) == Config.OWNER_ID

    async def _send_backup(client, chat_id, caption: str):
        path = f"flyton_backup_{int(time.time())}.json"
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(db.export_json())
            await client.send_document(chat_id, path, caption=caption)
        finally:
            if os.path.exists(path):
                os.remove(path)

    async def _show(query, panel):
        text, markup = panel
        await query.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML, disable_web_page_preview=True)

    def _start_input(uid: int, kind: str, key=None, field=None, back="pc_home"):
        PENDING[uid] = {"kind": kind, "key": key, "field": field, "back": back, "ts": time.time()}

    PROMPTS = {
        "link": {
            "news": "📰 Send the <b>News</b> link now (https://t.me/... or @username).",
            "backup": "🛡 Send the <b>Backup</b> link now (https://t.me/... or @username).",
            "watch": "📤 Send the <b>Watch</b> link now (or <code>AUTO</code> / <code>-</code> for the uploaded-episode link).",
            "all": None,
        },
        "names": "🏷 Send 3 button names separated by <code>|</code>:\n<code>📤 WATCH & DOWNLOAD 📤 | • ANIME NEWS • | • ALL BACKUP •</code>",
        "ignore": "🚫 Send words to skip, separated by space.\nExample: <code>sample trailer promo</code>\nSend <code>off</code> to clear.",
        "filename": ("📝 Send your file name format. Variables: <code>{badge}</code> <code>{season}</code> <code>{episode}</code> "
                     "<code>{title}</code> <code>{quality}</code> <code>{tag}</code> <code>{ext}</code>\n"
                     "Example: <code>{title} - {season}E{episode} [{quality}] {tag}</code>\nSend <code>-</code> for the default."),
        "logch": "📋 Send the log channel <b>ID</b> (-100…) or @username. Bot must be Admin there. Send <code>off</code> to remove.",
        "vcap": ("💬 Send the video caption for this anime. Variables: <code>{filename}</code> <code>{title}</code> <code>{season}</code> "
                 "<code>{episode}</code> <code>{quality}</code> <code>{tag}</code> <code>{ext}</code>\nSend <code>-</code> to use the global caption."),
        "pcap": ("📝 Send the Main-Channel post caption (HTML) for this anime. Variables: <code>{title} {season} {episode} {part} {audio} "
                 "{quality} {genres} {tag} {status} {next_ep}</code>\nSend <code>-</code> to use the global caption."),
        "status": "📌 Send <code>Status | Next episode info</code>, e.g. <code>Ongoing | Every Friday 8 PM</code>\nSend <code>-</code> to clear.",
        "sticker": "✨ Now <b>send me the sticker</b> (just forward / send any sticker).\nSend <code>-</code> to remove the sticker.",
        "offset": "🔢 Send the episode offset (whole number). Example: source Ep 25 should be Ep 1 → send <code>-24</code>.",
    }

    def _prompt_for(p: dict) -> str:
        if p["kind"] == "link":
            if p["field"] == "all":
                if p["key"] == "g":
                    return "⚡ Send <b>NEWS</b> and <b>BACKUP</b> links together (space or new line):\n<code>https://t.me/News https://t.me/Backup</code>\nUse <code>-</code> to skip one."
                return ("⚡ Send <b>WATCH NEWS BACKUP</b> links together (space or new line):\n"
                        "<code>AUTO https://t.me/News https://t.me/Backup</code>\nUse <code>-</code> to skip one.")
            return PROMPTS["link"][p["field"]]
        return PROMPTS[p["kind"]]

    async def _begin(query, uid, kind, key=None, field=None, back="pc_home"):
        _start_input(uid, kind, key, field, back)
        p = PENDING[uid]
        await query.message.edit_text(
            _bq(_prompt_for(p) + "\n\n⌛ I'm waiting for your message (5 min)."),
            reply_markup=InlineKeyboardMarkup([[make_button("❌ Cancel", "red", callback_data="pc_cancel")]]),
            parse_mode=ParseMode.HTML, disable_web_page_preview=True
        )

    # ------------------------------------------------------------------ callback router
    @bot_app.on_callback_query(owner_filter, group=-3)
    async def pro_callback(client, query):
        data = query.data or ""
        if not data.startswith(CB_PREFIXES):
            return
        toast = ""
        try:
            toast = await _route(client, query, data) or ""
        except Exception as e:
            if "MESSAGE_NOT_MODIFIED" not in str(e).upper().replace(" ", "_"):
                print(f"[Pro Callback Error] {data}: {e}")
                toast = "⚠️ Something went wrong"
        try:
            await query.answer(toast)
        except Exception:
            pass

    async def _route(client, query, data: str):
        uid = _uid(query)
        head, _, rest = data.partition(":")

        # ---------------- button links
        if data == "lk_home":
            return await _show(query, links_home())
        if data == "lk_a":
            return await _show(query, links_anime_list())
        if head == "lk_an":
            return await _show(query, links_anime(rest))
        if head == "lk_set":
            key, _, field = rest.partition(":")
            back = "lk_home" if key == "g" else f"lk_an:{key}"
            return await _begin(query, uid, "link", key, field, back)
        if head == "lk_reset":
            await db.set_anime_buttons(int(rest), watch_url="AUTO", news_url="", backup_url="")
            await _show(query, links_anime(rest))
            return "♻️ Reset"
        if data == "lk_names":
            return await _begin(query, uid, "names", back="lk_home")
        if data == "lk_prev":
            caption, markup = _preview_post()
            await query.message.reply_text(caption, reply_markup=markup, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
            return "👁 Preview sent"

        # ---------------- anime manager
        if data == "am_list":
            return await _show(query, manage_list())
        if head == "am_open":
            return await _show(query, manage_anime(rest))
        if head == "am_q":
            key, _, q = rest.partition(":")
            info = db.get_anime(int(key))
            if info:
                cur = list(info.get("qualities") or [])
                if q == "ALL":
                    cur = []
                elif q.lower() in [x.lower() for x in cur]:
                    cur = [x for x in cur if x.lower() != q.lower()]
                else:
                    cur.append(q)
                await db.set_anime_field(int(key), "qualities", cur)
            return await _show(query, manage_anime(key))
        if head == "am_off":
            key, _, delta = rest.partition(":")
            info = db.get_anime(int(key))
            if info:
                new = max(-999, min(999, int(info.get("offset") or 0) + int(delta)))
                await db.set_anime_field(int(key), "offset", new)
            return await _show(query, manage_anime(key))
        if head == "am_in":
            key, _, what = rest.partition(":")
            return await _begin(query, uid, what, key, None, "pc_home" if key == "g" else f"am_open:{key}")
        if head == "am_sdel":
            await db.del_anime_sticker(int(rest))
            await _show(query, manage_anime(rest))
            return "🗑 Sticker removed"
        if head == "am_siv":
            key, _, delta = rest.partition(":")
            info = db.get_anime(int(key))
            new = 0
            if info:
                cur = int(info.get("sticker_interval") or 0)
                new = 0 if int(delta) == 0 else max(0, min(50, cur + int(delta)))
                await db.set_anime_sticker_interval(int(key), new)
            await _show(query, manage_anime(key))
            return "Global interval" if not new else f"Every {new}"

        # ---------------- failed episodes
        if data == "fl_home":
            return await _show(query, failed_panel())
        if data == "fl_retry":
            queued, skipped = await worker.retry_failed()
            await _show(query, failed_panel())
            return f"🔁 Queued {queued} • skipped {skipped}"
        if data == "fl_clear":
            n = await db.clear_failed()
            await _show(query, failed_panel())
            return f"🗑 Cleared {n}"

        # ---------------- pro center
        if data == "pc_home":
            return await _show(query, pro_center())
        if data == "pc_noop":
            return ""
        if data == "pc_cancel":
            p = PENDING.pop(uid, None)
            back = (p or {}).get("back", "pc_home")
            await _route(client, query, back)
            return "Cancelled"
        if data == "pc_pause":
            worker.paused = not worker.paused
            await _show(query, pro_center())
            return "⏸ Paused" if worker.paused else "▶️ Resumed"
        if data == "pc_report":
            await db.set_daily_report(not db.get_daily_report())
            return await _show(query, pro_center())
        if data == "pc_abk":
            await db.set_auto_backup(not db.get_auto_backup())
            return await _show(query, pro_center())
        if head == "pc_rh":
            await db.set_report_hour((db.get_report_hour() + int(rest)) % 24)
            return await _show(query, pro_center())
        if data == "pc_quiet":
            await db.set_quiet_hours(enabled=not db.get_quiet_hours()["enabled"])
            return await _show(query, pro_center())
        if head == "pc_qs":
            await db.set_quiet_hours(start=(db.get_quiet_hours()["start"] + int(rest)) % 24)
            return await _show(query, pro_center())
        if head == "pc_qe":
            await db.set_quiet_hours(end=(db.get_quiet_hours()["end"] + int(rest)) % 24)
            return await _show(query, pro_center())
        if head == "pc_min":
            await db.set_min_size_mb(max(0, db.get_min_size_mb() + int(rest)))
            return await _show(query, pro_center())
        if head == "pc_in":
            return await _begin(query, uid, rest, back="pc_home")
        if data == "pc_logmode":
            order = ["both", "channel", "owner"]
            cur = db.get_log_mode()
            await db.set_log_mode(order[(order.index(cur) + 1) % 3] if cur in order else "both")
            return await _show(query, pro_center())
        if data == "pc_qlist":
            return await _show(query, (queue_list_text(), _back_markup("pc_home", "🔙 Pro Center")))
        if data == "pc_bknow":
            await _send_backup(client, query.message.chat.id, "💾 Manual backup (/restore this file to bring it back)")
            return "💾 Backup sent"
        return ""

    def _preview_post():
        g = db.get_global_buttons()
        try:
            caption = db.get_post_caption_template().format(**{k: html.escape(v) for k, v in SAMPLE_POST.items()})
        except Exception as e:
            caption = f"⚠️ Caption template error: {_esc(e)}"
        markup = build_main_post_markup(
            g["watch_text"], "https://t.me/FlyTon_Anime",
            g["news_text"], normalize_url(g["news_url"]),
            g["backup_text"], normalize_url(g["backup_url"]),
            db.get_post_btn_colors()
        )
        return caption, markup

    # ------------------------------------------------------------------ "send me the value" capture
    @bot_app.on_message(filters.private & filters.text & owner_filter & ~filters.regex(r"^/"), group=1)
    async def pending_input_handler(client, message):
        uid = _uid(message)
        p = PENDING.get(uid)
        if not p:
            return
        if time.time() - p["ts"] > PENDING_TTL:
            PENDING.pop(uid, None)
            return await message.reply_text(_bq("⌛ <b>Timed out.</b> Open the panel again."), parse_mode=ParseMode.HTML)
        ok, reply = await apply_setting(p, message.text)
        if ok:
            PENDING.pop(uid, None)
            markup = _back_markup(p["back"], "🔙 Back to panel")
        else:
            p["ts"] = time.time()  # keep waiting so you can just send it again
            reply += "\n\n<i>Send it again, or tap Cancel.</i>"
            markup = InlineKeyboardMarkup([[make_button("❌ Cancel", "red", callback_data="pc_cancel")]])
        await message.reply_text(reply, reply_markup=markup, parse_mode=ParseMode.HTML, disable_web_page_preview=True)

    @bot_app.on_message(filters.private & filters.sticker & owner_filter, group=1)
    async def pending_sticker_handler(client, message):
        """After tapping '✨ Set Sticker' the next sticker you send is saved for that anime (or globally)."""
        uid = _uid(message)
        p = PENDING.get(uid)
        if not p or p.get("kind") != "sticker":
            return
        if time.time() - p["ts"] > PENDING_TTL:
            PENDING.pop(uid, None)
            return await message.reply_text(_bq("⌛ <b>Timed out.</b> Open the panel again."), parse_mode=ParseMode.HTML)
        key = p.get("key")
        file_id = message.sticker.file_id
        msg_id = None
        if Config.DB_CHANNEL_ID:
            try:
                copied = await client.copy_message(
                    chat_id=Config.DB_CHANNEL_ID, from_chat_id=message.chat.id, message_id=message.id
                )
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
                return await message.reply_text(_bq("❌ Anime not found."), parse_mode=ParseMode.HTML)
            who = db.get_anime(int(key))["title"]
        PENDING.pop(uid, None)
        await message.reply_text(
            _bq(f"✅ <b>Sticker saved for:</b> <code>{_esc(who)}</code>\n"
                f"✨ <code>{_esc(sticker_line(None if key in (None, 'g') else int(key)))}</code>"),
            reply_markup=_back_markup(p["back"], "🔙 Back to panel"), parse_mode=ParseMode.HTML
        )

    @bot_app.on_message(filters.command("cancel") & owner_filter)
    async def cancel_cmd(client, message):
        PENDING.pop(_uid(message), None)
        await message.reply_text(_bq("❌ Cancelled."), parse_mode=ParseMode.HTML)

    # ------------------------------------------------------------------ panel commands
    async def _reply_panel(message, panel):
        text, markup = panel
        await message.reply_text(text, reply_markup=markup, parse_mode=ParseMode.HTML, disable_web_page_preview=True)

    @bot_app.on_message(filters.command(["links", "buttons"]) & owner_filter)
    async def links_cmd(client, message):
        await _reply_panel(message, links_home())

    @bot_app.on_message(filters.command("manage") & owner_filter)
    async def manage_cmd(client, message):
        await _reply_panel(message, manage_list())

    @bot_app.on_message(filters.command("pro") & owner_filter)
    async def pro_cmd(client, message):
        await _reply_panel(message, pro_center())

    @bot_app.on_message(filters.command("failed") & owner_filter)
    async def failed_cmd(client, message):
        await _reply_panel(message, failed_panel())

    @bot_app.on_message(filters.command("retry") & owner_filter)
    async def retry_cmd(client, message):
        queued, skipped = await worker.retry_failed()
        await message.reply_text(
            _bq(f"🔁 <b>Retry:</b> queued <code>{queued}</code> • skipped <code>{skipped}</code>"), parse_mode=ParseMode.HTML
        )

    # ------------------------------------------------------------------ queue control
    @bot_app.on_message(filters.command("pause") & owner_filter)
    async def pause_cmd(client, message):
        worker.paused = True
        await message.reply_text(_bq("⏸ <b>Queue paused.</b> Running uploads finish; nothing new starts. <code>/resume</code> to continue."), parse_mode=ParseMode.HTML)

    @bot_app.on_message(filters.command("resume") & owner_filter)
    async def resume_cmd(client, message):
        worker.paused = False
        await message.reply_text(_bq("▶️ <b>Queue resumed.</b>"), parse_mode=ParseMode.HTML)

    @bot_app.on_message(filters.command("qlist") & owner_filter)
    async def qlist_cmd(client, message):
        await message.reply_text(queue_list_text(), parse_mode=ParseMode.HTML)

    @bot_app.on_message(filters.command("qremove") & owner_filter)
    async def qremove_cmd(client, message):
        parts = message.text.split()
        if len(parts) < 2 or not parts[1].isdigit():
            return await message.reply_text(_bq("🗑 <b>Usage:</b> <code>/qremove 3</code> (number from <code>/qlist</code>)"), parse_mode=ParseMode.HTML)
        t = worker.remove_pending(int(parts[1]))
        if not t:
            return await message.reply_text(_bq("⚠️ No such item in the queue."), parse_mode=ParseMode.HTML)
        await message.reply_text(_bq(f"🗑 <b>Removed:</b> <code>{_esc(t['parsed'].get('file_name', ''))}</code>"), parse_mode=ParseMode.HTML)

    @bot_app.on_message(filters.command("quiet") & owner_filter)
    async def quiet_cmd(client, message):
        parts = message.text.split()[1:]
        q = db.get_quiet_hours()
        usage = (f"🌙 <b>Quiet hours:</b> <code>{_on_off(q['enabled'])} {q['start']:02d}:00–{q['end']:02d}:00 ({_tz_label()})</code>\n"
                 "<b>Usage:</b> <code>/quiet 2 6</code> (no uploads 02:00–06:00) • <code>/quiet off</code> • <code>/quiet on</code>")
        if not parts:
            return await message.reply_text(_bq(usage), parse_mode=ParseMode.HTML)
        if parts[0].lower() in ("off", "on"):
            await db.set_quiet_hours(enabled=(parts[0].lower() == "on"))
        elif len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit() and int(parts[0]) < 24 and int(parts[1]) < 24:
            await db.set_quiet_hours(enabled=True, start=int(parts[0]), end=int(parts[1]))
        else:
            return await message.reply_text(_bq(usage), parse_mode=ParseMode.HTML)
        q = db.get_quiet_hours()
        await message.reply_text(_bq(f"✅ <b>Quiet hours:</b> <code>{_on_off(q['enabled'])} {q['start']:02d}:00–{q['end']:02d}:00 ({_tz_label()})</code>"), parse_mode=ParseMode.HTML)

    # ------------------------------------------------------------------ simple "setting via text" commands
    async def _text_setting(message, kind, empty_usage):
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2:
            return await message.reply_text(_bq(empty_usage), parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        ok, reply = await apply_setting({"kind": kind, "key": None, "field": None}, parts[1])
        await message.reply_text(reply, parse_mode=ParseMode.HTML, disable_web_page_preview=True)

    @bot_app.on_message(filters.command("ignore_words") & owner_filter)
    async def ignore_words_cmd(client, message):
        cur = ", ".join(db.get_ignore_keywords()) or "none"
        await _text_setting(message, "ignore", f"🚫 <b>Ignore words:</b> <code>{_esc(cur)}</code>\n<b>Usage:</b> <code>/ignore_words sample trailer promo</code> • <code>/ignore_words off</code>")

    @bot_app.on_message(filters.command("set_filename") & owner_filter)
    async def set_filename_cmd(client, message):
        await _text_setting(message, "filename", (
            f"📝 <b>File name format:</b> <code>{_esc(db.get_filename_template()) or 'default'}</code>\n"
            "<b>Variables:</b> <code>{badge}</code> <code>{season}</code> <code>{episode}</code> <code>{title}</code> <code>{quality}</code> <code>{tag}</code> <code>{ext}</code>\n"
            "<b>Example:</b> <code>/set_filename {title} - {season}E{episode} [{quality}] {tag}</code>"))

    @bot_app.on_message(filters.command("reset_filename") & owner_filter)
    async def reset_filename_cmd(client, message):
        ok, reply = await apply_setting({"kind": "filename"}, "-")
        await message.reply_text(reply, parse_mode=ParseMode.HTML)

    @bot_app.on_message(filters.command("set_log_channel") & owner_filter)
    async def set_log_channel_cmd(client, message):
        await _text_setting(message, "logch", (
            f"📋 <b>Log channel:</b> <code>{db.get_log_channel() or 'not set'}</code>\n"
            "<b>Usage:</b> <code>/set_log_channel -1001234567890</code> • <code>/set_log_channel off</code>"))

    @bot_app.on_message(filters.command("log_mode") & owner_filter)
    async def log_mode_cmd(client, message):
        parts = message.text.split()
        if len(parts) < 2 or parts[1].lower() not in ("owner", "channel", "both"):
            return await message.reply_text(_bq(f"📡 <b>Log mode:</b> <code>{_esc(db.get_log_mode())}</code>\n<b>Usage:</b> <code>/log_mode owner</code> | <code>channel</code> | <code>both</code>"), parse_mode=ParseMode.HTML)
        await db.set_log_mode(parts[1].lower())
        await message.reply_text(_bq(f"✅ <b>Log mode:</b> <code>{parts[1].lower()}</code>"), parse_mode=ParseMode.HTML)

    @bot_app.on_message(filters.command("min_size") & owner_filter)
    async def min_size_cmd(client, message):
        parts = message.text.split()
        if len(parts) < 2 or not parts[1].isdigit():
            return await message.reply_text(_bq(f"📏 <b>Min file size:</b> <code>{db.get_min_size_mb()} MB</code>\n<b>Usage:</b> <code>/min_size 50</code> (MB) • <code>/min_size 0</code> = off"), parse_mode=ParseMode.HTML)
        await db.set_min_size_mb(int(parts[1]))
        await message.reply_text(_bq(f"✅ <b>Min file size:</b> <code>{int(parts[1])} MB</code> (smaller files are skipped)"), parse_mode=ParseMode.HTML)

    @bot_app.on_message(filters.command("daily_report") & owner_filter)
    async def daily_report_cmd(client, message):
        parts = message.text.split()
        usage = (f"📊 <b>Daily report:</b> <code>{_on_off(db.get_daily_report())} @ {db.get_report_hour():02d}:00 ({_tz_label()})</code>\n"
                 "<b>Usage:</b> <code>/daily_report on</code> • <code>off</code> • <code>/daily_report 22</code> (hour 0-23)")
        if len(parts) < 2:
            return await message.reply_text(_bq(usage), parse_mode=ParseMode.HTML)
        arg = parts[1].lower()
        if arg in ("on", "off"):
            await db.set_daily_report(arg == "on")
        elif arg.isdigit() and int(arg) < 24:
            await db.set_report_hour(int(arg))
            await db.set_daily_report(True)
        else:
            return await message.reply_text(_bq(usage), parse_mode=ParseMode.HTML)
        await message.reply_text(_bq(f"✅ <b>Daily report:</b> <code>{_on_off(db.get_daily_report())} @ {db.get_report_hour():02d}:00</code>"), parse_mode=ParseMode.HTML)

    @bot_app.on_message(filters.command("auto_backup") & owner_filter)
    async def auto_backup_cmd(client, message):
        parts = message.text.split()
        if len(parts) < 2 or parts[1].lower() not in ("on", "off"):
            return await message.reply_text(_bq(f"💾 <b>Auto-backup:</b> <code>{_on_off(db.get_auto_backup())}</code> (sent with the daily report)\n<b>Usage:</b> <code>/auto_backup on</code> | <code>off</code>"), parse_mode=ParseMode.HTML)
        await db.set_auto_backup(parts[1].lower() == "on")
        await message.reply_text(_bq(f"✅ <b>Auto-backup:</b> <code>{_on_off(db.get_auto_backup())}</code>"), parse_mode=ParseMode.HTML)

    @bot_app.on_message(filters.command("set_offset") & owner_filter)
    async def set_offset_cmd(client, message):
        raw = message.text.split(maxsplit=1)
        if len(raw) < 2 or "|" not in raw[1]:
            return await message.reply_text(_bq(
                "🔢 <b>Episode offset</b> (when a source numbers episodes continuously)\n"
                "<b>Usage:</b> <code>/set_offset Solo Leveling | -24</code>\nSource Ep 25 → Ep 1. Use <code>0</code> to turn off."), parse_mode=ParseMode.HTML)
        name, _, val = raw[1].rpartition("|")
        key, info = db.find_anime_by_query(name.strip())
        if not info:
            return await message.reply_text(_bq(f"❌ <b>Anime not found:</b> <code>{_esc(name.strip())}</code>"), parse_mode=ParseMode.HTML)
        ok, reply = await apply_setting({"kind": "offset", "key": key}, val.strip())
        await message.reply_text(reply, parse_mode=ParseMode.HTML)

    # ------------------------------------------------------------------ backup / restore
    @bot_app.on_message(filters.command("backup") & owner_filter)
    async def backup_cmd(client, message):
        await _send_backup(client, message.chat.id, "💾 Database backup. Reply to this file with /restore to bring it back.")

    @bot_app.on_message(filters.command("restore") & owner_filter)
    async def restore_cmd(client, message):
        rep = message.reply_to_message
        if not rep or not getattr(rep, "document", None):
            return await message.reply_text(_bq("♻️ <b>Restore:</b> reply to a backup <code>.json</code> file with <code>/restore</code>"), parse_mode=ParseMode.HTML)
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
            await message.reply_text(_bq(f"✅ <b>Database restored!</b>\n{_esc(info)}"), parse_mode=ParseMode.HTML)
        else:
            await message.reply_text(_bq(f"❌ <b>Restore failed:</b> <code>{_esc(info)}</code>"), parse_mode=ParseMode.HTML)

    # ------------------------------------------------------------------ sudo users (owner only)
    @bot_app.on_message(filters.command("addsudo") & owner_filter)
    async def addsudo_cmd(client, message):
        if not _is_owner(message):
            return await message.reply_text(_bq("🔒 Only the owner can add sudo users."), parse_mode=ParseMode.HTML)
        parts = message.text.split()
        if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
            return await message.reply_text(_bq("👥 <b>Usage:</b> <code>/addsudo 123456789</code> (their Telegram user ID)"), parse_mode=ParseMode.HTML)
        await db.add_sudo(int(parts[1]))
        await message.reply_text(_bq(f"✅ <b>Sudo added:</b> <code>{int(parts[1])}</code>\nThey can use all commands except sudo management."), parse_mode=ParseMode.HTML)

    @bot_app.on_message(filters.command("delsudo") & owner_filter)
    async def delsudo_cmd(client, message):
        if not _is_owner(message):
            return await message.reply_text(_bq("🔒 Only the owner can remove sudo users."), parse_mode=ParseMode.HTML)
        parts = message.text.split()
        if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
            return await message.reply_text(_bq("👥 <b>Usage:</b> <code>/delsudo 123456789</code>"), parse_mode=ParseMode.HTML)
        removed = await db.del_sudo(int(parts[1]))
        await message.reply_text(_bq("🗑 <b>Sudo removed.</b>" if removed else "⚠️ That user is not a sudo."), parse_mode=ParseMode.HTML)

    @bot_app.on_message(filters.command("sudo_list") & owner_filter)
    async def sudo_list_cmd(client, message):
        users = db.get_sudo_users()
        body = "\n".join(f"• <code>{u}</code>" for u in users) if users else "none"
        await message.reply_text(_bq(f"👥 <b>Sudo users</b> (owner: <code>{Config.OWNER_ID}</code>)\n{body}"), parse_mode=ParseMode.HTML)
