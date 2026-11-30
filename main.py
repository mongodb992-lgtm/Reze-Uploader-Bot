import asyncio
import sys
import aiohttp
from aiohttp import web
from pyrogram import Client, idle
from pyrogram.enums import ParseMode
import fancy
from config import Config, validate_config
from database import db
from storage import store
from worker import worker
from commands import register_all_handlers
from rename_flow import RENAME_FLOW_BUILD


# =========================================================================
# 1. RENDER / KOYEB 24/7 KEEP-ALIVE WEB SERVER
# =========================================================================
def _db_line() -> str:
    """One line for /health: which database is in use and how many Mongo clusters are online."""
    try:
        nodes = store.status()
        if nodes:
            ok = sum(1 for n in nodes if n["ok"])
            return f"🗄 Database: MongoDB {ok}/{len(nodes)} cluster online (loaded from: {db.loaded_from})\n"
        return f"🗄 Database: Telegram/local (loaded from: {db.loaded_from})\n"
    except Exception:
        return ""


async def health_check_handler(request):
    """
    Jab Render, Koyeb ya UptimeRobot is link par ping maarega,
    toh yeh live status dikhayega aur server ko 24/7 zinda rakhega.
    """
    status_data = (
        "🔥 PRO AUTO-LEECH & AUTO-RENAME ENGINE IS RUNNING 24/7!\n"
        f"⚙️ Worker State: {'Paused' if worker.paused else ('Busy' if worker.is_processing else 'Idle')}\n"
        f"📥 Queue Size: {worker.queue.qsize()}\n"
        f"✅ Completed: {worker.total_completed} | ❌ Failed: {worker.total_failed}\n"
        + _db_line()
    )
    return web.Response(text=status_data, content_type="text/plain")


async def start_web_server():
    """0.0.0.0:$PORT par halka web server start karega (0% RAM Load)"""
    app = web.Application()
    app.router.add_get("/", health_check_handler)
    app.router.add_get("/health", health_check_handler)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=Config.PORT)
    await site.start()
    print(f"[Web Server] 24/7 Health-Check Server started on Port {Config.PORT}")


async def self_ping_loop():
    """
    OPTIONAL keep-alive for Render free plan (sleeps after ~15 min without web traffic).
    Turn on with env SELF_PING=true. URL is taken from SELF_PING_URL or Render's RENDER_EXTERNAL_URL.
    """
    url = Config.SELF_PING_URL.rstrip("/") + "/health"
    print(f"[Self Ping] Keep-alive ON -> {url} (every 10 min)")
    while True:
        await asyncio.sleep(600)
        try:
            timeout = aiohttp.ClientTimeout(total=20)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url) as resp:
                    await resp.read()
        except Exception as e:
            print(f"[Self Ping Warning] {e}")


