import asyncio
import html
import json
import math
import random
import time
from datetime import datetime

import aiohttp
import aiosqlite
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    WebAppInfo,
)
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import uvicorn
import os

# ================= НАЛАШТУВАННЯ =================
BOT_TOKEN = os.getenv("BOT_TOKEN", "9294201698:AAEaYdTPFg3DTvpP3GTurCecToLpnhPoNNQ")
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://ignatiy.onrender.com").rstrip("/")
DB_PATH = os.getenv("DB_PATH", "../ignatius.db")
PORT = int(os.getenv("PORT", "8000"))

BASE_SPEED_KMH = 65.0          # Для швидкого тесту постав 6500.0
SLEEP_START_HOUR = 21          # Початок сну (21:00)
SLEEP_END_HOUR = 6             # Кінець сну (06:00)
SLEEP_CHECK_ENABLED = True     # False для тесту вночі
REST_DURATION_SEC = 1800       # Відпочинок після доставки (сек)
TICK_SECONDS = 5
WEATHER_UPDATE_INTERVAL = 300  # Оновлювати погоду в польоті раз на 5 хв
# ================================================

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
app = FastAPI(title="Голубина Пошта «Ігнатій»")
app.mount("/static", StaticFiles(directory="static"), name="static")

EVENT_POOL = [
    ("Ігнатій зупинився поїсти насіння біля вокзалу.", 0.85, 60),
    ("Тікає від рудого кота — форсаж.", 1.35, 0),
    ("Зустрів голубиху, залицяється.", 0.7, 120),
    ("Залетів під козирок перечекати хмару.", 0.8, 90),
    ("Задивився на вивіску шаурми.", 0.9, 30),
    ("Облітає зграю ворон, тримається мужньо.", 1.0, 0),
    ("Скинув баласт на чийсь свіжопомитий капот.", 1.15, 0),
    ("Питає дорогу у місцевих горобців.", 0.75, 180),
    ("Летить на автопілоті, думає про вічне.", 1.0, 0),
]

SHOP_ITEMS = {
    "crumbs": {
        "title": "Хлібні крихти",
        "price": 25,
        "col": "buff_crumbs",
        "desc": "+20% до швидкості на наступний політ",
    },
    "raincoat": {
        "title": "Плащ від дощу",
        "price": 40,
        "col": "buff_raincoat",
        "desc": "Прибирає штраф за дощ на наступний політ",
    },
    "night_goggles": {
        "title": "Нічні окуляри",
        "price": 70,
        "col": "buff_night",
        "desc": "Ігнатій не спить вночі на наступному рейсі",
    },
    "espresso": {
        "title": "Подвійний еспресо",
        "price": 35,
        "col": "buff_espresso",
        "desc": "Скорочує відпочинок після доставки вдвічі",
    },
}

user_states = {}


class LocationPayload(BaseModel):
    user_id: int
    lat: float
    lon: float
    username: str | None = None
    first_name: str | None = None


