import asyncio
import csv
import io
import json
import sqlite3
import time
from html import escape
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from aiogram import Bot, Dispatcher, types, F
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BotCommand, BotCommandScopeChat, CopyTextButton, BufferedInputFile, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup,
    KeyboardButton, ReplyKeyboardMarkup, WebAppInfo,
)

BASE_DIR = Path(__file__).parent
DB_PATH = BASE_DIR / "users.db"
WEBAPP_URL = "https://froxedsi.github.io/myapp/"

# Токен лежит в token.txt, ID админов в admins.txt (по одному на строке)
TOKEN = (BASE_DIR / "token.txt").read_text(encoding="utf-8-sig").strip()
ADMINS_FILE = BASE_DIR / "admins.txt"

STATUSES = {"new": "🆕 Новая", "work": "⏳ В работе", "done": "✅ Завершена", "no": "❌ Отклонена", "cancel": "🚫 Отменена"}
REASONS = {"sum": "неверная сумма", "contact": "нет связи по контакту", "data": "неполные данные", "other": "другая причина"}

bot = Bot(token=TOKEN)
dp = Dispatcher()


def admin_list() -> list[int]:
    if not ADMINS_FILE.exists():
        return []
    return [int(x) for x in ADMINS_FILE.read_text(encoding="utf-8-sig").split() if x.isdigit()]


def admins() -> set[int]:
    return set(admin_list())


def is_owner(user_id: int) -> bool:
    # главный админ: первый ID в admins.txt
    return admin_list()[:1] == [user_id]


def setting(key, default):
    rows = query("SELECT value FROM settings WHERE key = ?", (key,))[0]
    return rows[0][0] if rows else default


