import asyncio
import html
import logging
import os
import random
import sqlite3
import time

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    PreCheckoutQuery,
    KeyboardButton,
    LabeledPrice,
    Message,
    ReplyKeyboardMarkup,
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
PROVIDER_TOKEN = os.getenv("PROVIDER_TOKEN", "")  # Click/Payme token from @BotFather -> Payments
DB_PATH = "smo.db"

# ----------------------------------------------------------------- database
db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.executescript(
    """
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT, name TEXT,
    balance INTEGER DEFAULT 0, last_daily INTEGER DEFAULT 0, joined INTEGER);
CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, reward INTEGER,
    link TEXT, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS claims(id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER, user_id INTEGER,
    status TEXT DEFAULT 'pending', UNIQUE(task_id, user_id));
CREATE TABLE IF NOT EXISTS auctions(id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, descr TEXT,
    status TEXT DEFAULT 'open', winner INTEGER);
CREATE TABLE IF NOT EXISTS bids(auction_id INTEGER, user_id INTEGER, amount INTEGER,
    PRIMARY KEY(auction_id, user_id));
CREATE TABLE IF NOT EXISTS shop(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, price INTEGER, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS packs(id INTEGER PRIMARY KEY AUTOINCREMENT, coins INTEGER, price INTEGER, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS payments(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, pack_id INTEGER,
    file_id TEXT, status TEXT DEFAULT 'pending');
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS admins(id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS promos(code TEXT PRIMARY KEY, coins INTEGER, expires INTEGER DEFAULT 0,
    max_uses INTEGER DEFAULT 0, uses INTEGER DEFAULT 0, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS promo_uses(code TEXT, user_id INTEGER, PRIMARY KEY(code, user_id));
CREATE TABLE IF NOT EXISTS tariffs(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, price INTEGER,
    per_tap INTEGER, active INTEGER DEFAULT 1);
"""
)
for _ddl in (
    "ALTER TABLE auctions ADD COLUMN ends_at INTEGER DEFAULT 0",
    "ALTER TABLE users ADD COLUMN per_tap INTEGER DEFAULT 1",
    "ALTER TABLE users ADD COLUMN tap_day INTEGER DEFAULT 0",
    "ALTER TABLE users ADD COLUMN tap_count INTEGER DEFAULT 0",
    "ALTER TABLE users ADD COLUMN banned INTEGER DEFAULT 0",
    "ALTER TABLE users ADD COLUMN tap_limit INTEGER DEFAULT 0",
    "ALTER TABLE users ADD COLUMN ref_by INTEGER DEFAULT 0",
    "ALTER TABLE tariffs ADD COLUMN daily_limit INTEGER DEFAULT 0",
):
    try:
        db.execute(_ddl)
    except sqlite3.OperationalError:
        pass  # column already exists
db.commit()


def run(sql, args=()):
    cur = db.execute(sql, args)
    db.commit()
    return cur


def one(sql, args=()):
    return db.execute(sql, args).fetchone()


def many(sql, args=()):
    return db.execute(sql, args).fetchall()


def get_setting(key, default=""):
    r = one("SELECT value FROM settings WHERE key=?", (key,))
    return r["value"] if r else default


def set_setting(key, value):
    run("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, str(value)))


# Defaults (admin can change them with /setcard and /setdaily)
if not get_setting("card_number"):
    set_setting("card_number", "4073420077528242")
if not get_setting("card_owner"):
    set_setting("card_owner", "R.Nemat")
if not get_setting("daily"):
    set_setting("daily", "200")
if not get_setting("tap_limit"):
    set_setting("tap_limit", "100")
if get_setting("btn_ref") == "":
    set_setting("btn_ref", "0")  # referral is OFF by default
if get_setting("ref_bonus") == "":
    set_setting("ref_bonus", "0")  # no bonus until admin sets it


def touch(u):
    run(
        "INSERT OR IGNORE INTO users(id,username,name,balance,last_daily,joined) VALUES(?,?,?,0,0,?)",
        (u.id, u.username, u.full_name, int(time.time())),
    )
    run("UPDATE users SET username=?, name=? WHERE id=?", (u.username, u.full_name, u.id))
    return one("SELECT * FROM users WHERE id=?", (u.id,))


def balance(uid):
    return one("SELECT balance FROM users WHERE id=?", (uid,))["balance"]


def add_balance(uid, amount):
    run("UPDATE users SET balance = balance + ? WHERE id=?", (amount, uid))


def who(uid):
    r = one("SELECT * FROM users WHERE id=?", (uid,))
    if not r:
        return str(uid)
    uname = f" (@{r['username']})" if r["username"] else ""
    return f'<a href="tg://user?id={uid}">{html.escape(r["name"] or str(uid))}</a>{uname} [<code>{uid}</code>]'


def all_admins():
    return ADMIN_IDS | {r["id"] for r in many("SELECT id FROM admins")}


def is_admin(uid):
    return uid in all_admins()


# ------------------------------------------------------------------ helpers
# Every menu button is a feature that the admin can switch on/off (/buttons)
BTN = {
    "balance": "💰 Balans",
    "daily": "🎁 Kunlik bonus",
    "tap": "👆 Bosish",
    "tariffs": "⚡ Tariflar",
    "tasks": "📝 Vazifalar",
    "auction": "🔨 Auksion",
    "shop": "🛒 Do'kon",
    "buy": "💳 Coin sotib olish",
    "promo": "🎟 Promokod",
    "ref": "👥 Do'stlarni taklif qilish",
    "rating": "🏆 Reyting",
}
# callback prefix -> feature key (so disabled features also stop working from old messages)
CB_FEAT = {"tap": "tap", "tar:": "tariffs", "task:": "tasks", "bid:": "auction", "buy:": "shop", "pay:": "buy"}


def feature_on(key):
    return get_setting("btn_" + key, "1") == "1"


def main_menu(uid=None):
    labels = [BTN[k] for k in BTN if feature_on(k)]
    rows = [[KeyboardButton(text=t) for t in labels[i : i + 2]] for i in range(0, len(labels), 2)]
    if uid and is_admin(uid):
        rows.append([KeyboardButton(text="🛠 Admin")])
    if not rows:
        rows = [[KeyboardButton(text="/start")]]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


_member_cache = {}


async def is_member(bot, uid):
    ch = get_setting("channel", "")
    if not ch or is_admin(uid):
        return True
    if _member_cache.get(uid, 0) > time.time():
        return True
    try:
        cm = await bot.get_chat_member(ch, uid)
        ok = cm.status in ("member", "administrator", "creator")
    except Exception as e:  # bot is not admin in the channel, wrong name, etc.
        logging.warning("channel check failed: %s", e)
        return True
    if ok:
        _member_cache[uid] = time.time() + 300
    return ok


def join_kb():
    ch = get_setting("channel", "").lstrip("@")
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📢 Kanalga o'tish", url=f"https://t.me/{ch}")],
            [InlineKeyboardButton(text="✅ Tekshirish", callback_data="chk")],
        ]
    )