# ================= БАЗА ДАНИХ =================
async def _ensure_column(db: aiosqlite.Connection, table: str, col: str, ddl: str):
    cur = await db.execute(f"PRAGMA table_info({table})")
    cols = {row[1] for row in await cur.fetchall()}
    if col not in cols:
        await db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                lat REAL,
                lon REAL,
                coins INTEGER DEFAULT 50,
                rest_until REAL DEFAULT 0,
                buff_crumbs INTEGER DEFAULT 0,
                buff_raincoat INTEGER DEFAULT 0,
                buff_night INTEGER DEFAULT 0,
                buff_espresso INTEGER DEFAULT 0
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS deliveries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sender_id INTEGER,
                receiver_id INTEGER,
                text TEXT,
                photo_file_id TEXT,
                start_lat REAL,
                start_lon REAL,
                end_lat REAL,
                end_lon REAL,
                distance_km REAL,
                speed_kmh REAL,
                weather_desc TEXT,
                is_raining INTEGER DEFAULT 0,
                has_night_buff INTEGER DEFAULT 0,
                start_time REAL,
                arrival_time REAL,
                last_tick REAL,
                status TEXT DEFAULT 'flying',
                is_sleeping INTEGER DEFAULT 0,
                last_event TEXT
            )
        """)
        for col, ddl in [
            ("coins", "INTEGER DEFAULT 50"),
            ("rest_until", "REAL DEFAULT 0"),
            ("buff_crumbs", "INTEGER DEFAULT 0"),
            ("buff_raincoat", "INTEGER DEFAULT 0"),
            ("buff_night", "INTEGER DEFAULT 0"),
            ("buff_espresso", "INTEGER DEFAULT 0"),
        ]:
            await _ensure_column(db, "users", col, ddl)
        await db.commit()


# ================= МАТЕМАТИКА, СОН І ПОГОДА =================
def is_night_hour(ts: float | None = None) -> bool:
    if not SLEEP_CHECK_ENABLED:
        return False
    hour = datetime.fromtimestamp(ts or time.time()).hour
    if SLEEP_START_HOUR > SLEEP_END_HOUR:
        return hour >= SLEEP_START_HOUR or hour < SLEEP_END_HOUR
    return SLEEP_START_HOUR <= hour < SLEEP_END_HOUR


def haversine_km(lat1, lon1, lat2, lon2) -> float:
    R = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


async def get_weather_modifier(lat: float, lon: float, has_raincoat: bool = False):
    url = (
        f"https://api.open-meteo.com/v1/forecast?"
        f"latitude={lat}&longitude={lon}&current=temperature_2m,wind_speed_10m,precipitation"
    )
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=5) as resp:
                data = await resp.json()
                curr = data.get("current", {})
                wind = curr.get("wind_speed_10m", 10.0)
                rain = curr.get("precipitation", 0.0)
                temp = curr.get("temperature_2m", 15.0)

                is_raining = rain > 0.5
                speed = BASE_SPEED_KMH
                parts = [f"{temp}°C, вітер {wind} км/год"]

                if temp < 0:
                    speed *= 0.85
                    parts.append("мороз (-15%)")
                if is_raining:
                    if has_raincoat:
                        parts.append("опади (захищено плащем)")
                    else:
                        speed *= 0.65
                        parts.append("опади (-35% швидкості)")
                if wind > 25:
                    speed *= 0.75
                    parts.append("сильний вітер (-25%)")
                elif wind < 8:
                    speed *= 1.1
                    parts.append("штиль (+10%)")

                return max(15.0, round(speed, 1)), ", ".join(parts), int(is_raining)
    except Exception as e:
        print("Помилка погоди:", e)
        return BASE_SPEED_KMH, "погода невідома", 0


def format_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    days = seconds // 86400
    hours = (seconds % 86400) // 3600
    mins = (seconds % 3600) // 60
    parts = []
    if days:
        parts.append(f"{days} дн")
    if hours:
        parts.append(f"{hours} год")
    if mins or not parts:
        parts.append(f"{mins} хв")
    return " ".join(parts)


def calc_reward_coins(distance_km: float) -> int:
    return 10 + max(1, int(round(distance_km)))


# ================= КЛАВІАТУРИ =================
def main_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Оновити локацію", request_location=True)],
            [
                KeyboardButton(
                    text="Радар Ігнатія",
                    web_app=WebAppInfo(url=f"{WEBAPP_URL}/?v=4"),
                )
            ],
            [
                KeyboardButton(text="Відправити Ігнатія"),
                KeyboardButton(text="Крамниця і стан"),
            ],
        ],
        resize_keyboard=True,
    )


def shop_keyboard():
    rows = [
        [
            InlineKeyboardButton(
                text=f"{item['title']} ({item['price']} монет)",
                callback_data=f"buy:{key}",
            )
        ]
        for key, item in SHOP_ITEMS.items()
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ================= ХЕНДЛЕРИ БОТА =================
@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    u = message.from_user
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO users (user_id, username, first_name)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=excluded.username,
                first_name=excluded.first_name
            """,
            (u.id, u.username, u.first_name),
        )
        await db.commit()

    caption = (
        "<b>Голубина пошта «Ігнатій»</b>\n\n"
        "Повідомлення і фото летять за реальною відстанню, погодою та режимом сну.\n"
        "1. Натисни <b>Оновити локацію</b> або обери точку на карті в <b>Радарі Ігнатія</b>.\n"
        "2. Натисни <b>Відправити Ігнатія</b> і обери отримувача кнопкою."
    )
    avatar_path = "static/avatar.jpg"
    if os.path.exists(avatar_path):
        await message.answer_photo(
            photo=types.FSInputFile(avatar_path),
            caption=caption,
            reply_markup=main_keyboard(),
            parse_mode="HTML",
        )
    else:
        await message.answer(
            caption,
            reply_markup=main_keyboard(),
            parse_mode="HTML",
        )