# =========================================================================
# 2. MAIN DUAL-CLIENT STARTUP ENGINE (BOT + USERBOT)
# =========================================================================
async def main():
    print("=================================================================")
    print("🚀 STARTING PRO AUTO-LEECH & RENAME SYSTEM (0% SERVER LOAD) 🚀")
    print("=================================================================")

    # Step 1: Check karo ki saare tokens Config me dale hain ya nahi
    missing_vars = validate_config()
    if missing_vars:
        print(f"[Fatal Error] Yeh zaroori Environment Variables missing hain: {', '.join(missing_vars)}")
        print("Kripya Render/Koyeb ke Environment Variables me inko add karein!")
        sys.exit(1)

    # Step 2: 24/7 Web Server start karo (Render/Koyeb port binding ke liye)
    await start_web_server()

    ping_task = None
    if Config.SELF_PING and Config.SELF_PING_URL:
        ping_task = asyncio.create_task(self_ping_loop())  # keep a reference so it is not garbage-collected
    elif Config.SELF_PING:
        print("[Self Ping] SELF_PING=true but no URL found. Set SELF_PING_URL (your Render URL).")

    # Step 3: Controller Bot aur Userbot Clients initialize karo
    bot_app = Client(
        name="pro_controller_bot",
        api_id=Config.API_ID,
        api_hash=Config.API_HASH,
        bot_token=Config.BOT_TOKEN,
        in_memory=True,
        workers=Config.HANDLER_WORKERS,   # many taps/commands at once: a few slow actions must not make buttons look dead
    )
    # NEW DESIGN: everything the controller bot sends to the owner (DM + log channel) gets boxes / small caps (fancy.py).
    # Channel posts and the userbot are never touched. Switch: Settings -> Panel & Look -> New Design.
    fancy.install(bot_app, enabled=db.get_fancy_ui, extra_chats=lambda: [db.get_log_channel()])

    user_app = Client(
        name="pro_automation_userbot",
        api_id=Config.API_ID,
        api_hash=Config.API_HASH,
        session_string=Config.STRING_SESSION,
        in_memory=True,
        workers=Config.HANDLER_WORKERS,
    )

    # Step 4: Dono Clients (Bot + Userbot) ko start karo
    print(f"[Startup] Handler workers per client: {Config.HANDLER_WORKERS}")
    print("[Startup] Starting Controller Bot...")
    await bot_app.start()
    bot_me = await bot_app.get_me()
    print(f"[Startup] Controller Bot Ready: @{bot_me.username}")

    print("[Startup] Starting Automation Userbot (String Session)...")
    await user_app.start()
    user_me = await user_app.get_me()
    print(f"[Startup] Userbot Ready: {user_me.first_name} (ID: {user_me.id})")

    # Step 5: Database load karo (MongoDB pehle, Telegram DB channel sirf backup / migration ke liye)
    async def _to_owner(text: str):
        """A Markdown message to the owner: boxes (HTML) in the new design, the old text otherwise."""
        if db.get_fancy_ui():
            try:
                await bot_app.send_message(Config.OWNER_ID, fancy.md_box(text), parse_mode=ParseMode.HTML)
                return
            except Exception as e:
                print(f"[Fancy Warning] boxed message failed, sending the plain text: {e}")
        await bot_app.send_message(Config.OWNER_ID, text)

    async def _notify_owner(text: str):
        """MongoDB down / wapas online jaise alerts owner ko bhejta hai."""
        await _to_owner(text)

    db.alert_cb = _notify_owner
    print("[Startup] Loading Permanent Database (MongoDB / Telegram backup)...")
    await db.init_db(bot_app)
    print(f"[Startup] New design (boxes + small caps): {'ON' if db.get_fancy_ui() else 'OFF'}")

    # Step 6: Saare Admin Commands (/add_anime, /add_leech, /add_rename) register karo
    register_all_handlers(bot_app, user_app)
    print("[Startup] All Commands & Source Channel Watchers Registered!")
    print(f"[Startup] Rename flow build: {RENAME_FLOW_BUILD}")

    # Step 7: Background Queue & Auto-Reply Worker chalu karo
    await worker.start_worker(user_app, bot_app)

    # Step 8: Owner ko Telegram par Startup Message bhejo
    try:
        await _to_owner(
            "🟢 **Bot & Userbot Restarted Successfully!**\n\n"
            f"🤖 **Controller Bot:** @{bot_me.username}\n"
            f"👤 **Userbot Account:** `{user_me.first_name}` (`{user_me.id}`)\n"
            f"🎬 **Loaded Anime Channels:** `{len(db.get_all_animes())}`\n"
            f"⚡ **Loaded Leech Groups:** `{len(db.get_leech_list())}`\n"
            f"🛠 **Loaded Rename Bots:** `{len(db.get_rename_list())}`\n"
            f"🎬 **Rename Output (Document/Video):** `{db.get_rename_output()}`\n"
            f"🧩 **Build:** `{RENAME_FLOW_BUILD}`\n"
            f"🗄 **Database:** `{db.loaded_from}`"
            + (f" • MongoDB `{sum(1 for n in store.status() if n['ok'])}/{len(store.status())}`" if store.configured else "")
            + "\n\n"
            "Sab kuch 100% automatic chal raha hai! 🚀\n"
            "Panel kholne ke liye /start bhejo."
        )
    except Exception as e:
        print(f"[Startup Notice] Owner ko message bhejne me dikkat (Bot ko ek baar /start kar le): {e}")

    print("=================================================================")
    print("✅ SYSTEM IS LIVE 24/7! WAITING FOR NEW EPISODES IN CHANNELS... ✅")
    print("=================================================================")

    # Bot ko hamesha chalu rakhne ke liye idle() lagao
    await idle()

    # Shutdown hone par dono clients ko safely band karo
    print("[Shutdown] Stopping clients...")
    if ping_task:
        ping_task.cancel()
    try:
        await worker.flush_state()  # save the waiting queue so it comes back after the restart
    except Exception as e:
        print(f"[Shutdown Warning] flush_state: {e}")
    try:
        await db.close()  # stop background tasks + close the MongoDB connections
    except Exception as e:
        print(f"[Shutdown Warning] db.close: {e}")
    await user_app.stop()
    await bot_app.stop()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[Stopped] Bot manually band kiya gaya.")