async def send_home(msg, user):
    name = html.escape(user.full_name)
    text = (
        get_setting("welcome")
        or "Salom, <b>{name}</b>! 👋\n<b>SMO Coin</b> auksion botiga xush kelibsiz.\n"
        "Tanga yig'ing, vazifalar bajaring va auksionda yuting!"
    ).replace("{name}", name)
    bg = get_setting("bg_photo")
    if bg:
        try:
            return await msg.answer_photo(bg, caption=text, reply_markup=main_menu(user.id))
        except Exception as e:
            logging.warning("background photo failed: %s", e)
    await msg.answer(text, reply_markup=main_menu(user.id))


def kb(rows):
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows]
    )


async def notify_admins(bot: Bot, text, markup=None, photo=None):
    for aid in all_admins():
        try:
            if photo:
                await bot.send_photo(aid, photo, caption=text, reply_markup=markup)
            else:
                await bot.send_message(aid, text, reply_markup=markup)
        except Exception as e:  # admin may not have started the bot
            logging.warning("admin notify failed %s: %s", aid, e)


class Bid(StatesGroup):
    amount = State()


class Pay(StatesGroup):
    receipt = State()


class Promo(StatesGroup):
    code = State()


router = Router()


class GateMW(BaseMiddleware):
    """Ban check, disabled-feature check and required-channel check. Admins bypass everything."""

    async def __call__(self, handler, event, data):
        u = data.get("event_from_user")
        if not u or is_admin(u.id):
            return await handler(event, data)
        r = one("SELECT banned FROM users WHERE id=?", (u.id,))
        if r and r["banned"]:
            return None
        bot = data["bot"]
        if isinstance(event, Message):
            text = event.text or ""
            if text.startswith("/start") or event.successful_payment:
                return await handler(event, data)
            for key, label in BTN.items():
                if text == label and not feature_on(key):
                    await event.answer("⛔ Bu bo'lim vaqtincha o'chirilgan.", reply_markup=main_menu(u.id))
                    return None
            if not await is_member(bot, u.id):
                await event.answer("📢 Botdan foydalanish uchun avval kanalimizga a'zo bo'ling:", reply_markup=join_kb())
                return None
        elif isinstance(event, CallbackQuery):
            d = event.data or ""
            if d == "chk":
                return await handler(event, data)
            for prefix, key in CB_FEAT.items():
                if d.startswith(prefix) and not feature_on(key):
                    await event.answer("⛔ Bu bo'lim vaqtincha o'chirilgan.", show_alert=True)
                    return None
            if not await is_member(bot, u.id):
                await event.answer("📢 Avval kanalga a'zo bo'ling", show_alert=True)
                return None
        return await handler(event, data)


router.message.outer_middleware(GateMW())
router.callback_query.outer_middleware(GateMW())

# --------------------------------------------------------------------- user
@router.message(CommandStart())
async def start(m: Message, command: CommandObject, state: FSMContext, bot: Bot):
    await state.clear()
    uid = m.from_user.id
    existed = one("SELECT 1 FROM users WHERE id=?", (uid,))
    touch(m.from_user)
    # The very first person who starts the bot becomes admin (only if no admin is set yet)
    if not all_admins():
        run("INSERT OR IGNORE INTO admins(id) VALUES(?)", (uid,))
        await m.answer("👑 Siz botga birinchi kirgansiz, shuning uchun admin bo'ldingiz. Buyruqlar: /admin")
    # Referral (only when the admin turned it on and set a bonus)
    arg = command.args or ""
    if not existed and arg.startswith("ref_") and arg[4:].isdigit() and feature_on("ref"):
        rid = int(arg[4:])
        if rid != uid and one("SELECT 1 FROM users WHERE id=?", (rid,)):
            run("UPDATE users SET ref_by=? WHERE id=?", (rid, uid))
            bonus = int(get_setting("ref_bonus", "0"))
            if bonus > 0:
                add_balance(rid, bonus)
                try:
                    await bot.send_message(rid, f"👥 Do'stingiz qo'shildi! +{bonus} coin")
                except Exception:
                    pass
    if not await is_member(bot, uid):
        return await m.answer("📢 Botdan foydalanish uchun avval kanalimizga a'zo bo'ling:", reply_markup=join_kb())
    await send_home(m, m.from_user)


@router.callback_query(F.data == "chk")
async def check_channel(c: CallbackQuery, bot: Bot):
    _member_cache.pop(c.from_user.id, None)
    if await is_member(bot, c.from_user.id):
        await c.answer("✅ Rahmat!")
        await send_home(c.message, c.from_user)
    else:
        await c.answer("Siz hali kanalga a'zo emassiz", show_alert=True)


@router.message(F.text == "🎟 Promokod")
async def promo_ask(m: Message, state: FSMContext):
    touch(m.from_user)
    await state.set_state(Promo.code)
    await m.answer("🎟 4 raqamli promokodni kiriting:")


@router.message(Promo.code)
async def promo_enter(m: Message, state: FSMContext):
    code = (m.text or "").strip()
    await state.clear()
    if not (code.isdigit() and len(code) == 4):
        return await m.answer("❌ Promokod 4 ta raqamdan iborat bo'lishi kerak.")
    p = one("SELECT * FROM promos WHERE code=? AND active=1", (code,))
    if not p:
        return await m.answer("❌ Bunday promokod yo'q.")
    if p["expires"] and p["expires"] <= int(time.time()):
        return await m.answer("⌛ Bu promokodning muddati tugagan.")
    if p["max_uses"] and p["uses"] >= p["max_uses"]:
        return await m.answer("😔 Bu promokod limiti tugagan.")
    try:
        run("INSERT INTO promo_uses(code,user_id) VALUES(?,?)", (code, m.from_user.id))
    except sqlite3.IntegrityError:
        return await m.answer("Siz bu promokodni allaqachon ishlatgansiz.")
    run("UPDATE promos SET uses=uses+1 WHERE code=?", (code,))
    add_balance(m.from_user.id, p["coins"])
    await m.answer(f"✅ Promokod qabul qilindi! +{p['coins']} coin. Balans: <b>{balance(m.from_user.id)}</b>")


@router.message(F.text == "👥 Do'stlarni taklif qilish")
async def ref_info(m: Message, bot: Bot):
    u = touch(m.from_user)
    me = await bot.get_me()
    n = one("SELECT COUNT(*) c FROM users WHERE ref_by=?", (u["id"],))["c"]
    bonus = int(get_setting("ref_bonus", "0"))
    text = f"👥 Do'stlaringizni taklif qiling!\n🔗 Havolangiz:\nhttps://t.me/{me.username}?start=ref_{u['id']}\n\nTaklif qilganlar: {n}"
    if bonus:
        text += f"\n🎁 Har bir do'st uchun: {bonus} coin"
    await m.answer(text)


@router.message(F.text == "💰 Balans")
async def bal(m: Message):
    u = touch(m.from_user)
    await m.answer(f"💰 Balansingiz: <b>{u['balance']}</b> SMO coin\n🆔 ID: <code>{u['id']}</code>")