def set_setting(key, value):
    query("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))


def query(sql, args=()):
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    try:
        with db:
            cur = db.execute(sql, args)
            return cur.fetchall(), cur.lastrowid, cur.rowcount
    finally:
        db.close()


def init_db():
    query("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, first_name TEXT, "
          "username TEXT, joined TEXT DEFAULT CURRENT_TIMESTAMP)")
    query("CREATE TABLE IF NOT EXISTS requests (id INTEGER PRIMARY KEY AUTOINCREMENT, "
          "user_id INTEGER, name TEXT, contact TEXT, operation TEXT, amount REAL, comment TEXT, "
          "status TEXT DEFAULT 'new', handled_by TEXT DEFAULT '', "
          "created TEXT DEFAULT CURRENT_TIMESTAMP)")


    query("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
    query("CREATE TABLE IF NOT EXISTS banned (user_id INTEGER PRIMARY KEY)")
    query("CREATE TABLE IF NOT EXISTS cards (request_id INTEGER, chat_id INTEGER, message_id INTEGER, "
          "PRIMARY KEY (chat_id, message_id))")
    query("CREATE TABLE IF NOT EXISTS offduty (user_id INTEGER PRIMARY KEY)")
    query("CREATE TABLE IF NOT EXISTS names (user_id INTEGER PRIMARY KEY, name TEXT)")
    query("CREATE TABLE IF NOT EXISTS log (time TEXT DEFAULT CURRENT_TIMESTAMP, user_id INTEGER, action TEXT)")
    query("CREATE TABLE IF NOT EXISTS service_reviews (user_id INTEGER PRIMARY KEY, stars INTEGER, "
          "text TEXT, approved INTEGER DEFAULT 0)")
    query("CREATE TABLE IF NOT EXISTS profiles (user_id INTEGER PRIMARY KEY, nick TEXT, emoji TEXT, color INTEGER)")
    query("CREATE TABLE IF NOT EXISTS visits (user_id INTEGER PRIMARY KEY, name TEXT, username TEXT, last TEXT)")
    query("CREATE TABLE IF NOT EXISTS alerts (user_id INTEGER PRIMARY KEY, target REAL, start REAL)")
    columns = [c["name"] for c in query("PRAGMA table_info(requests)")[0]]
    if "rate" not in columns:
        query("ALTER TABLE requests ADD COLUMN rate REAL DEFAULT 95")
    for name, kind in (("photo", "TEXT"), ("handler_id", "INTEGER"), ("reminded", "INTEGER DEFAULT 0"),
                       ("reason", "TEXT"), ("closed", "TEXT"), ("note", "TEXT"), ("approved", "INTEGER DEFAULT 0"), ("method", "TEXT"), ("bank", "TEXT"), ("pdf", "INTEGER DEFAULT 0"), ("rating", "INTEGER"), ("review", "TEXT")):
        if name not in columns:
            query(f"ALTER TABLE requests ADD COLUMN {name} {kind}")


def save_user(user: types.User):
    query("INSERT INTO users (user_id, first_name, username) VALUES (?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET first_name = excluded.first_name, username = excluded.username",
          (user.id, user.first_name, user.username))


def limits() -> tuple[float, float]:
    return float(setting("min", "1000")), float(setting("max", "100000"))


def pack(rows) -> str:
    # в адрес приложения попадают только номера, суммы и статусы, без имён и контактов
    return ",".join(f"{r['id']}:{r['amount']:.2f}:{r['rate']:.2f}:{r['status']}:{int(r['operation'] == 'Продажа USDT')}"
                    for r in rows)


def client_data(user_id: int) -> dict:
    total, done, amount, since = query(
        "SELECT COUNT(*), COALESCE(SUM(status = 'done'), 0), "
        "COALESCE(SUM(CASE WHEN status = 'done' THEN amount END), 0), MIN(date(created)) "
        "FROM requests WHERE user_id = ?", (user_id,))[0][0]
    open_stats = query("SELECT COUNT(*), AVG((julianday(closed) - julianday(created)) * 1440) "
                       "FROM requests WHERE status = 'done'")[0][0]
    data = {"p": [total, done, amount, since or ""], "t": [open_stats[0], round(open_stats[1] or 0)]}
    active = query("SELECT id, status FROM requests WHERE user_id = ? AND status IN ('new', 'work') "
                   "ORDER BY id DESC LIMIT 1", (user_id,))[0]
    if active:
        ahead = query("SELECT COUNT(*) FROM requests WHERE status = 'new' AND id < ?", (active[0]["id"],))[0][0][0]
        minutes = query("SELECT AVG((julianday(closed) - julianday(created)) * 1440) FROM requests "
                        "WHERE status = 'done' AND closed >= datetime('now', '-7 days')")[0][0][0]
        data["a"] = [active[0]["id"], active[0]["status"], ahead, round(minutes or 0)]
    # рейтинг считается по всем оценкам, даже если текст отзыва не опубликован
    ops = query("SELECT handler_id, AVG(rating) a, COUNT(rating) c FROM requests "
                "WHERE rating IS NOT NULL AND handler_id IS NOT NULL GROUP BY handler_id ORDER BY c DESC LIMIT 5")[0]
    data["o"] = [[admin_name(o["handler_id"])[:20], round(o["a"], 1), o["c"]] for o in ops]
    reviews = query("SELECT rating, review, handler_id FROM requests WHERE approved = 1 AND review IS NOT NULL "
                    "ORDER BY id DESC LIMIT 4")[0]
    data["r"] = [[r["rating"], r["review"][:80], admin_name(r["handler_id"])[:20]] for r in reviews]
    service = query("SELECT stars, text FROM service_reviews WHERE approved = 1 ORDER BY rowid DESC LIMIT 3")[0]
    data["r"] += [[r["stars"], r["text"][:80], ""] for r in service]
    average = query("SELECT AVG(stars), COUNT(*) FROM service_reviews")[0][0]
    data["s"] = [round(average[0] or 0, 1), average[1]]
    me = profile(user_id)
    data["me"] = [me[0], me[1], me[2], user_id]
    return data


def profile(user_id: int):
    rows = query("SELECT nick, emoji, color FROM profiles WHERE user_id = ?", (user_id,))[0]
    return tuple(rows[0]) if rows else ("", "", 0)


def clean_phone(text: str) -> str:
    """Российский номер в виде +7XXXXXXXXXX или пустая строка."""
    digits = "".join(c for c in text if c in "0123456789")
    if len(digits) == 11 and digits[0] in "78":
        digits = digits[1:]
    elif len(digits) != 10:
        return ""
    return "+7" + digits if digits[0] == "9" else ""


def pack_queue(rows, viewer: int) -> str:
    items = []
    for r in rows:
        item = pack([r])
        if r["status"] == "work" and r["handler_id"] not in (None, viewer):
            item += ":" + quote(operator_name(r["handler_id"]).replace(":", " ").replace(",", " "))
        items.append(item)
    return ",".join(items)


def owner_data() -> dict:
    """Сводка для панели владельца. Данных клиентов здесь нет."""
    def period(delta):
        row = query("SELECT COUNT(*), COALESCE(SUM(CASE WHEN status = 'done' THEN amount END), 0) "
                    "FROM requests WHERE created >= datetime('now', ?)", (delta,))[0][0]
        return [row[0], round(row[1])]
    off = {row[0] for row in query("SELECT user_id FROM offduty")[0]}
    team = []
    for user_id in admin_list()[:8]:
        done = query("SELECT COUNT(*) FROM requests WHERE handler_id = ? AND status = 'done' "
                     "AND closed >= datetime('now', '-7 days')", (user_id,))[0][0][0]
        team.append([user_id, admin_name(user_id)[:20], int(user_id in off), done])
    return {"day": period("-1 day"), "week": period("-7 days"),
            "users": query("SELECT COUNT(*) FROM users")[0][0][0], "report": setting("report", "18"),
            "team": team, "ban": [r[0] for r in query("SELECT user_id FROM banned LIMIT 10")[0]]}


def app_keyboard(user_id: int):
    low, high = limits()
    url = (f"{WEBAPP_URL}?rate={setting('sell', '93')}&min={low:.2f}&max={high:.2f}"
           f"&open={setting('open', '1')}&sell={setting('sell', '93')}"
           f"&season={setting('season', 'auto')}&notice={quote(setting('notice', ''))}")
    url += "&mine=" + pack(query("SELECT * FROM requests WHERE user_id = ? ORDER BY id DESC LIMIT 10", (user_id,))[0])
    if user_id in admins():
        queue = query("SELECT * FROM requests WHERE status IN ('new', 'work') ORDER BY id DESC LIMIT 10")[0]
        url += f"&admin={2 if is_owner(user_id) else 1}&mode={setting('mode', 'all')}&queue={pack_queue(queue, user_id)}"
    url += "&x=" + quote(json.dumps(client_data(user_id), ensure_ascii=False, separators=(",", ":")))
    if is_owner(user_id):
        url += "&d=" + quote(json.dumps(owner_data(), ensure_ascii=False, separators=(",", ":")))
    button = KeyboardButton(text="🚀 Открыть PinkSwap", web_app=WebAppInfo(url=url))
    return ReplyKeyboardMarkup(keyboard=[[button]], resize_keyboard=True)


def card(r) -> str:
    user = query("SELECT first_name, username FROM users WHERE user_id = ?", (r["user_id"],))[0]
    first, username = (user[0][0], user[0][1]) if user else ("без имени", None)
    done = query("SELECT COUNT(*) FROM requests WHERE user_id = ? AND status = 'done'", (r["user_id"],))[0][0][0]
    level = "💎 Алмаз" if done >= 10 else "🧊 Лёд" if done >= 3 else "❄ Снежинка"
    sell = r["operation"] == "Продажа USDT"
    usdt, rub = f"{r['amount'] / r['rate']:.2f} USDT", f"{r['amount']:.2f} ₽"
    nick = profile(r["user_id"])[0]
    lines = [f"<b>Заявка №{r['id']}</b> · {STATUSES[r['status']]} ·", "━━━━━━━━━━━━",
             f"👤 <b>{escape(first)}</b> ({'@' + username if username else 'без username'})",
             f"🆔 ID: <code>{r['user_id']}</code>",
             f"🏅 Уровень: {level} (завершено: {done})"]
    if nick:
        lines.append(f"🏷 Ник: {escape(nick)}")
    lines += ["", f"💱 <b>{usdt} → {rub}</b>" if sell else f"💱 <b>{rub} → {usdt}</b>",
              f"📊 Курс: {r['rate']:.2f} ₽", ""]
    if r["method"]:
        lines.append(f"{'Клиент отдаёт' if sell else 'Получение USDT'}: {r['method']}")
    if sell:
        lines.append("🏦 <b>Выплата по СБП</b>")
    lines += [f"ФИО: {escape(r['name'])}", f"Телефон: <code>{escape(r['contact'])}</code>"]
    for title, key in (("Банк", "bank"), ("Комментарий", "comment"), ("Заметка", "note"),
                       ("Причина", "reason"), ("Обработал", "handled_by")):
        if r[key]:
            lines.append(f"{title}: {escape(str(r[key]))}")
    if r["rating"]:
        lines.append(f"Оценка: {'⭐' * r['rating']} {escape(r['review'] or '')}")
    lines.append(f"Создана (UTC): {r['created']}")
    return "\n".join(lines)


TEMPLATES = [("Ждать 10 мин", "Ожидайте, пожалуйста, около 10 минут."),
             ("Уточнить контакт", "Уточните контакт для связи: напишите в поддержку."),
             ("Ещё в работе", "Ваша заявка ещё в работе.")]


def card_keyboard(r):
    def btn(title, data):
        return InlineKeyboardButton(text=title, callback_data=data)
    i, rows = r["id"], []
    if r["status"] == "new":
        rows = [[btn("Взять в работу", f"st:{i}:work")], [btn("Отклонить", f"st:{i}:no")]]
    elif r["status"] == "work":
        rows = [[btn("Завершить", f"st:{i}:done"), btn("Отклонить", f"st:{i}:no")],
                [btn(title, f"t:{i}:{n}") for n, (title, _) in enumerate(TEMPLATES)],
                [btn("↩️ Вернуть в очередь", f"free:{i}")]]
    elif r["status"] in ("done", "no") and r["closed"]:
        fresh = query("SELECT datetime(?) >= datetime('now', '-60 seconds')", (r["closed"],))[0][0][0]
        if fresh:
            rows = [[btn("↶ Отменить действие", f"undo:{i}")]]
    if r["status"] == "work":
        value = f"{r['amount'] / r['rate']:.2f}" if r["operation"] == "Покупка USDT" else f"{r['amount']:.2f}"
        rows.append([InlineKeyboardButton(text="📋 Сумма", copy_text=CopyTextButton(text=value)),
                     InlineKeyboardButton(text="📋 Телефон", copy_text=CopyTextButton(text=r["contact"][:200] or "-"))])
    if r["status"] in ("new", "work"):
        rows.append([btn("🚫 Заблокировать клиента", f"ban:{i}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def operator_name(user_id: int) -> str:
    rows = query("SELECT username FROM users WHERE user_id = ?", (user_id,))[0]
    return "@" + rows[0][0] if rows and rows[0][0] else admin_name(user_id)


def view(r, viewer: int):
    """Что видит конкретный админ: чужая взятая заявка показывается одной строкой."""
    if r["status"] in ("work", "done", "no") and r["handler_id"] not in (None, viewer):
        text = f"Заявка №{r['id']}: {STATUSES[r['status']]} · оператор {escape(operator_name(r['handler_id']))}"
        rows = []
        if is_owner(viewer) and r["status"] == "work":
            rows.append([InlineKeyboardButton(text="↩️ Вернуть в очередь", callback_data=f"free:{r['id']}")])
        return text, InlineKeyboardMarkup(inline_keyboard=rows)
    return card(r), card_keyboard(r)


def remember(request_id: int, message: types.Message):
    query("INSERT OR IGNORE INTO cards VALUES (?, ?, ?)", (request_id, message.chat.id, message.message_id))


async def send_card(chat_id: int, r, title: str = ""):
    try:
        text, keyboard = view(r, chat_id)
        message = await bot.send_message(chat_id, title + text, reply_markup=keyboard, parse_mode="HTML")
        remember(r["id"], message)
    except TelegramAPIError as error:
        print(f"Не удалось отправить {chat_id}: {error}")


def get_request(request_id: int):
    rows = query("SELECT * FROM requests WHERE id = ?", (request_id,))[0]
    return rows[0] if rows else None


async def sync(request_id: int, message: types.Message | None = None):
    """Обновляет карточку заявки у всех админов."""
    if message:
        remember(request_id, message)
    r = get_request(request_id)
    for row in query("SELECT * FROM cards WHERE request_id = ?", (request_id,))[0]:
        if row["chat_id"] not in admins():
            continue
        try:
            text, keyboard = view(r, row["chat_id"])
            await bot.edit_message_text(text, chat_id=row["chat_id"], message_id=row["message_id"],
                                        reply_markup=keyboard, parse_mode="HTML")
        except TelegramAPIError:
            pass  # карточка не изменилась или удалена


def may_handle(r, user_id: int) -> bool:
    return r["status"] != "work" or r["handler_id"] in (None, user_id) or is_owner(user_id)


def duty() -> list[int]:
    off = {row[0] for row in query("SELECT user_id FROM offduty")[0]}
    return [i for i in admin_list() if i not in off] or admin_list()[:1]


def panel_keyboard():
    rows = []
    for key, title in STATUSES.items():
        count = query("SELECT COUNT(*) FROM requests WHERE status = ?", (key,))[0][0][0]
        rows.append([InlineKeyboardButton(text=f"{title}: {count}", callback_data=f"list:{key}")])
    rows.append([InlineKeyboardButton(text="👤 Мои в работе", callback_data="mywork")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.message(Command("start"))
async def start(message: types.Message):
    save_user(message.from_user)
    template = setting("hello", "Привет, {name}! 👋\nОткрой приложение кнопкой внизу.")
    text = escape(template).replace("{name}", f"<b>{escape(message.from_user.first_name)}</b>")
    text += "\nКакие данные сохраняются: /privacy"
    videos = list(BASE_DIR.glob("*.mp4"))
    if videos:
        await message.answer_video(FSInputFile(videos[0]), caption=text,
                                   parse_mode="HTML", reply_markup=app_keyboard(message.from_user.id))
    else:
        await message.answer(text, parse_mode="HTML", reply_markup=app_keyboard(message.from_user.id))


@dp.message(Command("id"))
async def my_id(message: types.Message):
    await message.answer(f"Ваш ID: {message.from_user.id}")


@dp.message(Command("admin"))
async def panel(message: types.Message):
    if message.from_user.id not in admins():
        return
    users = query("SELECT COUNT(*) FROM users")[0][0][0]
    await message.answer(f"Админ-панель\nПользователей: {users}", reply_markup=panel_keyboard())
    await message.answer("Данные в приложении обновлены.", reply_markup=app_keyboard(message.from_user.id))


@dp.message(Command("sellrate"))
async def set_sell_rate(message: types.Message, command: CommandObject):
    if not is_owner(message.from_user.id):
        return
    try:
        rate = float((command.args or "").replace(",", "."))
        if not 0 < rate < 1_000_000:
            raise ValueError
    except ValueError:
        await message.answer(f"Курс продажи: {setting('sell', '93')}. Изменить: /sellrate 93.5")
        return
    set_setting("sell", f"{rate:.2f}")
    await message.answer("Курс продажи сохранён.", reply_markup=app_keyboard(message.from_user.id))


@dp.message(Command("limits"))
async def set_limits(message: types.Message, command: CommandObject):
    if not is_owner(message.from_user.id):
        return
    try:
        low, high = map(float, (command.args or "").split())
        if not 0 < low <= high < 1_000_000_000:
            raise ValueError
    except ValueError:
        low, high = limits()
        await message.answer(f"Лимиты: {low:g} - {high:g} RUB. Изменить: /limits 1000 100000")
        return
    set_setting("min", f"{low:g}")
    set_setting("max", f"{high:g}")
    await message.answer("Лимиты сохранены. Клиентам нужно нажать /start.", reply_markup=app_keyboard(message.from_user.id))


@dp.message(Command("pause", "resume"))
async def pause(message: types.Message, command: CommandObject):
    if not is_owner(message.from_user.id):
        return
    opened = command.command == "resume"
    set_setting("open", "1" if opened else "0")
    await message.answer("Приём заявок включён." if opened else "Приём заявок приостановлен.",
                         reply_markup=app_keyboard(message.from_user.id))


@dp.message(Command("my"))
@dp.message(F.text == "📋 Мои заявки")
async def my_requests(message: types.Message):
    rows = query("SELECT * FROM requests WHERE user_id = ? ORDER BY id DESC LIMIT 10",
                 (message.from_user.id,))[0]
    if not rows:
        await message.answer("У вас пока нет заявок.")
        return
    lines = [f"№{r['id']}: {r['amount']:g} RUB, курс {r['rate']:g}, {STATUSES[r['status']]}" for r in rows]
    await message.answer("Ваши заявки:\n" + "\n".join(lines))


@dp.message(Command("rate"))
async def set_rate(message: types.Message, command: CommandObject):
    if not is_owner(message.from_user.id):
        return
    try:
        rate = float((command.args or "").replace(",", "."))
        if not 0 < rate < 1_000_000:
            raise ValueError
    except ValueError:
        await message.answer(f"Курс сейчас: {setting('sell', '93')}. Изменить: /rate 96.5")
        return
    set_setting("sell", f"{rate:g}")
    await message.answer(f"Новый курс: {rate:g}. Клиентам нужно нажать /start, чтобы увидеть его.",
                         reply_markup=app_keyboard(message.from_user.id))


@dp.message(Command("mode"))
async def set_mode(message: types.Message, command: CommandObject):
    if not is_owner(message.from_user.id):
        return
    if command.args not in ("all", "turn"):
        await message.answer("/mode all: заявки всем\n/mode turn: по очереди")
        return
    set_setting("mode", command.args)
    await message.answer("Сохранено")


@dp.message(Command("addadmin", "deladmin"))
async def edit_admins(message: types.Message, command: CommandObject):
    if not is_owner(message.from_user.id):
        return
    if not (command.args or "").isdigit():
        await message.answer(f"Напишите так: /{command.command} 123456789")
        return
    target, ids = int(command.args), admin_list()
    if target == ids[0]:
        await message.answer("Это главный админ, он остаётся.")
        return
    ids = [i for i in ids if i != target]
    if command.command == "addadmin":
        ids.append(target)
    ADMINS_FILE.write_text("\n".join(map(str, ids)), encoding="utf-8")
    await message.answer(f"Готово. Админов: {len(ids)}")


pending = {}  # текст рассылки, ожидающий подтверждения


@dp.message(Command("send"))
async def prepare_send(message: types.Message, command: CommandObject):
    if not is_owner(message.from_user.id):
        return
    if not command.args:
        await message.answer("Напишите так: /send Текст сообщения")
        return
    pending[message.from_user.id] = command.args
    ok = InlineKeyboardButton(text="Отправить всем", callback_data="broadcast")
    await message.answer(command.args, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[ok]]))


@dp.callback_query(F.data == "broadcast")
async def broadcast(callback: types.CallbackQuery):
    text = pending.pop(callback.from_user.id, None)
    if not text or not is_owner(callback.from_user.id):
        await callback.answer("Нечего отправлять")
        return
    await callback.answer("Отправляю")
    sent = 0
    for row in query("SELECT user_id FROM users")[0]:
        try:
            await bot.send_message(row["user_id"], text)
            sent += 1
        except TelegramAPIError:
            pass
        await asyncio.sleep(0.1)
    await callback.message.answer(f"Доставлено: {sent}")


@dp.callback_query(F.data.startswith("list:"))
async def show_list(callback: types.CallbackQuery):
    if callback.from_user.id not in admins():
        await callback.answer("Нет доступа")
        return
    status = callback.data.split(":")[1]
    rows = query("SELECT * FROM requests WHERE status = ? ORDER BY id DESC LIMIT 10", (status,))[0]
    await callback.answer("" if rows else "Здесь пока пусто")
    for r in rows:
        await send_card(callback.from_user.id, r)


@dp.callback_query(F.data.startswith("st:"))
async def set_status(callback: types.CallbackQuery):
    if callback.from_user.id not in admins():
        await callback.answer("Нет доступа")
        return
    _, request_id, status = callback.data.split(":")
    if status == "no":
        await callback.message.edit_reply_markup(reply_markup=reason_keyboard(int(request_id)))
        await callback.answer("Выберите причину")
        return
    r, changed = await change_status(int(request_id), status, callback.from_user)
    if r:
        await sync(r["id"], callback.message)
    await callback.answer("Готово" if changed else "Заявку ведёт другой или она закрыта")


async def change_status(request_id: int, status: str, user: types.User, reason: str = ""):
    if status not in ("work", "done", "no"):
        return None, 0
    save_user(user)
    old = get_request(request_id)
    if old and not may_handle(old, user.id):
        return old, 0
    # Взять можно только новую заявку: два админа не возьмут одну и ту же
    allowed = ("new",) if status == "work" else ("new", "work")
    marks = ",".join("?" * len(allowed))
    changed = query(f"UPDATE requests SET status = ?, handled_by = ?, handler_id = ? WHERE id = ? AND status IN ({marks})",
                    (status, user.full_name, user.id, request_id, *allowed))[2]
    if changed and status in ("done", "no"):
        query("UPDATE requests SET closed = datetime('now') WHERE id = ?", (request_id,))
    if changed and reason:
        query("UPDATE requests SET reason = ? WHERE id = ?", (reason, request_id))
    rows = query("SELECT * FROM requests WHERE id = ?", (request_id,))[0]
    if not rows:
        return None, 0
    r = rows[0]
    if changed:
        try:
            await bot.send_message(r["user_id"], f"Ваша заявка №{r['id']}: {STATUSES[status]}"
                                   + (f". Причина: {reason}" if reason else ""),
                                   reply_markup=app_keyboard(r["user_id"]))
            if status == "done":
                stars = [InlineKeyboardButton(text=f"{n}⭐", callback_data=f"star:{r['id']}:{n}") for n in range(1, 6)]
                await bot.send_message(r["user_id"], "Оцените обработку заявки:",
                                       reply_markup=InlineKeyboardMarkup(inline_keyboard=[stars]))
        except TelegramAPIError:
            pass
    await sync(r['id'])
    return r, changed


async def admin_action(message: types.Message, d: dict):
    user_id, act, value = message.from_user.id, d.get("act"), str(d.get("value", "")).strip()
    if user_id not in admins():
        return
    reply = "Нет доступа или неверное значение."
    try:
        if act == "status" and value == "no":
            await message.answer(f"Причина отклонения заявки №{int(d['id'])}:",
                                 reply_markup=reason_keyboard(int(d["id"])))
            return
        elif act == "find":
            await send_found(user_id, value)
            reply = "Поиск выполнен."
        elif act == "status":
            _, changed = await change_status(int(d["id"]), value, message.from_user)
            reply = "Статус изменён." if changed else "Заявку уже обработали."
        elif act == "refresh":
            reply = "Данные обновлены."
        elif is_owner(user_id):
            if act == "save":
                rate, low, high = float(d["rate"]), float(d["low"]), float(d["high"])
                report = str(d.get("report", ""))
                if (0 < rate < 1_000_000 and 0 < low <= high < 1_000_000_000 and d["open"] in ("0", "1")
                        and d["mode"] in ("all", "turn") and (report == "" or report.isdigit() and int(report) < 24)):
                    for key, new in (("sell", f"{rate:.2f}"), ("min", str(low)), ("max", str(high)),
                                     ("open", d["open"]), ("mode", d["mode"]), ("report", report)):
                        set_setting(key, new)
                    season = d.get("season", "auto")
                    if season in ("auto", "winter", "spring", "summer", "autumn"):
                        set_setting("season", season)
                    set_setting("notice", str(d.get("notice", "")).strip()[:150])
                    reply = "Настройки сохранены ✅"
            elif act == "ban" and value.isdigit():
                reply = "Заблокирован." if ban_user(int(value)) else "Админа заблокировать нельзя."
            elif act == "unban" and value.isdigit():
                query("DELETE FROM banned WHERE user_id = ?", (int(value),))
                reply = "Разблокирован."
            elif act in ("stats", "export", "backup"):
                await {"stats": send_stats, "export": send_export, "backup": send_backup}[act](user_id)
                reply = "Отправил в чат."
            elif act == "rate" and 0 < float(value) < 1_000_000:
                set_setting("sell", f"{float(value):.2f}")
                reply = "Курс сохранён."
            elif act == "limits":
                low, high = map(float, value.split())
                if 0 < low <= high < 1_000_000_000:
                    set_setting("min", str(low))
                    set_setting("max", str(high))
                    reply = "Лимиты сохранены."
            elif act == "open" and value in ("0", "1"):
                set_setting("open", value)
                reply = "Приём включён." if value == "1" else "Приём приостановлен."
            elif act == "mode" and value in ("all", "turn"):
                set_setting("mode", value)
                reply = "Режим сохранён."
            elif act in ("addadmin", "deladmin") and value.isdigit():
                ids, target = admin_list(), int(value)
                if target != ids[0]:
                    ids = [i for i in ids if i != target] + ([target] if act == "addadmin" else [])
                    ADMINS_FILE.write_text("\n".join(map(str, ids)), encoding="utf-8")
                    reply = f"Готово. Админов: {len(ids)}"
            elif act == "send" and value:
                pending[user_id] = value[:1000]
                ok = InlineKeyboardButton(text="Отправить всем", callback_data="broadcast")
                await message.answer(value[:1000], reply_markup=InlineKeyboardMarkup(inline_keyboard=[[ok]]))
                reply = "Проверьте текст и подтвердите рассылку."
    except (ValueError, KeyError, TypeError):
        pass
    await message.answer(reply, reply_markup=app_keyboard(user_id))


@dp.message(F.web_app_data)
async def got_order(message: types.Message):
    try:
        d = json.loads(message.web_app_data.data)
        if isinstance(d, dict) and d.get("type") == "profile":
            nick = " ".join(str(d.get("nick", "")).split())[:20]
            if any(word in nick.lower() for word in ("админ", "оператор", "поддержк", "admin", "support")):
                await message.answer("Этот ник занят служебными словами, выберите другой.",
                                     reply_markup=app_keyboard(message.from_user.id))
                return
            color = str(d.get("color", "0"))
            query("INSERT OR REPLACE INTO profiles VALUES (?, ?, ?, ?)",
                  (message.from_user.id, nick, str(d.get("emoji", ""))[:4], int(color) if color in "012345" and color else 0))
            await message.answer("Профиль сохранён ✅", reply_markup=app_keyboard(message.from_user.id))
            return
        if isinstance(d, dict) and d.get("type") in ("review", "alert"):
            await client_action(message, d)
            return
        if isinstance(d, dict) and d.get("type") == "cancel":
            changed = query("UPDATE requests SET status = 'cancel' WHERE id = ? AND user_id = ? AND status = 'new'",
                            (int(d["id"]), message.from_user.id))[2]
            await message.answer("Заявка отменена." if changed else "Эту заявку уже нельзя отменить.",
                                 reply_markup=app_keyboard(message.from_user.id))
            if changed:
                await sync(int(d["id"]))
                for admin_id in admins():
                    await safe_send(bot.send_message, admin_id, f"Клиент отменил заявку №{int(d['id'])}")
            return
        if isinstance(d, dict) and d.get("type") == "admin":
            await admin_action(message, d)
            return
        values = (message.from_user.id, str(d["name"])[:60], str(d["contact"])[:60],
                  "Покупка USDT", float(d["sum"]), str(d.get("comment", ""))[:300])
    except (ValueError, KeyError, TypeError):
        await message.answer("Не удалось прочитать заявку, попробуйте ещё раз.")
        return
    if setting("open", "1") != "1":
        await message.answer("Приём заявок временно приостановлен.")
        return
    low, high = limits()
    rate = float(setting("sell", "93"))
    if d.get("operation") == "Продажа USDT":
        rate = float(setting("sell", "93"))
        try:
            values = (*values[:3], "Продажа USDT", round(float(d["usdt"]) * rate, 2), values[5])
        except (ValueError, KeyError, TypeError):
            await message.answer("Не удалось прочитать сумму.")
            return
    if values[3] != "Продажа USDT":
        await message.answer("Доступна только продажа USDT. Нажмите /start и откройте приложение заново.",
                             reply_markup=app_keyboard(message.from_user.id))
        return
    if not low <= values[4] <= high:
        await message.answer(f"Сумма должна быть от {low:g} до {high:g} RUB.", reply_markup=app_keyboard(message.from_user.id))
        return
    if active_request(message.from_user.id):
        await message.answer("У вас уже есть активная заявка. Дождитесь её обработки или отмените.",
                             reply_markup=app_keyboard(message.from_user.id))
        return
    method, bank = str(d.get("method", "")), str(d.get("bank", "")).strip()[:40]
    if method not in ("Чек Crypto Bot", "Чек xRocket") or not bank:
        await message.answer("Выберите способ получения и укажите банк. Нажмите /start и откройте приложение заново.")
        return
    phone = clean_phone(values[2])
    if not phone:
        await message.answer("Проверьте телефон: нужен номер вида +7 9XX XXX-XX-XX.",
                             reply_markup=app_keyboard(message.from_user.id))
        return
    values = (*values[:2], phone, *values[3:])
    save_user(message.from_user)
    request_id = query("INSERT INTO requests (user_id, name, contact, operation, amount, comment, rate) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?)", (*values, rate))[1]
    query("UPDATE requests SET method = ?, bank = ?, pdf = ? WHERE id = ?",
          (method, bank, int(bool(d.get("pdf"))), request_id))
    r = query("SELECT * FROM requests WHERE id = ?", (request_id,))[0][0]
    targets = duty()
    if targets and setting("mode", "all") == "turn":
        targets = [targets[request_id % len(targets)]]
    for admin_id in targets:
        await send_card(admin_id, r)
    await message.answer(f"✅ заявка №{request_id} принята.",
                         reply_markup=app_keyboard(message.from_user.id))


def active_request(user_id: int):
    rows = query("SELECT * FROM requests WHERE user_id = ? AND status IN ('new', 'work') "
                 "ORDER BY id DESC LIMIT 1", (user_id,))[0]
    return rows[0] if rows else None


async def safe_send(method, chat_id, *args, **kwargs) -> bool:
    try:
        await method(chat_id, *args, **kwargs)
        return True
    except TelegramAPIError as error:
        print(f"Не удалось отправить {chat_id}: {error}")
        return False


@dp.message(F.photo)
async def got_photo(message: types.Message):
    r = active_request(message.from_user.id)
    if not r:
        await message.answer("Сначала отправьте заявку через приложение.")
        return
    photo = message.photo[-1].file_id
    query("UPDATE requests SET photo = ? WHERE id = ?", (photo, r["id"]))
    for admin_id in admins():
        await safe_send(bot.send_photo, admin_id, photo, caption=f"Фото к заявке №{r['id']}",
                        reply_markup=card_keyboard(r))
    await message.answer("Фото прикреплено.  присылайте только тестовые картинки.")


async def send_stats(chat_id: int):
    day = "datetime('now', '-1 day')"
    total = query(f"SELECT COUNT(*) FROM requests WHERE created >= {day}")[0][0][0]
    done, rub = query(f"SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM requests "
                      f"WHERE status = 'done' AND closed >= {day}")[0][0]
    week = query("SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM requests "
                 "WHERE status = 'done' AND closed >= datetime('now', '-7 days')")[0][0]
    lines = ["📊 Отчёт за 24 часа", f"Новых заявок: {total}", f"Завершено обменов: {done} на {rub:.2f} ₽",
             f"За 7 дней завершено: {week[0]} на {week[1]:.2f} ₽", "", "👨‍💼 Операторы:"]
    for user_id in admin_list():
        row = query(f"SELECT COALESCE(SUM(status = 'done'), 0), COALESCE(SUM(status = 'no'), 0), "
                    f"COALESCE(SUM(CASE WHEN status = 'done' THEN amount END), 0) FROM requests "
                    f"WHERE handler_id = ? AND closed >= {day}", (user_id,))[0][0]
        lines.append(f"{operator_name(user_id)}: выполнил {row[0]} на {row[2]:.2f} ₽, отклонил {row[1]}")
    clients = [v for v in query(f"SELECT * FROM visits WHERE last >= {day} ORDER BY last DESC")[0]
               if v["user_id"] not in admins()]
    lines += ["", f"👥 Клиенты, писавшие боту: {len(clients)}"]
    for v in clients[:25]:
        username = "@" + v["username"] if v["username"] else "без username"
        lines.append(f"{v['last'][11:16]} UTC · {v['name']} ({username}) · ID {v['user_id']}")
    if len(clients) > 25:
        lines.append(f"…и ещё {len(clients) - 25}")
    rows = query(f"SELECT * FROM requests WHERE created >= {day} OR closed >= {day} ORDER BY id")[0]
    lines += ["", f"📋 Все заявки за 24 часа: {len(rows)}"]
    for r in rows:
        who = operator_name(r["handler_id"]) if r["handler_id"] else "не взята"
        lines.append(f"№{r['id']} · {STATUSES[r['status']]} · {r['amount']:.2f} ₽ · {who} · клиент ID {r['user_id']}")
    refused = [r for r in rows if r["status"] == "no"]
    lines += ["", f"❌ Отказы: {len(refused)}"]
    for r in refused:
        who = operator_name(r["handler_id"]) if r["handler_id"] else "—"
        lines.append(f"№{r['id']} · {r['amount']:.2f} ₽ · {who} · причина: {r['reason'] or 'не указана'}")
    # длинный отчёт уходит несколькими сообщениями, ничего не обрезается
    part = ""
    for line in lines:
        if len(part) + len(line) > 3800:
            await bot.send_message(chat_id, part)
            part = ""
        part += line + "\n"
    await bot.send_message(chat_id, part)


async def send_export(chat_id: int):
    columns = ["id", "created", "name", "contact", "operation", "amount", "rate", "status", "handled_by", "method", "bank", "comment", "reason", "rating", "review"]
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";")
    writer.writerow(columns)
    for r in query("SELECT * FROM requests ORDER BY id")[0]:
        cells = [str(r[c] or "") for c in columns]
        # чтобы Excel не выполнил текст клиента как формулу
        writer.writerow(["'" + c if c.startswith(("=", "+", "-", "@")) else c for c in cells])
    file = BufferedInputFile(out.getvalue().encode("utf-8-sig"), filename="requests.csv")
    await bot.send_document(chat_id, file)


async def send_backup(chat_id: int):
    source, copy = sqlite3.connect(DB_PATH), BASE_DIR / "backup.db"
    target = sqlite3.connect(copy)
    source.backup(target)
    source.close()
    target.close()
    await bot.send_document(chat_id, BufferedInputFile(copy.read_bytes(), filename="backup.db"),
                            caption="Копия базы. Внутри личные данные, никому не пересылайте.")
    copy.unlink()


@dp.message(Command("stats", "export", "backup"))
async def owner_reports(message: types.Message, command: CommandObject):
    if is_owner(message.from_user.id):
        actions = {"stats": send_stats, "export": send_export, "backup": send_backup}
        await actions[command.command](message.from_user.id)


async def reminders(minutes: int = 10):
    while True:
        try:
            await remind_once(minutes)
        except Exception as error:  # цикл не должен останавливаться из-за одной ошибки
            print(f"Ошибка напоминаний: {error!r}")
            if admin_list():
                await safe_send(bot.send_message, admin_list()[0], f"⚠️ Ошибка напоминаний: {error!r}"[:1000])
            await asyncio.sleep(600)


async def remind_once(minutes: int):
    await asyncio.sleep(60)
    daily_backup()
    await send_daily_backup()
    delete_old_data()
    await check_alerts()
    now, hour = datetime.now(), setting("report", "18")
    if hour and now.hour >= int(hour) and setting("last_report", "") != str(now.date()) and admin_list():
        set_setting("last_report", str(now.date()))
        try:
            await send_stats(admin_list()[0])
        except TelegramAPIError as error:
            print(error)
    rows = query("SELECT * FROM requests WHERE status = 'new' AND COALESCE(reminded, 0) = 0 "
                 "AND created <= datetime('now', ?)", (f"-{minutes} minutes",))[0]
    for r in rows:
        for admin_id in duty():
            await send_card(admin_id, r, "⏰ Заявку никто не взял\n\n")
        query("UPDATE requests SET reminded = 1 WHERE id = ?", (r["id"],))


reviewing = {}  # клиент -> заявка, к которой ждём отзыв


def reason_keyboard(request_id: int):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text.capitalize(), callback_data=f"why:{request_id}:{key}")]
        for key, text in REASONS.items()])


