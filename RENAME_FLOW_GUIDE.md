# 🎬 Rename Flow Guide — Reze Uploader Bot

Ye guide batata hai ki button-wale Rename Bots (jaise **4gb Rename Bot**, **Tanjiro | AutoRename**) ke saath
bot ab kya karta hai, use kaise set karna hai, aur kuch atke to kahan dekhna hai.

---

## ⚡ Quick start (2 minute)

```text
/add_rename @4gb_Rename_Bot DIRECT      ← button-wale bot ke liye (DIRECT likhna kaafi hai)
/rename_mode video                      ← ya:  /rename_mode document
/rename_list                            ← check: bot save hua ya nahi
```

Bas. Ab 2nd ID (userbot) har video ke liye ye sab **khud** karta hai:

```text
1. Video rename bot ko bhejta hai
2. "File ready" card aata hai          →  ✏️ Rename  button dabata hai
3. Bot: "Send the new filename"        →  naya naam bhejta hai  (sirf EK baar)
4. "Choose the output format" aata hai →  📄 Document  ya  🎬 Video  dabata hai  (tera mode)
5. Renamed file wapas aati hai         →  bot use aage channel / post tak le jaata hai
```

---

## 🎬 Document ya Video? (naya "mode")

Rename bot jab puchhe *"Choose the output format"*, userbot wahi button dabata hai jo tune mode me rakha hai.
**Default = video.**

| Kaise badlein | Kya karna hai |
|---|---|
| Command | `/rename_mode video`  ·  `/rename_mode document` |
| Panel | `/rename_mode` (bina value) → **Leech & Rename** panel khulta hai → **🎬 Video** / **📄 Document** |
| Settings | Settings ke Queue/Gap/Retry wale page par **🎬 Rename Output** button (har tap par Video ⇄ Document) |
| Default (env) | `DEFAULT_RENAME_OUTPUT=video` ya `document` |

- Mode database me save hota hai → restart ke baad bhi wahi rehta hai. Command sirf owner chala sakta hai.
- **Video** = Telegram me video ki tarah (player wala preview). **Document** = file ke roop me (player wala preview nahi).
- Final upload me wahi type rehta hai jo rename bot ne wapas bheja — isliye mode seedha channel wali post ka type tay karta hai.
- Agar bot ne tera wala button diya hi nahi (sirf ek hi type offer kiya), to userbot doosra wala dabata hai — kaam rukta nahi.

---

## 🤖 Bot ke type

| Bot ka type | `/add_rename` | Userbot kya karta hai |
|---|---|---|
| **Button-wale** (File ready → Rename → naam → Document/Video) | `/add_rename @Bot DIRECT` | Poora flow upar wala (Rename tap, naam, Document/Video tap) |
| **Command-wale** (`/rename naya_naam` reply karke) | `/add_rename @Bot /rename` | Naam command me jaata hai; baad me sirf Document/Video tap |
| **Leech groups** | `/add_leech @Group /leech -n` | Jab leech bot "Choose output format" puchhe, wahi mode tap hota hai |

`DIRECT` ki jagah `BUTTONS`, `BUTTON`, `FLOW`, `AUTO` bhi chalta hai (matlab: koi `/command` mat bhejo).

---

## 🛡 Bot ke saath kya-kya sambhalta hai

- **Har button ek hi baar**: Telegram edits / duplicate updates bhejta hai — fir bhi naam ek baar jaata hai, button ek baar dabta hai.
- **Naam kabhi dobara nahi**: network error aaye tab bhi naam dubara nahi bhejta (warna file do baar rename hoti).
- **Purane cards ignore**: pichli video ke cards se aaj ki video confuse nahi hoti (parallel / sequential dono me).
- **"Time's Up" (60 sec window)**: 4gb bot ka *Try Again* khud dabata hai (max 2 baar), phir flow shuru se ek baar; fir bhi na bane to agla rename bot.
- **Fancy fonts / emoji / alag wording**: button **role** se pehchana jaata hai (Rename / Document / Video / Cancel / Try Again), file ke naam ke shabdon se nahi. "New name?", "Filename:", force-reply prompt — sab chalte hain.
- **Preview-card wale bots**: jo bot file ko preview ki tarah card ke saath bhejte hain, unka card "renamed file" nahi samjha jaata.
- **Progress posts** ("⏳ Processing… Join @channel") ko force-join ya error nahi samjhta; sachchi force-join wall / error par pehle jaisa behaviour.
- **Network hiccup / FloodWait**: button tap 3 baar tak retry hota hai.
- **Fail hone par alert** me ek line aati hai: `🔍 Last flow: …` (neeche dekho).

---

## 🔧 Settings (env / config.py)

| Variable | Default | Matlab |
|---|---|---|
| `DEFAULT_RENAME_OUTPUT` | `video` | Pehli baar kaunsa button dabe (baad me `/rename_mode` se badal sakta hai) |
| `FLOW_STEP_DELAY` | `1.5` | Har button tap se pehle kitne second ruke. Bot tez tap par ignore kare to `3` karo; `0` = turant |
| `RENAME_TIMEOUT` | `240` | Ek rename bot par kitne second wait (4 min). **Badi files / slow bot** ho to `600` jaisa rakho |

---

## 🔍 Kuch atke to — "Last flow" kaise padhein

Rename fail hone par alert me aisi line aati hai:

```text
🔍 Last flow: tap '✏️ Rename' > send new name | waiting for the Document / Video card | last bot message: "Send the new filename"
```

Format: **kya kiya gaya** | **kiska intezaar tha** | **bot ka aakhri message**.

| "waiting for …" | Matlab | Kya check karein |
|---|---|---|
| the 'File ready' card with a Rename button | Bot ne card bheja hi nahi | Bot ka username (`/rename_list`), bot chalu hai?, force-join / limit message to nahi? |
| the new-name prompt | Rename dab gaya, naam nahi maanga | Bot ka last message dekho — koi error / premium wall |
| the Document / Video card | Naam chala gaya, format card nahi aaya | `FLOW_STEP_DELAY` badhao; bot ka last message dekho |
| the renamed file | Format dab gaya, file wapas nahi aayi | Bot busy / badi file → `RENAME_TIMEOUT` badhao |

Console log me bhi dikhta hai:
`[Rename Flow | @Bot] tap '✏️ Rename'` … `[Rename Success | …] returned the renamed file! (flow: tap '🎬 Video')`

---

## 🧪 Tests

Tests me asli Telegram nahi lagta — fake rename bots hain (4gb jaisa flow, edit-style bot, duplicate updates,
slow answers, Time's Up, command bot, force-join wall, parallel episodes, etc.).

```bash
pip install pytest
python -m pytest tests -q          # ya:  python -m unittest discover -s tests
```

---

## 📁 Kaun si files badli

- **Naya:** `rename_flow.py` (flow ka dimaag), `tests/` (4 files), `RENAME_FLOW_GUIDE.md`
- **Badla:** `worker.py`, `config.py`, `database.py`, `pro_commands.py`, `commands.py`, `main.py`
- **Same:** `assets.py`, `buttons.py`, `parser.py`, `requirements.txt`, `storage.py`, `ui.py` — koi nayi library nahi chahiye.

---

## ✅ Pehli baar chalane ka tareeka

Real Telegram par sabse pehle **ek chhoti video / ek episode** chalao aur console me `[Rename Flow | …]` lines dekho.
Har rename bot ke apne words alag ho sakte hain — agar kisi bot par atke, to `🔍 Last flow:` wali line (aur bot ka
aakhri message) bhejo; usi se turant pata chal jaata hai ki kaunsa step miss hua.