@router.message(F.text == "🎁 Kunlik bonus")
async def daily(m: Message):
    u = touch(m.from_user)
    amount = int(get_setting("daily", "200"))
    left = u["last_daily"] + 86400 - int(time.time())
    if left > 0:
        await m.answer(f"⏳ Keyingi bonus {left // 3600} soat {(left % 3600) // 60} daqiqadan keyin.")
        return
    add_balance(u["id"], amount)
    run("UPDATE users SET last_daily=? WHERE id=?", (int(time.time()), u["id"]))
    await m.answer(f"🎁 +{amount} coin qo'shildi! Balans: <b>{balance(u['id'])}</b>")


@router.message(F.text == "🏆 Reyting")
async def top(m: Message):
    rows = many("SELECT * FROM users ORDER BY balance DESC LIMIT 10")
    text = "🏆 <b>Top 10</b>\n\n" + "\n".join(
        f"{i}. {html.escape(r['name'] or str(r['id']))} — {r['balance']}" for i, r in enumerate(rows, 1)
    )
    await m.answer(text)


# -------------------------------------------------------------------- tasks
@router.message(F.text == "📝 Vazifalar")
async def tasks(m: Message):
    u = touch(m.from_user)
    rows = many(
        "SELECT * FROM tasks WHERE active=1 AND id NOT IN (SELECT task_id FROM claims WHERE user_id=?)",
        (u["id"],),
    )
    if not rows:
        await m.answer("Hozircha yangi vazifa yo'q.")
        return
    for t in rows:
        link = f"\n🔗 {html.escape(t['link'])}" if t["link"] else ""
        await m.answer(
            f"📝 <b>{html.escape(t['title'])}</b>{link}\n🎯 Mukofot: {t['reward']} coin",
            reply_markup=kb([[("✅ Bajardim", f"task:{t['id']}")]]),
        )


@router.callback_query(F.data.startswith("task:"))
async def task_done(c: CallbackQuery, bot: Bot):
    u = touch(c.from_user)
    tid = int(c.data.split(":")[1])
    t = one("SELECT * FROM tasks WHERE id=? AND active=1", (tid,))
    if not t:
        await c.answer("Vazifa topilmadi", show_alert=True)
        return
    try:
        cur = run("INSERT INTO claims(task_id,user_id) VALUES(?,?)", (tid, u["id"]))
    except sqlite3.IntegrityError:
        await c.answer("Siz allaqachon yuborgansiz", show_alert=True)
        return
    await c.message.edit_text(c.message.html_text + "\n\n⏳ Admin tekshirmoqda...")
    await notify_admins(
        bot,
        f"📝 Vazifa tekshiruvi\n{who(u['id'])}\nVazifa: <b>{html.escape(t['title'])}</b> ({t['reward']} coin)",
        kb([[("✅ Tasdiqlash", f"cl:ok:{cur.lastrowid}"), ("❌ Rad", f"cl:no:{cur.lastrowid}")]]),
    )
    await c.answer("Adminga yuborildi")


@router.callback_query(F.data.startswith("cl:"))
async def claim_review(c: CallbackQuery, bot: Bot):
    if not is_admin(c.from_user.id):
        return await c.answer()
    _, act, cid = c.data.split(":")
    cl = one("SELECT * FROM claims WHERE id=? AND status='pending'", (int(cid),))
    if not cl:
        return await c.answer("Allaqachon ko'rib chiqilgan", show_alert=True)
    t = one("SELECT * FROM tasks WHERE id=?", (cl["task_id"],))
    if act == "ok":
        run("UPDATE claims SET status='ok' WHERE id=?", (cl["id"],))
        add_balance(cl["user_id"], t["reward"])
        await bot.send_message(cl["user_id"], f"✅ Vazifa tasdiqlandi! +{t['reward']} coin")
    else:
        run("UPDATE claims SET status='no' WHERE id=?", (cl["id"],))
        await bot.send_message(cl["user_id"], "❌ Vazifa rad etildi.")
    await c.message.edit_text(c.message.html_text + f"\n\n{'✅ Tasdiqlandi' if act == 'ok' else '❌ Rad etildi'}")


# ------------------------------------------------------------------ auction
def left_text(ts):
    if not ts:
        return "admin yopadi"
    s = ts - int(time.time())
    if s <= 0:
        return "tugadi"
    d, r = divmod(s, 86400)
    h, r = divmod(r, 3600)
    return f"{d} kun {h} soat {r // 60} daqiqa" if d else f"{h} soat {r // 60} daqiqa"


def auction_text(a):
    top_bid = one("SELECT * FROM bids WHERE auction_id=? ORDER BY amount DESC LIMIT 1", (a["id"],))
    leader = f"\n👑 Hozir yetakchi: <b>{top_bid['amount']}</b> coin" if top_bid else "\nHali stavka yo'q."
    descr = f"\n{html.escape(a['descr'])}" if a["descr"] else ""
    return (
        f"🔨 <b>#{a['id']} {html.escape(a['title'])}</b>{descr}{leader}"
        f"\n⏰ Qolgan vaqt: {left_text(a['ends_at'])}"
        "\n⚠️ Faqat eng ko'p coin qo'ygan yutadi, qolganlarning coini qaytarilmaydi."
    )


# ------------------------------------------------------------ tap / tariffs
def global_limit():
    return int(get_setting("tap_limit", "100"))