@dp.callback_query(F.data.startswith("why:"))
async def reject_reason(callback: types.CallbackQuery):
    if callback.from_user.id not in admins():
        await callback.answer("Нет доступа")
        return
    _, request_id, key = callback.data.split(":")
    r, changed = await change_status(int(request_id), "no", callback.from_user, REASONS[key])
    if r:
        await sync(r["id"], callback.message)
    await callback.answer("Отклонена" if changed else "Заявку ведёт другой или она закрыта")


@dp.callback_query(F.data.startswith("star:"))
async def got_star(callback: types.CallbackQuery):
    _, request_id, stars = callback.data.split(":")
    changed = query("UPDATE requests SET rating = ? WHERE id = ? AND user_id = ? AND status = 'done' AND rating IS NULL",
                    (int(stars), int(request_id), callback.from_user.id))[2]
    await callback.answer("Спасибо!" if changed else "Оценка уже есть")
    if changed:
        reviewing[callback.from_user.id] = int(request_id)
        await callback.message.edit_text("Спасибо! Можете написать короткий отзыв одним сообщением.")
        if admin_list():
            await safe_send(bot.send_message, admin_list()[0], f"Оценка заявки №{request_id}: {stars}⭐")


@dp.message(F.text & ~F.text.startswith("/"), lambda m: m.from_user.id in reviewing)
async def got_review(message: types.Message):
    request_id = reviewing.pop(message.from_user.id)
    query("UPDATE requests SET review = ?, approved = 0 WHERE id = ?", (message.text[:300], request_id))
    await moderate(f"req:{request_id}", f"Отзыв об операторе, заявка №{request_id}:\n{message.text[:300]}")
    await message.answer("Отзыв сохранён.")



