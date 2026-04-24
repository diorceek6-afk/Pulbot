import logging
import asyncio
import os
import sqlite3
from contextlib import suppress
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.utils.keyboard import ReplyKeyboardBuilder, InlineKeyboardBuilder
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

API_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
ADMIN_ID = int(os.environ.get("TELEGRAM_ADMIN_ID", "0"))

logging.basicConfig(level=logging.INFO)
bot = Bot(token=API_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

# --- DATABASE ---
db = sqlite3.connect("casino_pro.db")
cursor = db.cursor()

cursor.execute("""CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT,
    full_name TEXT,
    balance INTEGER DEFAULT 0,
    total_won INTEGER DEFAULT 0,
    ref_id INTEGER,
    ref_count INTEGER DEFAULT 0,
    banned INTEGER DEFAULT 0,
    joined_at TEXT DEFAULT CURRENT_TIMESTAMP)""")

cursor.execute("""CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT)""")

cursor.execute("""CREATE TABLE IF NOT EXISTS withdraw_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    amount INTEGER,
    card TEXT,
    status TEXT DEFAULT 'pending',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")

cursor.execute("""CREATE TABLE IF NOT EXISTS deposit_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    amount INTEGER,
    status TEXT DEFAULT 'pending',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")

cursor.execute("""CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT,
    link TEXT,
    reward INTEGER,
    active INTEGER DEFAULT 1,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")

cursor.execute("""CREATE TABLE IF NOT EXISTS task_completions (
    task_id INTEGER,
    user_id INTEGER,
    completed_at TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (task_id, user_id))""")

cursor.execute("""CREATE TABLE IF NOT EXISTS promo_codes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT UNIQUE,
    reward INTEGER,
    max_uses INTEGER,
    used_count INTEGER DEFAULT 0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")

cursor.execute("""CREATE TABLE IF NOT EXISTS promo_redemptions (
    promo_id INTEGER,
    user_id INTEGER,
    redeemed_at TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (promo_id, user_id))""")

# Migrate older rows that may be missing newer columns
for col, ddl in [
    ("username", "TEXT"),
    ("full_name", "TEXT"),
    ("total_won", "INTEGER DEFAULT 0"),
    ("ref_count", "INTEGER DEFAULT 0"),
    ("banned", "INTEGER DEFAULT 0"),
    ("joined_at", "TEXT"),
    ("last_bonus", "TEXT"),
]:
    try:
        cursor.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
    except sqlite3.OperationalError:
        pass

db.commit()


def get_setting(key: str, default: str = "") -> str:
    row = cursor.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def set_setting(key: str, value: str):
    cursor.execute(
        "INSERT INTO settings(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )
    db.commit()


# Defaults
DEFAULTS = {
    "currency": "so'm",
    "referral_bonus": "5000",
    "min_bet": "1000",
    "min_deposit": "10000",
    "min_withdraw": "50000",
    "deposit_card": "0000 0000 0000 0000",
    "sub_channel": "",
    "rasmiy_channel": "",
    "daily_bonus": "1000",
    "admin_contact": "",         # @username for "contact admin" button
    "extra_admins": "",          # comma-separated user ids
    "mult_basket": "2",
    "mult_bowling_strike": "3",
    "mult_bowling_hit": "1.5",
    "mult_dice_side": "2",       # less<7 or greater>7
    "mult_dice_seven": "5",      # exact 7
    "payments_channel": "",      # channel where deposit/withdraw requests are mirrored
}
for k, v in DEFAULTS.items():
    if cursor.execute("SELECT 1 FROM settings WHERE key=?", (k,)).fetchone() is None:
        set_setting(k, v)


def cur() -> str:
    return get_setting("currency", "so'm")


def admin_ids() -> set:
    ids = {ADMIN_ID}
    extra = get_setting("extra_admins", "")
    for x in extra.split(","):
        x = x.strip()
        if x.isdigit():
            ids.add(int(x))
    return ids


def is_admin(uid: int) -> bool:
    return uid in admin_ids()


# --- FSM ---
class GameState(StatesGroup):
    bet_amount = State()


class DepositState(StatesGroup):
    amount = State()
    receipt = State()


class AdminState(StatesGroup):
    set_referral = State()
    set_currency = State()
    set_card = State()
    set_min_withdraw = State()
    set_min_deposit = State()
    set_sub_channel = State()
    set_rasmiy_channel = State()
    broadcast = State()
    player_lookup = State()
    player_balance = State()
    set_daily_bonus = State()
    set_admin_contact = State()
    add_admin = State()
    remove_admin = State()
    set_game_mult = State()
    set_payments_channel = State()
    add_task_title = State()
    add_task_link = State()
    add_task_reward = State()
    add_promo_code = State()
    add_promo_reward = State()
    add_promo_uses = State()


class WithdrawState(StatesGroup):
    amount = State()
    card = State()
    confirm = State()


class PromoState(StatesGroup):
    enter_code = State()


# --- KEYBOARDS ---
def main_menu():
    kb = ReplyKeyboardBuilder()
    kb.row(types.KeyboardButton(text="🎮 O'yinlar"), types.KeyboardButton(text="💰 Balans"))
    kb.row(types.KeyboardButton(text="📥 Depozit"), types.KeyboardButton(text="📤 Yechish"))
    kb.row(types.KeyboardButton(text="🎁 Bonus"), types.KeyboardButton(text="👥 Referal"))
    kb.row(types.KeyboardButton(text="👤 Profil"), types.KeyboardButton(text="📞 Admin bilan bog'lanish"))
    return kb.as_markup(resize_keyboard=True)


def games_kb():
    kb = InlineKeyboardBuilder()
    mb = get_setting("mult_basket", "2")
    ms = get_setting("mult_bowling_strike", "3")
    md = get_setting("mult_dice_side", "2")
    kb.row(types.InlineKeyboardButton(text=f"🏀 Basket Shot ({mb}x)", callback_data="play_basket"))
    kb.row(types.InlineKeyboardButton(text=f"🎳 Bowling ({ms}x)", callback_data="play_bowling"))
    kb.row(types.InlineKeyboardButton(text=f"🎲 7 ostida/ustida ({md}x)", callback_data="play_dice"))
    kb.row(types.InlineKeyboardButton(text="⬅️ Orqaga", callback_data="back_main"))
    return kb.as_markup()


def dice_choice_kb():
    kb = InlineKeyboardBuilder()
    kb.row(
        types.InlineKeyboardButton(text="⬇️ 7 dan kam", callback_data="dice_low"),
        types.InlineKeyboardButton(text="🎯 Aynan 7", callback_data="dice_seven"),
        types.InlineKeyboardButton(text="⬆️ 7 dan ko'p", callback_data="dice_high"),
    )
    kb.row(types.InlineKeyboardButton(text="⬅️ Orqaga", callback_data="back_games"))
    return kb.as_markup()


def back_kb(target: str = "back_games"):
    kb = InlineKeyboardBuilder()
    kb.row(types.InlineKeyboardButton(text="⬅️ Orqaga", callback_data=target))
    return kb.as_markup()


# --- MANDATORY SUBSCRIPTION ---
async def is_subscribed(user_id: int) -> bool:
    ch = get_setting("sub_channel", "").strip()
    if not ch:
        return True
    try:
        m = await bot.get_chat_member(ch, user_id)
        return m.status in ("member", "administrator", "creator")
    except Exception:
        return True  # if bot can't check, don't lock users out


def sub_kb():
    ch = get_setting("sub_channel", "").strip()
    url = f"https://t.me/{ch.lstrip('@')}" if ch else ""
    kb = InlineKeyboardBuilder()
    if url:
        kb.row(types.InlineKeyboardButton(text="📢 Kanalga obuna bo'lish", url=url))
    kb.row(types.InlineKeyboardButton(text="✅ Tekshirish", callback_data="check_sub"))
    return kb.as_markup()


async def require_sub(message_or_cb) -> bool:
    user = message_or_cb.from_user
    target = message_or_cb if isinstance(message_or_cb, types.Message) else message_or_cb.message
    row = cursor.execute("SELECT banned FROM users WHERE id = ?", (user.id,)).fetchone()
    if row and row[0]:
        await target.answer("🚫 Siz bloklangansiz.")
        return False
    if user.id == ADMIN_ID:
        return True
    if await is_subscribed(user.id):
        return True
    target = message_or_cb if isinstance(message_or_cb, types.Message) else message_or_cb.message
    await target.answer(
        "Botdan foydalanish uchun avval kanalimizga obuna bo'ling:",
        reply_markup=sub_kb(),
    )
    return False


@dp.callback_query(F.data == "check_sub")
async def cb_check_sub(callback: types.CallbackQuery):
    if await is_subscribed(callback.from_user.id):
        await callback.message.answer("Rahmat! Asosiy menyu:", reply_markup=main_menu())
        with suppress(TelegramBadRequest):
            await callback.message.delete()
    else:
        await callback.answer("Hali obuna bo'lmagansiz!", show_alert=True)


# --- USER HANDLERS ---
@dp.message(CommandStart())
async def cmd_start(message: types.Message, command: CommandStart = None):
    args = message.text.split(maxsplit=1)
    ref_id = None
    if len(args) > 1 and args[1].isdigit():
        ref_id = int(args[1])
        if ref_id == message.from_user.id:
            ref_id = None

    existed = cursor.execute("SELECT 1 FROM users WHERE id = ?", (message.from_user.id,)).fetchone()
    if not existed:
        cursor.execute(
            "INSERT INTO users(id, username, full_name, ref_id) VALUES (?, ?, ?, ?)",
            (message.from_user.id, message.from_user.username or "", message.from_user.full_name or "", ref_id),
        )
        db.commit()
        if ref_id:
            row = cursor.execute("SELECT id FROM users WHERE id = ?", (ref_id,)).fetchone()
            if row:
                bonus = int(get_setting("referral_bonus", "0") or 0)
                cursor.execute(
                    "UPDATE users SET balance = balance + ?, ref_count = ref_count + 1 WHERE id = ?",
                    (bonus, ref_id),
                )
                db.commit()
                with suppress(Exception):
                    await bot.send_message(ref_id, f"🎉 Yangi referal! +{bonus:,} {cur()}")
    else:
        cursor.execute(
            "UPDATE users SET username = ?, full_name = ? WHERE id = ?",
            (message.from_user.username or "", message.from_user.full_name or "", message.from_user.id),
        )
        db.commit()

    if not await require_sub(message):
        return
    await message.answer("Xush kelibsiz! Menyudan tanlang.", reply_markup=main_menu())


@dp.message(F.text == "💰 Balans")
async def check_balance(message: types.Message):
    if not await require_sub(message):
        return
    res = cursor.execute("SELECT balance FROM users WHERE id = ?", (message.from_user.id,)).fetchone()
    bal = res[0] if res else 0
    await message.answer(f"Hisobingiz: {bal:,} {cur()}")


@dp.message(F.text == "👤 Profil")
async def profile(message: types.Message):
    if not await require_sub(message):
        return
    row = cursor.execute(
        "SELECT balance, total_won, ref_count FROM users WHERE id = ?",
        (message.from_user.id,),
    ).fetchone()
    if not row:
        return await message.answer("Profil topilmadi. /start bosing.")
    bal, won, refs = row
    await message.answer(
        f"👤 {message.from_user.full_name}\n"
        f"🆔 {message.from_user.id}\n"
        f"💰 Balans: {bal:,} {cur()}\n"
        f"🏆 Yutuqlar: {won:,} {cur()}\n"
        f"👥 Referallar: {refs}"
    )


@dp.message(F.text == "👥 Referal")
async def referral(message: types.Message):
    if not await require_sub(message):
        return
    me = await bot.get_me()
    bonus = int(get_setting("referral_bonus", "0") or 0)
    link = f"https://t.me/{me.username}?start={message.from_user.id}"
    refs = cursor.execute("SELECT ref_count FROM users WHERE id = ?", (message.from_user.id,)).fetchone()
    await message.answer(
        f"👥 Referal tizimi\n\n"
        f"Har bir do'stingiz uchun: {bonus:,} {cur()}\n"
        f"Sizning referallaringiz: {refs[0] if refs else 0}\n\n"
        f"Sizning havolangiz:\n{link}"
    )


@dp.message(F.text == "📥 Depozit")
async def deposit(message: types.Message):
    if not await require_sub(message):
        return
    card = get_setting("deposit_card", "")
    md = int(get_setting("min_deposit", "0") or 0)
    kb = InlineKeyboardBuilder()
    kb.row(types.InlineKeyboardButton(text="✅ To'lov qildim", callback_data="dep_start"))
    await message.answer(
        f"📥 Depozit\n\n"
        f"Minimal summa: {md:,} {cur()}\n"
        f"Karta raqami: <code>{card}</code>\n\n"
        f"To'lovni amalga oshirgach, quyidagi tugmani bosing va summa hamda chek rasmini yuboring.",
        parse_mode="HTML",
        reply_markup=kb.as_markup(),
    )


@dp.callback_query(F.data == "dep_start")
async def cb_dep_start(callback: types.CallbackQuery, state: FSMContext):
    md = int(get_setting("min_deposit", "0") or 0)
    await state.set_state(DepositState.amount)
    await callback.message.answer(
        f"To'lagan summangizni kiriting (minimal {md:,} {cur()}):"
    )


@dp.message(DepositState.amount)
async def dep_amount(message: types.Message, state: FSMContext):
    if not message.text or not message.text.strip().isdigit():
        return await message.answer("Faqat raqam kiriting!")
    amt = int(message.text.strip())
    md = int(get_setting("min_deposit", "0") or 0)
    if amt < md:
        return await message.answer(f"Minimal summa {md:,} {cur()}.")
    await state.update_data(dep_amount=amt)
    await state.set_state(DepositState.receipt)
    await message.answer("Endi chek rasmini (skrinshot) yuboring:")


@dp.message(DepositState.receipt, F.photo)
async def dep_receipt(message: types.Message, state: FSMContext):
    data = await state.get_data()
    amt = int(data.get("dep_amount", 0))
    uid = message.from_user.id
    cursor.execute(
        "INSERT INTO deposit_requests(user_id, amount) VALUES(?, ?)",
        (uid, amt),
    )
    db.commit()
    req_id = cursor.lastrowid
    await state.clear()

    user_row = cursor.execute(
        "SELECT full_name, username FROM users WHERE id = ?", (uid,)
    ).fetchone()
    fn = (user_row[0] if user_row else "") or "—"
    un = f"@{user_row[1]}" if user_row and user_row[1] else "—"

    kb = InlineKeyboardBuilder()
    kb.row(
        types.InlineKeyboardButton(text="✅ Tasdiqlash", callback_data=f"dep_ok_{req_id}"),
        types.InlineKeyboardButton(text="❌ Rad etish", callback_data=f"dep_no_{req_id}"),
    )
    caption = (
        f"💵 Yangi to'lov so'rovi #{req_id}\n\n"
        f"👤 {fn} ({un})\n🆔 {uid}\n💰 Summa: {amt:,} {cur()}"
    )
    photo_id = message.photo[-1].file_id
    for aid in admin_ids():
        try:
            await bot.send_photo(aid, photo_id, caption=caption, reply_markup=kb.as_markup())
        except Exception:
            pass

    await message.answer(
        f"✅ So'rov #{req_id} qabul qilindi. Admin tasdiqlagach, balansingiz to'ldiriladi."
    )


@dp.message(DepositState.receipt)
async def dep_receipt_invalid(message: types.Message):
    await message.answer("Iltimos, chek rasmini yuboring (photo).")


@dp.callback_query(F.data.startswith("dep_ok_") | F.data.startswith("dep_no_"))
async def cb_dep_decision(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        return await callback.answer("Ruxsat yo'q", show_alert=True)
    approve = callback.data.startswith("dep_ok_")
    req_id = int(callback.data.split("_")[-1])
    row = cursor.execute(
        "SELECT user_id, amount, status FROM deposit_requests WHERE id = ?", (req_id,)
    ).fetchone()
    if not row:
        return await callback.answer("So'rov topilmadi", show_alert=True)
    uid, amt, status = row
    if status != "pending":
        return await callback.answer(f"Allaqachon: {status}", show_alert=True)

    if approve:
        cursor.execute("UPDATE deposit_requests SET status='approved' WHERE id = ?", (req_id,))
        cursor.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (amt, uid))
        db.commit()
        try:
            await bot.send_message(
                uid,
                f"✅ To'lovingiz tasdiqlandi!\nBalansingizga +{amt:,} {cur()} qo'shildi.",
            )
        except Exception:
            pass
        ch = get_setting("rasmiy_channel", "").strip()
        if ch:
            urow = cursor.execute(
                "SELECT full_name, username FROM users WHERE id = ?", (uid,)
            ).fetchone()
            name = (urow[0] if urow else "") or "Foydalanuvchi"
            uname = f" (@{urow[1]})" if urow and urow[1] else ""
            try:
                await bot.send_message(
                    ch,
                    f"💸 Yangi to'lov tasdiqlandi!\n\n"
                    f"👤 {name}{uname}\n💰 Summa: {amt:,} {cur()}",
                )
            except Exception as e:
                logging.warning(f"Rasmiy kanalga yuborib bo'lmadi: {e}")
        try:
            await callback.message.edit_caption(
                (callback.message.caption or "") + f"\n\n✅ TASDIQLANDI"
            )
        except Exception:
            pass
        await callback.answer("Tasdiqlandi")
    else:
        cursor.execute("UPDATE deposit_requests SET status='rejected' WHERE id = ?", (req_id,))
        db.commit()
        try:
            await bot.send_message(uid, f"❌ To'lov so'rovingiz #{req_id} rad etildi.")
        except Exception:
            pass
        try:
            await callback.message.edit_caption(
                (callback.message.caption or "") + f"\n\n❌ RAD ETILDI"
            )
        except Exception:
            pass
        await callback.answer("Rad etildi")


# --- WITHDRAW FLOW ---
async def notify_admins_and_payments(text: str, kb=None):
    """Send a message to all admins and (if set) to the payments channel."""
    for aid in admin_ids():
        try:
            await bot.send_message(aid, text, reply_markup=kb)
        except Exception:
            pass
    pch = get_setting("payments_channel", "").strip()
    if pch:
        try:
            await bot.send_message(pch, text)
        except Exception as e:
            logging.warning(f"To'lovlar kanaliga yuborib bo'lmadi: {e}")


@dp.message(F.text == "📤 Yechish")
async def withdraw_start(message: types.Message, state: FSMContext):
    if not await require_sub(message):
        return
    mw = int(get_setting("min_withdraw", "0") or 0)
    bal = cursor.execute("SELECT balance FROM users WHERE id = ?", (message.from_user.id,)).fetchone()
    bal = bal[0] if bal else 0
    await state.set_state(WithdrawState.amount)
    await message.answer(
        f"📤 Pul yechish\n\n"
        f"Balansingiz: {bal:,} {cur()}\n"
        f"Minimal summa: {mw:,} {cur()}\n\n"
        f"Yechmoqchi bo'lgan summangizni kiriting:"
    )


@dp.message(WithdrawState.amount)
async def withdraw_amount(message: types.Message, state: FSMContext):
    if not message.text or not message.text.strip().isdigit():
        return await message.answer("Faqat raqam kiriting!")
    amt = int(message.text.strip())
    mw = int(get_setting("min_withdraw", "0") or 0)
    bal = cursor.execute("SELECT balance FROM users WHERE id = ?", (message.from_user.id,)).fetchone()
    bal = bal[0] if bal else 0
    if amt < mw:
        return await message.answer(f"Minimal summa {mw:,} {cur()}.")
    if amt > bal:
        return await message.answer(f"Balansingiz yetarli emas. Balans: {bal:,} {cur()}")
    await state.update_data(wd_amount=amt)
    await state.set_state(WithdrawState.card)
    await message.answer("Karta raqamingizni kiriting (16 raqam):")


@dp.message(WithdrawState.card)
async def withdraw_card(message: types.Message, state: FSMContext):
    card = (message.text or "").strip()
    digits = "".join(c for c in card if c.isdigit())
    if len(digits) < 12:
        return await message.answer("Karta raqami noto'g'ri. Qaytadan kiriting:")
    data = await state.get_data()
    amt = int(data.get("wd_amount", 0))
    await state.update_data(wd_card=card)
    await state.set_state(WithdrawState.confirm)
    kb = InlineKeyboardBuilder()
    kb.row(
        types.InlineKeyboardButton(text="✅ Tasdiqlash", callback_data="wd_confirm"),
        types.InlineKeyboardButton(text="❌ Bekor qilish", callback_data="wd_cancel"),
    )
    await message.answer(
        f"Tasdiqlang:\n\n💰 Summa: {amt:,} {cur()}\n💳 Karta: <code>{card}</code>",
        parse_mode="HTML",
        reply_markup=kb.as_markup(),
    )


@dp.callback_query(F.data == "wd_cancel", WithdrawState.confirm)
async def wd_cancel(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.answer("❌ So'rov bekor qilindi.")


@dp.callback_query(F.data == "wd_confirm", WithdrawState.confirm)
async def wd_confirm(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    amt = int(data.get("wd_amount", 0))
    card = data.get("wd_card", "")
    uid = callback.from_user.id
    bal = cursor.execute("SELECT balance FROM users WHERE id = ?", (uid,)).fetchone()
    bal = bal[0] if bal else 0
    if amt > bal:
        await state.clear()
        return await callback.message.answer("Balans yetarli emas.")
    cursor.execute("UPDATE users SET balance = balance - ? WHERE id = ?", (amt, uid))
    cursor.execute(
        "INSERT INTO withdraw_requests(user_id, amount, card) VALUES(?, ?, ?)",
        (uid, amt, card),
    )
    db.commit()
    req_id = cursor.lastrowid
    await state.clear()

    urow = cursor.execute("SELECT full_name, username FROM users WHERE id = ?", (uid,)).fetchone()
    fn = (urow[0] if urow else "") or "—"
    un = f"@{urow[1]}" if urow and urow[1] else "—"
    text = (
        f"📤 Yangi pul yechish so'rovi #{req_id}\n\n"
        f"👤 {fn} ({un})\n🆔 {uid}\n💰 Summa: {amt:,} {cur()}\n💳 Karta: {card}"
    )
    kb = InlineKeyboardBuilder()
    kb.row(
        types.InlineKeyboardButton(text="✅ To'landi", callback_data=f"wd_ok_{req_id}"),
        types.InlineKeyboardButton(text="❌ Rad etish", callback_data=f"wd_no_{req_id}"),
    )
    for aid in admin_ids():
        try:
            await bot.send_message(aid, text, reply_markup=kb.as_markup())
        except Exception:
            pass
    pch = get_setting("payments_channel", "").strip()
    if pch:
        try:
            await bot.send_message(pch, text)
        except Exception:
            pass

    await callback.message.answer(
        f"✅ So'rov #{req_id} qabul qilindi. Admin tasdiqlagandan keyin to'lov amalga oshiriladi."
    )


@dp.callback_query(F.data.startswith("wd_ok_") | F.data.startswith("wd_no_"))
async def cb_wd_decision(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        return await callback.answer("Ruxsat yo'q", show_alert=True)
    approve = callback.data.startswith("wd_ok_")
    req_id = int(callback.data.split("_")[-1])
    row = cursor.execute(
        "SELECT user_id, amount, card, status FROM withdraw_requests WHERE id = ?", (req_id,)
    ).fetchone()
    if not row:
        return await callback.answer("So'rov topilmadi", show_alert=True)
    uid, amt, card, status = row
    if status != "pending":
        return await callback.answer(f"Allaqachon: {status}", show_alert=True)

    if approve:
        cursor.execute("UPDATE withdraw_requests SET status='paid' WHERE id = ?", (req_id,))
        db.commit()
        with suppress(Exception):
            await bot.send_message(
                uid, f"✅ Pul yechish so'rovingiz #{req_id} bajarildi: {amt:,} {cur()}"
            )
        pch = get_setting("payments_channel", "").strip()
        if pch:
            urow = cursor.execute("SELECT full_name FROM users WHERE id = ?", (uid,)).fetchone()
            name = (urow[0] if urow else "") or "Foydalanuvchi"
            with suppress(Exception):
                await bot.send_message(
                    pch, f"💸 Pul to'landi!\n\n👤 {name}\n💰 {amt:,} {cur()}\n💳 {card}"
                )
        with suppress(Exception):
            await callback.message.edit_text((callback.message.text or "") + "\n\n✅ TO'LANDI")
        await callback.answer("Tasdiqlandi")
    else:
        # refund
        cursor.execute("UPDATE withdraw_requests SET status='rejected' WHERE id = ?", (req_id,))
        cursor.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (amt, uid))
        db.commit()
        with suppress(Exception):
            await bot.send_message(
                uid, f"❌ Pul yechish so'rovingiz #{req_id} rad etildi. Summa qaytarildi."
            )
        with suppress(Exception):
            await callback.message.edit_text((callback.message.text or "") + "\n\n❌ RAD ETILDI")
        await callback.answer("Rad etildi")


# --- BONUS MENU (3 options) ---
def bonus_kb():
    kb = InlineKeyboardBuilder()
    kb.row(types.InlineKeyboardButton(text="📋 Vazifani bajarish", callback_data="bonus_tasks"))
    kb.row(types.InlineKeyboardButton(text="🎁 Kunlik bonus", callback_data="bonus_daily"))
    kb.row(types.InlineKeyboardButton(text="🎟 Promo kod", callback_data="bonus_promo"))
    return kb.as_markup()


@dp.message(F.text == "🎁 Bonus")
async def bonus_menu(message: types.Message):
    if not await require_sub(message):
        return
    await message.answer("🎁 Bonuslar bo'limi. Quyidagidan birini tanlang:", reply_markup=bonus_kb())


@dp.callback_query(F.data == "bonus_daily")
async def cb_bonus_daily(callback: types.CallbackQuery):
    import datetime as _dt
    today = _dt.date.today().isoformat()
    uid = callback.from_user.id
    row = cursor.execute("SELECT last_bonus FROM users WHERE id = ?", (uid,)).fetchone()
    last = row[0] if row else None
    if last == today:
        return await callback.message.answer("🎁 Kunlik bonusni bugun olib bo'ldingiz. Ertaga qayta urinib ko'ring.")
    bonus = int(get_setting("daily_bonus", "0") or 0)
    if bonus <= 0:
        return await callback.message.answer("Kunlik bonus hozircha o'chirilgan.")
    cursor.execute(
        "UPDATE users SET balance = balance + ?, last_bonus = ? WHERE id = ?",
        (bonus, today, uid),
    )
    db.commit()
    await callback.message.answer(f"🎉 Kunlik bonus qabul qilindi: +{bonus:,} {cur()}")


@dp.callback_query(F.data == "bonus_tasks")
async def cb_bonus_tasks(callback: types.CallbackQuery):
    rows = cursor.execute(
        "SELECT id, title, reward FROM tasks WHERE active=1 ORDER BY id DESC"
    ).fetchall()
    if not rows:
        return await callback.message.answer("Hozircha vazifalar yo'q.")
    kb = InlineKeyboardBuilder()
    uid = callback.from_user.id
    for tid, title, reward in rows:
        done = cursor.execute(
            "SELECT 1 FROM task_completions WHERE task_id=? AND user_id=?", (tid, uid)
        ).fetchone()
        mark = "✅" if done else "🔹"
        kb.row(types.InlineKeyboardButton(
            text=f"{mark} {title} (+{reward:,} {cur()})",
            callback_data=f"task_open_{tid}",
        ))
    await callback.message.answer("📋 Mavjud vazifalar:", reply_markup=kb.as_markup())


@dp.callback_query(F.data.startswith("task_open_"))
async def cb_task_open(callback: types.CallbackQuery):
    tid = int(callback.data.split("_")[-1])
    row = cursor.execute(
        "SELECT title, link, reward FROM tasks WHERE id=? AND active=1", (tid,)
    ).fetchone()
    if not row:
        return await callback.answer("Vazifa topilmadi", show_alert=True)
    title, link, reward = row
    uid = callback.from_user.id
    done = cursor.execute(
        "SELECT 1 FROM task_completions WHERE task_id=? AND user_id=?", (tid, uid)
    ).fetchone()
    if done:
        return await callback.answer("Bu vazifa allaqachon bajarilgan", show_alert=True)
    kb = InlineKeyboardBuilder()
    if link:
        kb.row(types.InlineKeyboardButton(text="🔗 Havolaga o'tish", url=link))
    kb.row(types.InlineKeyboardButton(text="✅ Bajardim", callback_data=f"task_done_{tid}"))
    await callback.message.answer(
        f"📋 {title}\n\nMukofot: {reward:,} {cur()}\n\n"
        f"Vazifani bajaring va keyin '✅ Bajardim' tugmasini bosing.",
        reply_markup=kb.as_markup(),
    )


@dp.callback_query(F.data.startswith("task_done_"))
async def cb_task_done(callback: types.CallbackQuery):
    tid = int(callback.data.split("_")[-1])
    row = cursor.execute(
        "SELECT reward, link FROM tasks WHERE id=? AND active=1", (tid,)
    ).fetchone()
    if not row:
        return await callback.answer("Vazifa topilmadi", show_alert=True)
    reward, link = row
    uid = callback.from_user.id
    done = cursor.execute(
        "SELECT 1 FROM task_completions WHERE task_id=? AND user_id=?", (tid, uid)
    ).fetchone()
    if done:
        return await callback.answer("Bu vazifa allaqachon bajarilgan", show_alert=True)
    # If link looks like a Telegram channel, verify subscription
    ch = None
    if link:
        l = link.strip()
        if l.startswith("@"):
            ch = l
        elif "t.me/" in l:
            handle = l.split("t.me/")[-1].split("/")[0].split("?")[0]
            if handle and not handle.startswith("+"):
                ch = "@" + handle
    if ch:
        try:
            member = await bot.get_chat_member(ch, uid)
            if member.status not in ("member", "administrator", "creator"):
                return await callback.answer(
                    "Hali kanalga obuna bo'lmagansiz!", show_alert=True
                )
        except Exception:
            return await callback.answer(
                "Obunani tekshira olmadim. Bot kanalda admin ekanligini tekshiring.",
                show_alert=True,
            )
    cursor.execute(
        "INSERT INTO task_completions(task_id, user_id) VALUES(?, ?)", (tid, uid)
    )
    cursor.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (reward, uid))
    db.commit()
    await callback.message.answer(f"🎉 Vazifa bajarildi! +{reward:,} {cur()}")


@dp.callback_query(F.data == "bonus_promo")
async def cb_bonus_promo(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(PromoState.enter_code)
    await callback.message.answer("🎟 Promo kodni kiriting:")


@dp.message(PromoState.enter_code)
async def promo_enter(message: types.Message, state: FSMContext):
    code = (message.text or "").strip().upper()
    await state.clear()
    row = cursor.execute(
        "SELECT id, reward, max_uses, used_count FROM promo_codes WHERE code=?", (code,)
    ).fetchone()
    if not row:
        return await message.answer("❌ Bunday promo kod mavjud emas.")
    pid, reward, max_uses, used = row
    if used >= max_uses:
        return await message.answer("❌ Bu promo kod tugagan.")
    uid = message.from_user.id
    already = cursor.execute(
        "SELECT 1 FROM promo_redemptions WHERE promo_id=? AND user_id=?", (pid, uid)
    ).fetchone()
    if already:
        return await message.answer("❌ Siz bu promo kodni allaqachon ishlatgansiz.")
    cursor.execute(
        "INSERT INTO promo_redemptions(promo_id, user_id) VALUES(?, ?)", (pid, uid)
    )
    cursor.execute("UPDATE promo_codes SET used_count = used_count + 1 WHERE id=?", (pid,))
    cursor.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (reward, uid))
    db.commit()
    await message.answer(f"🎉 Promo kod faollashtirildi! +{reward:,} {cur()}")


@dp.message(F.text == "📞 Admin bilan bog'lanish")
async def contact_admin(message: types.Message):
    if not await require_sub(message):
        return
    contact = get_setting("admin_contact", "").strip()
    if not contact:
        return await message.answer("Admin aloqasi hali sozlanmagan.")
    handle = contact.lstrip("@")
    kb = InlineKeyboardBuilder()
    kb.row(types.InlineKeyboardButton(text="✍️ Yozish", url=f"https://t.me/{handle}"))
    await message.answer(f"📞 Admin: @{handle}", reply_markup=kb.as_markup())


# --- GAMES ---
@dp.message(F.text == "🎮 O'yinlar")
async def games_list(message: types.Message):
    if not await require_sub(message):
        return
    await message.answer("O'yinni tanlang:", reply_markup=games_kb())


@dp.callback_query(F.data == "back_main")
async def back_to_main(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    with suppress(TelegramBadRequest):
        await callback.message.delete()
    await callback.message.answer("Asosiy menyu:", reply_markup=main_menu())


@dp.callback_query(F.data == "back_games")
async def back_to_games(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.answer("O'yinni tanlang:", reply_markup=games_kb())


@dp.callback_query(F.data == "play_dice")
async def play_dice_choice(callback: types.CallbackQuery, state: FSMContext):
    side = get_setting("mult_dice_side", "2")
    seven = get_setting("mult_dice_seven", "5")
    await callback.message.answer(
        f"🎲 Ikki zarni tashlaymiz. Tanlovingiz:\n\n"
        f"⬇️ 7 dan kam — {side}x\n"
        f"⬆️ 7 dan ko'p — {side}x\n"
        f"🎯 Aynan 7 — {seven}x",
        reply_markup=dice_choice_kb(),
    )


@dp.callback_query(F.data.in_({"dice_low", "dice_high", "dice_seven"}))
async def dice_pick(callback: types.CallbackQuery, state: FSMContext):
    pick = callback.data.split("_", 1)[1]  # low / high / seven
    await state.update_data(game="dice", dice_pick=pick)
    mb = int(get_setting("min_bet", "1000") or 1000)
    await callback.message.answer(
        f"Tikish miqdorini yozing (minimum {mb:,} {cur()}):",
        reply_markup=back_kb("back_games"),
    )
    await state.set_state(GameState.bet_amount)


@dp.callback_query(F.data.startswith("play_"))
async def start_bet(callback: types.CallbackQuery, state: FSMContext):
    game_type = callback.data.split("_", 1)[1]
    await state.update_data(game=game_type)
    mb = int(get_setting("min_bet", "1000") or 1000)
    await callback.message.answer(
        f"Tikish miqdorini yozing (minimum {mb:,} {cur()}):",
        reply_markup=back_kb("back_games"),
    )
    await state.set_state(GameState.bet_amount)


@dp.message(GameState.bet_amount)
async def process_bet(message: types.Message, state: FSMContext):
    if not message.text.isdigit():
        return await message.answer("Faqat raqam yozing!")

    bet = int(message.text)
    mb = int(get_setting("min_bet", "1000") or 1000)
    user_data = cursor.execute("SELECT balance FROM users WHERE id = ?", (message.from_user.id,)).fetchone()
    if not user_data:
        return await message.answer("/start bosing.")
    if bet < mb:
        return await message.answer(f"Minimal stavka: {mb:,} {cur()}")
    if bet > user_data[0]:
        return await message.answer("Mablag' yetarli emas!")

    data = await state.get_data()
    game = data['game']

    cursor.execute("UPDATE users SET balance = balance - ? WHERE id = ?", (bet, message.from_user.id))
    db.commit()

    win = 0
    if game == "basket":
        mult = float(get_setting("mult_basket", "2") or 2)
        dice = await message.answer_dice(emoji="🏀")
        await asyncio.sleep(4)
        if dice.dice.value >= 4:
            win = int(bet * mult)
            await message.answer(f"🎉 G'alaba! Yutuq: {win:,} {cur()}")
        else:
            await message.answer("❌ Afsus, tushmadi.")
    elif game == "bowling":
        m_strike = float(get_setting("mult_bowling_strike", "3") or 3)
        m_hit = float(get_setting("mult_bowling_hit", "1.5") or 1.5)
        dice = await message.answer_dice(emoji="🎳")
        await asyncio.sleep(4)
        if dice.dice.value == 6:
            win = int(bet * m_strike)
            await message.answer(f"🎳 STRIKE! Yutuq: {win:,} {cur()}")
        elif dice.dice.value >= 2:
            win = int(bet * m_hit)
            await message.answer(f"✨ {m_hit}x Yutuq: {win:,} {cur()}")
        else:
            await message.answer("❌ Hammasi yonidan o'tib ketdi.")
    elif game == "dice":
        m_side = float(get_setting("mult_dice_side", "2") or 2)
        m_seven = float(get_setting("mult_dice_seven", "5") or 5)
        pick = data.get("dice_pick", "low")
        d1 = await message.answer_dice(emoji="🎲")
        await asyncio.sleep(2)
        d2 = await message.answer_dice(emoji="🎲")
        await asyncio.sleep(4)
        total = d1.dice.value + d2.dice.value
        await message.answer(f"🎲 Natija: {d1.dice.value} + {d2.dice.value} = {total}")
        won = (
            (pick == "low" and total < 7)
            or (pick == "high" and total > 7)
            or (pick == "seven" and total == 7)
        )
        if won:
            mult = m_seven if pick == "seven" else m_side
            win = int(bet * mult)
            await message.answer(f"🎉 G'alaba! {mult}x — Yutuq: {win:,} {cur()}")
        else:
            await message.answer("❌ Afsus, tanlovingiz tushmadi.")

    if win > 0:
        cursor.execute(
            "UPDATE users SET balance = balance + ?, total_won = total_won + ? WHERE id = ?",
            (win, win, message.from_user.id),
        )
        db.commit()

    await state.clear()


# ============================================================
# ADMIN PANEL
# ============================================================
def is_admin(uid: int) -> bool:
    return uid == ADMIN_ID


def admin_kb():
    kb = InlineKeyboardBuilder()
    kb.row(types.InlineKeyboardButton(text="👥 Foydalanuvchilar", callback_data="adm_users"))
    kb.row(
        types.InlineKeyboardButton(text="🏆 TOP referal", callback_data="adm_top_ref"),
        types.InlineKeyboardButton(text="💎 TOP yutuq", callback_data="adm_top_win"),
    )
    kb.row(types.InlineKeyboardButton(text="🔧 Foydalanuvchini boshqarish", callback_data="adm_player"))
    kb.row(types.InlineKeyboardButton(text="📨 Xabar yuborish (broadcast)", callback_data="adm_broadcast"))
    kb.row(
        types.InlineKeyboardButton(text="💵 Referal summasi", callback_data="adm_ref_amt"),
        types.InlineKeyboardButton(text="💱 Valyuta", callback_data="adm_currency"),
    )
    kb.row(
        types.InlineKeyboardButton(text="💳 Depozit kartasi", callback_data="adm_card"),
        types.InlineKeyboardButton(text="📥 Min. depozit", callback_data="adm_min_dep"),
    )
    kb.row(
        types.InlineKeyboardButton(text="📤 Min. yechish", callback_data="adm_min_wd"),
        types.InlineKeyboardButton(text="🎁 Kunlik bonus", callback_data="adm_daily"),
    )
    kb.row(
        types.InlineKeyboardButton(text="📢 Majburiy kanal", callback_data="adm_sub_ch"),
        types.InlineKeyboardButton(text="📣 Rasmiy kanal", callback_data="adm_rasmiy_ch"),
    )
    kb.row(types.InlineKeyboardButton(text="🎮 O'yinlarni boshqarish", callback_data="adm_games"))
    kb.row(
        types.InlineKeyboardButton(text="📋 Vazifalar", callback_data="adm_tasks"),
        types.InlineKeyboardButton(text="🎟 Promo kodlar", callback_data="adm_promos"),
    )
    kb.row(types.InlineKeyboardButton(text="💵 To'lovlar kanali", callback_data="adm_pay_ch"))
    kb.row(
        types.InlineKeyboardButton(text="📞 Admin aloqasi", callback_data="adm_contact"),
        types.InlineKeyboardButton(text="👮 Adminlar", callback_data="adm_admins"),
    )
    kb.row(types.InlineKeyboardButton(text="📊 Statistika", callback_data="adm_stats"))
    return kb.as_markup()


def tasks_admin_kb():
    kb = InlineKeyboardBuilder()
    rows = cursor.execute("SELECT id, title, active FROM tasks ORDER BY id DESC").fetchall()
    for tid, title, active in rows:
        mark = "✅" if active else "⛔"
        kb.row(
            types.InlineKeyboardButton(text=f"{mark} {title}", callback_data=f"tk_toggle_{tid}"),
            types.InlineKeyboardButton(text="🗑", callback_data=f"tk_del_{tid}"),
        )
    kb.row(types.InlineKeyboardButton(text="➕ Yangi vazifa", callback_data="adm_add_task"))
    kb.row(types.InlineKeyboardButton(text="⬅️ Admin menyu", callback_data="adm_home"))
    return kb.as_markup()


def promos_admin_kb():
    kb = InlineKeyboardBuilder()
    rows = cursor.execute(
        "SELECT id, code, reward, max_uses, used_count FROM promo_codes ORDER BY id DESC"
    ).fetchall()
    for pid, code, reward, mu, used in rows:
        kb.row(
            types.InlineKeyboardButton(
                text=f"{code} — {reward:,} ({used}/{mu})", callback_data=f"pr_info_{pid}"
            ),
            types.InlineKeyboardButton(text="🗑", callback_data=f"pr_del_{pid}"),
        )
    kb.row(types.InlineKeyboardButton(text="➕ Yangi promo", callback_data="adm_add_promo"))
    kb.row(types.InlineKeyboardButton(text="⬅️ Admin menyu", callback_data="adm_home"))
    return kb.as_markup()


def games_admin_kb():
    kb = InlineKeyboardBuilder()
    kb.row(types.InlineKeyboardButton(text=f"🏀 Basket: {get_setting('mult_basket')}x", callback_data="gm_basket"))
    kb.row(types.InlineKeyboardButton(text=f"🎳 Bowling STRIKE: {get_setting('mult_bowling_strike')}x", callback_data="gm_bowling_strike"))
    kb.row(types.InlineKeyboardButton(text=f"🎳 Bowling HIT: {get_setting('mult_bowling_hit')}x", callback_data="gm_bowling_hit"))
    kb.row(types.InlineKeyboardButton(text=f"🎲 7 ostida/ustida: {get_setting('mult_dice_side')}x", callback_data="gm_dice_side"))
    kb.row(types.InlineKeyboardButton(text=f"🎲 Aynan 7: {get_setting('mult_dice_seven')}x", callback_data="gm_dice_seven"))
    kb.row(types.InlineKeyboardButton(text="⬅️ Admin menyu", callback_data="adm_home"))
    return kb.as_markup()


def admins_kb():
    kb = InlineKeyboardBuilder()
    kb.row(types.InlineKeyboardButton(text="➕ Admin qo'shish", callback_data="adm_add_admin"))
    kb.row(types.InlineKeyboardButton(text="➖ Admin o'chirish", callback_data="adm_rm_admin"))
    kb.row(types.InlineKeyboardButton(text="⬅️ Admin menyu", callback_data="adm_home"))
    return kb.as_markup()


def admin_back_kb():
    kb = InlineKeyboardBuilder()
    kb.row(types.InlineKeyboardButton(text="⬅️ Admin menyu", callback_data="adm_home"))
    return kb.as_markup()


@dp.message(Command("admin"))
async def admin_panel(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer("🛠 Admin panel:", reply_markup=admin_kb())


@dp.callback_query(F.data == "adm_home")
async def cb_adm_home(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.clear()
    await callback.message.answer("🛠 Admin panel:", reply_markup=admin_kb())


@dp.callback_query(F.data == "adm_stats")
async def cb_stats(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    total = cursor.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    bal_sum = cursor.execute("SELECT COALESCE(SUM(balance),0) FROM users").fetchone()[0]
    won_sum = cursor.execute("SELECT COALESCE(SUM(total_won),0) FROM users").fetchone()[0]
    await callback.message.answer(
        f"📊 Statistika\n\n"
        f"👥 Foydalanuvchilar: {total}\n"
        f"💰 Umumiy balans: {bal_sum:,} {cur()}\n"
        f"🏆 Umumiy yutuqlar: {won_sum:,} {cur()}",
        reply_markup=admin_back_kb(),
    )


@dp.callback_query(F.data == "adm_users")
async def cb_users(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    rows = cursor.execute(
        "SELECT id, username, full_name, joined_at FROM users ORDER BY joined_at DESC LIMIT 30"
    ).fetchall()
    if not rows:
        return await callback.message.answer("Foydalanuvchilar yo'q.", reply_markup=admin_back_kb())
    lines = ["👥 So'nggi 30 foydalanuvchi:\n"]
    for uid, un, fn, ja in rows:
        u = f"@{un}" if un else "—"
        lines.append(f"{uid} | {fn or '—'} | {u} | {ja or ''}")
    await callback.message.answer("\n".join(lines), reply_markup=admin_back_kb())


@dp.callback_query(F.data == "adm_top_ref")
async def cb_top_ref(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    rows = cursor.execute(
        "SELECT id, full_name, username, ref_count FROM users ORDER BY ref_count DESC LIMIT 20"
    ).fetchall()
    lines = ["🏆 TOP referallar:\n"]
    for i, (uid, fn, un, rc) in enumerate(rows, 1):
        u = f"@{un}" if un else str(uid)
        lines.append(f"{i}. {fn or u} — {rc} ta")
    await callback.message.answer("\n".join(lines) if rows else "Bo'sh.", reply_markup=admin_back_kb())


@dp.callback_query(F.data == "adm_top_win")
async def cb_top_win(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    rows = cursor.execute(
        "SELECT id, full_name, username, total_won FROM users ORDER BY total_won DESC LIMIT 20"
    ).fetchall()
    lines = [f"💎 TOP yutuq egalari ({cur()}):\n"]
    for i, (uid, fn, un, tw) in enumerate(rows, 1):
        u = f"@{un}" if un else str(uid)
        lines.append(f"{i}. {fn or u} — {tw:,}")
    await callback.message.answer("\n".join(lines) if rows else "Bo'sh.", reply_markup=admin_back_kb())


# --- Single-input admin actions ---
PROMPTS = {
    "adm_ref_amt": ("Yangi referal bonus summasini kiriting (raqam):", AdminState.set_referral),
    "adm_currency": ("Yangi valyuta nomini kiriting (masalan: so'm, USD):", AdminState.set_currency),
    "adm_card": ("Yangi depozit karta raqamini kiriting:", AdminState.set_card),
    "adm_min_wd": ("Yangi minimal yechish summasini kiriting:", AdminState.set_min_withdraw),
    "adm_min_dep": ("Yangi minimal depozit summasini kiriting:", AdminState.set_min_deposit),
    "adm_sub_ch": ("Majburiy kanal username'ini kiriting (@kanal). Bo'sh xabar — o'chirish.\nEslatma: bot kanalda admin bo'lishi shart.", AdminState.set_sub_channel),
    "adm_rasmiy_ch": ("Rasmiy kanal username'ini kiriting (@kanal). Bo'sh xabar — o'chirish.", AdminState.set_rasmiy_channel),
    "adm_broadcast": ("Yubormoqchi bo'lgan xabaringizni kiriting:", AdminState.broadcast),
    "adm_player": ("Foydalanuvchi ID raqamini kiriting:", AdminState.player_lookup),
    "adm_daily": ("Yangi kunlik bonus summasini kiriting (0 — o'chirish):", AdminState.set_daily_bonus),
    "adm_contact": ("Admin username'ini kiriting (@username). Bo'sh xabar — o'chirish.", AdminState.set_admin_contact),
    "adm_add_admin": ("Yangi admin Telegram ID'sini kiriting:", AdminState.add_admin),
    "adm_rm_admin": ("O'chiriladigan admin Telegram ID'sini kiriting:", AdminState.remove_admin),
    "adm_pay_ch": ("To'lovlar kanali username'ini kiriting (@kanal). Bo'sh xabar — o'chirish.\nBot kanalda admin bo'lishi shart.", AdminState.set_payments_channel),
    "adm_add_task": ("Yangi vazifa nomini kiriting (masalan: 'Kanalimizga obuna bo'l'):", AdminState.add_task_title),
    "adm_add_promo": ("Yangi promo kodni kiriting (masalan: WELCOME2025):", AdminState.add_promo_code),
}


@dp.callback_query(F.data.in_(PROMPTS.keys()))
async def cb_prompt(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    text, st = PROMPTS[callback.data]
    await state.set_state(st)
    await callback.message.answer(text, reply_markup=admin_back_kb())


@dp.message(AdminState.set_referral)
async def adm_set_ref(message: types.Message, state: FSMContext):
    if not message.text.isdigit():
        return await message.answer("Faqat raqam!")
    set_setting("referral_bonus", message.text)
    await state.clear()
    await message.answer(f"✅ Referal bonus: {int(message.text):,} {cur()}", reply_markup=admin_back_kb())


@dp.message(AdminState.set_currency)
async def adm_set_cur(message: types.Message, state: FSMContext):
    set_setting("currency", message.text.strip())
    await state.clear()
    await message.answer(f"✅ Valyuta: {message.text.strip()}", reply_markup=admin_back_kb())


@dp.message(AdminState.set_card)
async def adm_set_card(message: types.Message, state: FSMContext):
    set_setting("deposit_card", message.text.strip())
    await state.clear()
    await message.answer(f"✅ Karta: {message.text.strip()}", reply_markup=admin_back_kb())


@dp.message(AdminState.set_min_withdraw)
async def adm_set_mw(message: types.Message, state: FSMContext):
    if not message.text.isdigit():
        return await message.answer("Faqat raqam!")
    set_setting("min_withdraw", message.text)
    await state.clear()
    await message.answer(f"✅ Min. yechish: {int(message.text):,} {cur()}", reply_markup=admin_back_kb())


@dp.message(AdminState.set_min_deposit)
async def adm_set_md(message: types.Message, state: FSMContext):
    if not message.text.isdigit():
        return await message.answer("Faqat raqam!")
    set_setting("min_deposit", message.text)
    await state.clear()
    await message.answer(f"✅ Min. depozit: {int(message.text):,} {cur()}", reply_markup=admin_back_kb())


@dp.message(AdminState.set_sub_channel)
async def adm_set_sub(message: types.Message, state: FSMContext):
    val = message.text.strip()
    if val and not val.startswith("@"):
        val = "@" + val
    set_setting("sub_channel", val)
    await state.clear()
    label = val or "o'chirildi"
    await message.answer(
        "✅ Majburiy kanal: " + label + "\n\n"
        "⚠️ Bot ushbu kanalda administrator bo'lishi kerak, aks holda obuna tekshirilmaydi.",
        reply_markup=admin_back_kb(),
    )


@dp.message(AdminState.set_rasmiy_channel)
async def adm_set_rasmiy(message: types.Message, state: FSMContext):
    val = message.text.strip()
    if val and not val.startswith("@"):
        val = "@" + val
    set_setting("rasmiy_channel", val)
    await state.clear()
    label = val or "o'chirildi"
    await message.answer("✅ Rasmiy kanal: " + label, reply_markup=admin_back_kb())


@dp.message(AdminState.set_daily_bonus)
async def adm_set_daily(message: types.Message, state: FSMContext):
    if not message.text.isdigit():
        return await message.answer("Faqat raqam!")
    set_setting("daily_bonus", message.text)
    await state.clear()
    await message.answer(f"✅ Kunlik bonus: {int(message.text):,} {cur()}", reply_markup=admin_back_kb())


@dp.message(AdminState.set_admin_contact)
async def adm_set_contact(message: types.Message, state: FSMContext):
    val = message.text.strip()
    if val and not val.startswith("@"):
        val = "@" + val
    set_setting("admin_contact", val)
    await state.clear()
    label = val or "o'chirildi"
    await message.answer("✅ Admin aloqasi: " + label, reply_markup=admin_back_kb())


@dp.message(AdminState.add_admin)
async def adm_add_admin(message: types.Message, state: FSMContext):
    if not message.text.strip().lstrip("-").isdigit():
        return await message.answer("Faqat raqam ID!")
    new_id = int(message.text.strip())
    extra = [x.strip() for x in get_setting("extra_admins", "").split(",") if x.strip()]
    if str(new_id) not in extra and new_id != ADMIN_ID:
        extra.append(str(new_id))
    set_setting("extra_admins", ",".join(extra))
    await state.clear()
    await message.answer(f"✅ Admin qo'shildi: {new_id}", reply_markup=admins_kb())


@dp.message(AdminState.remove_admin)
async def adm_rm_admin(message: types.Message, state: FSMContext):
    if not message.text.strip().lstrip("-").isdigit():
        return await message.answer("Faqat raqam ID!")
    rid = message.text.strip()
    extra = [x.strip() for x in get_setting("extra_admins", "").split(",") if x.strip() and x.strip() != rid]
    set_setting("extra_admins", ",".join(extra))
    await state.clear()
    await message.answer(f"✅ Admin o'chirildi: {rid}", reply_markup=admins_kb())


@dp.callback_query(F.data == "adm_games")
async def cb_games(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    await callback.message.answer(
        "🎮 O'yin koeffitsentlarini boshqarish.\nO'zgartirish uchun tanlang:",
        reply_markup=games_admin_kb(),
    )


GAME_MULT_KEYS = {
    "gm_basket": ("mult_basket", "🏀 Basket koeffitsenti"),
    "gm_bowling_strike": ("mult_bowling_strike", "🎳 Bowling STRIKE koeffitsenti"),
    "gm_bowling_hit": ("mult_bowling_hit", "🎳 Bowling HIT koeffitsenti"),
    "gm_dice_side": ("mult_dice_side", "🎲 7 ostida/ustida koeffitsenti"),
    "gm_dice_seven": ("mult_dice_seven", "🎲 Aynan 7 koeffitsenti"),
}


@dp.callback_query(F.data.in_(GAME_MULT_KEYS.keys()))
async def cb_game_mult(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    key, label = GAME_MULT_KEYS[callback.data]
    await state.set_state(AdminState.set_game_mult)
    await state.update_data(mult_key=key, mult_label=label)
    await callback.message.answer(
        f"{label} uchun yangi qiymat (masalan: 2 yoki 1.5):",
        reply_markup=admin_back_kb(),
    )


@dp.message(AdminState.set_game_mult)
async def adm_set_game_mult(message: types.Message, state: FSMContext):
    try:
        v = float(message.text.replace(",", "."))
        if v <= 0:
            raise ValueError
    except ValueError:
        return await message.answer("Noto'g'ri qiymat! 0 dan katta son kiriting.")
    data = await state.get_data()
    key = data.get("mult_key")
    label = data.get("mult_label", "Koeffitsent")
    set_setting(key, str(v))
    await state.clear()
    await message.answer(f"✅ {label}: {v}x", reply_markup=games_admin_kb())


@dp.callback_query(F.data == "adm_admins")
async def cb_admins_list(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    ids = sorted(admin_ids())
    text = "👮 Adminlar ro'yxati:\n\n" + "\n".join(
        f"• {i}{'  (asosiy)' if i == ADMIN_ID else ''}" for i in ids
    )
    await callback.message.answer(text, reply_markup=admins_kb())


# --- Payments channel ---
@dp.message(AdminState.set_payments_channel)
async def adm_set_pay_ch(message: types.Message, state: FSMContext):
    val = message.text.strip()
    if val and not val.startswith("@"):
        val = "@" + val
    set_setting("payments_channel", val)
    await state.clear()
    label = val or "o'chirildi"
    await message.answer(
        "✅ To'lovlar kanali: " + label + "\n\n"
        "⚠️ Bot ushbu kanalda administrator bo'lishi kerak.",
        reply_markup=admin_back_kb(),
    )


# --- Tasks admin ---
@dp.callback_query(F.data == "adm_tasks")
async def cb_adm_tasks(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    await callback.message.answer(
        "📋 Vazifalarni boshqarish.\nTugmani bosib aktiv/passiv qiling, 🗑 — o'chirish.",
        reply_markup=tasks_admin_kb(),
    )


@dp.callback_query(F.data.startswith("tk_toggle_"))
async def cb_task_toggle(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    tid = int(callback.data.split("_")[-1])
    cursor.execute("UPDATE tasks SET active = 1 - active WHERE id = ?", (tid,))
    db.commit()
    await callback.message.edit_reply_markup(reply_markup=tasks_admin_kb())
    await callback.answer("Holati o'zgartirildi")


@dp.callback_query(F.data.startswith("tk_del_"))
async def cb_task_del(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    tid = int(callback.data.split("_")[-1])
    cursor.execute("DELETE FROM tasks WHERE id = ?", (tid,))
    cursor.execute("DELETE FROM task_completions WHERE task_id = ?", (tid,))
    db.commit()
    await callback.message.edit_reply_markup(reply_markup=tasks_admin_kb())
    await callback.answer("O'chirildi")


@dp.message(AdminState.add_task_title)
async def adm_task_title(message: types.Message, state: FSMContext):
    title = (message.text or "").strip()
    if not title:
        return await message.answer("Vazifa nomi bo'sh bo'lmasin.")
    await state.update_data(t_title=title)
    await state.set_state(AdminState.add_task_link)
    await message.answer(
        "Havolani kiriting (masalan kanal: @kanal yoki https://t.me/kanal). "
        "Havola kerak bo'lmasa '-' yuboring."
    )


@dp.message(AdminState.add_task_link)
async def adm_task_link(message: types.Message, state: FSMContext):
    link = (message.text or "").strip()
    if link == "-":
        link = ""
    await state.update_data(t_link=link)
    await state.set_state(AdminState.add_task_reward)
    await message.answer("Mukofot summasini kiriting (raqam):")


@dp.message(AdminState.add_task_reward)
async def adm_task_reward(message: types.Message, state: FSMContext):
    if not message.text or not message.text.strip().isdigit():
        return await message.answer("Faqat raqam!")
    reward = int(message.text.strip())
    data = await state.get_data()
    cursor.execute(
        "INSERT INTO tasks(title, link, reward) VALUES(?, ?, ?)",
        (data.get("t_title"), data.get("t_link", ""), reward),
    )
    db.commit()
    await state.clear()
    await message.answer(
        f"✅ Vazifa qo'shildi: {data.get('t_title')} — {reward:,} {cur()}",
        reply_markup=tasks_admin_kb(),
    )


# --- Promo admin ---
@dp.callback_query(F.data == "adm_promos")
async def cb_adm_promos(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    await callback.message.answer(
        "🎟 Promo kodlarni boshqarish:", reply_markup=promos_admin_kb()
    )


@dp.callback_query(F.data.startswith("pr_del_"))
async def cb_promo_del(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    pid = int(callback.data.split("_")[-1])
    cursor.execute("DELETE FROM promo_codes WHERE id = ?", (pid,))
    cursor.execute("DELETE FROM promo_redemptions WHERE promo_id = ?", (pid,))
    db.commit()
    await callback.message.edit_reply_markup(reply_markup=promos_admin_kb())
    await callback.answer("O'chirildi")


@dp.callback_query(F.data.startswith("pr_info_"))
async def cb_promo_info(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    pid = int(callback.data.split("_")[-1])
    row = cursor.execute(
        "SELECT code, reward, max_uses, used_count FROM promo_codes WHERE id=?", (pid,)
    ).fetchone()
    if not row:
        return await callback.answer("Topilmadi", show_alert=True)
    code, r, mu, used = row
    await callback.answer(f"{code}\nMukofot: {r}\nIshlatilgan: {used}/{mu}", show_alert=True)


@dp.message(AdminState.add_promo_code)
async def adm_promo_code(message: types.Message, state: FSMContext):
    code = (message.text or "").strip().upper()
    if not code:
        return await message.answer("Kod bo'sh bo'lmasin.")
    if cursor.execute("SELECT 1 FROM promo_codes WHERE code=?", (code,)).fetchone():
        return await message.answer("Bunday kod allaqachon mavjud. Boshqa kod kiriting:")
    await state.update_data(p_code=code)
    await state.set_state(AdminState.add_promo_reward)
    await message.answer("Mukofot summasini kiriting (raqam):")


@dp.message(AdminState.add_promo_reward)
async def adm_promo_reward(message: types.Message, state: FSMContext):
    if not message.text or not message.text.strip().isdigit():
        return await message.answer("Faqat raqam!")
    await state.update_data(p_reward=int(message.text.strip()))
    await state.set_state(AdminState.add_promo_uses)
    await message.answer("Necha kishi ishlata olsin? (raqam):")


@dp.message(AdminState.add_promo_uses)
async def adm_promo_uses(message: types.Message, state: FSMContext):
    if not message.text or not message.text.strip().isdigit():
        return await message.answer("Faqat raqam!")
    uses = int(message.text.strip())
    if uses <= 0:
        return await message.answer("0 dan katta son kiriting.")
    data = await state.get_data()
    cursor.execute(
        "INSERT INTO promo_codes(code, reward, max_uses) VALUES(?, ?, ?)",
        (data.get("p_code"), int(data.get("p_reward", 0)), uses),
    )
    db.commit()
    await state.clear()
    await message.answer(
        f"✅ Promo kod yaratildi:\n"
        f"Kod: {data.get('p_code')}\n"
        f"Mukofot: {int(data.get('p_reward', 0)):,} {cur()}\n"
        f"Limit: {uses} kishi",
        reply_markup=promos_admin_kb(),
    )


@dp.message(AdminState.broadcast)
async def adm_broadcast(message: types.Message, state: FSMContext):
    await state.clear()
    rows = cursor.execute("SELECT id FROM users").fetchall()
    sent = 0
    failed = 0
    await message.answer(f"📨 Yuborilmoqda... ({len(rows)} foydalanuvchi)")
    for (uid,) in rows:
        try:
            await message.copy_to(uid)
            sent += 1
        except (TelegramForbiddenError, TelegramBadRequest):
            failed += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)
    await message.answer(f"✅ Yuborildi: {sent}\n❌ Xato: {failed}", reply_markup=admin_back_kb())


# --- Player management ---
def player_kb(uid: int):
    kb = InlineKeyboardBuilder()
    kb.row(
        types.InlineKeyboardButton(text="💰 Balans o'zgartirish", callback_data=f"pl_bal_{uid}"),
    )
    row = cursor.execute("SELECT banned FROM users WHERE id = ?", (uid,)).fetchone()
    banned = row[0] if row else 0
    if banned:
        kb.row(types.InlineKeyboardButton(text="✅ Blokdan chiqarish", callback_data=f"pl_unban_{uid}"))
    else:
        kb.row(types.InlineKeyboardButton(text="🚫 Bloklash", callback_data=f"pl_ban_{uid}"))
    kb.row(types.InlineKeyboardButton(text="⬅️ Admin menyu", callback_data="adm_home"))
    return kb.as_markup()


def show_player_text(uid: int) -> str:
    row = cursor.execute(
        "SELECT id, username, full_name, balance, total_won, ref_count, banned FROM users WHERE id = ?",
        (uid,),
    ).fetchone()
    if not row:
        return ""
    pid, un, fn, bal, won, refs, banned = row
    return (
        f"👤 Foydalanuvchi\n\n"
        f"🆔 {pid}\n"
        f"📛 {fn or '—'} (@{un or '—'})\n"
        f"💰 Balans: {bal:,} {cur()}\n"
        f"🏆 Yutuqlar: {won:,} {cur()}\n"
        f"👥 Referallar: {refs}\n"
        f"Holat: {'🚫 Bloklangan' if banned else '✅ Faol'}"
    )


@dp.message(AdminState.player_lookup)
async def adm_player_lookup(message: types.Message, state: FSMContext):
    if not message.text.isdigit():
        return await message.answer("Faqat ID raqam!")
    uid = int(message.text)
    text = show_player_text(uid)
    if not text:
        await state.clear()
        return await message.answer("Topilmadi.", reply_markup=admin_back_kb())
    await state.clear()
    await message.answer(text, reply_markup=player_kb(uid))


@dp.callback_query(F.data.startswith("pl_ban_"))
async def cb_ban(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    uid = int(callback.data.split("_")[2])
    cursor.execute("UPDATE users SET banned = 1 WHERE id = ?", (uid,))
    db.commit()
    await callback.message.answer("🚫 Bloklandi.\n\n" + show_player_text(uid), reply_markup=player_kb(uid))


@dp.callback_query(F.data.startswith("pl_unban_"))
async def cb_unban(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    uid = int(callback.data.split("_")[2])
    cursor.execute("UPDATE users SET banned = 0 WHERE id = ?", (uid,))
    db.commit()
    await callback.message.answer("✅ Blokdan chiqarildi.\n\n" + show_player_text(uid), reply_markup=player_kb(uid))


@dp.callback_query(F.data.startswith("pl_bal_"))
async def cb_bal_prompt(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    uid = int(callback.data.split("_")[2])
    await state.set_state(AdminState.player_balance)
    await state.update_data(target=uid)
    await callback.message.answer(
        "Balansga qo'shiladigan summani kiriting (manfiy son ham mumkin, masalan -5000):",
        reply_markup=admin_back_kb(),
    )


@dp.message(AdminState.player_balance)
async def adm_player_balance(message: types.Message, state: FSMContext):
    txt = message.text.strip()
    try:
        delta = int(txt)
    except ValueError:
        return await message.answer("Faqat butun son!")
    data = await state.get_data()
    uid = data.get("target")
    cursor.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (delta, uid))
    db.commit()
    await state.clear()
    await message.answer(
        f"✅ Balans yangilandi ({delta:+,} {cur()}).\n\n" + show_player_text(uid),
        reply_markup=player_kb(uid),
    )


# --- MAIN ---
async def main():
    while True:
        try:
            await dp.start_polling(
                bot,
                polling_timeout=30,
                handle_signals=False,
                allowed_updates=dp.resolve_used_update_types(),
            )
        except Exception as e:
            logging.exception("Polling crashed, restarting in 5s: %s", e)
            await asyncio.sleep(5)


if __name__ == "__main__"
    asyncio.run(main())
