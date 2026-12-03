import asyncio
import csv
import io
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import BaseFilter, Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
DB_PATH = os.getenv("DB_PATH", "bookings.db")
TZ = timezone(timedelta(hours=int(os.getenv("TZ_OFFSET", "3"))))
DEMO = os.getenv("DEMO_MODE", "0") == "1"  # в демо-режиме админка открыта всем
ADMIN_IDS = {
    int(x)
    for x in re.split(r"[,\s]+", os.getenv("ADMIN_IDS", "") + "," + os.getenv("ADMIN_CHAT_ID", ""))
    if x.strip().lstrip("-").isdigit()
}
WD = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

DEFAULTS = {
    "biz_name": "Барбершоп «Демо»",
    "address": "ул. Примерная, 1",
    "phone": "+7 900 000-00-00",
    "about": "Работаем ежедневно. Запись онлайн 24/7, напоминаем о визите.",
    "work_start": "10:00",
    "work_end": "20:00",
    "step": "30",
    "days_ahead": "7",
    "days_off": "6",
}


def is_admin(uid: int) -> bool:
    if DEMO or uid in ADMIN_IDS:
        return True
    try:
        return run("SELECT 1 FROM admins WHERE user_id=?", (uid,), "one") is not None
    except sqlite3.Error:
        return False


def all_admin_ids() -> set:
    try:
        return set(ADMIN_IDS) | {r[0] for r in run("SELECT user_id FROM admins", (), "all")}
    except sqlite3.Error:
        return set(ADMIN_IDS)


class IsAdmin(BaseFilter):
    async def __call__(self, obj) -> bool:
        return bool(obj.from_user) and is_admin(obj.from_user.id)


class Booking(StatesGroup):
    contact = State()
    promo = State()


class Adm(StatesGroup):
    service = State()
    master = State()
    hours = State()
    field = State()
    broadcast = State()
    promo = State()
    photo = State()
    admin = State()