async def send_found(chat_id: int, text: str):
    text = text.strip().lstrip("№").lower()
    rows = [r for r in query("SELECT * FROM requests ORDER BY id DESC")[0]
            if text and (text == str(r["id"]) or text in f"{r['name']} {r['contact']}".lower())][:10]
    if not rows:
        await bot.send_message(chat_id, "Ничего не найдено.")
    for r in rows:
        await send_card(chat_id, r)


@dp.message(Command("find"))
async def find(message: types.Message, command: CommandObject):
    if message.from_user.id in admins():
        await send_found(message.from_user.id, command.args or "")


def ban_user(user_id: int) -> bool:
    if user_id in admins():
        return False
    query("INSERT OR IGNORE INTO banned (user_id) VALUES (?)", (user_id,))
    return True


@dp.callback_query(F.data.startswith("ban:"))
async def ban_button(callback: types.CallbackQuery):
    if not is_owner(callback.from_user.id):
        await callback.answer("Только главный админ")
        return
    request_id = int(callback.data.split(":")[1])
    rows = query("SELECT user_id FROM requests WHERE id = ?", (request_id,))[0]
    if not rows or not ban_user(rows[0][0]):
        await callback.answer("Админа заблокировать нельзя")
        return
    query("UPDATE requests SET status = 'no', reason = 'блокировка' WHERE user_id = ? AND status IN ('new', 'work')",
          (rows[0][0],))
    for row in query("SELECT DISTINCT request_id FROM cards")[0]:
        await sync(row[0])
    await callback.answer("Заблокирован")
    await callback.message.answer(f"Клиент заблокирован. Разблокировать: /unban {rows[0][0]}")