@dp.message(F.location)
async def handle_location(message: types.Message):
    u = message.from_user
    lat, lon = message.location.latitude, message.location.longitude
    print(f"[LOC] user={u.id} lat={lat} lon={lon}")
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO users (user_id, username, first_name, lat, lon)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=excluded.username,
                first_name=excluded.first_name,
                lat=excluded.lat,
                lon=excluded.lon
            """,
            (u.id, u.username, u.first_name, lat, lon),
        )
        await db.commit()
    await message.answer(
        "Локація оновлена!",
        reply_markup=main_keyboard(),
    )


@dp.message(F.web_app_data)
async def handle_webapp_data(message: types.Message):
    try:
        payload = json.loads(message.web_app_data.data)
    except Exception:
        return
    if payload.get("type") != "set_location":
        return

    lat = float(payload["lat"])
    lon = float(payload["lon"])
    u = message.from_user
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO users (user_id, username, first_name, lat, lon)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=excluded.username,
                first_name=excluded.first_name,
                lat=excluded.lat,
                lon=excluded.lon
            """,
            (u.id, u.username, u.first_name, lat, lon),
        )
        await db.commit()
    await message.answer(
        f"Точку оновлено з карти: <code>{lat:.4f}, {lon:.4f}</code>",
        reply_markup=main_keyboard(),
        parse_mode="HTML",
    )