# ================= база данных =================
def conn_():
    c = sqlite3.connect(DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def run(sql, args=(), fetch=None):
    c = conn_()
    try:
        cur = c.execute(sql, args)
        c.commit()
        if fetch == "all":
            return cur.fetchall()
        if fetch == "one":
            return cur.fetchone()
        return cur.lastrowid
    finally:
        c.close()


def pick_db_path():
    """Если путь из DB_PATH недоступен, работаем с локальным файлом, а не падаем."""
    global DB_PATH
    DB_PATH = DB_PATH.strip().strip("\"'")
    try:
        folder = os.path.dirname(DB_PATH)
        if folder:
            os.makedirs(folder, exist_ok=True)
        conn_().close()
    except (OSError, sqlite3.Error) as e:
        logging.warning("DB_PATH=%r недоступен (%s). Использую bookings.db без сохранения между деплоями.", DB_PATH, e)
        DB_PATH = "bookings.db"


def init_db():
    pick_db_path()
    c = conn_()
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS services(id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT, price INTEGER, dur INTEGER, active INTEGER DEFAULT 1);
        CREATE TABLE IF NOT EXISTS masters(id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT, active INTEGER DEFAULT 1);
        CREATE TABLE IF NOT EXISTS users(user_id INTEGER PRIMARY KEY, name TEXT, phone TEXT, username TEXT);
        CREATE TABLE IF NOT EXISTS blocked(day TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS promos(code TEXT PRIMARY KEY, percent INTEGER, active INTEGER DEFAULT 1, uses INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS waitlist(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, svc_id INTEGER, day TEXT,
            UNIQUE(user_id, svc_id, day));
        CREATE TABLE IF NOT EXISTS photos(id INTEGER PRIMARY KEY AUTOINCREMENT, file_id TEXT);
        CREATE TABLE IF NOT EXISTS admins(user_id INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS bookings(id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER, svc_id INTEGER, master_id INTEGER, day TEXT, start INTEGER, dur INTEGER,
            price INTEGER, name TEXT, phone TEXT, status TEXT DEFAULT 'active',
            r24 INTEGER DEFAULT 0, r1 INTEGER DEFAULT 0, rating INTEGER);
        """
    )
    c.commit()
    cols = {r[1] for r in c.execute("PRAGMA table_info(bookings)")}
    for col, ddl in (("discount", "INTEGER DEFAULT 0"), ("promo", "TEXT")):
        if col not in cols:
            c.execute(f"ALTER TABLE bookings ADD COLUMN {col} {ddl}")
    c.commit()
    if not c.execute("SELECT 1 FROM services").fetchone():
        c.executemany(
            "INSERT INTO services(name,price,dur) VALUES(?,?,?)",
            [("Стрижка", 1500, 45), ("Борода", 800, 30), ("Стрижка + борода", 2100, 75), ("Детская стрижка", 1000, 30)],
        )
    if not c.execute("SELECT 1 FROM masters").fetchone():
        c.executemany("INSERT INTO masters(name) VALUES(?)", [("Алексей",), ("Дмитрий",)])
    c.commit()
    c.close()


def get(k):
    r = run("SELECT v FROM settings WHERE k=?", (k,), "one")
    return r["v"] if r else DEFAULTS[k]


def put(k, v):
    run("INSERT INTO settings(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


# ================= время =================
def now():
    return datetime.now(TZ)


def to_min(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def hm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def day_label(iso: str) -> str:
    d = datetime.strptime(iso, "%Y-%m-%d")
    return f"{WD[d.weekday()]} {d.strftime('%d.%m')}"


def days_off() -> set:
    return {int(x) for x in get("days_off").split(",") if x.strip().isdigit()}


def is_open_day(iso: str) -> bool:
    d = datetime.strptime(iso, "%Y-%m-%d")
    if d.weekday() in days_off():
        return False
    return not run("SELECT 1 FROM blocked WHERE day=?", (iso,), "one")


def start_dt(iso: str, start: int) -> datetime:
    return datetime.strptime(iso, "%Y-%m-%d").replace(tzinfo=TZ) + timedelta(minutes=start)


# ================= доступность =================
def active_masters(mid: int = 0):
    if mid:
        return run("SELECT * FROM masters WHERE id=? AND active=1", (mid,), "all")
    return run("SELECT * FROM masters WHERE active=1 ORDER BY id", (), "all")


def master_free(c, day, mid, start, dur) -> bool:
    r = c.execute(
        "SELECT 1 FROM bookings WHERE master_id=? AND day=? AND status='active' AND start<? AND start+dur>?",
        (mid, day, start + dur, start),
    ).fetchone()
    return r is None


def free_slots(svc_id: int, mid: int, day: str) -> list:
    svc = run("SELECT * FROM services WHERE id=?", (svc_id,), "one")
    if not svc or not is_open_day(day):
        return []
    ws, we, step = to_min(get("work_start")), to_min(get("work_end")), max(5, int(get("step")))
    masters = active_masters(mid)
    n = now()
    min_start = (n.hour * 60 + n.minute + 30) if day == n.strftime("%Y-%m-%d") else 0
    c = conn_()
    try:
        out = []
        for t in range(ws, we - svc["dur"] + 1, step):
            if t < min_start:
                continue
            if any(master_free(c, day, m["id"], t, svc["dur"]) for m in masters):
                out.append(t)
        return out
    finally:
        c.close()


def create_booking(user_id, svc_id, mid, day, start, name, phone, discount=0, promo=None):
    svc = run("SELECT * FROM services WHERE id=?", (svc_id,), "one")
    c = conn_()
    try:
        c.execute("BEGIN IMMEDIATE")
        chosen = None
        for m in active_masters(mid):
            if master_free(c, day, m["id"], start, svc["dur"]):
                chosen = m["id"]
                break
        if chosen is None:
            c.rollback()
            return None
        cur = c.execute(
            "INSERT INTO bookings(user_id,svc_id,master_id,day,start,dur,price,name,phone,discount,promo) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (user_id, svc_id, chosen, day, start, svc["dur"], svc["price"] * (100 - discount) // 100,
             name, phone, discount, promo),
        )
        if promo:
            c.execute("UPDATE promos SET uses=uses+1 WHERE code=?", (promo,))
        c.commit()
        return cur.lastrowid
    finally:
        c.close()


BK_SQL = """SELECT b.*, s.name AS svc, m.name AS master FROM bookings b
            LEFT JOIN services s ON s.id=b.svc_id LEFT JOIN masters m ON m.id=b.master_id"""


def booking(bid):
    return run(BK_SQL + " WHERE b.id=?", (bid,), "one")


def line(b, with_client=False) -> str:
    s = f"{day_label(b['day'])} {hm(b['start'])}–{hm(b['start'] + b['dur'])} · {b['svc']} · {b['master']}"
    if with_client:
        s += f" · {b['name']}, {b['phone']}"
    if b["discount"]:
        s += f" · −{b['discount']}%"
    return s


def bookings_between(d1, d2, limit=15):
    return run(
        BK_SQL + " WHERE b.status='active' AND b.day>=? AND b.day<=? ORDER BY b.day,b.start LIMIT ?",
        (d1, d2, limit),
        "all",
    )


# ================= интерфейс =================
def kb(rows):
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in r] for r in rows]
    )


async def show(c: CallbackQuery, text, markup=None):
    try:
        await c.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest:
        await c.message.answer(text, reply_markup=markup)
    await c.answer()


def main_menu(uid):
    rows = [
        [("📝 Записаться", "book")],
        [("👤 Личный кабинет", "me"), ("📋 Мои записи", "my")],
        [("💰 Прайс", "price"), ("ℹ️ О нас", "about")],
    ]
    if run("SELECT 1 FROM photos LIMIT 1", (), "one"):
        rows.insert(2, [("🖼 Наши работы", "works")])
    if is_admin(uid):
        rows.append([("🛠 Админ-панель", "adm")])
    return kb(rows)


def svc_text(s) -> str:
    return f"{s['name']} — {s['price']} ₽ · {s['dur']} мин"


async def notify_admins(bot: Bot, text: str):
    for uid in all_admin_ids():
        try:
            await bot.send_message(uid, text)
        except Exception:
            logging.warning("Не удалось уведомить админа %s", uid)


client = Router()
admin = Router()
admin.message.filter(IsAdmin())
admin.callback_query.filter(IsAdmin())


# ================= клиент =================
def remember_user(m):
    u = m.from_user
    run(
        "INSERT INTO users(user_id,name,username) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET username=excluded.username",
        (u.id, u.full_name, u.username),
    )


@client.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    remember_user(m)
    await m.answer(
        f"Здравствуйте! Это {get('biz_name')}.\nЗапишу вас онлайн за полминуты.",
        reply_markup=main_menu(m.from_user.id),
    )


@client.callback_query(F.data == "menu")
async def menu(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(c, f"{get('biz_name')}. Что хотите сделать?", main_menu(c.from_user.id))


@client.callback_query(F.data == "price")
async def price(c: CallbackQuery):
    rows = run("SELECT * FROM services WHERE active=1", (), "all")
    text = "💰 Прайс:\n\n" + "\n".join("• " + svc_text(s) for s in rows)
    await show(c, text, kb([[("📝 Записаться", "book")], [("« Меню", "menu")]]))


@client.callback_query(F.data == "about")
async def about(c: CallbackQuery):
    text = (
        f"{get('biz_name')}\n📍 {get('address')}\n📞 {get('phone')}\n"
        f"🕒 {get('work_start')}–{get('work_end')}, выходные: "
        f"{', '.join(WD[i] for i in sorted(days_off())) or 'нет'}\n\n{get('about')}"
    )
    await show(c, text, kb([[("« Меню", "menu")]]))


LOYALTY_EVERY = 5  # каждый 6-й визит со скидкой
LOYALTY_PERCENT = 20


def visits_count(uid) -> int:
    return run("SELECT COUNT(*) FROM bookings WHERE user_id=? AND status IN ('active','done')", (uid,), "one")[0]


def loyalty_percent(uid) -> int:
    return LOYALTY_PERCENT if visits_count(uid) % (LOYALTY_EVERY + 1) == LOYALTY_EVERY else 0


def get_promo(code):
    if not code:
        return None
    return run("SELECT * FROM promos WHERE code=? AND active=1", (code.strip().upper(),), "one")


def calc_discount(uid, promo_code):
    """Возвращает (процент, пояснение, код промокода). Скидки не суммируются, берётся большая."""
    loy, pr = loyalty_percent(uid), get_promo(promo_code)
    pp = pr["percent"] if pr else 0
    if pp > loy:
        return pp, f"промокод {pr['code']}", pr["code"]
    if loy:
        return loy, "бонус за лояльность", None
    return 0, "", None


@client.callback_query(F.data == "me")
async def cabinet(c: CallbackQuery):
    uid = c.from_user.id
    u = run("SELECT * FROM users WHERE user_id=?", (uid,), "one")
    q = lambda sql, a=(): run(sql, a, "one")[0] or 0
    done = q("SELECT COUNT(*) FROM bookings WHERE user_id=? AND status='done'", (uid,))
    spent = q("SELECT SUM(price) FROM bookings WHERE user_id=? AND status='done'", (uid,))
    up = [b for b in run(BK_SQL + " WHERE b.user_id=? AND b.status='active' ORDER BY b.day,b.start", (uid,), "all")
          if start_dt(b["day"], b["start"]) > now()]
    left = LOYALTY_EVERY - (visits_count(uid) % (LOYALTY_EVERY + 1))
    text = (
        f"👤 Личный кабинет\n\nИмя: {(u and u['name']) or c.from_user.full_name}\n"
        f"Телефон: {(u and u['phone']) or 'не указан'}\n\n"
        f"Визитов: {done}\nПотрачено: {spent} ₽\n"
        + (f"🎁 Ваша следующая запись со скидкой {LOYALTY_PERCENT}%!\n\n" if left == 0
           else f"🎁 До визита со скидкой {LOYALTY_PERCENT}%: {left}\n\n")
        + ("Ближайшая запись:\n" + line(up[0]) if up else "Ближайших записей нет.")
    )
    await show(c, text, kb([
        [("📋 Мои записи", "my"), ("🕘 История", "hist")],
        [("✏️ Изменить контакт", "chg"), ("📝 Записаться", "book")],
        [("« Меню", "menu")],
    ]))


@client.callback_query(F.data == "hist")
async def history(c: CallbackQuery):
    rows = run(BK_SQL + " WHERE b.user_id=? AND b.status IN ('done','cancelled') ORDER BY b.day DESC,b.start DESC LIMIT 10",
               (c.from_user.id,), "all")
    text = "🕘 История визитов\n\n" + ("\n".join(("✅ " if b["status"] == "done" else "❌ ") + line(b) for b in rows) or "Пока пусто.")
    await show(c, text, kb([[("« Кабинет", "me")]]))


@client.callback_query(F.data == "chg")
async def change_contact(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(Booking.contact)
    await c.message.answer(
        "Отправьте новый контакт: кнопкой или текстом (имя и телефон).",
        reply_markup=ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="📱 Отправить мой номер", request_contact=True)]],
            resize_keyboard=True, one_time_keyboard=True),
    )
    await c.answer()


@client.callback_query(F.data == "works")
async def works(c: CallbackQuery, bot: Bot):
    await c.answer()
    ph = [p["file_id"] for p in run("SELECT file_id FROM photos ORDER BY id DESC LIMIT 10", (), "all")][::-1]
    if not ph:
        return await c.message.answer("Портфолио пока пусто.")
    if len(ph) == 1:
        await bot.send_photo(c.from_user.id, ph[0])
    else:
        await bot.send_media_group(c.from_user.id, [InputMediaPhoto(media=f) for f in ph])
    await c.message.answer("Наши работы 👆", reply_markup=kb([[("📝 Записаться", "book")], [("« Меню", "menu")]]))


@client.callback_query(F.data == "book")
async def book(c: CallbackQuery):
    rows = run("SELECT * FROM services WHERE active=1", (), "all")
    await show(c, "Выберите услугу:", kb([[(svc_text(s), f"s:{s['id']}")] for s in rows] + [[("« Меню", "menu")]]))


async def show_masters(c: CallbackQuery, svc):
    ms = active_masters()
    if len(ms) <= 1:
        return await show_days(c, svc, 0)
    rows = [[("Любой свободный мастер", f"m:{svc}:0")]] + [[(m["name"], f"m:{svc}:{m['id']}")] for m in ms]
    await show(c, "Выберите мастера:", kb(rows + [[("« Назад", "book")]]))


@client.callback_query(F.data.startswith("s:"))
async def pick_service(c: CallbackQuery):
    await show_masters(c, int(c.data.split(":")[1]))


def full_days(svc) -> list:
    """Рабочие дни, где свободных окон нет (для листа ожидания)."""
    n, out = now(), []
    for i in range(int(get("days_ahead"))):
        iso = (n + timedelta(days=i)).strftime("%Y-%m-%d")
        if is_open_day(iso) and not free_slots(svc, 0, iso):
            out.append(iso)
    return out


async def show_days(c: CallbackQuery, svc, mid):
    n = now()
    btns = []
    for i in range(int(get("days_ahead"))):
        iso = (n + timedelta(days=i)).strftime("%Y-%m-%d")
        if free_slots(svc, mid, iso):
            btns.append((day_label(iso), f"d:{svc}:{mid}:{iso}"))
    full = full_days(svc)
    if not btns and not full:
        return await show(c, "Свободных дат пока нет. Загляните позже.", kb([[("« Меню", "menu")]]))
    rows = [btns[i : i + 2] for i in range(0, len(btns), 2)]
    if full:
        rows.append([("🔔 Лист ожидания", f"wl:{svc}")])
    text = "Выберите день:" if btns else "На ближайшие дни окон нет. Можно встать в лист ожидания."
    await show(c, text, kb(rows + [[("« Назад", f"s:{svc}")]]))


@client.callback_query(F.data.startswith("wl:"))
async def waitlist_days(c: CallbackQuery):
    svc = int(c.data[3:])
    btns = [(day_label(iso), f"wj:{svc}:{iso}") for iso in full_days(svc)]
    if not btns:
        return await show(c, "Сейчас везде есть свободные окна.", kb([[("📝 Записаться", f"s:{svc}")]]))
    rows = [btns[i : i + 2] for i in range(0, len(btns), 2)]
    await show(c, "На какой день сообщить, если освободится окно?", kb(rows + [[("« Назад", f"s:{svc}")]]))


@client.callback_query(F.data.startswith("wj:"))
async def waitlist_join(c: CallbackQuery):
    _, svc, day = c.data.split(":")
    run("INSERT OR IGNORE INTO waitlist(user_id,svc_id,day) VALUES(?,?,?)", (c.from_user.id, int(svc), day))
    await show(c, f"🔔 Готово! Сообщу, если на {day_label(day)} освободится окно.", kb([[("« Меню", "menu")]]))


async def notify_waitlist(bot: Bot, day: str):
    for w in run("SELECT * FROM waitlist WHERE day=?", (day,), "all"):
        if free_slots(w["svc_id"], 0, day):
            run("DELETE FROM waitlist WHERE id=?", (w["id"],))
            try:
                await bot.send_message(
                    w["user_id"],
                    f"🔔 Освободилось окно на {day_label(day)}. Успейте записаться!",
                    reply_markup=kb([[("📝 Записаться", f"s:{w['svc_id']}")]]),
                )
            except Exception:
                logging.warning("Не удалось отправить уведомление из листа ожидания")


@client.callback_query(F.data.startswith("m:"))
async def pick_master(c: CallbackQuery):
    _, svc, mid = c.data.split(":")
    await show_days(c, int(svc), int(mid))


@client.callback_query(F.data.startswith("d:"))
async def pick_day(c: CallbackQuery):
    _, svc, mid, day = c.data.split(":")
    slots = free_slots(int(svc), int(mid), day)
    if not slots:
        await c.answer("На этот день окон уже нет", show_alert=True)
        return await show_days(c, int(svc), int(mid))
    btns = [(hm(t), f"t:{svc}:{mid}:{day}:{hm(t).replace(':', '')}") for t in slots]
    rows = [btns[i : i + 4] for i in range(0, len(btns), 4)]
    await show(c, f"{day_label(day)}. Выберите время:", kb(rows + [[("« Назад", f"m:{svc}:{mid}")]]))


def confirm_kb():
    return kb([[("✅ Подтвердить", "ok")], [("🏷 Промокод", "promo")], [("« Отмена", "menu")]])


def summary(d, uid) -> str:
    s = run("SELECT * FROM services WHERE id=?", (d["svc"],), "one")
    master = "любой свободный" if not d["mid"] else run("SELECT name FROM masters WHERE id=?", (d["mid"],), "one")["name"]
    pct, why, _ = calc_discount(uid, d.get("promo"))
    cost = f"{s['price']} ₽" if not pct else f"{s['price']} ₽ → {s['price'] * (100 - pct) // 100} ₽ (−{pct}%, {why})"
    return (
        f"Проверьте запись:\n\n{s['name']} ({s['dur']} мин)\n{day_label(d['day'])} в {hm(d['start'])}\n"
        f"Мастер: {master}\nСтоимость: {cost}"
    )


@client.callback_query(F.data.startswith("t:"))
async def pick_time(c: CallbackQuery, state: FSMContext):
    _, svc, mid, day, t = c.data.split(":")
    start = to_min(t[:2] + ":" + t[2:])
    if start not in free_slots(int(svc), int(mid), day):
        await c.answer("Это время только что заняли", show_alert=True)
        return await c.message.edit_text("Выберите другое время:", reply_markup=kb([[("« Назад", f"m:{svc}:{mid}")]]))
    await state.update_data(svc=int(svc), mid=int(mid), day=day, start=start)
    u = run("SELECT * FROM users WHERE user_id=?", (c.from_user.id,), "one")
    if u and u["phone"]:
        d = await state.get_data()
        return await show(c, summary(d, c.from_user.id) + f"\nКонтакт: {u['name']}, {u['phone']}", confirm_kb())
    await state.set_state(Booking.contact)
    await c.message.edit_text("Почти готово.")
    await c.message.answer(
        "Оставьте контакт: нажмите кнопку или напишите имя и телефон одним сообщением.",
        reply_markup=ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="📱 Отправить мой номер", request_contact=True)]],
            resize_keyboard=True,
            one_time_keyboard=True,
        ),
    )
    await c.answer()


@client.message(Booking.contact)
async def got_contact(m: Message, state: FSMContext):
    if m.contact:
        name, phone = m.contact.first_name or m.from_user.full_name, m.contact.phone_number
    else:
        text = (m.text or "").strip()
        found = re.search(r"\+?\d[\d\s\-()]{5,}", text)
        if not found:
            return await m.answer("Не вижу номера. Напишите, например: Иван +7 900 123-45-67")
        phone = found.group().strip()
        name = (text.replace(found.group(), "").strip(" ,.-") or m.from_user.full_name)[:60]
    run(
        "INSERT INTO users(user_id,name,phone,username) VALUES(?,?,?,?) ON CONFLICT(user_id) "
        "DO UPDATE SET name=excluded.name, phone=excluded.phone, username=excluded.username",
        (m.from_user.id, name, phone, m.from_user.username),
    )
    d = await state.get_data()
    await state.set_state(None)
    if not d.get("svc"):
        await m.answer("Контакт обновлён ✅", reply_markup=ReplyKeyboardRemove())
        return await m.answer("Что дальше?", reply_markup=kb([[("👤 Кабинет", "me")], [("📝 Записаться", "book")]]))
    await m.answer("Спасибо!", reply_markup=ReplyKeyboardRemove())
    await m.answer(summary(d, m.from_user.id) + f"\nКонтакт: {name}, {phone}", reply_markup=confirm_kb())


@client.callback_query(F.data == "promo")
async def ask_promo(c: CallbackQuery, state: FSMContext):
    await state.set_state(Booking.promo)
    await c.message.answer("Введите промокод:")
    await c.answer()


@client.message(Booking.promo)
async def got_promo(m: Message, state: FSMContext):
    await state.set_state(None)
    d = await state.get_data()
    if not d.get("svc"):
        return await m.answer("Сессия устарела.", reply_markup=main_menu(m.from_user.id))
    pr = get_promo(m.text or "")
    if pr:
        await state.update_data(promo=pr["code"])
        d["promo"] = pr["code"]
        await m.answer(f"Промокод применён: −{pr['percent']}%")
    else:
        await m.answer("Такого промокода нет или он отключён.")
    u = run("SELECT * FROM users WHERE user_id=?", (m.from_user.id,), "one")
    await m.answer(summary(d, m.from_user.id) + (f"\nКонтакт: {u['name']}, {u['phone']}" if u else ""), reply_markup=confirm_kb())


@client.callback_query(F.data == "ok")
async def confirm(c: CallbackQuery, state: FSMContext, bot: Bot):
    d = await state.get_data()
    u = run("SELECT * FROM users WHERE user_id=?", (c.from_user.id,), "one")
    if not d.get("svc") or not u or not u["phone"]:
        return await show(c, "Сессия устарела, начнём заново.", kb([[("📝 Записаться", "book")]]))
    pct, _, code = calc_discount(c.from_user.id, d.get("promo"))
    bid = create_booking(c.from_user.id, d["svc"], d["mid"], d["day"], d["start"], u["name"], u["phone"], pct, code)
    await state.clear()
    if not bid:
        return await show(c, "Увы, это время уже заняли. Выберите другое.", kb([[("📝 Записаться", "book")]]))
    b = booking(bid)
    await show(
        c,
        f"✅ Вы записаны!\n\n{line(b)}\n📍 {get('address')}\n\nНапомню за сутки и за час.",
        kb([[("📋 Мои записи", "my")], [("« Меню", "menu")]]),
    )
    await notify_admins(bot, f"🆕 Новая запись\n{line(b, True)}")


async def send_my(uid, send):
    rows = run(
        BK_SQL + " WHERE b.user_id=? AND b.status='active' AND b.day>=? ORDER BY b.day,b.start",
        (uid, now().strftime("%Y-%m-%d")),
        "all",
    )
    rows = [b for b in rows if start_dt(b["day"], b["start"]) > now()]
    if not rows:
        return await send("Активных записей нет.", kb([[("📝 Записаться", "book")], [("« Меню", "menu")]]))
    for b in rows:
        await send(line(b), kb([[("🔁 Перенести", f"rs:{b['id']}"), ("❌ Отменить", f"cx:{b['id']}")]]))


@client.callback_query(F.data == "my")
async def my_cb(c: CallbackQuery):
    await c.answer()
    await send_my(c.from_user.id, lambda t, k: c.message.answer(t, reply_markup=k))


@client.message(Command("my"))
async def my_cmd(m: Message):
    await send_my(m.from_user.id, lambda t, k: m.answer(t, reply_markup=k))


async def cancel_by_client(c: CallbackQuery, bot: Bot, bid: int):
    b = booking(bid)
    if not b or b["user_id"] != c.from_user.id or b["status"] != "active":
        await c.answer("Запись не найдена", show_alert=True)
        return None
    run("UPDATE bookings SET status='cancelled' WHERE id=?", (bid,))
    await notify_admins(bot, f"❌ Клиент отменил запись\n{line(b, True)}")
    await notify_waitlist(bot, b["day"])
    return b


@client.callback_query(F.data.startswith("cx:"))
async def cancel_my(c: CallbackQuery, bot: Bot):
    if await cancel_by_client(c, bot, int(c.data[3:])):
        await show(c, "Запись отменена.", kb([[("📝 Записаться снова", "book")]]))


@client.callback_query(F.data.startswith("rs:"))
async def reschedule(c: CallbackQuery, bot: Bot):
    b = await cancel_by_client(c, bot, int(c.data[3:]))
    if b:
        await show_masters(c, b["svc_id"])


@client.callback_query(F.data.startswith("rv:"))
async def review(c: CallbackQuery, bot: Bot):
    _, bid, stars = c.data.split(":")
    b = booking(int(bid))
    if not b or b["user_id"] != c.from_user.id:
        return await c.answer()
    run("UPDATE bookings SET rating=? WHERE id=?", (int(stars), int(bid)))
    await show(c, "Спасибо за оценку! Будем рады видеть вас снова.", kb([[("📝 Записаться", "book")]]))
    await notify_admins(bot, f"{'⭐' * int(stars)} Отзыв: {b['name']}, {b['svc']} ({b['master']})")


# ================= админка =================
ADM_MENU = [
    [("📅 Сегодня", "a:day:0"), ("📆 Завтра", "a:day:1")],
    [("🗓 Ближайшие", "a:up"), ("📊 Статистика", "a:st")],
    [("💇 Услуги", "a:sv"), ("👤 Мастера", "a:ms")],
    [("⏰ Расписание", "a:sch"), ("🏢 О бизнесе", "a:bz")],
    [("🏷 Промокоды", "a:pr"), ("🖼 Портфолио", "a:ph")],
    [("📢 Рассылка", "a:bc"), ("📤 Экспорт CSV", "a:csv")],
    [("👑 Админы", "a:ad")],
]


def adm_summary() -> str:
    n = now()
    today = n.strftime("%Y-%m-%d")
    q = lambda sql, a=(): run(sql, a, "one")[0] or 0
    cnt = q("SELECT COUNT(*) FROM bookings WHERE day=? AND status IN ('active','done')", (today,))
    rev = q("SELECT SUM(price) FROM bookings WHERE day=? AND status IN ('active','done')", (today,))
    new = q("SELECT COUNT(*) FROM users")
    nxt = [b for b in bookings_between(today, "9999-12-31", 30) if start_dt(b["day"], b["start"]) > n][:1]
    busy = run("SELECT COUNT(*) FROM masters WHERE active=1", (), "one")[0]
    return (
        f"🛠 Дашборд администратора{' (демо)' if DEMO else ''}\n\n"
        f"📅 Сегодня записей: {cnt}\n💰 Выручка за сегодня: {rev} ₽\n"
        f"👥 Клиентов в базе: {new}\n👤 Активных мастеров: {busy}\n\n"
        + ("⏭ Следующая запись:\n" + line(nxt[0], True) if nxt else "⏭ Ближайших записей нет.")
    )


@admin.message(Command("admin"))
async def adm_cmd(m: Message, state: FSMContext):
    await state.clear()
    remember_user(m)
    await m.answer(adm_summary(), reply_markup=adm_menu())


def adm_menu():
    rows = list(ADM_MENU)
    if DEMO:
        rows.append([("🎲 Наполнить примерами", "a:seed")])
    rows.append([("« Клиентское меню", "menu")])
    return kb(rows)


@admin.callback_query(F.data == "adm")
async def adm_cb(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(c, adm_summary(), adm_menu())


BACK = [("« Админка", "adm")]


async def show_list(c, title, rows):
    if not rows:
        return await show(c, f"{title}\n\nЗаписей нет.", kb([BACK]))
    text = title + "\n\n" + "\n".join(f"{i}. {line(b, True)}" for i, b in enumerate(rows, 1))
    btns = [[(f"❌ {i}. {hm(b['start'])} {b['name'][:15]}", f"a:cx:{b['id']}")] for i, b in enumerate(rows, 1)]
    await show(c, text, kb(btns + [BACK]))


@admin.callback_query(F.data.startswith("a:day:"))
async def adm_day(c: CallbackQuery):
    iso = (now() + timedelta(days=int(c.data[6:]))).strftime("%Y-%m-%d")
    await show_list(c, f"📅 {day_label(iso)}", bookings_between(iso, iso))


@admin.callback_query(F.data == "a:up")
async def adm_up(c: CallbackQuery):
    d1 = now().strftime("%Y-%m-%d")
    await show_list(c, "🗓 Ближайшие записи", bookings_between(d1, "9999-12-31"))


@admin.callback_query(F.data.startswith("a:cx:"))
async def adm_cancel(c: CallbackQuery, bot: Bot):
    b = booking(int(c.data[5:]))
    if b and b["status"] == "active":
        run("UPDATE bookings SET status='cancelled' WHERE id=?", (b["id"],))
        await notify_waitlist(bot, b["day"])
        if b["user_id"] > 0:
            try:
                await bot.send_message(b["user_id"], f"Запись отменена администратором:\n{line(b)}\nНапишите нам, чтобы перенести.")
            except Exception:
                pass
    await show(c, "Запись отменена.", kb([BACK]))


@admin.callback_query(F.data == "a:st")
async def adm_stats(c: CallbackQuery):
    n = now()
    today, week, month = n.strftime("%Y-%m-%d"), (n + timedelta(days=7)).strftime("%Y-%m-%d"), n.strftime("%Y-%m")
    one = lambda sql, a=(): run(sql, a, "one")[0] or 0
    act = "status IN ('active','done')"
    t = one(f"SELECT COUNT(*) FROM bookings WHERE day=? AND {act}", (today,))
    w = one(f"SELECT COUNT(*) FROM bookings WHERE day>=? AND day<=? AND {act}", (today, week))
    mc = one(f"SELECT COUNT(*) FROM bookings WHERE day LIKE ? AND {act}", (month + "%",))
    rev = one(f"SELECT SUM(price) FROM bookings WHERE day LIKE ? AND {act}", (month + "%",))
    canc = one("SELECT COUNT(*) FROM bookings WHERE day LIKE ? AND status='cancelled'", (month + "%",))
    cl = one("SELECT COUNT(*) FROM users")
    rt = run("SELECT AVG(rating) FROM bookings WHERE rating IS NOT NULL", (), "one")[0]
    top = run(
        f"SELECT s.name, COUNT(*) c FROM bookings b JOIN services s ON s.id=b.svc_id WHERE b.day LIKE ? AND b.{act} GROUP BY s.id ORDER BY c DESC LIMIT 1",
        (month + "%",),
        "one",
    )
    text = (
        f"📊 Статистика\n\nСегодня записей: {t}\nБлижайшие 7 дней: {w}\n\nЗа месяц: {mc} записей\n"
        f"Выручка (по записям): {rev} ₽\nОтмен: {canc}\nПопулярная услуга: {top['name'] if top else '—'}\n\n"
        f"Клиентов в базе: {cl}\nСредняя оценка: {round(rt, 1) if rt else '—'}"
    )
    await show(c, text, kb([BACK]))


# ----- услуги -----
@admin.callback_query(F.data == "a:sv")
async def adm_services(c: CallbackQuery, state: FSMContext):
    await state.clear()
    rows = run("SELECT * FROM services", (), "all")
    btns = [[(("✅ " if s["active"] else "🚫 ") + svc_text(s), f"a:svt:{s['id']}")] for s in rows]
    btns.append([("➕ Добавить", "a:sva")])
    await show(c, "💇 Услуги. Нажмите на услугу, чтобы изменить или скрыть.", kb(btns + [BACK]))


@admin.callback_query(F.data.startswith("a:svt:"))
async def adm_service_one(c: CallbackQuery):
    sid = int(c.data[6:])
    s = run("SELECT * FROM services WHERE id=?", (sid,), "one")
    await show(c, svc_text(s), kb([[("👁 Скрыть/показать", f"a:svh:{sid}"), ("✏️ Изменить", f"a:sve:{sid}")], [("« Услуги", "a:sv")]]))


@admin.callback_query(F.data.startswith("a:svh:"))
async def adm_service_toggle(c: CallbackQuery, state: FSMContext):
    run("UPDATE services SET active=1-active WHERE id=?", (int(c.data[6:]),))
    await adm_services(c, state)


@admin.callback_query(F.data.in_({"a:sva"}) | F.data.startswith("a:sve:"))
async def adm_service_ask(c: CallbackQuery, state: FSMContext):
    sid = int(c.data[6:]) if c.data.startswith("a:sve:") else 0
    await state.set_state(Adm.service)
    await state.update_data(sid=sid)
    await show(c, "Отправьте одним сообщением: Название; цена; минуты\nНапример: Стрижка машинкой; 1200; 30")


@admin.message(Adm.service)
async def adm_service_save(m: Message, state: FSMContext):
    parts = [p.strip() for p in (m.text or "").split(";")]
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit() or not 5 <= int(parts[2]) <= 480:
        return await m.answer("Формат: Название; цена; минуты (от 5 до 480). Попробуйте ещё раз.")
    sid = (await state.get_data())["sid"]
    if sid:
        run("UPDATE services SET name=?, price=?, dur=? WHERE id=?", (parts[0], int(parts[1]), int(parts[2]), sid))
    else:
        run("INSERT INTO services(name,price,dur) VALUES(?,?,?)", (parts[0], int(parts[1]), int(parts[2])))
    await state.clear()
    await m.answer("Сохранено ✅", reply_markup=kb([[("💇 Услуги", "a:sv")], BACK]))


# ----- мастера -----
@admin.callback_query(F.data == "a:ms")
async def adm_masters(c: CallbackQuery, state: FSMContext):
    await state.clear()
    rows = run("SELECT * FROM masters", (), "all")
    btns = [[(("✅ " if r["active"] else "🚫 ") + r["name"], f"a:mst:{r['id']}")] for r in rows]
    btns.append([("➕ Добавить мастера", "a:msa")])
    await show(c, "👤 Мастера. Нажмите, чтобы включить или отключить.", kb(btns + [BACK]))


@admin.callback_query(F.data.startswith("a:mst:"))
async def adm_master_toggle(c: CallbackQuery, state: FSMContext):
    run("UPDATE masters SET active=1-active WHERE id=?", (int(c.data[6:]),))
    await adm_masters(c, state)


@admin.callback_query(F.data == "a:msa")
async def adm_master_ask(c: CallbackQuery, state: FSMContext):
    await state.set_state(Adm.master)
    await show(c, "Напишите имя мастера:")


@admin.message(Adm.master)
async def adm_master_save(m: Message, state: FSMContext):
    run("INSERT INTO masters(name) VALUES(?)", ((m.text or "Мастер").strip()[:40],))
    await state.clear()
    await m.answer("Мастер добавлен ✅", reply_markup=kb([[("👤 Мастера", "a:ms")], BACK]))


# ----- расписание -----
def sched_view():
    off = days_off()
    text = (
        f"⏰ Расписание\n\nЧасы работы: {get('work_start')}–{get('work_end')}\n"
        f"Шаг слотов: {get('step')} мин\nЗапись открыта на {get('days_ahead')} дн. вперёд\n\n"
        "Выходные дни недели отмечены 🚫:"
    )
    wd = [[((("🚫" if i in off else "✅") + WD[i]), f"a:wd:{i}") for i in range(7)]]
    rows = wd + [
        [("🕒 Изменить часы", "a:hrs")],
        [(("• " if get("step") == str(s) else "") + f"{s} мин", f"a:stp:{s}") for s in (15, 30, 60)],
        [(("• " if get("days_ahead") == str(s) else "") + f"{s} дн.", f"a:dah:{s}") for s in (3, 7, 14, 30)],
        [("📌 Закрыть отдельные даты", "a:blk")],
    ]
    return text, kb(rows + [BACK])


@admin.callback_query(F.data == "a:sch")
async def adm_sched(c: CallbackQuery, state: FSMContext):
    await state.clear()
    text, markup = sched_view()
    await show(c, text, markup)


@admin.callback_query(F.data.regexp(r"^a:(wd|stp|dah):\d+$"))
async def adm_sched_set(c: CallbackQuery):
    _, kind, val = c.data.split(":")
    if kind == "wd":
        off = days_off() ^ {int(val)}
        put("days_off", ",".join(map(str, sorted(off))))
    elif kind == "stp":
        put("step", val)
    else:
        put("days_ahead", val)
    text, markup = sched_view()
    await show(c, text, markup)


@admin.callback_query(F.data == "a:hrs")
async def adm_hours_ask(c: CallbackQuery, state: FSMContext):
    await state.set_state(Adm.hours)
    await show(c, "Напишите часы работы, например: 09:00-21:00")


@admin.message(Adm.hours)
async def adm_hours_save(m: Message, state: FSMContext):
    r = re.match(r"^\s*(\d{1,2}):(\d{2})\s*[-–]\s*(\d{1,2}):(\d{2})\s*$", m.text or "")
    if not r:
        return await m.answer("Формат: 09:00-21:00")
    a, b = int(r[1]) * 60 + int(r[2]), int(r[3]) * 60 + int(r[4])
    if not (0 <= a < b <= 24 * 60) or int(r[2]) > 59 or int(r[4]) > 59:
        return await m.answer("Время начала должно быть раньше окончания.")
    put("work_start", hm(a))
    put("work_end", hm(b))
    await state.clear()
    await m.answer("Сохранено ✅", reply_markup=kb([[("⏰ Расписание", "a:sch")]]))


@admin.callback_query(F.data.startswith("a:blk"))
async def adm_block(c: CallbackQuery):
    if c.data.startswith("a:blk:"):
        iso = c.data[6:]
        if run("SELECT 1 FROM blocked WHERE day=?", (iso,), "one"):
            run("DELETE FROM blocked WHERE day=?", (iso,))
        else:
            run("INSERT INTO blocked(day) VALUES(?)", (iso,))
    btns = []
    for i in range(14):
        iso = (now() + timedelta(days=i)).strftime("%Y-%m-%d")
        mark = "🚫" if run("SELECT 1 FROM blocked WHERE day=?", (iso,), "one") else "✅"
        btns.append((f"{mark} {day_label(iso)}", f"a:blk:{iso}"))
    rows = [btns[i : i + 2] for i in range(0, len(btns), 2)]
    await show(c, "📌 Нажмите на дату, чтобы закрыть или открыть её (отпуск, праздник).", kb(rows + [[("« Расписание", "a:sch")]]))


# ----- данные о бизнесе -----
FIELDS = {"biz_name": "Название", "address": "Адрес", "phone": "Телефон", "about": "Описание"}


@admin.callback_query(F.data == "a:bz")
async def adm_biz(c: CallbackQuery, state: FSMContext):
    await state.clear()
    text = "🏢 О бизнесе\n\n" + "\n".join(f"{v}: {get(k)}" for k, v in FIELDS.items())
    await show(c, text, kb([[(f"✏️ {v}", f"a:bzf:{k}")] for k, v in FIELDS.items()] + [BACK]))


@admin.callback_query(F.data.startswith("a:bzf:"))
async def adm_biz_ask(c: CallbackQuery, state: FSMContext):
    key = c.data[6:]
    if key not in FIELDS:
        return await c.answer()
    await state.set_state(Adm.field)
    await state.update_data(key=key)
    await show(c, f"Напишите новое значение: {FIELDS[key]}")


@admin.message(Adm.field)
async def adm_biz_save(m: Message, state: FSMContext):
    key = (await state.get_data())["key"]
    put(key, (m.text or "").strip()[:300])
    await state.clear()
    await m.answer("Сохранено ✅", reply_markup=kb([[("🏢 О бизнесе", "a:bz")]]))


# ----- рассылка -----
@admin.callback_query(F.data == "a:bc")
async def adm_bc(c: CallbackQuery, state: FSMContext):
    if DEMO:
        return await c.answer("В демо-режиме рассылка отключена. В боте клиента она работает.", show_alert=True)
    await state.set_state(Adm.broadcast)
    await show(c, "Напишите текст рассылки. Его получат все, кто запускал бота.")


@admin.message(Adm.broadcast)
async def adm_bc_preview(m: Message, state: FSMContext):
    await state.update_data(text=m.text or "")
    n = run("SELECT COUNT(*) FROM users", (), "one")[0]
    await m.answer(f"Отправить {n} получателям?\n\n{m.text}", reply_markup=kb([[("✅ Отправить", "a:bcok")], BACK]))


@admin.callback_query(F.data == "a:bcok")
async def adm_bc_send(c: CallbackQuery, state: FSMContext, bot: Bot):
    text = (await state.get_data()).get("text")
    await state.clear()
    if not text or DEMO:
        return await c.answer("Нечего отправлять", show_alert=True)
    sent = 0
    for u in run("SELECT user_id FROM users", (), "all"):
        try:
            await bot.send_message(u["user_id"], text)
            sent += 1
        except Exception:
            pass
        await asyncio.sleep(0.05)
    await show(c, f"Отправлено: {sent}", kb([BACK]))


# ----- промокоды -----
@admin.callback_query(F.data == "a:pr")
async def adm_promos(c: CallbackQuery, state: FSMContext):
    await state.clear()
    rows = run("SELECT * FROM promos", (), "all")
    btns = [[(("✅ " if p["active"] else "🚫 ") + f"{p['code']} −{p['percent']}% (исп. {p['uses']})", f"a:prt:{p['code']}")] for p in rows]
    btns.append([("➕ Добавить", "a:pra")])
    await show(c, "🏷 Промокоды. Нажмите на код, чтобы включить или выключить.\nСкидки не суммируются: действует большая.", kb(btns + [BACK]))


@admin.callback_query(F.data.startswith("a:prt:"))
async def adm_promo_toggle(c: CallbackQuery, state: FSMContext):
    run("UPDATE promos SET active=1-active WHERE code=?", (c.data[6:],))
    await adm_promos(c, state)


@admin.callback_query(F.data == "a:pra")
async def adm_promo_ask(c: CallbackQuery, state: FSMContext):
    await state.set_state(Adm.promo)
    await show(c, "Отправьте: КОД; процент\nНапример: ВЕСНА; 15")


@admin.message(Adm.promo)
async def adm_promo_save(m: Message, state: FSMContext):
    parts = [p.strip() for p in (m.text or "").split(";")]
    ok = len(parts) == 2 and re.fullmatch(r"[A-Za-zА-Яа-я0-9_-]{2,20}", parts[0]) and parts[1].isdigit() and 1 <= int(parts[1]) <= 90
    if not ok:
        return await m.answer("Формат: КОД; процент (1-90). Код: буквы и цифры, до 20 знаков.")
    run("INSERT INTO promos(code,percent) VALUES(?,?) ON CONFLICT(code) DO UPDATE SET percent=excluded.percent, active=1",
        (parts[0].upper(), int(parts[1])))
    await state.clear()
    await m.answer("Промокод сохранён ✅", reply_markup=kb([[("🏷 Промокоды", "a:pr")], BACK]))


# ----- портфолио -----
@admin.callback_query(F.data == "a:ph")
async def adm_photos(c: CallbackQuery, state: FSMContext):
    await state.clear()
    n = run("SELECT COUNT(*) FROM photos", (), "one")[0]
    await show(c, f"🖼 Портфолио: {n} фото. Клиенты видят последние 10.",
               kb([[("➕ Добавить фото", "a:pha")], [("🗑 Очистить всё", "a:phc")], BACK]))


@admin.callback_query(F.data == "a:pha")
async def adm_photo_ask(c: CallbackQuery, state: FSMContext):
    await state.set_state(Adm.photo)
    await show(c, "Отправьте фото (можно несколько по одному). Когда закончите, напишите: Готово")


@admin.message(Adm.photo, F.photo)
async def adm_photo_save(m: Message):
    run("INSERT INTO photos(file_id) VALUES(?)", (m.photo[-1].file_id,))
    await m.answer("Фото добавлено ✅ Ещё одно или напишите «Готово».")


@admin.message(Adm.photo)
async def adm_photo_done(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Готово.", reply_markup=kb([[("🖼 Портфолио", "a:ph")], BACK]))


@admin.callback_query(F.data == "a:phc")
async def adm_photo_clear(c: CallbackQuery):
    run("DELETE FROM photos")
    await show(c, "Портфолио очищено.", kb([BACK]))


# ----- администраторы -----
@admin.callback_query(F.data == "a:ad")
async def adm_admins(c: CallbackQuery, state: FSMContext):
    await state.clear()
    extra = run("SELECT user_id FROM admins", (), "all")
    text = "👑 Администраторы\n\nОсновные (из настроек сервера): " + (", ".join(map(str, sorted(ADMIN_IDS))) or "нет")
    if DEMO:
        text += "\n\nВ демо-режиме админкой может пользоваться любой."
    btns = [[(f"❌ Убрать {r['user_id']}", f"a:adr:{r['user_id']}")] for r in extra]
    btns.append([("➕ Добавить", "a:ada")])
    await show(c, text, kb(btns + [BACK]))


@admin.callback_query(F.data.startswith("a:adr:"))
async def adm_admin_remove(c: CallbackQuery, state: FSMContext):
    run("DELETE FROM admins WHERE user_id=?", (int(c.data[6:]),))
    await adm_admins(c, state)


@admin.callback_query(F.data == "a:ada")
async def adm_admin_ask(c: CallbackQuery, state: FSMContext):
    await state.set_state(Adm.admin)
    await show(c, "Отправьте числовой id нового администратора. Он может узнать его у бота @userinfobot.")


@admin.message(Adm.admin)
async def adm_admin_save(m: Message, state: FSMContext):
    t = (m.text or "").strip()
    if not t.isdigit():
        return await m.answer("Нужен числовой id, например 123456789.")
    run("INSERT OR IGNORE INTO admins(user_id) VALUES(?)", (int(t),))
    await state.clear()
    await m.answer("Администратор добавлен ✅", reply_markup=kb([[("👑 Админы", "a:ad")], BACK]))


# ----- экспорт и демо-данные -----
@admin.callback_query(F.data == "a:csv")
async def adm_csv(c: CallbackQuery):
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["id", "дата", "время", "услуга", "мастер", "клиент", "телефон", "цена", "статус", "оценка", "скидка %", "промокод"])
    for b in run(BK_SQL + " ORDER BY b.day,b.start", (), "all"):
        w.writerow([b["id"], b["day"], hm(b["start"]), b["svc"], b["master"], b["name"], b["phone"], b["price"], b["status"], b["rating"] or "", b["discount"] or 0, b["promo"] or ""])
    data = ("﻿" + buf.getvalue()).encode("utf-8")
    await c.message.answer_document(BufferedInputFile(data, "bookings.csv"), caption="Все записи (откройте в Excel)")
    await c.answer()


@admin.callback_query(F.data == "a:seed")
async def adm_seed(c: CallbackQuery):
    if not DEMO:
        return await c.answer()
    run("DELETE FROM bookings WHERE user_id=0")
    names = [("Иван", "+7 900 111-22-33"), ("Сергей", "+7 900 222-33-44"), ("Андрей", "+7 900 333-44-55"), ("Олег", "+7 900 444-55-66")]
    ms = [m["id"] for m in run("SELECT id FROM masters WHERE active=1", (), "all")]
    sv = run("SELECT * FROM services WHERE active=1", (), "all")
    k = 0
    for d in (0, 1, 2):
        iso = (now() + timedelta(days=d)).strftime("%Y-%m-%d")
        if not is_open_day(iso):
            continue
        for j, start in enumerate((11 * 60, 13 * 60 + 30, 16 * 60)):
            s, nm = sv[(k + j) % len(sv)], names[(k + j) % len(names)]
            if start in free_slots(s["id"], ms[j % len(ms)], iso):
                run(
                    "INSERT INTO bookings(user_id,svc_id,master_id,day,start,dur,price,name,phone) VALUES(0,?,?,?,?,?,?,?,?)",
                    (s["id"], ms[j % len(ms)], iso, start, s["dur"], s["price"], nm[0], nm[1]),
                )
        k += 1
    await show(c, "Примеры записей добавлены. Загляните в «Сегодня» и «Статистику».", kb([BACK]))


# ================= фоновые задачи =================
async def reminder_loop(bot: Bot):
    while True:
        try:
            n = now()
            run("DELETE FROM waitlist WHERE day<?", (n.strftime("%Y-%m-%d"),))
            for b in run(BK_SQL + " WHERE b.status='active' AND b.user_id>0", (), "all"):
                st = start_dt(b["day"], b["start"])
                left = st - n
                if timedelta(hours=1) < left <= timedelta(hours=24) and not b["r24"]:
                    run("UPDATE bookings SET r24=1 WHERE id=?", (b["id"],))
                    await bot.send_message(b["user_id"], f"Напоминание: завтра/сегодня у вас запись.\n{line(b)}\n📍 {get('address')}")
                elif timedelta(0) < left <= timedelta(hours=1) and not b["r1"]:
                    run("UPDATE bookings SET r1=1, r24=1 WHERE id=?", (b["id"],))
                    await bot.send_message(b["user_id"], f"Через час у вас запись: {hm(b['start'])}, {b['svc']}. Ждём вас!")
                elif n >= st + timedelta(minutes=b["dur"]):
                    run("UPDATE bookings SET status='done' WHERE id=?", (b["id"],))
                    if n - st < timedelta(hours=24):
                        await bot.send_message(
                            b["user_id"],
                            "Спасибо, что были у нас! Оцените визит:",
                            reply_markup=kb([[(f"{'⭐' * i}", f"rv:{b['id']}:{i}") for i in (1, 2, 3, 4, 5)]]),
                        )
        except Exception:
            logging.exception("Ошибка в фоновых задачах")
        await asyncio.sleep(60)


@client.message(F.text)
async def fallback(m: Message):
    await m.answer("Нажмите /start, чтобы открыть меню.", reply_markup=main_menu(m.from_user.id))


async def main():
    logging.basicConfig(level=logging.INFO)
    if not BOT_TOKEN:
        raise SystemExit("Не задана переменная BOT_TOKEN")
    init_db()
    bot = Bot(BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(admin)
    dp.include_router(client)
    task = asyncio.create_task(reminder_loop(bot))
    try:
        await dp.start_polling(bot)
    finally:
        task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