@dp.message(Command("ban", "unban", "report"))
async def owner_tools(message: types.Message, command: CommandObject):
    if not is_owner(message.from_user.id):
        return
    value = command.args or ""
    if command.command == "report":
        if value == "off" or (value.isdigit() and int(value) < 24):
            set_setting("report", "" if value == "off" else value)
            await message.answer("Сохранено.")
        else:
            await message.answer("/report 21 (час отправки) или /report off")
    elif not value.isdigit():
        await message.answer(f"/{command.command} 123456789")
    elif command.command == "ban":
        await message.answer("Заблокирован." if ban_user(int(value)) else "Админа заблокировать нельзя.")
    else:
        query("DELETE FROM banned WHERE user_id = ?", (int(value),))
        await message.answer("Разблокирован.")


async def block_banned(handler, event, data):
    if query("SELECT 1 FROM banned WHERE user_id = ?", (event.from_user.id,))[0]:
        return
    return await handler(event, data)


dp.message.outer_middleware(block_banned)
dp.callback_query.outer_middleware(block_banned)


async def show_mine(user_id: int):
    rows = query("SELECT * FROM requests WHERE status = 'work' AND handler_id = ? ORDER BY id", (user_id,))[0]
    if not rows:
        await bot.send_message(user_id, "У вас нет заявок в работе.")
    for r in rows:
        await send_card(user_id, r)