@dp.message(F.text == "Крамниця і стан")
async def show_shop_and_status(message: types.Message):
    uid = message.from_user.id
    now = time.time()
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            SELECT coins, rest_until, buff_crumbs, buff_raincoat, buff_night, buff_espresso, lat
            FROM users WHERE user_id = ?
            """,
            (uid,),
        )
        row = await cur.fetchone()

    if not row:
        await message.answer("Спочатку натисни /start.", reply_markup=main_keyboard())
        return

    coins, rest_until, crumbs, raincoat, night, espresso, lat = row
    rest_text = (
        f"Відпочиває ще {format_duration(rest_until - now)}"
        if rest_until > now
        else "Готовий до вильоту"
    )
    loc_text = "Вказана" if lat is not None else "Не вказана"
    day_text = "Ніч (сон активний)" if is_night_hour(now) else "День"

    text = (
        f"<b>Стан Ігнатія</b>\n"
        f"Баланс: <b>{coins}</b> монет\n"
        f"Локація: {loc_text}\n"
        f"Статус: {rest_text} | {day_text}\n"
        f"Бонуси: крихти x{crumbs}, плащ x{raincoat}, окуляри x{night}, еспресо x{espresso}\n\n"
        f"<b>Крамниця:</b>\n"
        + "\n".join(f"- {v['title']}: {v['desc']} ({v['price']} монет)" for v in SHOP_ITEMS.values())
    )
    await message.answer(text, reply_markup=shop_keyboard(), parse_mode="HTML")


@dp.callback_query(F.data.startswith("buy:"))
async def handle_buy(callback: types.CallbackQuery):
    key = callback.data.split(":", 1)[1]
    item = SHOP_ITEMS.get(key)
    if not item:
        await callback.answer("Невідомий товар", show_alert=True)
        return

    uid = callback.from_user.id
    col = item["col"]
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT coins FROM users WHERE user_id = ?", (uid,))
        row = await cur.fetchone()
        coins = row[0] if row else 0
        if coins < item["price"]:
            await callback.answer("Недостатньо монет", show_alert=True)
            return

        await db.execute(
            f"UPDATE users SET coins = coins - ?, {col} = {col} + 1 WHERE user_id = ?",
            (item["price"], uid),
        )
        await db.commit()

    await callback.answer("Придбано", show_alert=True)
    await callback.message.answer(f"Додано бонус: <b>{html.escape(item['title'])}</b>.", parse_mode="HTML")


@dp.message(F.text == "Відправити Ігнатія")
async def start_send(message: types.Message):
    uid = message.from_user.id
    now = time.time()
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT rest_until, lat FROM users WHERE user_id = ?", (uid,))
        me = await cur.fetchone()
        if not me or me[1] is None:
            await message.answer("Спочатку онови свою локацію або обери точку на карті.", reply_markup=main_keyboard())
            return
        if me[0] > now:
            await message.answer(f"Ігнатій відпочиває ще <b>{format_duration(me[0] - now)}</b>.", parse_mode="HTML")
            return

        cur = await db.execute(
            "SELECT user_id, first_name, username FROM users WHERE user_id != ? AND lat IS NOT NULL ORDER BY first_name",
            (uid,),
        )
        others = await cur.fetchall()

    if not others:
        await message.answer(
            "Поки немає інших користувачів з локацією. Попроси друга натиснути /start і передати координати."
        )
        return

    buttons = []
    for oid, name, uname in others[:12]:
        label = f"{name} (@{uname})" if uname else f"{name} [{oid}]"
        buttons.append([InlineKeyboardButton(text=label, callback_data=f"to:{oid}")])

    await message.answer(
        "Обери отримувача:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@dp.callback_query(F.data.startswith("to:"))
async def pick_receiver_callback(callback: types.CallbackQuery):
    uid = callback.from_user.id
    receiver_id = int(callback.data.split(":", 1)[1])
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT user_id, first_name, lat, lon FROM users WHERE user_id = ? AND lat IS NOT NULL",
            (receiver_id,),
        )
        receiver = await cur.fetchone()

    if not receiver:
        await callback.answer("Отримувач недоступний", show_alert=True)
        return

    user_states[uid] = {
        "step": "send_payload",
        "receiver_id": receiver[0],
        "receiver_name": receiver[1],
        "end_lat": receiver[2],
        "end_lon": receiver[3],
    }
    await callback.answer()
    await callback.message.answer(
        f"Отримувач: <b>{html.escape(receiver[1])}</b>. Надішли текст або фото для відправки.",
        parse_mode="HTML",
    )


@dp.message()
async def handle_payload(message: types.Message):
    uid = message.from_user.id
    state = user_states.get(uid)
    if not state or state.get("step") != "send_payload":
        return

    now = time.time()
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            SELECT lat, lon, rest_until, buff_crumbs, buff_raincoat, buff_night
            FROM users WHERE user_id = ?
            """,
            (uid,),
        )
        sender = await cur.fetchone()

    if not sender or sender[0] is None:
        user_states.pop(uid, None)
        await message.answer("Спочатку вкажи свою локацію.")
        return

    start_lat, start_lon, rest_until, crumbs, raincoat, night = sender
    if rest_until > now:
        user_states.pop(uid, None)
        await message.answer(f"Ігнатій відпочиває ще {format_duration(rest_until - now)}.")
        return

    end_lat, end_lon = state["end_lat"], state["end_lon"]
    dist_km = haversine_km(start_lat, start_lon, end_lat, end_lon)
    mid_lat, mid_lon = (start_lat + end_lat) / 2, (start_lon + end_lon) / 2

    has_raincoat = raincoat > 0
    has_night = night > 0
    speed_kmh, weather_desc, is_raining = await get_weather_modifier(mid_lat, mid_lon, has_raincoat)

    used_buffs = []
    if crumbs > 0:
        speed_kmh = round(speed_kmh * 1.2, 1)
        used_buffs.append("хлібні крихти")
    if has_raincoat and is_raining:
        used_buffs.append("плащ від дощу")
    if has_night:
        used_buffs.append("нічні окуляри")

    duration_sec = max(15.0, (dist_km / speed_kmh) * 3600)
    arrival = now + duration_sec
    event_text, _, _ = random.choice(EVENT_POOL)
    sleeping_now = int(is_night_hour(now) and not has_night)

    text = message.text or message.caption or ""
    photo_id = message.photo[-1].file_id if message.photo else None

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO deliveries
            (sender_id, receiver_id, text, photo_file_id, start_lat, start_lon,
             end_lat, end_lon, distance_km, speed_kmh, weather_desc, is_raining,
             has_night_buff, start_time, arrival_time, last_tick, status, is_sleeping, last_event)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'flying', ?, ?)
            """,
            (
                uid, state["receiver_id"], text, photo_id,
                start_lat, start_lon, end_lat, end_lon,
                round(dist_km, 2), speed_kmh, weather_desc, is_raining,
                int(has_night), now, arrival, now, sleeping_now, event_text,
            ),
        )
        if crumbs > 0:
            await db.execute("UPDATE users SET buff_crumbs = buff_crumbs - 1 WHERE user_id = ?", (uid,))
        if has_raincoat and is_raining:
            await db.execute("UPDATE users SET buff_raincoat = buff_raincoat - 1 WHERE user_id = ?", (uid,))
        if has_night:
            await db.execute("UPDATE users SET buff_night = buff_night - 1 WHERE user_id = ?", (uid,))
        await db.commit()

    user_states.pop(uid, None)
    buffs_line = f"\nБонуси: {', '.join(used_buffs)}" if used_buffs else ""
    sleep_line = "\nРежим: спить до ранку" if sleeping_now else ""

    await message.answer(
        f"<b>Ігнатій вилетів</b>\n"
        f"Кому: <b>{html.escape(state['receiver_name'])}</b>\n"
        f"Відстань: <b>{dist_km:.1f} км</b> | Швидкість: <b>{speed_kmh} км/год</b>\n"
        f"Погода: {html.escape(weather_desc)}{buffs_line}\n"
        f"Орієнтовно: <b>{format_duration(duration_sec)}</b>{sleep_line}\n"
        f"Подія: {html.escape(event_text)}",
        parse_mode="HTML",
    )


# ================= ФОНОВИЙ ЦИКЛ =================
async def delivery_worker():
    while True:
        await asyncio.sleep(TICK_SECONDS)
        now = time.time()

        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute(
                """
                SELECT id, sender_id, receiver_id, text, photo_file_id,
                       start_lat, start_lon, end_lat, end_lon, distance_km,
                       speed_kmh, has_night_buff, start_time, arrival_time, last_tick
                FROM deliveries
                WHERE status = 'flying'
                """
            )
            flights = await cur.fetchall()

            for (
                d_id, s_id, r_id, text, photo_id,
                s_lat, s_lon, e_lat, e_lon, dist_km,
                speed, has_night, st, arr, last_tick
            ) in flights:
                elapsed = max(0.0, now - (last_tick or now))
                sleeping_now = int(is_night_hour(now) and not has_night)

                if sleeping_now:
                    arr += elapsed
                    await db.execute(
                        "UPDATE deliveries SET arrival_time = ?, last_tick = ?, is_sleeping = 1, last_event = ? WHERE id = ?",
                        (arr, now, "Ігнатій спить і чекає світанку.", d_id),
                    )
                    continue

                weather_sql = ""
                weather_params = []
                if int(now // WEATHER_UPDATE_INTERVAL) != int((last_tick or 0) // WEATHER_UPDATE_INTERVAL):
                    total = max(1.0, arr - st)
                    progress = min(1.0, max(0.0, (now - st) / total))
                    cur_lat = s_lat + (e_lat - s_lat) * progress
                    cur_lon = s_lon + (e_lon - s_lon) * progress

                    new_speed, new_weather, new_rain = await get_weather_modifier(cur_lat, cur_lon, False)
                    remaining_km = dist_km * (1.0 - progress)
                    if remaining_km > 0.1:
                        arr = now + (remaining_km / new_speed) * 3600
                    speed = new_speed
                    weather_sql = ", speed_kmh = ?, weather_desc = ?, is_raining = ?, arrival_time = ?"
                    weather_params = [speed, new_weather, new_rain, arr]

                event_sql = ""
                event_params = []
                if random.random() < 0.15:
                    ev_text, mult, delay_sec = random.choice(EVENT_POOL)
                    speed = max(15.0, round(speed * mult, 1))
                    if delay_sec:
                        arr += delay_sec
                    event_sql = ", speed_kmh = ?, arrival_time = ?, last_event = ?"
                    event_params = [speed, arr, ev_text]

                await db.execute(
                    f"UPDATE deliveries SET last_tick = ?, is_sleeping = ?{weather_sql}{event_sql} WHERE id = ?",
                    [now, sleeping_now, *weather_params, *event_params, d_id],
                )

                if now >= arr:
                    reward = calc_reward_coins(dist_km)
                    e_cur = await db.execute("SELECT buff_espresso FROM users WHERE user_id = ?", (s_id,))
                    e_row = await e_cur.fetchone()
                    has_espresso = bool(e_row and e_row[0] > 0)
                    rest_sec = REST_DURATION_SEC // 2 if has_espresso else REST_DURATION_SEC

                    await db.execute(
                        """
                        UPDATE users
                        SET coins = coins + ?, rest_until = ?,
                            buff_espresso = CASE WHEN buff_espresso > 0 THEN buff_espresso - 1 ELSE 0 END
                        WHERE user_id = ?
                        """,
                        (reward, now + rest_sec, s_id),
                    )
                    await db.execute("UPDATE deliveries SET status = 'delivered', is_sleeping = 0 WHERE id = ?", (d_id,))

                    safe_text = html.escape(text or "(без тексту)")
                    caption = f"<b>Ігнатій долетів</b> ({dist_km:.1f} км)\n\n{safe_text}"
                    try:
                        if photo_id:
                            await bot.send_photo(r_id, photo=photo_id, caption=caption, parse_mode="HTML")
                        else:
                            await bot.send_message(r_id, caption, parse_mode="HTML")

                        await bot.send_message(
                            s_id,
                            f"Доставлено. Нараховано <b>+{reward}</b> монет. "
                            f"Відпочинок: <b>{format_duration(rest_sec)}</b>.",
                            parse_mode="HTML",
                        )
                    except Exception as e:
                        print("Помилка доставки:", e)

            await db.commit()


# ================= FASTAPI =================
@app.get("/")
async def index():
    return FileResponse("static/index.html")


@app.post("/api/location")
async def api_set_location(payload: LocationPayload):
    print(f"[API LOC] user={payload.user_id} lat={payload.lat} lon={payload.lon}")
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO users (user_id, username, first_name, lat, lon)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=COALESCE(excluded.username, users.username),
                first_name=COALESCE(excluded.first_name, users.first_name),
                lat=excluded.lat,
                lon=excluded.lon
            """,
            (payload.user_id, payload.username, payload.first_name, payload.lat, payload.lon),
        )
        await db.commit()
    return {"ok": True, "lat": payload.lat, "lon": payload.lon}