def tap_state(u):
    today = int(time.time() // 86400)
    count = u["tap_count"] if u["tap_day"] == today else 0
    limit = u["tap_limit"] or global_limit()  # a tariff can raise the daily limit (e.g. 6000)
    return today, count, limit


def tap_text(uid, per, count, limit):
    return (
        f"👆 <b>Bosish</b>\n+{per} coin / bosish\n"
        f"Bugun: {count}/{limit}\n💰 Balans: <b>{balance(uid)}</b>"
    )


@router.message(F.text == "👆 Bosish")
async def tap(m: Message):
    u = touch(m.from_user)
    _, count, limit = tap_state(u)
    per = u["per_tap"] or 1
    await m.answer(tap_text(u["id"], per, count, limit), reply_markup=kb([[(f"👆 +{per}", "tap")]]))


@router.callback_query(F.data == "tap")
async def tap_press(c: CallbackQuery):
    u = touch(c.from_user)
    today, count, limit = tap_state(u)
    per = u["per_tap"] or 1
    if count >= limit:
        return await c.answer(f"Bugungi limit tugadi ({limit} ta). Ertaga qaytib keling yoki ⚡ Tariflarni ko'ring.", show_alert=True)
    add_balance(u["id"], per)
    run("UPDATE users SET tap_day=?, tap_count=? WHERE id=?", (today, count + 1, u["id"]))
    await c.answer()
    try:
        await c.message.edit_text(tap_text(u["id"], per, count + 1, limit), reply_markup=kb([[(f"👆 +{per}", "tap")]]))
    except Exception:
        pass


@router.message(F.text == "⚡ Tariflar")
async def tariffs(m: Message):
    u = touch(m.from_user)
    rows = many("SELECT * FROM tariffs WHERE active=1 ORDER BY price")
    if not rows:
        return await m.answer("Hozircha tariflar yo'q.")
    await m.answer(
        f"⚡ <b>Tariflar</b>\nHozirgi tarifingiz: <b>1 bosishda {u['per_tap'] or 1} coin, kuniga {u['tap_limit'] or global_limit()} ta bosish</b>\n"
        "Sotib olish uchun tanlang:",
        reply_markup=kb(
            [
                [(f"{r['name']}: {r['per_tap']} coin × {r['daily_limit'] or global_limit()}/kun — {r['price']} coin", f"tar:{r['id']}")]
                for r in rows
            ]
        ),
    )


@router.callback_query(F.data.startswith("tar:"))
async def buy_tariff(c: CallbackQuery):
    u = touch(c.from_user)
    t = one("SELECT * FROM tariffs WHERE id=? AND active=1", (int(c.data.split(":")[1]),))
    if not t:
        return await c.answer("Topilmadi", show_alert=True)
    cur_per = u["per_tap"] or 1
    cur_lim = u["tap_limit"] or global_limit()
    new_lim = t["daily_limit"] or global_limit()
    if cur_per >= t["per_tap"] and cur_lim >= new_lim:
        return await c.answer("Sizda bu yoki undan yuqori tarif bor", show_alert=True)
    if u["balance"] < t["price"]:
        return await c.answer("❌ Balans yetarli emas", show_alert=True)
    add_balance(u["id"], -t["price"])
    run(
        "UPDATE users SET per_tap=?, tap_limit=? WHERE id=?",
        (max(cur_per, t["per_tap"]), max(cur_lim, new_lim), u["id"]),
    )
    await c.message.answer(
        f"✅ <b>{html.escape(t['name'])}</b> yoqildi! 1 bosishda {max(cur_per, t['per_tap'])} coin, kuniga {max(cur_lim, new_lim)} ta bosish."
    )
    await c.answer()


async def finalize_auction(bot: Bot, aid: int):
    a = one("SELECT * FROM auctions WHERE id=? AND status='open'", (aid,))
    if not a:
        return None
    bids = many("SELECT * FROM bids WHERE auction_id=? ORDER BY amount DESC", (aid,))
    if not bids:
        run("UPDATE auctions SET status='closed' WHERE id=?", (aid,))
        await notify_admins(bot, f"🏁 Auksion #{aid} ({html.escape(a['title'])}) stavkasiz yopildi.")
        return "Stavka bo'lmagan, auksion yopildi."
    win = bids[0]
    run("UPDATE auctions SET status='closed', winner=? WHERE id=?", (win["user_id"], aid))
    try:
        await bot.send_message(
            win["user_id"],
            f"🎉 Tabriklaymiz! Siz <b>{html.escape(a['title'])}</b> auksionini {win['amount']} coin bilan yutdingiz!\n"
            "Admin siz bilan tez orada bog'lanadi.",
        )
    except Exception:
        pass
    for b in bids[1:]:
        try:
            await bot.send_message(
                b["user_id"],
                f"Auksion #{aid} ({html.escape(a['title'])}) yakunlandi. Afsuski yutmadingiz (g'olib {win['amount']} coin qo'ygan).",
            )
        except Exception:
            pass
    summary = f"🏁 Auksion #{aid} ({html.escape(a['title'])}) tugadi.\nG'olib: {who(win['user_id'])} — {win['amount']} coin"
    await notify_admins(bot, summary)
    return summary


async def auction_watcher(bot: Bot):
    while True:
        try:
            for a in many("SELECT id FROM auctions WHERE status='open' AND ends_at>0 AND ends_at<=?", (int(time.time()),)):
                await finalize_auction(bot, a["id"])
        except Exception:
            logging.exception("auction watcher")
        await asyncio.sleep(15)


@router.message(F.text == "🔨 Auksion")
async def auctions(m: Message):
    touch(m.from_user)
    rows = many("SELECT * FROM auctions WHERE status='open'")
    if not rows:
        await m.answer("Hozircha faol auksion yo'q.")
        return
    for a in rows:
        mine = one("SELECT amount FROM bids WHERE auction_id=? AND user_id=?", (a["id"], m.from_user.id))
        extra = f"\n💼 Sizning stavkangiz: {mine['amount']}" if mine else ""
        await m.answer(auction_text(a) + extra, reply_markup=kb([[("💸 Stavka qo'yish", f"bid:{a['id']}")]]))


@router.callback_query(F.data.startswith("bid:"))
async def bid_start(c: CallbackQuery, state: FSMContext):
    touch(c.from_user)
    aid = int(c.data.split(":")[1])
    if not one("SELECT 1 FROM auctions WHERE id=? AND status='open'", (aid,)):
        return await c.answer("Auksion yopilgan", show_alert=True)
    await state.set_state(Bid.amount)
    await state.update_data(aid=aid)
    await c.message.answer(
        f"Qancha coin qo'shmoqchisiz? Balans: {balance(c.from_user.id)}\n"
        "(Kiritilgan coin stavkangizga qo'shiladi. Yutmasangiz coin qaytarilmaydi!)"
    )
    await c.answer()


@router.message(Bid.amount)
async def bid_amount(m: Message, state: FSMContext, bot: Bot):
    if not (m.text or "").isdigit() or int(m.text) <= 0:
        return await m.answer("Musbat butun son kiriting yoki /start bosing.")
    add = int(m.text)
    data = await state.get_data()
    aid = data["aid"]
    a = one("SELECT * FROM auctions WHERE id=? AND status='open'", (aid,))
    if not a or (a["ends_at"] and a["ends_at"] <= int(time.time())):
        await state.clear()
        return await m.answer("Auksion yopilgan.")
    if balance(m.from_user.id) < add:
        return await m.answer("❌ Balans yetarli emas.")
    mine = one("SELECT amount FROM bids WHERE auction_id=? AND user_id=?", (aid, m.from_user.id))
    total = (mine["amount"] if mine else 0) + add
    others = one(
        "SELECT MAX(amount) AS mx FROM bids WHERE auction_id=? AND user_id<>?", (aid, m.from_user.id)
    )["mx"] or 0
    if total <= others:
        return await m.answer(f"❌ Yetarli emas. Umumiy stavka kamida {others + 1} bo'lishi kerak (hozir {total}).")
    prev = one("SELECT user_id FROM bids WHERE auction_id=? ORDER BY amount DESC LIMIT 1", (aid,))
    add_balance(m.from_user.id, -add)
    run(
        "INSERT INTO bids(auction_id,user_id,amount) VALUES(?,?,?) "
        "ON CONFLICT(auction_id,user_id) DO UPDATE SET amount=?",
        (aid, m.from_user.id, total, total),
    )
    await state.clear()
    await m.answer(f"✅ Stavka qabul qilindi. Umumiy stavkangiz: <b>{total}</b>. Balans: {balance(m.from_user.id)}")
    if prev and prev["user_id"] != m.from_user.id:
        try:
            await bot.send_message(
                prev["user_id"],
                f"⚠️ Auksion #{aid} ({html.escape(a['title'])}): stavkangiz o'tib ketildi! Yangi yetakchi stavkasi: {total} coin.",
            )
        except Exception:
            pass


# --------------------------------------------------------------------- shop
@router.message(F.text == "🛒 Do'kon")
async def shop(m: Message):
    touch(m.from_user)
    rows = many("SELECT * FROM shop WHERE active=1 ORDER BY price")
    if not rows:
        await m.answer("Do'kon hozircha bo'sh.")
        return
    await m.answer(
        "🛒 <b>Do'kon</b> — sotib olish uchun tanlang:",
        reply_markup=kb([[(f"{r['name']} — {r['price']} coin", f"buy:{r['id']}")] for r in rows]),
    )


@router.callback_query(F.data.startswith("buy:"))
async def buy(c: CallbackQuery, bot: Bot):
    u = touch(c.from_user)
    item = one("SELECT * FROM shop WHERE id=? AND active=1", (int(c.data.split(":")[1]),))
    if not item:
        return await c.answer("Topilmadi", show_alert=True)
    if u["balance"] < item["price"]:
        return await c.answer("❌ Balans yetarli emas", show_alert=True)
    add_balance(u["id"], -item["price"])
    await c.message.answer(f"✅ <b>{html.escape(item['name'])}</b> sotib olindi. Admin tez orada yetkazadi.")
    await notify_admins(bot, f"🛒 Yangi buyurtma\n{who(u['id'])}\nMahsulot: <b>{html.escape(item['name'])}</b> ({item['price']} coin)")
    await c.answer()


# ----------------------------------------------------------------- payments
@router.message(F.text == "💳 Coin sotib olish")
async def packs(m: Message):
    touch(m.from_user)
    rows = many("SELECT * FROM packs WHERE active=1 ORDER BY price")
    if not rows:
        await m.answer("Hozircha paketlar yo'q.")
        return
    await m.answer(
        "💳 Paketni tanlang:",
        reply_markup=kb([[(f"{r['coins']} coin — {r['price']} so'm", f"pay:{r['id']}")] for r in rows]),
    )


@router.callback_query(F.data.startswith("pay:"))
async def pay_start(c: CallbackQuery, state: FSMContext, bot: Bot):
    p = one("SELECT * FROM packs WHERE id=? AND active=1", (int(c.data.split(":")[1]),))
    if not p:
        return await c.answer("Topilmadi", show_alert=True)
    if PROVIDER_TOKEN:
        # Fully automatic: Telegram Payments (Click/Payme). Coins are credited on successful payment.
        await bot.send_invoice(
            c.from_user.id,
            title=f"{p['coins']} SMO coin",
            description=f"{p['coins']} coin sotib olish",
            payload=f"pack:{p['id']}",
            provider_token=PROVIDER_TOKEN,
            currency="UZS",
            prices=[LabeledPrice(label=f"{p['coins']} coin", amount=p["price"] * 100)],
        )
        return await c.answer()
    await state.set_state(Pay.receipt)
    await state.update_data(pack_id=p["id"])
    await c.message.answer(
        f"💳 Karta: <code>{get_setting('card_number')}</code>\n"
        f"👤 Egasi: {html.escape(get_setting('card_owner'))}\n"
        f"💵 To'lov summasi: <b>{p['price']} so'm</b> ({p['coins']} coin)\n\n"
        "To'lovni qilib, <b>chek skrinshotini</b> shu yerga rasm qilib yuboring."
    )
    await c.answer()


@router.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    p = one("SELECT * FROM packs WHERE id=? AND active=1", (int((q.invoice_payload or "pack:0").split(":")[1]),))
    await q.answer(ok=bool(p), error_message=None if p else "Paket topilmadi")


@router.message(F.successful_payment)
async def paid(m: Message, bot: Bot):
    sp = m.successful_payment
    charge = "tg:" + sp.telegram_payment_charge_id
    if one("SELECT 1 FROM payments WHERE file_id=?", (charge,)):
        return  # already credited
    p = one("SELECT * FROM packs WHERE id=?", (int(sp.invoice_payload.split(":")[1]),))
    run("INSERT INTO payments(user_id,pack_id,file_id,status) VALUES(?,?,?,'ok')", (m.from_user.id, p["id"], charge))
    add_balance(m.from_user.id, p["coins"])
    await m.answer(f"✅ To'lov qabul qilindi! +{p['coins']} coin. Balans: <b>{balance(m.from_user.id)}</b>")
    await notify_admins(bot, f"💳 Avto to'lov: {who(m.from_user.id)} — {p['coins']} coin / {p['price']} so'm")


@router.message(Pay.receipt, F.photo)
async def pay_receipt(m: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    p = one("SELECT * FROM packs WHERE id=?", (data["pack_id"],))
    fid = m.photo[-1].file_id
    cur = run("INSERT INTO payments(user_id,pack_id,file_id) VALUES(?,?,?)", (m.from_user.id, p["id"], fid))
    await state.clear()
    await m.answer("⏳ Chek adminga yuborildi. Tasdiqlangach coinlar qo'shiladi.")
    await notify_admins(
        bot,
        f"💳 To'lov #{cur.lastrowid}\n{who(m.from_user.id)}\n{p['coins']} coin / {p['price']} so'm",
        kb([[("✅ Tasdiqlash", f"pp:ok:{cur.lastrowid}"), ("❌ Rad", f"pp:no:{cur.lastrowid}")]]),
        photo=fid,
    )


@router.message(Pay.receipt)
async def pay_wrong(m: Message):
    await m.answer("Iltimos, chek skrinshotini rasm sifatida yuboring (yoki /start).")


@router.callback_query(F.data.startswith("pp:"))
async def pay_review(c: CallbackQuery, bot: Bot):
    if not is_admin(c.from_user.id):
        return await c.answer()
    _, act, pid = c.data.split(":")
    pay = one("SELECT * FROM payments WHERE id=? AND status='pending'", (int(pid),))
    if not pay:
        return await c.answer("Allaqachon ko'rib chiqilgan", show_alert=True)
    p = one("SELECT * FROM packs WHERE id=?", (pay["pack_id"],))
    if act == "ok":
        run("UPDATE payments SET status='ok' WHERE id=?", (pay["id"],))
        add_balance(pay["user_id"], p["coins"])
        await bot.send_message(pay["user_id"], f"✅ To'lov tasdiqlandi! +{p['coins']} coin")
    else:
        run("UPDATE payments SET status='no' WHERE id=?", (pay["id"],))
        await bot.send_message(pay["user_id"], "❌ To'lov rad etildi. Muammo bo'lsa adminga murojaat qiling.")
    await c.message.edit_caption(caption=(c.message.caption or "") + f"\n\n{'✅ Tasdiqlandi' if act == 'ok' else '❌ Rad etildi'}")


# -------------------------------------------------------------------- admin
ADMIN_HELP = """🛠 <b>Admin buyruqlari</b>
/addtask mukofot | sarlavha | havola(ixtiyoriy)
/deltask id
/newauction daqiqa | sarlavha | tavsif  — vaqt tugagach g'olib avto aniqlanadi va xabar boradi (0 = qo'lda)
/endauction id  — muddatdan oldin yopish (qolganlarning coini qaytarilmaydi)
/addtariff narx | bir_bosishda | kunlik_limit | nomi  (masalan: 4000 | 30 | 6000 | Premium)
/edittariff id | narx | bir_bosishda | kunlik_limit
/deltariff id
/settaplimit son  — kuniga necha marta bosish mumkin
/addshop narx | nomi   (masalan: /addshop 400 | Skin A)
/delshop id
/addpack coin | narx_somda
/delpack id
/give user_id miqdor   (manfiy bo'lsa ayiradi)
/setdaily miqdor
/setcard raqam | ega
/broadcast matn
/stats
/users — oxirgi foydalanuvchilar
/user id — foydalanuvchi ma'lumoti
/setbalance id miqdor — balansni aniq qiymatga qo'yish
/setpertap id son — shu odamning bir bosishdagi coini
/ban id, /unban id — bloklash / blokdan chiqarish
/addadmin id, /deladmin id — admin qo'shish / olib tashlash
/cancelauction id — auksionni bekor qilib, stavkalarni qaytarish
/lists — vazifa, do'kon, paket, auksion ID lari
/buttons — tugmalarni yoqish / o'chirish
/addpromo 1234 | coin | soat | limit — 4 raqamli promokod (soat 0 = muddatsiz, limit 0 = cheksiz)
/genpromo coin | soat | limit — tasodifiy 4 raqamli promokod
/delpromo kod, /promos — promokodlar
/setref miqdor — do'st taklif qilgani uchun bonus (0 = yo'q). Yoqish: /buttons
/setchannel @kanal | off — majburiy obuna
/setbg — rasm izohiga yoki rasmga reply qilib yozing; /delbg — o'chirish
/setwelcome matn — salomlashuv matni ({name} = ism)"""


def parts(cmd: CommandObject, n_min):
    items = [x.strip() for x in (cmd.args or "").split("|")]
    return items if len(items) >= n_min and all(items[:n_min]) else None


@router.message(Command("admin"))
@router.message(F.text == "🛠 Admin")
async def admin_help(m: Message):
    if is_admin(m.from_user.id):
        await m.answer(ADMIN_HELP)
    else:
        await m.answer("Siz admin emassiz.")


@router.message(Command("addtask"))
async def addtask(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    p = parts(command, 2)
    if not p or not p[0].isdigit():
        return await m.answer("Format: /addtask 100 | Kanalga a'zo bo'l | https://t.me/kanal")
    run("INSERT INTO tasks(title,reward,link) VALUES(?,?,?)", (p[1], int(p[0]), p[2] if len(p) > 2 else ""))
    await m.answer("✅ Vazifa qo'shildi.")


@router.message(Command("deltask"))
async def deltask(m: Message, command: CommandObject):
    if is_admin(m.from_user.id) and (command.args or "").isdigit():
        run("UPDATE tasks SET active=0 WHERE id=?", (int(command.args),))
        await m.answer("🗑 O'chirildi.")


@router.message(Command("newauction"))
async def newauction(m: Message, command: CommandObject, bot: Bot):
    if not is_admin(m.from_user.id):
        return
    p = parts(command, 2)
    if not p or not p[0].isdigit():
        return await m.answer("Format: /newauction daqiqa | Sarlavha | Tavsif\nMasalan: /newauction 1440 | iPhone | Yangi telefon\n(0 = vaqt cheklanmagan, /endauction bilan yopiladi)")
    ends = int(time.time()) + int(p[0]) * 60 if int(p[0]) > 0 else 0
    cur = run(
        "INSERT INTO auctions(title,descr,ends_at) VALUES(?,?,?)",
        (p[1], p[2] if len(p) > 2 else "", ends),
    )
    await m.answer(f"✅ Auksion #{cur.lastrowid} ochildi. Tugashi: {left_text(ends)} dan keyin.")


@router.message(Command("endauction"))
async def endauction(m: Message, command: CommandObject, bot: Bot):
    if not is_admin(m.from_user.id) or not (command.args or "").isdigit():
        return
    res = await finalize_auction(bot, int(command.args))
    if res is None:
        await m.answer("Auksion topilmadi yoki yopilgan.")


@router.message(Command("addshop"))
async def addshop(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    p = parts(command, 2)
    if not p or not p[0].isdigit():
        return await m.answer("Format: /addshop 400 | Skin A")
    run("INSERT INTO shop(name,price) VALUES(?,?)", (p[1], int(p[0])))
    await m.answer("✅ Do'konga qo'shildi.")


@router.message(Command("delshop"))
async def delshop(m: Message, command: CommandObject):
    if is_admin(m.from_user.id) and (command.args or "").isdigit():
        run("UPDATE shop SET active=0 WHERE id=?", (int(command.args),))
        await m.answer("🗑 O'chirildi.")


@router.message(Command("addtariff"))
async def addtariff(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    p = parts(command, 3)
    usage = "Format: /addtariff narx | bir_bosishda_coin | kunlik_limit | nomi\nMasalan: /addtariff 4000 | 30 | 6000 | Premium"
    if not p or not p[0].isdigit() or not p[1].isdigit():
        return await m.answer(usage)
    if len(p) >= 4:
        if not p[2].isdigit():
            return await m.answer(usage)
        limit, name = int(p[2]), p[3]
    else:  # old format without limit: narx | bosishda | nomi
        limit, name = 0, p[2]
    run("INSERT INTO tariffs(name,price,per_tap,daily_limit) VALUES(?,?,?,?)", (name, int(p[0]), int(p[1]), limit))
    await m.answer("✅ Tarif qo'shildi.")


@router.message(Command("edittariff"))
async def edittariff(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    p = parts(command, 4)
    if not p or not all(x.isdigit() for x in p[:4]) or not one("SELECT 1 FROM tariffs WHERE id=?", (int(p[0]),)):
        return await m.answer("Format: /edittariff id | narx | bir_bosishda | kunlik_limit")
    run("UPDATE tariffs SET price=?, per_tap=?, daily_limit=? WHERE id=?", (int(p[1]), int(p[2]), int(p[3]), int(p[0])))
    await m.answer("✅ Tarif yangilandi.")


@router.message(Command("deltariff"))
async def deltariff(m: Message, command: CommandObject):
    if is_admin(m.from_user.id) and (command.args or "").isdigit():
        run("UPDATE tariffs SET active=0 WHERE id=?", (int(command.args),))
        await m.answer("🗑 O'chirildi.")


@router.message(Command("settaplimit"))
async def settaplimit(m: Message, command: CommandObject):
    if is_admin(m.from_user.id) and (command.args or "").isdigit():
        set_setting("tap_limit", command.args)
        await m.answer(f"✅ Kunlik bosish limiti: {command.args}")


def arg_ids(command: CommandObject, n=1):
    a = (command.args or "").split()
    return a if len(a) >= n and a[0].lstrip("-").isdigit() else None


@router.message(Command("addadmin"))
async def addadmin(m: Message, command: CommandObject):
    a = arg_ids(command)
    if not is_admin(m.from_user.id) or not a:
        return
    run("INSERT OR IGNORE INTO admins(id) VALUES(?)", (int(a[0]),))
    await m.answer(f"✅ {a[0]} admin qilindi (u botga /start bosgan bo'lishi kerak).")


@router.message(Command("deladmin"))
async def deladmin(m: Message, command: CommandObject):
    a = arg_ids(command)
    if not is_admin(m.from_user.id) or not a:
        return
    if int(a[0]) in ADMIN_IDS:
        return await m.answer("Asosiy adminni (ADMIN_IDS) bu yerdan o'chirib bo'lmaydi.")
    run("DELETE FROM admins WHERE id=?", (int(a[0]),))
    await m.answer("✅ Admin huquqi olib tashlandi.")


@router.message(Command("ban"))
async def ban(m: Message, command: CommandObject):
    a = arg_ids(command)
    if is_admin(m.from_user.id) and a:
        run("UPDATE users SET banned=1 WHERE id=?", (int(a[0]),))
        await m.answer(f"🚫 {a[0]} bloklandi.")


@router.message(Command("unban"))
async def unban(m: Message, command: CommandObject):
    a = arg_ids(command)
    if is_admin(m.from_user.id) and a:
        run("UPDATE users SET banned=0 WHERE id=?", (int(a[0]),))
        await m.answer(f"✅ {a[0]} blokdan chiqarildi.")


@router.message(Command("user"))
async def user_info(m: Message, command: CommandObject):
    a = arg_ids(command)
    if not is_admin(m.from_user.id) or not a:
        return
    u = one("SELECT * FROM users WHERE id=?", (int(a[0]),))
    if not u:
        return await m.answer("Foydalanuvchi topilmadi.")
    bids = many("SELECT * FROM bids WHERE user_id=?", (u["id"],))
    await m.answer(
        f"{who(u['id'])}\n💰 Balans: {u['balance']}\n👆 Bosishda: {u['per_tap']}\n"
        f"🚫 Blok: {'ha' if u['banned'] else 'yo`q'}\n🔨 Stavkalar: "
        + (", ".join(f"#{b['auction_id']}={b['amount']}" for b in bids) or "yo'q")
    )


@router.message(Command("users"))
async def users_list(m: Message):
    if not is_admin(m.from_user.id):
        return
    rows = many("SELECT * FROM users ORDER BY joined DESC LIMIT 30")
    await m.answer("👥 <b>Oxirgi 30 foydalanuvchi</b>\n" + "\n".join(
        f"<code>{r['id']}</code> {html.escape(r['name'] or '')} — {r['balance']}" for r in rows))


@router.message(Command("setbalance"))
async def setbalance(m: Message, command: CommandObject):
    a = arg_ids(command, 2)
    if not is_admin(m.from_user.id) or not a or not a[1].lstrip("-").isdigit():
        return
    run("UPDATE users SET balance=? WHERE id=?", (int(a[1]), int(a[0])))
    await m.answer(f"✅ Balans: {a[1]}")


@router.message(Command("setpertap"))
async def setpertap(m: Message, command: CommandObject):
    a = arg_ids(command, 2)
    if not is_admin(m.from_user.id) or not a or not a[1].isdigit():
        return
    run("UPDATE users SET per_tap=? WHERE id=?", (int(a[1]), int(a[0])))
    await m.answer(f"✅ Bir bosishda: {a[1]} coin")


@router.message(Command("cancelauction"))
async def cancelauction(m: Message, command: CommandObject, bot: Bot):
    a = arg_ids(command)
    if not is_admin(m.from_user.id) or not a:
        return
    au = one("SELECT * FROM auctions WHERE id=? AND status='open'", (int(a[0]),))
    if not au:
        return await m.answer("Auksion topilmadi yoki yopilgan.")
    for b in many("SELECT * FROM bids WHERE auction_id=?", (au["id"],)):
        add_balance(b["user_id"], b["amount"])
        try:
            await bot.send_message(b["user_id"], f"Auksion #{au['id']} bekor qilindi. Stavkangiz ({b['amount']}) qaytarildi.")
        except Exception:
            pass
    run("UPDATE auctions SET status='cancelled' WHERE id=?", (au["id"],))
    await m.answer("✅ Auksion bekor qilindi, barcha stavkalar qaytarildi.")


def buttons_kb():
    rows = [[(f"{'✅' if feature_on(k) else '❌'} {label}", f"bt:{k}")] for k, label in BTN.items()]
    rows.append([("🟢 Hammasini yoqish", "bt:all1"), ("🔴 Hammasini o'chirish", "bt:all0")])
    return kb(rows)


@router.message(Command("buttons"))
async def buttons(m: Message):
    if is_admin(m.from_user.id):
        await m.answer("Tugmalarni yoqish / o'chirish (bosing):", reply_markup=buttons_kb())


@router.callback_query(F.data.startswith("bt:"))
async def toggle_button(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return await c.answer()
    key = c.data[3:]
    if key in ("all1", "all0"):
        for k in BTN:
            set_setting("btn_" + k, key[-1])
    elif key in BTN:
        set_setting("btn_" + key, "0" if feature_on(key) else "1")
    await c.message.edit_reply_markup(reply_markup=buttons_kb())
    await c.answer("Saqlandi. Foydalanuvchilarda menyu /start bosganda yangilanadi.")


@router.message(Command("addpromo"))
async def addpromo(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    p = parts(command, 2)
    usage = "Format: /addpromo 1234 | 100 | 24 | 50\n(kod | coin | necha soat amal qiladi | necha kishi ishlata oladi; 0 = cheklanmagan)"
    if not p or not (p[0].isdigit() and len(p[0]) == 4) or not p[1].isdigit():
        return await m.answer(usage)
    hours = int(p[2]) if len(p) > 2 and p[2].isdigit() else 0
    limit = int(p[3]) if len(p) > 3 and p[3].isdigit() else 0
    expires = int(time.time()) + hours * 3600 if hours else 0
    run("DELETE FROM promo_uses WHERE code=?", (p[0],))
    run(
        "INSERT OR REPLACE INTO promos(code,coins,expires,max_uses,uses,active) VALUES(?,?,?,?,0,1)",
        (p[0], int(p[1]), expires, limit),
    )
    await m.answer(f"✅ Promokod <code>{p[0]}</code>: {p[1]} coin, muddat: {left_text(expires) if expires else 'cheksiz'}, limit: {limit or 'cheksiz'}")


@router.message(Command("genpromo"))
async def genpromo(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    p = parts(command, 1)
    if not p or not p[0].isdigit():
        return await m.answer("Format: /genpromo 100 | 24 | 50  (coin | soat | limit)")
    for _ in range(200):
        code = f"{random.randint(0, 9999):04d}"
        if not one("SELECT 1 FROM promos WHERE code=? AND active=1", (code,)):
            break
    hours = int(p[1]) if len(p) > 1 and p[1].isdigit() else 0
    limit = int(p[2]) if len(p) > 2 and p[2].isdigit() else 0
    expires = int(time.time()) + hours * 3600 if hours else 0
    run("DELETE FROM promo_uses WHERE code=?", (code,))
    run("INSERT OR REPLACE INTO promos(code,coins,expires,max_uses,uses,active) VALUES(?,?,?,?,0,1)", (code, int(p[0]), expires, limit))
    await m.answer(f"🎟 Yangi promokod: <code>{code}</code>\n{p[0]} coin, muddat: {left_text(expires) if expires else 'cheksiz'}, limit: {limit or 'cheksiz'}")


@router.message(Command("delpromo"))
async def delpromo(m: Message, command: CommandObject):
    if is_admin(m.from_user.id) and (command.args or "").strip().isdigit():
        run("UPDATE promos SET active=0 WHERE code=?", (command.args.strip(),))
        await m.answer("🗑 O'chirildi.")


@router.message(Command("promos"))
async def promos(m: Message):
    if not is_admin(m.from_user.id):
        return
    rows = many("SELECT * FROM promos WHERE active=1")
    await m.answer("🎟 <b>Promokodlar</b>\n" + ("\n".join(
        f"<code>{r['code']}</code> — {r['coins']} coin, {left_text(r['expires']) if r['expires'] else 'cheksiz'}, ishlatilgan {r['uses']}/{r['max_uses'] or '∞'}"
        for r in rows) or "yo'q"))


@router.message(Command("setref"))
async def setref(m: Message, command: CommandObject):
    if is_admin(m.from_user.id) and (command.args or "").strip().isdigit():
        set_setting("ref_bonus", command.args.strip())
        await m.answer(f"✅ Do'st taklif bonusi: {command.args.strip()} coin. Tizim yoqilganini /buttons dan tekshiring.")


@router.message(Command("setchannel"))
async def setchannel(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    arg = (command.args or "").strip()
    if arg.lower() in ("off", "0"):
        set_setting("channel", "")
        await m.answer("✅ Majburiy obuna o'chirildi.")
    elif arg.startswith("@"):
        set_setting("channel", arg)
        await m.answer(f"✅ Majburiy kanal: {arg}\nBotni shu kanalga ADMIN qilib qo'shing, aks holda tekshira olmaydi.")
    else:
        await m.answer("Format: /setchannel @kanal_nomi   yoki   /setchannel off")


@router.message(F.photo, F.caption.startswith("/setbg"))
async def setbg_photo(m: Message):
    if is_admin(m.from_user.id):
        set_setting("bg_photo", m.photo[-1].file_id)
        await m.answer("✅ Orqa fon rasmi o'rnatildi. Tekshirish: /start")


@router.message(Command("setbg"))
async def setbg_reply(m: Message):
    if not is_admin(m.from_user.id):
        return
    r = m.reply_to_message
    if r and r.photo:
        set_setting("bg_photo", r.photo[-1].file_id)
        await m.answer("✅ Orqa fon rasmi o'rnatildi. Tekshirish: /start")
    else:
        await m.answer("Rasm yuboring va izohiga /setbg yozing (yoki rasmga reply qilib /setbg yozing).")


@router.message(Command("delbg"))
async def delbg(m: Message):
    if is_admin(m.from_user.id):
        set_setting("bg_photo", "")
        await m.answer("🗑 Orqa fon o'chirildi.")


@router.message(Command("setwelcome"))
async def setwelcome(m: Message, command: CommandObject):
    if is_admin(m.from_user.id):
        set_setting("welcome", command.args or "")
        await m.answer("✅ Salomlashuv matni yangilandi." if command.args else "✅ Standart matn tiklandi.")


@router.message(Command("addpack"))
async def addpack(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    p = parts(command, 2)
    if not p or not p[0].isdigit() or not p[1].isdigit():
        return await m.answer("Format: /addpack 1000 | 10000")
    run("INSERT INTO packs(coins,price) VALUES(?,?)", (int(p[0]), int(p[1])))
    await m.answer("✅ Paket qo'shildi.")


@router.message(Command("delpack"))
async def delpack(m: Message, command: CommandObject):
    if is_admin(m.from_user.id) and (command.args or "").isdigit():
        run("UPDATE packs SET active=0 WHERE id=?", (int(command.args),))
        await m.answer("🗑 O'chirildi.")


@router.message(Command("give"))
async def give(m: Message, command: CommandObject, bot: Bot):
    if not is_admin(m.from_user.id):
        return
    a = (command.args or "").split()
    if len(a) != 2 or not a[0].isdigit() or not a[1].lstrip("-").isdigit() or not one("SELECT 1 FROM users WHERE id=?", (int(a[0]),)):
        return await m.answer("Format: /give user_id miqdor")
    add_balance(int(a[0]), int(a[1]))
    await m.answer(f"✅ Yangi balans: {balance(int(a[0]))}")
    try:
        await bot.send_message(int(a[0]), f"💰 Balansingiz {int(a[1]):+d} coin o'zgardi.")
    except Exception:
        pass


@router.message(Command("setdaily"))
async def setdaily(m: Message, command: CommandObject):
    if is_admin(m.from_user.id) and (command.args or "").isdigit():
        set_setting("daily", command.args)
        await m.answer(f"✅ Kunlik bonus: {command.args}")


@router.message(Command("setcard"))
async def setcard(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    p = parts(command, 2)
    if not p:
        return await m.answer("Format: /setcard 8600xxxxxxxxxxxx | Ism F.")
    set_setting("card_number", p[0])
    set_setting("card_owner", p[1])
    await m.answer("✅ Karta yangilandi.")


@router.message(Command("broadcast"))
async def broadcast(m: Message, command: CommandObject, bot: Bot):
    if not is_admin(m.from_user.id) or not command.args:
        return
    ok = 0
    for u in many("SELECT id FROM users"):
        try:
            await bot.send_message(u["id"], command.args)
            ok += 1
            await asyncio.sleep(0.05)
        except Exception:
            pass
    await m.answer(f"📣 Yuborildi: {ok}")


@router.message(Command("stats"))
async def stats(m: Message):
    if is_admin(m.from_user.id):
        n = one("SELECT COUNT(*) c, COALESCE(SUM(balance),0) s FROM users")
        await m.answer(f"👥 Foydalanuvchilar: {n['c']}\n💰 Jami coin: {n['s']}")


@router.message(Command("lists"))
async def lists(m: Message):
    if not is_admin(m.from_user.id):
        return
    out = ["<b>Vazifalar</b>"] + [f"{t['id']}: {t['title']} ({t['reward']})" for t in many("SELECT * FROM tasks WHERE active=1")]
    out += ["\n<b>Do'kon</b>"] + [f"{s['id']}: {s['name']} ({s['price']})" for s in many("SELECT * FROM shop WHERE active=1")]
    out += ["\n<b>Tariflar</b>"] + [f"{t['id']}: {t['name']} — {t['per_tap']}/bosish, kuniga {t['daily_limit'] or global_limit()}, {t['price']} coin" for t in many("SELECT * FROM tariffs WHERE active=1")]
    out += ["\n<b>Paketlar</b>"] + [f"{p['id']}: {p['coins']} coin / {p['price']} so'm" for p in many("SELECT * FROM packs WHERE active=1")]
    out += ["\n<b>Auksionlar</b>"] + [f"{a['id']}: {a['title']} [{a['status']}]" for a in many("SELECT * FROM auctions ORDER BY id DESC LIMIT 10")]
    await m.answer("\n".join(out))


# --------------------------------------------------------------------- main
async def main():
    logging.basicConfig(level=logging.INFO)
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN o'rnatilmagan")
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    asyncio.create_task(auction_watcher(bot))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())