@dp.message(Command("mywork"))
async def mywork(message: types.Message):
    if message.from_user.id in admins():
        await show_mine(message.from_user.id)


@dp.callback_query(F.data == "mywork")
async def mywork_button(callback: types.CallbackQuery):
    await callback.answer()
    if callback.from_user.id in admins():
        await show_mine(callback.from_user.id)


@dp.callback_query(F.data.regexp(r"^(t|free|undo):"))
async def card_actions(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    kind, request_id, *rest = callback.data.split(":")
    r = get_request(int(request_id))
    if user_id not in admins() or not r:
        await callback.answer("Нет доступа")
        return
    allowed = is_owner(user_id) or r["handler_id"] == user_id
    note = "Это заявка другого админа"
    if allowed and kind == "t" and r["status"] == "work":
        ok = await safe_send(bot.send_message, r["user_id"], f"Заявка №{r['id']}: {TEMPLATES[int(rest[0])][1]}")
        note = "Отправлено" if ok else "Не доставлено"
    elif allowed and kind == "free" and r["status"] == "work":
        query("UPDATE requests SET status = 'new', handler_id = NULL, handled_by = '', reminded = 0 WHERE id = ?",
              (r["id"],))
        note = "Возвращена в очередь"
    elif allowed and kind == "undo":
        status = "work" if r["handler_id"] else "new"
        changed = query("UPDATE requests SET status = ?, closed = NULL, reason = NULL, rating = NULL WHERE id = ? "
                        "AND status IN ('done', 'no') AND closed >= datetime('now', '-60 seconds')",
                        (status, r["id"]))[2]
        note = "Действие отменено" if changed else "Прошло больше минуты"
        if changed:
            await safe_send(bot.send_message, r["user_id"],
                            f"Статус заявки №{r['id']} исправлен: {STATUSES[status]}")
    await callback.answer(note)
    await sync(r["id"], callback.message)


@dp.message(Command("off", "on"))
async def shift(message: types.Message, command: CommandObject):
    if message.from_user.id not in admins():
        return
    if command.command == "off":
        query("INSERT OR IGNORE INTO offduty VALUES (?)", (message.from_user.id,))
        await message.answer("Вы не на смене. Вернуться: /on")
    else:
        query("DELETE FROM offduty WHERE user_id = ?", (message.from_user.id,))
        await message.answer("Вы на смене.")


@dp.message(Command("note"))
async def add_note(message: types.Message, command: CommandObject):
    if message.from_user.id not in admins():
        return
    number, _, text = (command.args or "").partition(" ")
    if not number.isdigit() or not text or not get_request(int(number)):
        await message.answer("Напишите так: /note 12 текст заметки")
        return
    query("UPDATE requests SET note = ? WHERE id = ?", (text[:300], int(number)))
    await sync(int(number))
    await message.answer("Заметка сохранена.")


def admin_name(user_id: int) -> str:
    rows = query("SELECT name FROM names WHERE user_id = ? UNION ALL "
                 "SELECT first_name FROM users WHERE user_id = ?", (user_id, user_id))[0]
    return rows[0][0] if rows else str(user_id)


@dp.message(Command("joinadmin"))
async def join(message: types.Message):
    user = message.from_user
    if user.id in admins() or not admin_list():
        await message.answer("Вы уже админ или админы не настроены.")
        return
    query("INSERT OR REPLACE INTO names VALUES (?, ?)", (user.id, user.full_name))
    buttons = [InlineKeyboardButton(text="Принять", callback_data=f"join:{user.id}:1"),
               InlineKeyboardButton(text="Отклонить", callback_data=f"join:{user.id}:0")]
    await safe_send(bot.send_message, admin_list()[0],
                    f"Хочет в админы: {user.full_name} (@{user.username or 'без username'}, ID {user.id})",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[buttons]))
    await message.answer("Запрос отправлен.")


