import os
from dotenv import load_dotenv


def _env_float(name: str, default: float) -> float:
    raw = (os.getenv(name) or "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        print(f"[Config Warning] {name}={raw!r} is not a valid number, using default {default}")
        return default


def _env_int(name: str, default: int) -> int:
    """Reads an integer env var safely (blank / invalid value -> default instead of crashing)."""
    raw = (os.getenv(name) or "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        print(f"[Config Warning] {name}={raw!r} is not a valid number, using default {default}")
        return default


# Agar local par .env file hai toh usko load karega
load_dotenv()


class Config:
    # =========================================================================
    # 1. TELEGRAM API & ACCOUNT CREDENTIALS (Sabse Zaroori Settings)
    # =========================================================================
    
    # my.telegram.org se mila hua API_ID (Yeh number me hota hai)
    API_ID = _env_int("API_ID", 0)
    
    # my.telegram.org se mila hua API_HASH
    API_HASH = os.getenv("API_HASH", "")
    
    # @BotFather se banaya hua normal Bot Token (Jahan tu commands dega)
    BOT_TOKEN = os.getenv("BOT_TOKEN", "")
    
    # Tere khareede hue Telegram Account ka Pyrogram/Pyrofork String Session
    # Yahi account Leech Group aur Rename Bot me jaakar auto-reply karega
    STRING_SESSION = os.getenv("STRING_SESSION", "")
    
    # Tera khud ka Telegram User ID (Taaki tere alawa koi aur bot use na kar sake)
    OWNER_ID = _env_int("OWNER_ID", 0)

    # =========================================================================
    # 2. PERMANENT DATABASE SETTINGS (0% Data Loss)
    # =========================================================================
    
    # Ek Private Telegram Channel bana kar usme Apne Bot aur Userbot dono ko Admin bana de.
    # Us channel ki ID (-100xxxxxxxxxx) yahan daal. Bot apni saari settings is channel me Pin karke save rakhega!
    DB_CHANNEL_ID = _env_int("DB_CHANNEL_ID", 0)
    
    # MongoDB (recommended): the bot keeps ALL settings here. You can add MANY clusters so it never gets full:
    #   MONGO_URI, MONGO_URI_2, MONGO_URI_3 ... (one per env var)  or  MONGO_URIS="uri1,uri2,uri3"
    # Every change is mirrored to all clusters; a full / dead cluster is skipped automatically.
    MONGO_URI = os.getenv("MONGO_URI", "")
    MONGO_DB_NAME = (os.getenv("MONGO_DB_NAME", "") or "flyton_bot").strip()

    # Telegram DB-channel JSON backup (the DB channel is ALWAYS still used to keep thumbnails / pictures / stickers).
    #   auto   = with MongoDB: backup every TG_DB_SYNC_INTERVAL seconds only (fast, no FloodWait). Without MongoDB: on every save.
    #   always = back up on every save (old behaviour) | off = never back up settings to Telegram
    TG_DB_SYNC = (os.getenv("TG_DB_SYNC", "auto") or "auto").strip().lower()
    TG_DB_SYNC_INTERVAL = _env_int("TG_DB_SYNC_INTERVAL", 900)

    @staticmethod
    def mongo_uris() -> list:
        """All MongoDB URIs from the environment (MONGO_URI, MONGO_URI_2..9, MONGO_URIS), no duplicates."""
        raw = []
        for name in ("MONGO_URI", "MONGODB_URI", "MONGO_URL") + tuple(f"MONGO_URI_{i}" for i in range(1, 10)):
            raw.append(os.getenv(name, ""))
        raw.extend((os.getenv("MONGO_URIS", "") or "").replace(",", " ").split())
        out = []
        for item in raw:
            item = (item or "").strip().strip('"').strip("'")
            if item.lower().startswith(("mongodb://", "mongodb+srv://")) and item not in out:
                out.append(item)
        return out

    # =========================================================================
    # 3. DEFAULT RENAME & CAPTION SETTINGS
    # =========================================================================
    
    # File rename hone ke baad last me jo tera default tag lagega (Isse bot se /set_tag se bhi badal sakta hai)
    DEFAULT_TAG = os.getenv("DEFAULT_TAG", "@Reze_Anime_Hindi")
    
    # Target channel me video daalte waqt caption kaisa rakhna hai:
    # "clean" = Rename bot ka kachra caption hata kar sirf saaf file name likhega
    # "empty" = Bilkul khali caption bhejega (Agar tere channel me pehle se alag Auto-Caption bot laga hai)
    DEFAULT_CAPTION_MODE = os.getenv("DEFAULT_CAPTION_MODE", "clean")

    # Rename / Leech bots jab "Choose the output format: [Document] [Video]" puchte hain, userbot kaunsa button dabaye?
    # "video"    = Video button (streamable)           "document" = Document button (file)
    # Bot ke andar /rename_mode ya Leech & Rename panel se kabhi bhi badal sakta hai (wahi setting sabse upar rahegi).
    DEFAULT_RENAME_OUTPUT = (os.getenv("DEFAULT_RENAME_OUTPUT", "video") or "video").strip().lower()

    # =========================================================================
    # 4. AUTO-FALLBACK & ANTI-BAN TIMERS (Pro Safety Settings)
    # =========================================================================
    
    # Leech Group #1 me kitne second wait kare (Default: 360 sec = 6 minute)
    # Agar 6 minute me leech nahi hua ya bot busy hai, toh automatic Leech Group #2 me chala jayega
    LEECH_TIMEOUT = _env_int("LEECH_TIMEOUT", 360)
    
    # Public Rename Bot #1 me kitne second wait kare (Default: 240 sec = 4 minute)
    # Agar 4 minute me rename hokar video wapas nahi aayi, toh automatic Rename Bot #2 me chala jayega
    RENAME_TIMEOUT = _env_int("RENAME_TIMEOUT", 240)
    
    # Leech Group me file bhejne ke kitne second baad uspar Reply maare (Safe: 3 seconds)
    REPLY_DELAY = _env_int("REPLY_DELAY", 3)

    # Rename bot ke button-flow me ("File ready" -> Rename -> naam -> Document/Video) har button dabane se pehle
    # kitne second ruke (Safe: 1.5 seconds). 0 = turant dabaye.
    FLOW_STEP_DELAY = _env_float("FLOW_STEP_DELAY", 1.5)

    # Ek video poori upload hone ke baad agali video shuru karne ke beech ka gap (Anti-FloodWait Shield)
    QUEUE_COOLDOWN = _env_int("QUEUE_COOLDOWN", 5)

    # =========================================================================
    # 5. RENDER / KOYEB 24/7 WEB SERVER PORT
    # =========================================================================
    
    # Render aur Koyeb par bot ko 24/7 zinda rakhne ke liye Port number
    PORT = _env_int("PORT", 8080)

    # =========================================================================
    # 6. BUTTON COLOUR ENGINE
    # =========================================================================

    # auto  = real Telegram button colours if the library supports it, else emoji colours (🔴🟢🔵)
    # native = force real colours | emoji = force emoji colours
    BUTTON_STYLE_MODE = (os.getenv("BUTTON_STYLE_MODE", "auto") or "auto").strip().lower()

    # Time zone used for Quiet Hours + Daily Report (hours from UTC; India = 5.5)
    TZ_OFFSET_HOURS = _env_float("TZ_OFFSET_HOURS", 5.5)

    # Optional keep-alive for Render free plan: set SELF_PING=true (uses RENDER_EXTERNAL_URL automatically)
    SELF_PING = (os.getenv("SELF_PING", "false") or "false").strip().lower() in ("1", "true", "yes", "on")
    SELF_PING_URL = (os.getenv("SELF_PING_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip()

    # =========================================================================
    # 7. SPEED (no more hanging buttons) & LOOK
    # =========================================================================

    # How many Telegram updates (commands / button taps) the bot may process AT THE SAME TIME.
    # Pyrogram's default is only ~8 on a small server: a few slow actions then make every other button look dead.
    # 32 is a safe default (these tasks mostly wait for the network, they cost almost no CPU). Allowed: 8 - 64.
    HANDLER_WORKERS = max(8, min(64, _env_int("HANDLER_WORKERS", 32)))

    # Boxed small-caps look ("ᴀɴɪᴍᴇ ᴅᴇᴛᴀɪʟꜱ" inside quote boxes) for every message of the controller bot.
    # true = on (default) | false = old plain look. Can also be switched inside the bot (Settings panel).
    FANCY_UI = (os.getenv("FANCY_UI", "true") or "true").strip().lower() not in ("0", "false", "no", "off")


# Validation Check: Start hone se pehle check karega ki koi zaroori token chhoot toh nahi gaya
def validate_config():
    missing = []
    if not Config.API_ID:
        missing.append("API_ID")
    if not Config.API_HASH:
        missing.append("API_HASH")
    if not Config.BOT_TOKEN:
        missing.append("BOT_TOKEN")
    if not Config.STRING_SESSION:
        missing.append("STRING_SESSION")
    if not Config.OWNER_ID:
        missing.append("OWNER_ID")
    if not Config.DB_CHANNEL_ID:
        missing.append("DB_CHANNEL_ID")
    return missing
