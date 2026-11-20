import asyncio
import sys
import aiohttp
from aiohttp import web
from pyrogram import Client, idle
from config import Config, validate_config
from database import db
from worker import worker
from commands import register_all_handlers


# =========================================================================
# 1. RENDER / KOYEB 24/7 KEEP-ALIVE WEB SERVER
# =========================================================================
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
        in_memory=True
    )

    user_app = Client(
        name="pro_automation_userbot",
        api_id=Config.API_ID,
        api_hash=Config.API_HASH,
        session_string=Config.STRING_SESSION,
        in_memory=True
    )

    # Step 4: Dono Clients (Bot + Userbot) ko start karo
    print("[Startup] Starting Controller Bot...")
    await bot_app.start()
    bot_me = await bot_app.get_me()
    print(f"[Startup] Controller Bot Ready: @{bot_me.username}")

    print("[Startup] Starting Automation Userbot (String Session)...")
    await user_app.start()
    user_me = await user_app.get_me()
    print(f"[Startup] Userbot Ready: {user_me.first_name} (ID: {user_me.id})")

    # Step 5: Private Telegram DB Channel se saara permanent data load karo
    print("[Startup] Loading Permanent Database from DB Channel...")
    await db.init_db(bot_app)

    # Step 6: Saare Admin Commands (/add_anime, /add_leech, /add_rename) register karo
    register_all_handlers(bot_app, user_app)
    print("[Startup] All Commands & Source Channel Watchers Registered!")

    # Step 7: Background Queue & Auto-Reply Worker chalu karo
    await worker.start_worker(user_app, bot_app)

    # Step 8: Owner ko Telegram par Startup Message bhejo
    try:
        await bot_app.send_message(
            Config.OWNER_ID,
            "🟢 **Bot & Userbot Restarted Successfully!**\n\n"
            f"🤖 **Controller Bot:** @{bot_me.username}\n"
            f"👤 **Userbot Account:** `{user_me.first_name}` (`{user_me.id}`)\n"
            f"🎬 **Loaded Anime Channels:** `{len(db.get_all_animes())}`\n"
            f"⚡ **Loaded Leech Groups:** `{len(db.get_leech_list())}`\n"
            f"🛠 **Loaded Rename Bots:** `{len(db.get_rename_list())}`\n\n"
            "Sab kuch 100% automatic chal raha hai! 🚀"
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
    await worker.flush_state()  # save the waiting queue so it comes back after the restart
    await user_app.stop()
    await bot_app.stop()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[Stopped] Bot manually band kiya gaya.")