@dp.callback_query(F.data.startswith("join:"))
async def join_answer(callback: types.CallbackQuery):
    if not is_owner(callback.from_user.id):
        await callback.answer("Только главный админ")
        return
    _, user_id, yes = callback.data.split(":")
    user_id = int(user_id)
    if yes == "1" and user_id not in admins():
        ADMINS_FILE.write_text("\n".join(map(str, admin_list() + [user_id])), encoding="utf-8")
        await safe_send(bot.send_message, user_id, "Вы теперь админ. Команды: /help",
                        reply_markup=app_keyboard(user_id))
    await callback.message.edit_text(f"{admin_name(user_id)}: {'принят' if yes == '1' else 'отклонён'}")
    await callback.answer()


@dp.message(Command("team"))
async def team(message: types.Message):
    if not is_owner(message.from_user.id):
        return
    off = {row[0] for row in query("SELECT user_id FROM offduty")[0]}
    lines = []
    for user_id in admin_list():
        done, rejected, minutes = query(
            "SELECT COALESCE(SUM(status = 'done'), 0), COALESCE(SUM(status = 'no'), 0), "
            "AVG((julianday(closed) - julianday(created)) * 1440) FROM requests "
            "WHERE handler_id = ? AND closed >= datetime('now', '-7 days')", (user_id,))[0][0]
        lines.append(f"{admin_name(user_id)} ({user_id}){' 💤' if user_id in off else ''}: "
                     f"завершено {done}, отклонено {rejected}, в среднем {minutes or 0:.0f} мин")
    await message.answer("За 7 дней:\n" + "\n".join(lines) + "\nУбрать админа: /deladmin ID")


@dp.message(Command("help"))
async def help_admin(message: types.Message):
    if message.from_user.id not in admins():
        await message.answer("1. Нажмите /start\n2. Откройте приложение кнопкой внизу\n"
                             "3. Укажите сумму и данные\nСтатус виден во вкладке «Мои заявки».\n/privacy о данных")
        return
    text = ("/admin панель\n/queue очередь\n/mywork мои в работе\n/off и /on смена\n/note 12 текст\n/find текст")
    if is_owner(message.from_user.id):
        text += ("\n/team команда и итоги\n/rate /limits /pause /resume\n/stats /export /backup\n"
                 "/send /report /mode /ban /unban\nНовый админ пишет боту /joinadmin")
    await message.answer(text)


async def log_admin(handler, event, data):
    """Записывает действия админов: команды, кнопки и действия из приложения."""
    if event.from_user.id in admins():
        if isinstance(event, types.CallbackQuery):
            action = event.data
        elif event.web_app_data:
            action = event.web_app_data.data if '"admin"' in event.web_app_data.data else ""
        else:
            action = event.text if (event.text or "").startswith("/") else ""
        if action:
            query("INSERT INTO log (user_id, action) VALUES (?, ?)", (event.from_user.id, action[:100]))
    return await handler(event, data)


dp.message.outer_middleware(log_admin)
dp.callback_query.outer_middleware(log_admin)


@dp.message(Command("log"))
async def show_log(message: types.Message):
    if not is_owner(message.from_user.id):
        return
    rows = query("SELECT * FROM log ORDER BY rowid DESC LIMIT 20")[0]
    text = "\n".join(f"{r['time'][5:16]} {admin_name(r['user_id'])}: {r['action']}" for r in rows)
    await message.answer(("Время UTC\n" + text)[:4000])


@dp.message(Command("privacy"))
async def privacy(message: types.Message):
    await message.answer(" Бот сохраняет ваш Telegram ID, имя, username, время последнего обращения, а из заявок ФИО, телефон, банк, "
                         "сумму, комментарий, фото и отзыв. Их видят админы. Удалить: /deleteme")


@dp.message(Command("deleteme"))
async def delete_me(message: types.Message):
    button = InlineKeyboardButton(text="Да, удалить мои данные", callback_data="deleteme")
    await message.answer("Удалить ваши данные? Активная заявка будет отменена.",
                         reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button]]))