@app.get("/api/flights")
async def get_flights():
    now = time.time()
    result = []
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            SELECT id, start_lat, start_lon, end_lat, end_lon,
                   distance_km, speed_kmh, weather_desc, start_time, arrival_time, is_sleeping, last_event
            FROM deliveries
            WHERE status = 'flying'
            """
        )
        rows = await cur.fetchall()

    for d_id, s_lat, s_lon, e_lat, e_lon, dist, speed, weather, st, arr, sleeping, event in rows:
        total = max(1.0, arr - st)
        progress = min(1.0, max(0.0, (now - st) / total))
        cur_lat = s_lat + (e_lat - s_lat) * progress
        cur_lon = s_lon + (e_lon - s_lon) * progress

        result.append({
            "id": d_id,
            "start": [s_lat, s_lon],
            "end": [e_lat, e_lon],
            "current": [cur_lat, cur_lon],
            "progress": round(progress * 100, 1),
            "distance_km": dist,
            "speed_kmh": speed,
            "weather": weather,
            "is_sleeping": bool(sleeping),
            "eta": format_duration(max(0.0, arr - now)),
            "event": event,
        })
    return result


async def main():
    await init_db()
    asyncio.create_task(delivery_worker())
    asyncio.create_task(dp.start_polling(bot))
    config = uvicorn.Config(app, host="0.0.0.0", port=PORT, log_level="info")
    await uvicorn.Server(config).serve()


if __name__ == "__main__":
    asyncio.run(main())