@dp.callback_query(F.data == "deleteme")
async def delete_confirmed(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    ids = [r["id"] for r in query("SELECT id FROM requests WHERE user_id = ?", (user_id,))[0]]
    query("UPDATE requests SET status = 'cancel' WHERE user_id = ? AND status IN ('new', 'work')", (user_id,))
    query("UPDATE requests SET name = 'удалено', contact = 'удалено', comment = '', photo = NULL, "
          "review = NULL, note = NULL, bank = '' WHERE user_id = ?", (user_id,))
    for table in ("users", "service_reviews", "alerts", "profiles", "visits"):
        query(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
    reviewing.pop(user_id, None)
    for request_id in ids:
        await sync(request_id)
    await callback.answer()
    await callback.message.edit_text("Данные удалены из базы. Сообщения в чатах админов и старые копии "
                                     "базы нужно удалять отдельно.")


@dp.errors()
async def on_error(event: types.ErrorEvent):
    print(f"Ошибка: {event.exception!r}")
    if "query is too old" in str(event.exception):
        return  # кнопку нажали, пока бот был выключен: это не поломка
    if admin_list():
        await safe_send(bot.send_message, admin_list()[0], f"⚠️ Ошибка в боте: {event.exception!r}"[:1000])


async def moderate(key: str, text: str):
    if not admin_list():
        return
    buttons = [InlineKeyboardButton(text="Опубликовать", callback_data=f"pub:{key}:1"),
               InlineKeyboardButton(text="Не публиковать", callback_data=f"pub:{key}:0")]
    await safe_send(bot.send_message, admin_list()[0], text,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[buttons]))


@dp.callback_query(F.data.startswith("pub:"))
async def publish(callback: types.CallbackQuery):
    if not is_owner(callback.from_user.id):
        await callback.answer("Только главный админ")
        return
    _, kind, key, yes = callback.data.split(":")
    if kind == "req":
        query("UPDATE requests SET approved = ? WHERE id = ?", (int(yes), int(key)))
    else:
        query("UPDATE service_reviews SET approved = ? WHERE user_id = ?", (int(yes), int(key)))
    await callback.answer("Опубликован" if yes == "1" else "Скрыт")


async def client_action(message: types.Message, d: dict):
    user_id = message.from_user.id
    reply = "Не получилось: проверьте значения."
    try:
        if d["type"] == "alert":
            target, rate = float(d["rate"]), float(setting("sell", "93"))
            if 0 < target < 1_000_000 and target != rate:
                query("INSERT OR REPLACE INTO alerts VALUES (?, ?, ?)", (user_id, target, rate))
                reply = f"Напишу, когда курс дойдёт до {target:g}."
        else:
            stars, text = int(d["stars"]), str(d["text"]).strip()[:300]
            done = query("SELECT 1 FROM requests WHERE user_id = ? AND status = 'done'", (user_id,))[0]
            if not done:
                reply = "Отзыв можно оставить после завершённой заявки."
            elif 1 <= stars <= 5 and text:
                query("INSERT OR REPLACE INTO service_reviews VALUES (?, ?, ?, 0)", (user_id, stars, text))
                await moderate(f"svc:{user_id}", f"Отзыв об обменнике, {stars}⭐:\n{text}")
                reply = "Спасибо! Отзыв появится после проверки."
    except (ValueError, KeyError, TypeError):
        pass
    await message.answer(reply, reply_markup=app_keyboard(user_id))


async def check_alerts():
    rate = float(setting("sell", "93"))
    for a in query("SELECT * FROM alerts")[0]:
        reached = rate <= a["target"] if a["start"] > a["target"] else rate >= a["target"]
        if reached:
            query("DELETE FROM alerts WHERE user_id = ?", (a["user_id"],))
            await safe_send(bot.send_message, a["user_id"], f"🔔 курс теперь {rate:g} RUB за USDT.",
                            reply_markup=app_keyboard(a["user_id"]))


def daily_backup(keep: int = 7):
    """Одна копия базы в день в папке backups, хранятся последние семь."""
    folder = BASE_DIR / "backups"
    folder.mkdir(exist_ok=True)
    path = folder / f"backup_{datetime.now():%Y-%m-%d}.db"
    if not path.exists():
        source, target = sqlite3.connect(DB_PATH), sqlite3.connect(path)
        source.backup(target)
        source.close()
        target.close()
    for old in sorted(folder.glob("backup_*.db"))[:-keep]:
        old.unlink()


def delete_old_data(days: int = 30):
    """Стирает личные данные из заявок, закрытых больше 30 дней назад."""
    query("UPDATE requests SET name = 'удалено', contact = 'удалено', bank = '', comment = '', "
          "photo = NULL, note = NULL WHERE status IN ('done', 'no', 'cancel') AND name != 'удалено' "
          "AND COALESCE(closed, created) < datetime('now', ?)", (f"-{days} days",))


recent = {}  # пользователь -> время его последних действий


async def anti_flood(handler, event, data):
    """Не больше 8 действий за 5 секунд. На админов не действует."""
    user_id = event.from_user.id
    if user_id not in admins():
        now = time.monotonic()
        times = [t for t in recent.get(user_id, []) if now - t < 5]
        recent[user_id] = (times + [now])[-9:]
        if len(times) >= 8:
            if len(times) == 8 and isinstance(event, types.Message):
                await event.answer("Слишком часто. Подождите несколько секунд.")
            return
    return await handler(event, data)


dp.message.outer_middleware(anti_flood)
dp.callback_query.outer_middleware(anti_flood)


@dp.message(Command("queue"))
async def queue(message: types.Message):
    if message.from_user.id not in admins():
        return
    rows = query("SELECT *, CAST((julianday('now') - julianday(created)) * 1440 AS INTEGER) AS waiting "
                 "FROM requests WHERE status = 'new' ORDER BY id LIMIT 10")[0]
    if not rows:
        await message.answer("Очередь пуста 🎉")
    for r in rows:
        await send_card(message.from_user.id, r, f"⏱ Ждёт {r['waiting']} мин\n")


@dp.message(Command("hello"))
async def set_hello(message: types.Message, command: CommandObject):
    if not is_owner(message.from_user.id):
        return
    if not command.args:
        await message.answer("Напишите: /hello Привет, {name}! Ваш текст\n{name} заменится на имя клиента.")
        return
    set_setting("hello", command.args[:700])
    await message.answer("Приветствие сохранено. Проверьте: /start")


async def set_menu():
    """Кнопка «Меню» рядом с полем ввода."""
    client = [BotCommand(command=c, description=d) for c, d in
              (("start", "Открыть обменник"), ("help", "Как пользоваться"), ("privacy", "Мои данные"))]
    staff = [BotCommand(command=c, description=d) for c, d in
             (("admin", "Панель"), ("queue", "Очередь"), ("mywork", "Мои в работе"), ("off", "Уйти со смены"),
              ("on", "Вернуться на смену"), ("help", "Все команды"), ("start", "Обновить приложение"))]
    try:
        await bot.set_my_commands(client)
        for admin_id in admins():
            await bot.set_my_commands(staff, scope=BotCommandScopeChat(chat_id=admin_id))
    except TelegramAPIError as error:
        print(f"Меню не установлено: {error}")


async def track_visit(handler, event, data):
    """Запоминает, кто и когда обращался к боту, для отчёта владельца."""
    user = event.from_user
    query("INSERT OR REPLACE INTO visits VALUES (?, ?, ?, datetime('now'))",
          (user.id, user.full_name[:60], user.username))
    return await handler(event, data)


dp.message.outer_middleware(track_visit)
dp.callback_query.outer_middleware(track_visit)


async def send_daily_backup():
    """Раз в сутки присылает копию базы главному админу."""
    today = str(datetime.now().date())
    if not admin_list() or setting("last_backup_sent", "") == today:
        return
    try:
        await send_backup(admin_list()[0])
        set_setting("last_backup_sent", today)
    except TelegramAPIError as error:
        print(f"Копия не отправлена: {error}")


@dp.message()
async def other(message: types.Message):
    save_user(message.from_user)
    await message.answer("Нажмите кнопку внизу 👇", reply_markup=app_keyboard(message.from_user.id))


async def main():
    init_db()
    print("Бот запущен")
    await set_menu()
    task = asyncio.create_task(reminders())
    if admin_list():
        await safe_send(bot.send_message, admin_list()[0], "Бот запущен ✅")
    try:
        await dp.start_polling(bot)
    finally:
        task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
