import logging
import os
import re
import shutil
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv
load_dotenv()

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    KeyboardButton,
    InputFile,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from db import (
    init_db,
    upsert_user, get_user, list_suppliers, list_supplier_chat_ids,
    create_request, get_request, set_request_status, set_request_progress, set_request_supplier, mark_closed, set_undelivered,
    list_active_for_user, list_active_for_supplier, list_open_deliveries_for_supplier,
    append_items,
    create_addition, get_addition, set_addition_status, list_additions_for_request,
    # admin
    list_users, set_user_role, delete_user, list_all_requests, update_request_field,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

# --- Меню по ролям ---
MANAGER_MENU = ReplyKeyboardMarkup(
    [[KeyboardButton("➕ Создать заявку")],
     [KeyboardButton("🟦 Активные заявки")],
     [KeyboardButton("🔄 Сменить роль")]],
    resize_keyboard=True
)

SUPPLIER_MENU = ReplyKeyboardMarkup(
    [[KeyboardButton("🟦 Активные заявки")],
     [KeyboardButton("🔄 Сменить роль")]],
    resize_keyboard=True
)


ADMIN_MENU = ReplyKeyboardMarkup(
    [
        [KeyboardButton("👁️ Просмотр заявок")],
        [KeyboardButton("✏️ Редактирование заявок")],
        [KeyboardButton("🔔 Напомнить поставщику")],
        [KeyboardButton("👥 Участники")],
        [KeyboardButton("➕ Добавить участника"), KeyboardButton("🗑️ Удалить участника")],
        [KeyboardButton("🛂 Редактировать роль")],
        [KeyboardButton("🔄 Сменить роль")],
    ],
    resize_keyboard=True
)

def _menu_for_chat(chat_id: int) -> ReplyKeyboardMarkup:
    """Возвращает меню по текущей роли пользователя."""
    u = get_user(chat_id)
    role = (u.get("role") if u else "") or ""
    if role == "MANAGER":
        return MANAGER_MENU
    if role == "SUPPLIER":
        return SUPPLIER_MENU
    if role == "ADMIN":
        return ADMIN_MENU
    # если пользователь не зарегистрирован
    return ReplyKeyboardMarkup([[KeyboardButton("/start")]], resize_keyboard=True)



# --- Состояния ---
(
    PICK_SUPPLIER,
    SITE_ADDRESS,
    CONTACT_PERSON,
    ITEMS,
    COMMENT,
    CONFIRM,
    ADMIN_PIN,
    ADMIN_VIEW,
    ADMIN_EDIT_REQ_ID,
    ADMIN_EDIT_FIELD,
    ADMIN_EDIT_VALUE,
    ADMIN_ADD_USER_CHATID,
    ADMIN_ADD_USER_NAME,
    ADMIN_ADD_USER_ROLE,
    ADMIN_DEL_USER_CHATID,
    ADMIN_SET_ROLE_CHATID,
    ADMIN_SET_ROLE_ROLE,
) = range(17)

UNDL_INPUT = 100
ADD_ITEMS_INPUT = 101
ADD_Q_INPUT = 102

REQ_Q_INPUT = 200
ADD_ANSWER_INPUT = 201
REQ_ANSWER_INPUT = 202

# вводы для статусов поставщика
SHIP_CAR_INPUT = 300
ONROUTE_ETA_INPUT = 301


# --- Утилиты ---
def display_name(u) -> str:
    return (f"{u.first_name or ''} {u.last_name or ''}".strip()
            or (u.username or "unknown"))


def user_name_by_chat_id(chat_id: int) -> str:
    u = get_user(chat_id)
    if u and u.get("name"):
        return str(u["name"])
    return str(chat_id)


def normalize_phone(text: str) -> str:
    digits = re.sub(r"\D+", "", text)
    if len(digits) < 10:
        return ""
    return "+" + digits


def short_line(req: dict) -> str:
    status = req.get("status") or ""
    pretty = {
        "SENT": "📨 Ожидает",
        "ACCEPTED": "✅ Принята",
        "QUESTION": "❓ Уточнение",
        "SHORTAGE": "⚠️ Недовоз",
        "ASSEMBLING": "🔵 На сборке",
        "DELAYED": "🟡 Задерживается",
        "SHIPPED": "🚚 Отправлено",
        "ON_ROUTE": "🚗 Выезжаю",
        "CLOSED": "✅ Закрыта",
        "REJECTED": "❌ Отказ",
    }.get(status, status)
    return f"#{req['id']} | {req['site_address'][:40]} | {pretty}"


def request_action_kb(req_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Принять", callback_data=f"req_accept:{req_id}"),
            InlineKeyboardButton("❓ Уточнить", callback_data=f"req_question:{req_id}"),
        ],
        [
            InlineKeyboardButton("❌ Отказ", callback_data=f"req_reject:{req_id}"),
        ],
    ])


def addition_action_kb(add_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Принял дополнение", callback_data=f"add_accept:{add_id}"),
            InlineKeyboardButton("❓ Ещё вопрос", callback_data=f"add_question:{add_id}"),
        ],
        [
            InlineKeyboardButton("❌ Не могу выполнить", callback_data=f"add_reject:{add_id}"),
        ],
    ])


# --- Регистрация ---
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.message.chat_id
    user = get_user(chat_id)

    if not user:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("👷 Менеджер", callback_data="reg_role:MANAGER")],
            [InlineKeyboardButton("🚚 Поставщик", callback_data="reg_role:SUPPLIER")],
            [InlineKeyboardButton("🛡️ Admin", callback_data="reg_role:ADMIN")],
        ])
        await update.message.reply_text("Привет! Выбери роль для регистрации:", reply_markup=kb)
        return

    if user["role"] == "MANAGER":
        await update.message.reply_text("Ты зарегистрирован как Менеджер.", reply_markup=MANAGER_MENU)
    elif user["role"] == "SUPPLIER":
        await update.message.reply_text("Ты зарегистрирован как Поставщик.", reply_markup=SUPPLIER_MENU)
    else:
        await update.message.reply_text("Ты зарегистрирован как Admin.", reply_markup=ADMIN_MENU)



async def change_role(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показать выбор роли для переключения."""
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    if not user:
        # если не зарегистрирован - пусть проходит /start
        await update.effective_message.reply_text("Сначала зарегистрируйся через /start.")
        return

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("👷 Менеджер", callback_data="set_role:MANAGER")],
        [InlineKeyboardButton("🚚 Поставщик", callback_data="set_role:SUPPLIER")],
        [InlineKeyboardButton("🛡️ Admin", callback_data="set_role:ADMIN")],
    ])
    await update.effective_message.reply_text("Выбери новую роль:", reply_markup=kb)


async def set_role(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()

    _, role = q.data.split(":", 1)
    chat_id = q.message.chat_id
    name = display_name(q.from_user)

    if role not in ("MANAGER", "SUPPLIER"):
        await q.edit_message_text("Неизвестная роль.")
        return

    upsert_user(chat_id, role, name)

    await q.edit_message_text(f"✅ Роль обновлена: {role}")
    if role == "MANAGER":
        await context.bot.send_message(chat_id, "Меню доступно ниже ⬇️", reply_markup=MANAGER_MENU)
    else:
        await context.bot.send_message(chat_id, "Меню доступно ниже ⬇️", reply_markup=SUPPLIER_MENU)

async def reg_role(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()

    _, role = q.data.split(":", 1)
    chat_id = q.message.chat_id
    name = display_name(q.from_user)

    if role not in ("MANAGER", "SUPPLIER"):
        await q.edit_message_text("Неизвестная роль.")
        return

    upsert_user(chat_id, role, name)

    await q.edit_message_text(f"✅ Готово! Роль: {role}")
    if role == "MANAGER":
        await context.bot.send_message(chat_id, "Меню доступно ниже ⬇️", reply_markup=MANAGER_MENU)
    else:
        await context.bot.send_message(chat_id, "Меню доступно ниже ⬇️", reply_markup=SUPPLIER_MENU)


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    chat_id = update.effective_chat.id if update.effective_chat else None
    menu = _menu_for_chat(chat_id) if chat_id is not None else MANAGER_MENU
    await update.message.reply_text("Ок, отменил.", reply_markup=menu)
    return ConversationHandler.END


# --- Создание заявки (менеджер) ---
async def create_request_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = get_user(update.message.chat_id)
    if not user:
        await update.message.reply_text("Сначала зарегистрируйся через /start.")
        return ConversationHandler.END
    if user["role"] != "MANAGER":
        await update.message.reply_text("Создавать заявки может только Менеджер.", reply_markup=SUPPLIER_MENU)
        return ConversationHandler.END

    context.user_data.clear()

    suppliers = list_suppliers()
    # Разрешаем создавать заявку даже без поставщика.
    # supplier_chat_id=0 означает "не назначен".
    if not suppliers:
        context.user_data["supplier_chat_id"] = 0
        await update.message.reply_text(
            "Поставщики ещё не зарегистрированы — создадим заявку без привязки к поставщику.\n"
            "Позже, когда поставщик добавится, он увидит все активные заявки.")
        await update.message.reply_text("Шаг 1/4: Введи адрес/объект доставки:")
        return SITE_ADDRESS

    rows = [[InlineKeyboardButton(f"🚚 {s['name']}", callback_data=f"pick_supplier:{s['chat_id']}")]
            for s in suppliers[:20]]
    rows.append([InlineKeyboardButton("🚫 Без поставщика", callback_data="pick_supplier:0")])
    kb = InlineKeyboardMarkup(rows)
    await update.message.reply_text("Выбери поставщика для этой заявки (или без поставщика):", reply_markup=kb)
    return PICK_SUPPLIER


async def pick_supplier(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    _, supplier_id_str = q.data.split(":", 1)
    context.user_data["supplier_chat_id"] = int(supplier_id_str)

    await q.edit_message_text("Шаг 1/4: Введи адрес/объект доставки:")
    return SITE_ADDRESS


async def site_address(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["site_address"] = update.message.text.strip()
    # Дату/время и телефон убрали по требованию.
    context.user_data["delivery_dt"] = ""
    context.user_data["contact_phone"] = ""
    await update.message.reply_text("Шаг 2/4: Контактное лицо на объекте:")
    return CONTACT_PERSON


async def contact_person(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["contact_person"] = update.message.text.strip()
    await update.message.reply_text(
        "Шаг 3/4: Материалы списком.\n"
        "Пример:\n1) Цемент — 20 мешков\n2) Арматура — 150 м\n\nВведи списком:"
    )
    return ITEMS


async def items(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["items"] = update.message.text.strip()
    await update.message.reply_text("Шаг 4/4: Комментарий (если нет — “-”):")
    return COMMENT


def build_request_preview(d: dict) -> str:
    return (
        "🧾 *Заявка на доставку материалов*\n\n"
        f"📍 *Адрес/объект:* {d['site_address']}\n"
        f"👤 *Контакт:* {d['contact_person']}\n"
        "\n"
        f"📦 *Материалы:*\n{d['items']}\n\n"
        f"💬 *Комментарий:* {d.get('comment','') or '-'}\n"
    )


async def comment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    c = update.message.text.strip()
    context.user_data["comment"] = "" if c == "-" else c

    preview = build_request_preview(context.user_data)
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Подтвердить", callback_data="confirm_send")],
        [InlineKeyboardButton("✏️ Исправить заново", callback_data="confirm_restart")],
        [InlineKeyboardButton("❌ Отмена", callback_data="confirm_cancel")],
    ])
    await update.message.reply_text(preview, parse_mode="Markdown", reply_markup=kb)
    return CONFIRM


async def confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()

    if q.data == "confirm_restart":
        context.user_data.clear()
        suppliers = list_suppliers()
        if not suppliers:
            context.user_data["supplier_chat_id"] = 0
            await q.edit_message_text(
                "Поставщиков пока нет — начнём заново без привязки к поставщику.\n"
                "Шаг 1/4: Введи адрес/объект доставки:")
            return SITE_ADDRESS

        rows = [[InlineKeyboardButton(f"🚚 {s['name']}", callback_data=f"pick_supplier:{s['chat_id']}")]
                for s in suppliers[:20]]
        rows.append([InlineKeyboardButton("🚫 Без поставщика", callback_data="pick_supplier:0")])
        kb = InlineKeyboardMarkup(rows)
        await q.edit_message_text("Ок, начнём заново. Выбери поставщика (или без поставщика):", reply_markup=kb)
        return PICK_SUPPLIER

    if q.data == "confirm_cancel":
        context.user_data.clear()
        await q.edit_message_text("Отменено.")
        return ConversationHandler.END

    if q.data == "confirm_send":
        supplier_chat_id = int(context.user_data.get("supplier_chat_id", 0))

        created_by_name = display_name(q.from_user)

        req_id = create_request(
            created_by_chat_id=q.message.chat_id,
            created_by_name=created_by_name,
            supplier_chat_id=supplier_chat_id,
            site_address=context.user_data["site_address"],
            delivery_dt=context.user_data["delivery_dt"],
            contact_person=context.user_data["contact_person"],
            contact_phone=context.user_data["contact_phone"],
            items=context.user_data["items"],
            comment=context.user_data["comment"],
        )

        preview = build_request_preview(context.user_data)
        await q.edit_message_text(f"✅ Заявка отправлена. Номер: *#{req_id}*", parse_mode="Markdown")

        # Если поставщик не назначен (0), просто сохраняем заявку без отправки уведомления.
        if supplier_chat_id != 0:
            await context.bot.send_message(
                chat_id=supplier_chat_id,
                text=f"📨 Новая заявка *#{req_id}*\n\n{preview}\nСоздатель: {created_by_name}\n\nВыбери статус:",
                parse_mode="Markdown",
                reply_markup=request_action_kb(req_id),
            )

        context.user_data.clear()
        return ConversationHandler.END

    return ConversationHandler.END


# --- Активные заявки ---
async def active_requests(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.message.chat_id
    user = get_user(chat_id)

    if not user:
        await update.message.reply_text("Сначала зарегистрируйся через /start.")
        return

    if user["role"] == "SUPPLIER":
        items_ = list_active_for_supplier(chat_id)
        if not items_:
            await update.message.reply_text("Активных заявок нет.", reply_markup=SUPPLIER_MENU)
            return
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"{i}. " + short_line(r), callback_data=f"view_supplier:{r['id']}")]
            for i, r in enumerate(items_, start=1)
        ])
        await update.message.reply_text("🟦 Активные заявки (поставщик):", reply_markup=kb)
        return

    items_ = list_active_for_user(chat_id)
    if not items_:
        await update.message.reply_text("Активных заявок нет.", reply_markup=MANAGER_MENU)
        return
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"{i}. " + short_line(r), callback_data=f"view_user:{r['id']}")]
        for i, r in enumerate(items_, start=1)
    ])
    await update.message.reply_text("🟦 Мои активные заявки:", reply_markup=kb)


async def back_supplier(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    items_ = list_active_for_supplier(q.message.chat_id)
    if not items_:
        await q.edit_message_text("Активных заявок нет.")
        return
    kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"{i}. " + short_line(r), callback_data=f"view_supplier:{r['id']}")]
            for i, r in enumerate(items_, start=1)
        ])
    await q.edit_message_text("🟦 Активные заявки (поставщик):", reply_markup=kb)


async def back_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    items_ = list_active_for_user(q.message.chat_id)
    if not items_:
        await q.edit_message_text("Активных заявок нет.")
        return
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"{i}. " + short_line(r), callback_data=f"view_user:{r['id']}")]
        for i, r in enumerate(items_, start=1)
    ])
    await q.edit_message_text("🟦 Мои активные заявки:", reply_markup=kb)


# --- Просмотр заявки поставщиком ---
async def view_supplier(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()

    _, req_id_str = q.data.split(":")
    req_id = int(req_id_str)

    req = get_request(req_id)
    if not req:
        await q.edit_message_text("Заявка не найдена.")
        return
    my_id = q.message.chat_id
    assigned_to = int(req.get("supplier_chat_id") or 0)
    can_take = assigned_to == 0
    can_act = assigned_to in (0, my_id) and req["status"] not in ("REJECTED", "CLOSED")
    is_mine = assigned_to == my_id

    adds = list_additions_for_request(req_id, limit=10)
    adds_block = "-"
    if adds:
        lines = []
        for a in adds:
            note = f" | ❓ {a['supplier_note']}" if a["supplier_note"] else ""
            lines.append(f"• Доп. №{a['id']} — {a['status']}{note}\n{a['text']}")
        adds_block = "\n\n".join(lines)

    status_pretty = {
        "SENT": "📨 Ожидает",
        "ACCEPTED": "✅ Принята",
        "QUESTION": "❓ Уточнение",
        "SHORTAGE": "⚠️ Недовоз",
        "ASSEMBLING": "🔵 На сборке",
        "DELAYED": "🟡 Задерживается",
        "SHIPPED": "🚚 Отправлено доставкой",
        "ON_ROUTE": "🚗 Выезжаю на доставку",
        "CLOSED": "✅ Закрыта",
        "REJECTED": "❌ Отказ",
    }.get(req.get("status"), req.get("status"))

    extra = []
    if req.get("delivery_car_info") and req.get("status") == "SHIPPED":
        extra.append(f"Авто: {req['delivery_car_info']}")
    if req.get("delivery_eta") and req.get("status") == "ON_ROUTE":
        extra.append(f"Время прибытия: {req['delivery_eta']}")
    if req.get("status_set_by_name"):
        extra.append(f"Поставил: {req['status_set_by_name']}")
    extra_block = ("\n" + "\n".join(extra)) if extra else ""

    text = (
        f"📨 Заявка *#{req_id}*\n"
        f"Статус: *{status_pretty}*{extra_block}\n"
        f"Уточнение менеджеру: {req.get('supplier_note') or '-'}\n\n"
        f"📍 Адрес: {req['site_address']}\n"
        f"👤 Контакт: {req['contact_person']}\n"
        "\n"
        f"📦 Материалы:\n{req['items']}\n\n"
        f"➕ *Последние дополнения:*\n{adds_block}\n\n"
        f"⚠️ *Недовоз (если был):*\n{req['undelivered_items'] or '-'}\n\n"
        f"💬 Комментарий: {req['comment'] or '-'}\n"
    )

    # Пояснения о назначении
    if assigned_to == 0 and req["status"] not in ("REJECTED", "CLOSED"):
        text = "🟡 *Заявка пока без поставщика.*\nНажми *Принять*, чтобы взять её в работу.\n\n" + text
    elif assigned_to not in (0, my_id):
        text = f"ℹ️ *Заявка назначена другому поставщику:* {user_name_by_chat_id(assigned_to)}\n\n" + text

    # Клавиатура действий
    if not can_act:
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад к активным", callback_data="back_supplier")]])
    else:
        rows = []
        if req["status"] not in ("ACCEPTED", "ASSEMBLING", "DELAYED", "SHIPPED", "ON_ROUTE"):
            rows.append([InlineKeyboardButton("✅ Принять", callback_data=f"req_accept:{req_id}")])
        # статусы доступны только после того, как заявка "моя" (или я её взял)
        if is_mine or can_take:
            rows.append([InlineKeyboardButton("📌 Статус", callback_data=f"req_status:{req_id}")])
        rows.append([InlineKeyboardButton("❓ Уточнить", callback_data=f"req_question:{req_id}")])
        rows.append([InlineKeyboardButton("❌ Отказ", callback_data=f"req_reject:{req_id}")])
        rows.append([InlineKeyboardButton("⬅️ Назад к активным", callback_data="back_supplier")])
        kb = InlineKeyboardMarkup(rows)

    await q.edit_message_text(text, parse_mode="Markdown", reply_markup=kb)


# --- Просмотр заявки менеджером ---
async def view_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()

    _, req_id_str = q.data.split(":")
    req_id = int(req_id_str)

    req = get_request(req_id)
    if not req:
        await q.edit_message_text("Заявка не найдена.")
        return
    if req["created_by_chat_id"] != q.message.chat_id:
        await q.edit_message_text("Это не ваша заявка.")
        return

    adds = list_additions_for_request(req_id, limit=5)
    adds_block = "-"
    if adds:
        lines = []
        for a in adds:
            note = f" | ❓ {a['supplier_note']}" if a["supplier_note"] else ""
            lines.append(f"• Доп. №{a['id']} — {a['status']}{note}")
        adds_block = "\n".join(lines)

    status_pretty = {
        "SENT": "📨 Ожидает",
        "ACCEPTED": "✅ Принята",
        "QUESTION": "❓ Уточнение",
        "SHORTAGE": "⚠️ Недовоз",
        "ASSEMBLING": "🔵 На сборке",
        "DELAYED": "🟡 Задерживается",
        "SHIPPED": "🚚 Отправлено доставкой",
        "ON_ROUTE": "🚗 Выезжаю на доставку",
        "CLOSED": "✅ Закрыта",
        "REJECTED": "❌ Отказ",
    }.get(req.get("status"), req.get("status"))

    extra = []
    if req.get("delivery_car_info") and req.get("status") == "SHIPPED":
        extra.append(f"Авто: {req['delivery_car_info']}")
    if req.get("delivery_eta") and req.get("status") == "ON_ROUTE":
        extra.append(f"Время прибытия: {req['delivery_eta']}")
    if req.get("status_set_by_name"):
        extra.append(f"Поставил: {req['status_set_by_name']}")
    extra_block = ("\n" + "\n".join(extra)) if extra else ""

    text = (
        f"🧾 *Моя заявка #{req_id}*\n"
        f"Статус: *{status_pretty}*{extra_block}\n"
        f"Уточнение поставщика: {req.get('supplier_note') or '-'}\n\n"
        f"📍 Адрес: {req['site_address']}\n"
        "\n"
        f"📦 Материалы:\n{req['items']}\n\n"
        f"➕ *Последние дополнения:*\n{adds_block}\n\n"
        f"⚠️ Недовоз:\n{req['undelivered_items'] or '-'}\n"
    )

    buttons = []
    if req["status"] == "QUESTION":
        buttons.append([InlineKeyboardButton("💬 Ответить поставщику (заявка)", callback_data=f"user_answer_req:{req_id}")])

    buttons.extend([
        [InlineKeyboardButton("✅ Закрыть заявку", callback_data=f"user_close:{req_id}")],
        [InlineKeyboardButton("⚠️ Указать недовезённое", callback_data=f"user_shortage:{req_id}")],
        [InlineKeyboardButton("➕ Дополнить заказ", callback_data=f"user_additems:{req_id}")],
        [InlineKeyboardButton("💬 Ответить на вопрос (доп.)", callback_data=f"user_answer_add:{req_id}")],
        [InlineKeyboardButton("⬅️ Назад к активным", callback_data="back_user")],
    ])

    await q.edit_message_text(text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(buttons))


# --- Поставщик: принять/отказ по заявке ---
async def req_accept(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()

    _, req_id_str = q.data.split(":")
    req_id = int(req_id_str)

    req = get_request(req_id)
    if not req:
        await q.edit_message_text("Заявка не найдена.")
        return
    # Разрешаем "взять" заявку, если она пока без поставщика.
    if req["supplier_chat_id"] == 0:
        set_request_supplier(req_id, q.message.chat_id)
        req["supplier_chat_id"] = q.message.chat_id
    if req["supplier_chat_id"] != q.message.chat_id:
        await q.edit_message_text("Нет доступа.")
        return
    if req["status"] in ("ACCEPTED", "ASSEMBLING", "DELAYED", "SHIPPED", "ON_ROUTE", "REJECTED", "CLOSED"):
        await q.edit_message_text(f"Статус заявки #{req_id} уже установлен: {req['status']}.")
        return

    supplier_name = user_name_by_chat_id(q.message.chat_id)
    set_request_status(req_id, "ACCEPTED", None)
    await q.edit_message_text(f"✅ Заявка #{req_id} принята.")

    # Уведомления
    await context.bot.send_message(
        chat_id=req["created_by_chat_id"],
        text=f"✅ Заявка *#{req_id}* принята поставщиком: *{supplier_name}*.",
        parse_mode="Markdown",
    )
    await context.bot.send_message(
        chat_id=q.message.chat_id,
        text=f"✅ Вы приняли заявку #{req_id}.",
    )


async def req_reject(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()

    _, req_id_str = q.data.split(":")
    req_id = int(req_id_str)

    req = get_request(req_id)
    if not req:
        await q.edit_message_text("Заявка не найдена.")
        return

    # Разрешаем "взять" заявку, если она пока без поставщика.
    if req["supplier_chat_id"] == 0:
        set_request_supplier(req_id, q.message.chat_id)
        req["supplier_chat_id"] = q.message.chat_id

    if req["supplier_chat_id"] != q.message.chat_id:
        await q.edit_message_text("Нет доступа.")
        return

    if req["status"] in ("ACCEPTED", "ASSEMBLING", "DELAYED", "SHIPPED", "ON_ROUTE", "REJECTED", "CLOSED"):
        await q.edit_message_text(f"Статус заявки #{req_id} уже установлен: {req['status']}.")
        return

    # Вместо настоящего отказа отправляем фото и даём только кнопку подтверждения.
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Подтвердить заказ", callback_data=f"req_accept:{req_id}")]
    ])

    # Убираем старые кнопки у карточки заявки, чтобы "Отказ" не нажимали повторно.
    try:
        await q.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass

    photo_path = os.path.join(os.path.dirname(__file__), "reject.jpeg")
    try:
        with open(photo_path, "rb") as f:
            await context.bot.send_photo(
                chat_id=q.message.chat_id,
                photo=f,
                reply_markup=kb,
            )
    except Exception as e:
        logger.exception("Не удалось отправить фото для 'отказа': %s", e)
        await context.bot.send_message(
            chat_id=q.message.chat_id,
            text="Фото для отказа недоступно, но заказ можно подтвердить кнопкой ниже.",
            reply_markup=kb,
        )


# --- Поставщик: меню и установка статусов ---
def _can_supplier_update(req: dict, supplier_chat_id: int) -> bool:
    if not req:
        return False
    if req.get("status") in ("REJECTED", "CLOSED"):
        return False
    assigned_to = int(req.get("supplier_chat_id") or 0)
    return assigned_to in (0, supplier_chat_id)


async def req_status_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    _, req_id_str = q.data.split(":")
    req_id = int(req_id_str)

    req = get_request(req_id)
    if not req:
        await q.edit_message_text("Заявка не найдена.")
        return

    my_id = q.message.chat_id
    if not _can_supplier_update(req, my_id):
        await q.edit_message_text("Нет доступа к изменению статуса.", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("⬅️ Назад", callback_data=f"view_supplier:{req_id}")]
        ]))
        return

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔵 На сборке", callback_data=f"req_set_status:{req_id}:ASSEMBLING")],
        [InlineKeyboardButton("🟡 Задерживается", callback_data=f"req_set_status:{req_id}:DELAYED")],
        [InlineKeyboardButton("🚚 Отправлено доставкой", callback_data=f"req_ship:{req_id}")],
        [InlineKeyboardButton("🚗 Выезжаю на доставку", callback_data=f"req_onroute:{req_id}")],
        [InlineKeyboardButton("⬅️ Назад к заявке", callback_data=f"view_supplier:{req_id}")],
    ])
    await q.edit_message_text(f"Выбери статус для заявки #{req_id}:", reply_markup=kb)


async def req_set_status_simple(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    _, req_id_str, status_code = q.data.split(":")
    req_id = int(req_id_str)

    req = get_request(req_id)
    if not req:
        await q.edit_message_text("Заявка не найдена.")
        return

    my_id = q.message.chat_id
    if not _can_supplier_update(req, my_id):
        await q.edit_message_text("Нет доступа к изменению статуса.")
        return

    # если заявка без поставщика — берём в работу
    if int(req.get("supplier_chat_id") or 0) == 0:
        set_request_supplier(req_id, my_id)
        req["supplier_chat_id"] = my_id

    supplier_name = user_name_by_chat_id(my_id)
    set_request_progress(req_id, status_code, set_by_chat_id=my_id, set_by_name=supplier_name)

    pretty = {
        "ASSEMBLING": "🔵 На сборке",
        "DELAYED": "🟡 Задерживается",
    }.get(status_code, status_code)

    await q.edit_message_text(
        f"✅ Статус заявки #{req_id} обновлён: {pretty}.",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ К заявке", callback_data=f"view_supplier:{req_id}")]]),
    )

    # уведомление менеджеру
    await context.bot.send_message(
        chat_id=req["created_by_chat_id"],
        text=f"{pretty} — статус заявки *#{req_id}* обновлён. Поставщик: *{supplier_name}*.",
        parse_mode="Markdown",
    )


async def req_ship_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    _, req_id_str = q.data.split(":")
    req_id = int(req_id_str)

    req = get_request(req_id)
    if not req:
        await q.edit_message_text("Заявка не найдена.")
        return ConversationHandler.END

    my_id = q.message.chat_id
    if not _can_supplier_update(req, my_id):
        await q.edit_message_text("Нет доступа к изменению статуса.")
        return ConversationHandler.END

    # если заявка без поставщика — берём в работу
    if int(req.get("supplier_chat_id") or 0) == 0:
        set_request_supplier(req_id, my_id)

    context.user_data["ship_req_id"] = req_id
    await q.edit_message_text(
        f"🚚 Заявка #{req_id}: введи номер и марку авто доставки (в одном сообщении).\nОтмена: /cancel",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data=f"req_status:{req_id}")]]),
    )
    return SHIP_CAR_INPUT


async def req_ship_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    req_id = int(context.user_data.get("ship_req_id", 0))
    if not req_id:
        await update.message.reply_text("Не понял, к какой заявке относится ввод.")
        return ConversationHandler.END

    req = get_request(req_id)
    if not req:
        await update.message.reply_text("Заявка не найдена.")
        return ConversationHandler.END

    my_id = update.message.chat_id
    if not _can_supplier_update(req, my_id):
        await update.message.reply_text("Нет доступа.")
        return ConversationHandler.END

    # если заявка без поставщика — берём в работу
    if int(req.get("supplier_chat_id") or 0) == 0:
        set_request_supplier(req_id, my_id)
        req["supplier_chat_id"] = my_id

    car_info = update.message.text.strip()
    supplier_name = user_name_by_chat_id(my_id)
    set_request_progress(req_id, "SHIPPED", set_by_chat_id=my_id, set_by_name=supplier_name, delivery_car_info=car_info)

    await update.message.reply_text(
        f"✅ Статус заявки #{req_id}: 🚚 Отправлено доставкой.",
        reply_markup=SUPPLIER_MENU,
    )

    await context.bot.send_message(
        chat_id=req["created_by_chat_id"],
        text=(
            f"🚚 *К вам выехала доставка* по заявке *#{req_id}*.\n"
            f"Поставщик: *{supplier_name}*\n"
            f"Авто: *{car_info}*"
        ),
        parse_mode="Markdown",
    )

    context.user_data.pop("ship_req_id", None)
    return ConversationHandler.END


async def req_onroute_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    _, req_id_str = q.data.split(":")
    req_id = int(req_id_str)

    req = get_request(req_id)
    if not req:
        await q.edit_message_text("Заявка не найдена.")
        return ConversationHandler.END

    my_id = q.message.chat_id
    if not _can_supplier_update(req, my_id):
        await q.edit_message_text("Нет доступа к изменению статуса.")
        return ConversationHandler.END

    if int(req.get("supplier_chat_id") or 0) == 0:
        set_request_supplier(req_id, my_id)

    context.user_data["onroute_req_id"] = req_id
    await q.edit_message_text(
        f"🚗 Заявка #{req_id}: введи примерное время приезда (например: 40 минут / 18:30).\nОтмена: /cancel",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data=f"req_status:{req_id}")]]),
    )
    return ONROUTE_ETA_INPUT


async def req_onroute_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    req_id = int(context.user_data.get("onroute_req_id", 0))
    if not req_id:
        await update.message.reply_text("Не понял, к какой заявке относится ввод.")
        return ConversationHandler.END

    req = get_request(req_id)
    if not req:
        await update.message.reply_text("Заявка не найдена.")
        return ConversationHandler.END

    my_id = update.message.chat_id
    if not _can_supplier_update(req, my_id):
        await update.message.reply_text("Нет доступа.")
        return ConversationHandler.END

    if int(req.get("supplier_chat_id") or 0) == 0:
        set_request_supplier(req_id, my_id)
        req["supplier_chat_id"] = my_id

    eta = update.message.text.strip()
    supplier_name = user_name_by_chat_id(my_id)
    set_request_progress(req_id, "ON_ROUTE", set_by_chat_id=my_id, set_by_name=supplier_name, delivery_eta=eta)

    await update.message.reply_text(
        f"✅ Статус заявки #{req_id}: 🚗 Выезжаю на доставку.",
        reply_markup=SUPPLIER_MENU,
    )

    await context.bot.send_message(
        chat_id=req["created_by_chat_id"],
        text=(
            f"🚗 *Выезжаю на доставку* по заявке *#{req_id}*.\n"
            f"Поставщик: *{supplier_name}*\n"
            f"Время прибытия: *{eta}*"
        ),
        parse_mode="Markdown",
    )

    context.user_data.pop("onroute_req_id", None)
    return ConversationHandler.END


async def req_question_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()

    _, req_id_str = q.data.split(":")
    req_id = int(req_id_str)

    req = get_request(req_id)
    if not req:
        await q.edit_message_text("Заявка не найдена.")
        return ConversationHandler.END
    if req["supplier_chat_id"] == 0:
        set_request_supplier(req_id, q.message.chat_id)
        req["supplier_chat_id"] = q.message.chat_id
    if req["supplier_chat_id"] == 0:
        set_request_supplier(req_id, q.message.chat_id)
        req["supplier_chat_id"] = q.message.chat_id
    if req["supplier_chat_id"] != q.message.chat_id:
        await q.edit_message_text("Нет доступа.")
        return ConversationHandler.END
    if req["status"] in ("ACCEPTED", "ASSEMBLING", "DELAYED", "SHIPPED", "ON_ROUTE", "REJECTED", "CLOSED"):
        await q.edit_message_text(f"По этой заявке уже установлен статус: {req['status']}.")
        return ConversationHandler.END

    context.user_data["req_question_id"] = req_id
    await q.edit_message_text(f"Напиши уточнение по заявке #{req_id}.\nОтмена: /cancel")
    return REQ_Q_INPUT


async def req_question_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    req_id = int(context.user_data.get("req_question_id", 0))
    if not req_id:
        await update.message.reply_text("Не понял, к какой заявке вопрос.")
        return ConversationHandler.END

    req = get_request(req_id)
    if not req:
        await update.message.reply_text("Заявка не найдена.")
        return ConversationHandler.END
    if req["supplier_chat_id"] == 0:
        set_request_supplier(req_id, update.message.chat_id)
        req["supplier_chat_id"] = update.message.chat_id
    if req["supplier_chat_id"] == 0:
        set_request_supplier(req_id, update.message.chat_id)
        req["supplier_chat_id"] = update.message.chat_id
    if req["supplier_chat_id"] == 0:
        set_request_supplier(req_id, update.message.chat_id)
        req["supplier_chat_id"] = update.message.chat_id
    if req["supplier_chat_id"] != update.message.chat_id:
        await update.message.reply_text("Нет доступа.")
        return ConversationHandler.END

    note = update.message.text.strip()
    set_request_status(req_id, "QUESTION", note)

    # Поставщику — подтверждение и текст уточнения, чтобы он видел, что именно отправилось
    await update.message.reply_text(
        f"❓ Уточнение по заявке #{req_id} отправлено менеджеру:\n\n{note}",
        reply_markup=SUPPLIER_MENU,
    )

    # Менеджеру — сообщение с кнопкой "Уточнить" (по факту: ответить поставщику)
    await context.bot.send_message(
        chat_id=req["created_by_chat_id"],
        text=f"❓ Поставщик просит уточнение по заявке #{req_id}:\n\n{note}",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("❓ Уточнить", callback_data=f"user_answer_req:{req_id}")]]
        ),
    )

    context.user_data.pop("req_question_id", None)
    return ConversationHandler.END


# --- Менеджер: ответ по заявке (и снова кнопки) ---
async def user_answer_req_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()

    _, req_id_str = q.data.split(":")
    req_id = int(req_id_str)

    req = get_request(req_id)
    if not req or req["created_by_chat_id"] != q.message.chat_id:
        await q.edit_message_text("Заявка не найдена или нет доступа.")
        return ConversationHandler.END

    if req["status"] != "QUESTION":
        await q.edit_message_text("По этой заявке сейчас нет запроса уточнения.")
        return ConversationHandler.END

    context.user_data["answer_req_id"] = req_id
    question = req.get("supplier_note") or "(вопрос не сохранён)"
    await q.edit_message_text(
        f"❓ Вопрос поставщика по заявке #{req_id}:\n{question}\n\n"
        "Напиши ответ поставщику.\nОтмена: /cancel"
    )
    return REQ_ANSWER_INPUT


async def user_answer_req_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    req_id = int(context.user_data.get("answer_req_id", 0))
    if not req_id:
        await update.message.reply_text("Не понял, по какой заявке ответ.")
        return ConversationHandler.END

    req = get_request(req_id)
    if not req:
        await update.message.reply_text("Заявка не найдена.")
        return ConversationHandler.END
    if req["created_by_chat_id"] != update.message.chat_id:
        await update.message.reply_text("Нет доступа.")
        return ConversationHandler.END

    answer = update.message.text.strip()
    await update.message.reply_text("Ответ отправлен поставщику.", reply_markup=MANAGER_MENU)

    await context.bot.send_message(
        chat_id=req["supplier_chat_id"],
        text=(
            f"💬 Ответ менеджера по заявке *#{req_id}*:\n\n{answer}\n\n"
            "Пожалуйста, подтвердите заявку:"
        ),
        parse_mode="Markdown",
        reply_markup=request_action_kb(req_id)
    )

    context.user_data.pop("answer_req_id", None)
    return ConversationHandler.END


# --- Менеджер: закрытие заявки ---
async def user_close(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()

    _, req_id_str = q.data.split(":")
    req_id = int(req_id_str)

    req = get_request(req_id)
    if not req or req["created_by_chat_id"] != q.message.chat_id:
        await q.edit_message_text("Заявка не найдена или нет доступа.")
        return

    mark_closed(req_id)
    await q.edit_message_text(f"✅ Заявка *#{req_id}* закрыта.", parse_mode="Markdown")
    if req["supplier_chat_id"] != 0:
        await context.bot.send_message(
            chat_id=req["supplier_chat_id"],
            text=f"✅ Заявка *#{req_id}* закрыта менеджером.",
            parse_mode="Markdown"
        )


# --- Менеджер: недовоз ---
async def user_shortage_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()

    _, req_id_str = q.data.split(":")
    req_id = int(req_id_str)

    req = get_request(req_id)
    if not req or req["created_by_chat_id"] != q.message.chat_id:
        await q.edit_message_text("Заявка не найдена или нет доступа.")
        return ConversationHandler.END

    context.user_data["undl_req_id"] = req_id
    await q.edit_message_text("Напиши недовезённые материалы списком.\nОтмена: /cancel")
    return UNDL_INPUT


async def user_shortage_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    req_id = int(context.user_data.get("undl_req_id", 0))
    if not req_id:
        await update.message.reply_text("Не понял к какой заявке относится недовоз.")
        return ConversationHandler.END

    undl = update.message.text.strip()
    req = get_request(req_id)
    if not req:
        await update.message.reply_text("Заявка не найдена.")
        return ConversationHandler.END
    if req["created_by_chat_id"] != update.message.chat_id:
        await update.message.reply_text("Нет доступа.")
        return ConversationHandler.END

    set_undelivered(req_id, undl)

    if req["supplier_chat_id"] != 0:
        await update.message.reply_text(
            f"⚠️ Недовоз по заявке #{req_id} сохранён и отправлен поставщику.",
            reply_markup=MANAGER_MENU
        )
        await context.bot.send_message(
            chat_id=req["supplier_chat_id"],
            text=f"⚠️ Недовоз по заявке *#{req_id}*\n\nНедовезено:\n{undl}",
            parse_mode="Markdown"
        )
    else:
        await update.message.reply_text(
            f"⚠️ Недовоз по заявке #{req_id} сохранён. В заявке нет поставщика — отправить уведомление некому.",
            reply_markup=MANAGER_MENU
        )

    context.user_data.pop("undl_req_id", None)
    return ConversationHandler.END


# --- Менеджер: дополнение заказа ---
async def user_additems_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()

    _, req_id_str = q.data.split(":")
    req_id = int(req_id_str)

    req = get_request(req_id)
    if not req or req["created_by_chat_id"] != q.message.chat_id:
        await q.edit_message_text("Заявка не найдена или нет доступа.")
        return ConversationHandler.END
    if req["status"] == "CLOSED":
        await q.edit_message_text("Заявка уже закрыта — дополнение невозможно.")
        return ConversationHandler.END

    context.user_data["add_req_id"] = req_id
    await q.edit_message_text("Напиши, что нужно ДОБАВИТЬ к заказу, списком.\nОтмена: /cancel")
    return ADD_ITEMS_INPUT


async def user_additems_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    req_id = int(context.user_data.get("add_req_id", 0))
    if not req_id:
        await update.message.reply_text("Не понял, к какой заявке дополнение.")
        return ConversationHandler.END

    extra = update.message.text.strip()
    req = get_request(req_id)
    if not req:
        await update.message.reply_text("Заявка не найдена.")
        return ConversationHandler.END
    if req["created_by_chat_id"] != update.message.chat_id:
        await update.message.reply_text("Нет доступа.")
        return ConversationHandler.END
    if req["status"] == "CLOSED":
        await update.message.reply_text("Заявка уже закрыта — дополнение невозможно.")
        return ConversationHandler.END

    append_items(req_id, extra)

    # Если поставщик ещё не назначен, сохраняем дополнение, но не отправляем.
    add_id = create_addition(
        request_id=req_id,
        created_by_chat_id=update.message.chat_id,
        supplier_chat_id=req["supplier_chat_id"],
        text=extra
    )

    if req["supplier_chat_id"] != 0:
        await update.message.reply_text(
            f"➕ Дополнение к заявке #{req_id} отправлено поставщику (доп. №{add_id}).",
            reply_markup=MANAGER_MENU
        )
        await context.bot.send_message(
            chat_id=req["supplier_chat_id"],
            text=(
                f"➕ *Дополнение №{add_id}* к заявке *#{req_id}*\n\n"
                f"Добавить:\n{extra}\n\n"
                "Подтвердите дополнение:"
            ),
            parse_mode="Markdown",
            reply_markup=addition_action_kb(add_id)
        )
    else:
        await update.message.reply_text(
            f"➕ Дополнение к заявке #{req_id} сохранено (доп. №{add_id}).\n"
            "В заявке пока нет поставщика — уведомление не отправлено.",
            reply_markup=MANAGER_MENU
        )

    context.user_data.pop("add_req_id", None)
    return ConversationHandler.END


# --- Поставщик: дополнение ---
async def add_accept(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()

    _, add_id_str = q.data.split(":")
    add_id = int(add_id_str)

    add = get_addition(add_id)
    if not add:
        await q.edit_message_text("Дополнение не найдено.")
        return
    if add["supplier_chat_id"] != q.message.chat_id:
        await q.edit_message_text("Нет доступа.")
        return
    if add["status"] in ("ACCEPTED", "REJECTED"):
        await q.edit_message_text(f"Статус по доп. №{add_id} уже установлен: {add['status']}.")
        return

    set_addition_status(add_id, "ACCEPTED", None)
    await q.edit_message_text(f"✅ Дополнение №{add_id} принято.")

    await context.bot.send_message(
        chat_id=add["created_by_chat_id"],
        text=f"✅ Поставщик *принял дополнение* №{add_id} к заявке *#{add['request_id']}*.",
        parse_mode="Markdown"
    )


async def add_reject(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()

    _, add_id_str = q.data.split(":")
    add_id = int(add_id_str)

    add = get_addition(add_id)
    if not add:
        await q.edit_message_text("Дополнение не найдено.")
        return
    if add["supplier_chat_id"] != q.message.chat_id:
        await q.edit_message_text("Нет доступа.")
        return
    if add["status"] in ("ACCEPTED", "REJECTED"):
        await q.edit_message_text(f"Статус по доп. №{add_id} уже установлен: {add['status']}.")
        return

    set_addition_status(add_id, "REJECTED", None)
    await q.edit_message_text(f"❌ По доп. №{add_id} отмечено: не могу выполнить.")

    await context.bot.send_message(
        chat_id=add["created_by_chat_id"],
        text=f"❌ Поставщик *не может выполнить* доп. №{add_id} к заявке *#{add['request_id']}*.",
        parse_mode="Markdown"
    )


async def add_question_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()

    _, add_id_str = q.data.split(":")
    add_id = int(add_id_str)

    add = get_addition(add_id)
    if not add:
        await q.edit_message_text("Дополнение не найдено.")
        return ConversationHandler.END
    if add["supplier_chat_id"] != q.message.chat_id:
        await q.edit_message_text("Нет доступа.")
        return ConversationHandler.END

    context.user_data["add_question_id"] = add_id
    await q.edit_message_text(f"Напиши вопрос по доп. №{add_id} (заявка #{add['request_id']}).\nОтмена: /cancel")
    return ADD_Q_INPUT


async def add_question_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    add_id = int(context.user_data.get("add_question_id", 0))
    if not add_id:
        await update.message.reply_text("Не понял, к какому дополнению вопрос.")
        return ConversationHandler.END

    add = get_addition(add_id)
    if not add:
        await update.message.reply_text("Дополнение не найдено.")
        return ConversationHandler.END
    if add["supplier_chat_id"] != update.message.chat_id:
        await update.message.reply_text("Нет доступа.")
        return ConversationHandler.END

    note = update.message.text.strip()
    set_addition_status(add_id, "QUESTION", supplier_note=note)

    await update.message.reply_text(f"❓ Вопрос по доп. №{add_id} отправлен менеджеру.", reply_markup=SUPPLIER_MENU)

    await context.bot.send_message(
        chat_id=add["created_by_chat_id"],
        text=f"❓ Поставщик просит уточнение по *доп. №{add_id}* к заявке *#{add['request_id']}*:\n\n{note}",
        parse_mode="Markdown"
    )

    context.user_data.pop("add_question_id", None)
    return ConversationHandler.END


# --- Менеджер: ответ по дополнению (выбор + ответ) ---
async def user_answer_add_choose(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()

    _, req_id_str = q.data.split(":")
    req_id = int(req_id_str)

    req = get_request(req_id)
    if not req or req["created_by_chat_id"] != q.message.chat_id:
        await q.edit_message_text("Заявка не найдена или нет доступа.")
        return

    adds = list_additions_for_request(req_id, limit=20)
    questions = [a for a in adds if a["status"] == "QUESTION"]
    if not questions:
        await q.edit_message_text("Нет дополнений со статусом QUESTION.")
        return

    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"Доп. №{a['id']} — ❓ { (a['supplier_note'] or '')[:40] }",
                               callback_data=f"user_answer_add_pick:{a['id']}")]
         for a in questions]
        + [[InlineKeyboardButton("⬅️ Назад", callback_data=f"view_user:{req_id}")]]
    )
    await q.edit_message_text("Выбери дополнение, по которому нужно ответить:", reply_markup=kb)


async def user_answer_add_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()

    _, add_id_str = q.data.split(":")
    add_id = int(add_id_str)

    add = get_addition(add_id)
    if not add:
        await q.edit_message_text("Дополнение не найдено.")
        return ConversationHandler.END
    if add["created_by_chat_id"] != q.message.chat_id:
        await q.edit_message_text("Нет доступа.")
        return ConversationHandler.END

    context.user_data["answer_add_id"] = add_id
    question = add.get("supplier_note") or "(вопрос не сохранён)"
    await q.edit_message_text(
        f"❓ Вопрос по доп. №{add_id} (заявка #{add['request_id']}):\n{question}\n\n"
        "Напиши ответ поставщику.\nОтмена: /cancel"
    )
    return ADD_ANSWER_INPUT


async def user_answer_add_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    add_id = int(context.user_data.get("answer_add_id", 0))
    if not add_id:
        await update.message.reply_text("Не понял, по какому дополнению ответ.")
        return ConversationHandler.END

    add = get_addition(add_id)
    if not add:
        await update.message.reply_text("Дополнение не найдено.")
        return ConversationHandler.END
    if add["created_by_chat_id"] != update.message.chat_id:
        await update.message.reply_text("Нет доступа.")
        return ConversationHandler.END

    answer = update.message.text.strip()
    await update.message.reply_text("Ответ отправлен поставщику.", reply_markup=MANAGER_MENU)

    await context.bot.send_message(
        chat_id=add["supplier_chat_id"],
        text=(
            f"💬 Ответ менеджера по доп. *№{add_id}* (заявка *#{add['request_id']}*):\n\n"
            f"{answer}\n\n"
            "Пожалуйста, подтвердите дополнение:"
        ),
        parse_mode="Markdown",
        reply_markup=addition_action_kb(add_id)
    )

    context.user_data.pop("answer_add_id", None)
    return ConversationHandler.END


# --- Напоминания поставщикам ---
async def remind_open_requests(context: ContextTypes.DEFAULT_TYPE) -> None:
    supplier_ids = list_supplier_chat_ids()
    if not supplier_ids:
        return

    for supplier_chat_id in supplier_ids:
        open_reqs = list_open_deliveries_for_supplier(supplier_chat_id, limit=20)
        if not open_reqs:
            continue

        lines = [f"• #{r['id']} | {r['site_address'][:40]} | {r['status']}" for r in open_reqs]
        text = (
            "⏰ *Напоминание: есть незакрытые заявки на привоз*\n\n"
            + "\n".join(lines)
            + "\n\nОткрой: 🟦 Активные заявки"
        )
        await context.bot.send_message(chat_id=supplier_chat_id, text=text, parse_mode="Markdown")


# --- Ежедневный бэкап базы ---
async def backup_db_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Делает ежедневный бэкап deliveries.db в папку backups/ и удаляет старые копии."""
    try:
        src = "deliveries.db"
        if not os.path.exists(src):
            return

        os.makedirs("backups", exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        dst = os.path.join("backups", f"deliveries_{stamp}.db")

        # Надёжное копирование (без зависимостей), работает на Windows/Linux
        with open(src, "rb") as fsrc, open(dst, "wb") as fdst:
            shutil.copyfileobj(fsrc, fdst)

        # Ротация: оставляем последние 30 бэкапов
        backups = [
            os.path.join("backups", f)
            for f in os.listdir("backups")
            if f.startswith("deliveries_") and f.endswith(".db")
        ]
        backups.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        for old in backups[30:]:
            try:
                os.remove(old)
            except OSError:
                pass

        logger.info("DB backup created: %s", dst)
    except Exception:
        logger.exception("DB backup failed")



# ----------------- Admin -----------------

ADMIN_PIN_CODE = "113337"

def _is_admin(chat_id: int) -> bool:
    u = get_user(chat_id)
    return bool(u and u.get("role") == "ADMIN")


async def admin_remind_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin: начать ручное напоминание поставщику."""
    chat_id = update.effective_chat.id
    if not _is_admin(chat_id):
        await update.effective_message.reply_text("Недостаточно прав.")
        return

    suppliers = list_suppliers()
    if not suppliers:
        await update.effective_message.reply_text("Поставщиков пока нет.", reply_markup=ADMIN_MENU)
        return

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🚚 {s['name']}", callback_data=f"admin_remind_sup:{s['chat_id']}")]
        for s in suppliers[:40]
    ])
    await update.effective_message.reply_text("Выбери поставщика для ручного напоминания:", reply_markup=kb)


async def admin_remind_send(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()

    admin_chat_id = q.message.chat_id
    if not _is_admin(admin_chat_id):
        await q.edit_message_text("Недостаточно прав.")
        return

    try:
        _, sup_id_str = q.data.split(":", 1)
        supplier_chat_id = int(sup_id_str)
    except Exception:
        await q.edit_message_text("Ошибка данных.")
        return

    open_reqs = list_open_deliveries_for_supplier(supplier_chat_id, limit=20)

    if open_reqs:
        lines = [f"• #{r['id']} | {r['site_address'][:40]} | {r['status']}" for r in open_reqs]
        text_to_supplier = (
            '🔔 *Ручное напоминание: проверь заявки на доставку*\n\n'
            + '\n'.join(lines)
            + '\n\nОткрой: 🟦 Активные заявки'
        )
    else:
        text_to_supplier = (
            '🔔 *Ручное напоминание:* проверь, нет ли новых заявок (возможно, они уже закрыты).\n'
            'Открой: 🟦 Активные заявки'
        )

    try:
        await context.bot.send_message(chat_id=supplier_chat_id, text=text_to_supplier, parse_mode="Markdown")
    except Exception as e:
        await q.edit_message_text(f"Не удалось отправить напоминание: {e}")
        return

    await q.edit_message_text("✅ Напоминание отправлено поставщику.")



async def admin_pin_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Entry point from inline кнопки reg_role:ADMIN / set_role:ADMIN."""
    q = update.callback_query
    await q.answer()
    chat_id = q.message.chat_id
    name = display_name(q.from_user)

    # запомним предыдущую роль, чтобы можно было вернуться назад
    u = get_user(chat_id)
    context.user_data["admin_prev_role"] = u.get("role") if u else None
    context.user_data["admin_pin_is_reg"] = bool(q.data.startswith("reg_role:"))

    context.user_data["admin_pin_chat_id"] = chat_id
    context.user_data["admin_pin_name"] = name

    kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="admin_pin_back")]])
    await q.edit_message_text("🛡️ Введите PIN-код администратора:", reply_markup=kb)
    return ADMIN_PIN


async def admin_pin_back(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Отменить вход в Admin и вернуться назад."""
    q = update.callback_query
    if q:
        await q.answer()
        chat_id = q.message.chat_id
    else:
        chat_id = update.effective_chat.id

    prev_role = context.user_data.pop("admin_prev_role", None)
    is_reg = bool(context.user_data.pop("admin_pin_is_reg", False))
    context.user_data.pop("admin_pin_chat_id", None)
    context.user_data.pop("admin_pin_name", None)

    # если это callback — подчистим исходное сообщение
    if q:
        try:
            await q.edit_message_text("↩️ Вход в Admin отменён.")
        except Exception:
            pass

    if is_reg or not prev_role:
        # если это регистрация и роли ещё нет — покажем выбор роли заново
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("👷 Менеджер", callback_data="reg_role:MANAGER")],
            [InlineKeyboardButton("🚚 Поставщик", callback_data="reg_role:SUPPLIER")],
            [InlineKeyboardButton("🛡️ Admin", callback_data="reg_role:ADMIN")],
        ])
        await context.bot.send_message(chat_id, "Выбери роль:", reply_markup=kb)
        return ConversationHandler.END

    # иначе просто вернём меню по текущей роли (она ещё не менялась на ADMIN)
    await context.bot.send_message(chat_id, "Ок, вернулся назад.", reply_markup=_menu_for_chat(chat_id))
    return ConversationHandler.END


async def admin_pin_check(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    pin = (update.message.text or "").strip()
    chat_id = context.user_data.get("admin_pin_chat_id") or update.effective_chat.id
    name = context.user_data.get("admin_pin_name") or display_name(update.effective_user)

    # удобный выход назад (если кнопка отправилась текстом)
    if pin == "⬅️ Назад":
        return await admin_pin_back(update, context)

    # если пользователь прислал явно не PIN (например текст заявки) — не блокируем чат
    if not pin.isdigit():
        # завершаем диалог входа в админ, возвращаем меню по текущей роли
        context.user_data.pop("admin_prev_role", None)
        context.user_data.pop("admin_pin_is_reg", None)
        context.user_data.pop("admin_pin_chat_id", None)
        context.user_data.pop("admin_pin_name", None)
        await update.message.reply_text("↩️ Вход в Admin отменён.", reply_markup=_menu_for_chat(chat_id))
        return ConversationHandler.END

    if pin != ADMIN_PIN_CODE:
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="admin_pin_back")]])
        await update.message.reply_text("❌ Неверный PIN. Попробуй ещё раз или нажми «Назад».", reply_markup=kb)
        return ADMIN_PIN

    upsert_user(chat_id, "ADMIN", name)
    context.user_data.pop("admin_prev_role", None)
    context.user_data.pop("admin_pin_is_reg", None)
    context.user_data.pop("admin_pin_chat_id", None)
    context.user_data.pop("admin_pin_name", None)

    await update.message.reply_text("✅ Доступ разрешён.", reply_markup=ADMIN_MENU)
    return ConversationHandler.END

async def admin_view_requests(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    if not _is_admin(chat_id):
        await update.effective_message.reply_text("Недостаточно прав.")
        return

    reqs = list_all_requests()
    if not reqs:
        await update.effective_message.reply_text("Заявок пока нет.")
        return

    lines = ["📦 Все заявки (по возрастанию ID):"]
    for i, r in enumerate(reqs, start=1):
        lines.append(f"{i}. #ID{r['id']} — {r['status']} — {r.get('site_address','')}")
    # ограничим длину сообщения
    msg = "\n".join(lines)
    if len(msg) > 3800:
        msg = msg[:3800] + "\n…"
    await update.effective_message.reply_text(msg, reply_markup=ADMIN_MENU)


async def admin_users_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    if not _is_admin(chat_id):
        await update.effective_message.reply_text("Недостаточно прав.")
        return

    users = list_users()
    if not users:
        await update.effective_message.reply_text("Пользователей пока нет.")
        return

    lines = ["👥 Участники:"]
    for i, u in enumerate(users, start=1):
        nm = u.get("name") or ""
        lines.append(f"{i}. {u['chat_id']} — {u['role']} — {nm}")
    msg = "\n".join(lines)
    if len(msg) > 3800:
        msg = msg[:3800] + "\n…"
    await update.effective_message.reply_text(msg, reply_markup=ADMIN_MENU)


# --- Добавить участника ---
async def admin_add_user_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not _is_admin(update.effective_chat.id):
        await update.effective_message.reply_text("Недостаточно прав.")
        return ConversationHandler.END
    await update.effective_message.reply_text("Введите chat_id нового участника (цифрами):")
    return ADMIN_ADD_USER_CHATID


async def admin_add_user_chatid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    txt = (update.message.text or "").strip()
    if not txt.isdigit():
        await update.message.reply_text("Нужно число. Введите chat_id:")
        return ADMIN_ADD_USER_CHATID
    context.user_data["new_user_chat_id"] = int(txt)
    await update.message.reply_text("Введите имя участника (как будет отображаться):")
    return ADMIN_ADD_USER_NAME


async def admin_add_user_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    name = (update.message.text or "").strip()
    context.user_data["new_user_name"] = name

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("👷 MANAGER", callback_data="admin_add_role:MANAGER")],
        [InlineKeyboardButton("🚚 SUPPLIER", callback_data="admin_add_role:SUPPLIER")],
        [InlineKeyboardButton("🛡️ ADMIN", callback_data="admin_add_role:ADMIN")],
    ])
    await update.message.reply_text("Выберите роль:", reply_markup=kb)
    return ADMIN_ADD_USER_ROLE


async def admin_add_user_role(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    _, role = q.data.split(":", 1)

    chat_id = context.user_data.get("new_user_chat_id")
    name = context.user_data.get("new_user_name") or ""
    if chat_id is None:
        await q.edit_message_text("Ошибка: не задан chat_id. Начни заново.")
        return ConversationHandler.END

    upsert_user(int(chat_id), role, name)

    context.user_data.pop("new_user_chat_id", None)
    context.user_data.pop("new_user_name", None)

    await q.edit_message_text(f"✅ Участник добавлен/обновлён: {chat_id} → {role}")
    await context.bot.send_message(update.effective_chat.id, "Меню админа ⬇️", reply_markup=ADMIN_MENU)
    return ConversationHandler.END


# --- Удалить участника ---
async def admin_del_user_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not _is_admin(update.effective_chat.id):
        await update.effective_message.reply_text("Недостаточно прав.")
        return ConversationHandler.END
    await update.effective_message.reply_text("Введите chat_id участника для удаления:")
    return ADMIN_DEL_USER_CHATID


async def admin_del_user_chatid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    txt = (update.message.text or "").strip()
    if not txt.isdigit():
        await update.message.reply_text("Нужно число. Введите chat_id:")
        return ADMIN_DEL_USER_CHATID
    target = int(txt)
    delete_user(target)
    await update.message.reply_text(f"✅ Участник {target} удалён.", reply_markup=ADMIN_MENU)
    return ConversationHandler.END


# --- Изменить роль участника ---
async def admin_set_role_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not _is_admin(update.effective_chat.id):
        await update.effective_message.reply_text("Недостаточно прав.")
        return ConversationHandler.END
    await update.effective_message.reply_text("Введите chat_id участника, которому меняем роль:")
    return ADMIN_SET_ROLE_CHATID


async def admin_set_role_chatid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    txt = (update.message.text or "").strip()
    if not txt.isdigit():
        await update.message.reply_text("Нужно число. Введите chat_id:")
        return ADMIN_SET_ROLE_CHATID
    context.user_data["target_role_chat_id"] = int(txt)

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("👷 MANAGER", callback_data="admin_set_role:MANAGER")],
        [InlineKeyboardButton("🚚 SUPPLIER", callback_data="admin_set_role:SUPPLIER")],
        [InlineKeyboardButton("🛡️ ADMIN", callback_data="admin_set_role:ADMIN")],
    ])
    await update.message.reply_text("Выберите новую роль:", reply_markup=kb)
    return ADMIN_SET_ROLE_ROLE


async def admin_set_role_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    _, role = q.data.split(":", 1)
    target = context.user_data.get("target_role_chat_id")
    if target is None:
        await q.edit_message_text("Ошибка: не задан chat_id. Начни заново.")
        return ConversationHandler.END

    set_user_role(int(target), role)
    context.user_data.pop("target_role_chat_id", None)

    await q.edit_message_text(f"✅ Роль обновлена: {target} → {role}")
    await context.bot.send_message(update.effective_chat.id, "Меню админа ⬇️", reply_markup=ADMIN_MENU)
    return ConversationHandler.END


# --- Редактирование заявки ---
EDIT_FIELDS = [
    ("status", "Статус"),
    ("supplier_chat_id", "Поставщик chat_id"),
    ("site_address", "Адрес/объект"),
    ("delivery_dt", "Дата/время (YYYY-MM-DD HH:MM)"),
    ("contact_person", "Контактное лицо"),
    ("contact_phone", "Телефон"),
    ("items", "Материалы"),
    ("comment", "Комментарий"),
]

async def admin_edit_req_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not _is_admin(update.effective_chat.id):
        await update.effective_message.reply_text("Недостаточно прав.")
        return ConversationHandler.END
    await update.effective_message.reply_text("Введите ID заявки (например 12):")
    return ADMIN_EDIT_REQ_ID


async def admin_edit_req_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    txt = (update.message.text or "").strip()
    if not txt.isdigit():
        await update.message.reply_text("Нужно число. Введите ID заявки:")
        return ADMIN_EDIT_REQ_ID
    rid = int(txt)
    r = get_request(rid)
    if not r:
        await update.message.reply_text("Заявка не найдена. Введите другой ID:")
        return ADMIN_EDIT_REQ_ID
    context.user_data["edit_request_id"] = rid

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(lbl, callback_data=f"admin_edit_field:{fld}")]
        for fld, lbl in EDIT_FIELDS
    ])
    await update.message.reply_text(
        f"Выбери поле для редактирования (заявка #{rid}):",
        reply_markup=kb
    )
    return ADMIN_EDIT_FIELD


async def admin_edit_pick_field(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    _, fld = q.data.split(":", 1)
    context.user_data["edit_field"] = fld
    await q.edit_message_text(f"Введите новое значение для поля: {fld}")
    return ADMIN_EDIT_VALUE


async def admin_edit_value(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    rid = context.user_data.get("edit_request_id")
    fld = context.user_data.get("edit_field")
    if rid is None or fld is None:
        await update.message.reply_text("Ошибка контекста. Начни заново.", reply_markup=ADMIN_MENU)
        return ConversationHandler.END

    val = (update.message.text or "").strip()

    # минимальная валидация
    if fld == "supplier_chat_id":
        if not val.isdigit():
            await update.message.reply_text("supplier_chat_id должен быть числом. Введите ещё раз:")
            return ADMIN_EDIT_VALUE
        val = int(val)

    update_request_field(int(rid), fld, val)

    context.user_data.pop("edit_request_id", None)
    context.user_data.pop("edit_field", None)

    await update.message.reply_text(f"✅ Заявка #{rid} обновлена.", reply_markup=ADMIN_MENU)
    return ConversationHandler.END


def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN. Создай .env рядом с bot.py и добавь BOT_TOKEN=...")

    init_db()
    app = Application.builder().token(BOT_TOKEN).build()

    # /start + регистрация
    app.add_handler(CommandHandler("start", start))
    # смена роли
    app.add_handler(CommandHandler("role", change_role))
    app.add_handler(MessageHandler(filters.Regex(r"^🔄 Сменить роль$"), change_role))
    
    # admin: PIN для роли ADMIN (регистрация/смена роли)
    admin_pin_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(admin_pin_start, pattern=r"^(reg_role:ADMIN|set_role:ADMIN)$")],
        states={ADMIN_PIN: [CallbackQueryHandler(admin_pin_back, pattern=r'^admin_pin_back$'), MessageHandler(filters.TEXT & ~filters.COMMAND, admin_pin_check)]},
        fallbacks=[CommandHandler("cancel", cancel)],
    )
    app.add_handler(admin_pin_conv)

    # admin меню
    app.add_handler(MessageHandler(filters.Regex(r"^👁️ Просмотр заявок$"), admin_view_requests))
    app.add_handler(MessageHandler(filters.Regex(r"^👥 Участники$"), admin_users_list))

    app.add_handler(MessageHandler(filters.Regex(r"^🔔 Напомнить поставщику$"), admin_remind_start))
    app.add_handler(CallbackQueryHandler(admin_remind_send, pattern=r"^admin_remind_sup:\d+$"))

    # admin: добавить участника
    admin_add_user_conv = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex(r"^➕ Добавить участника$"), admin_add_user_start)],
        states={
            ADMIN_ADD_USER_CHATID: [MessageHandler(filters.TEXT & ~filters.COMMAND, admin_add_user_chatid)],
            ADMIN_ADD_USER_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, admin_add_user_name)],
            ADMIN_ADD_USER_ROLE: [CallbackQueryHandler(admin_add_user_role, pattern=r"^admin_add_role:(MANAGER|SUPPLIER|ADMIN)$")],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )
    app.add_handler(admin_add_user_conv)

    # admin: удалить участника
    admin_del_user_conv = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex(r"^🗑️ Удалить участника$"), admin_del_user_start)],
        states={
            ADMIN_DEL_USER_CHATID: [MessageHandler(filters.TEXT & ~filters.COMMAND, admin_del_user_chatid)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )
    app.add_handler(admin_del_user_conv)

    # admin: изменить роль участника
    admin_set_role_conv = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex(r"^🛂 Редактировать роль$"), admin_set_role_start)],
        states={
            ADMIN_SET_ROLE_CHATID: [MessageHandler(filters.TEXT & ~filters.COMMAND, admin_set_role_chatid)],
            ADMIN_SET_ROLE_ROLE: [CallbackQueryHandler(admin_set_role_pick, pattern=r"^admin_set_role:(MANAGER|SUPPLIER|ADMIN)$")],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )
    app.add_handler(admin_set_role_conv)

    # admin: редактирование заявок
    admin_edit_req_conv = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex(r"^✏️ Редактирование заявок$"), admin_edit_req_start)],
        states={
            ADMIN_EDIT_REQ_ID: [MessageHandler(filters.TEXT & ~filters.COMMAND, admin_edit_req_id)],
            ADMIN_EDIT_FIELD: [CallbackQueryHandler(admin_edit_pick_field, pattern=r"^admin_edit_field:")],
            ADMIN_EDIT_VALUE: [MessageHandler(filters.TEXT & ~filters.COMMAND, admin_edit_value)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )
    app.add_handler(admin_edit_req_conv)
    app.add_handler(CallbackQueryHandler(set_role, pattern=r"^set_role:(MANAGER|SUPPLIER)$"))

    app.add_handler(CallbackQueryHandler(reg_role, pattern=r"^reg_role:(MANAGER|SUPPLIER)$"))

    # создание заявки (Conversation)
    conv = ConversationHandler(
        entry_points=[MessageHandler(filters.TEXT & filters.Regex(r"^➕ Создать заявку$"), create_request_entry)],
        states={
            PICK_SUPPLIER: [CallbackQueryHandler(pick_supplier, pattern=r"^pick_supplier:\d+$")],
            SITE_ADDRESS: [MessageHandler(filters.TEXT & ~filters.COMMAND, site_address)],
            CONTACT_PERSON: [MessageHandler(filters.TEXT & ~filters.COMMAND, contact_person)],
            ITEMS: [MessageHandler(filters.TEXT & ~filters.COMMAND, items)],
            COMMENT: [MessageHandler(filters.TEXT & ~filters.COMMAND, comment)],
            CONFIRM: [CallbackQueryHandler(confirm)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True,
    )
    app.add_handler(conv)

    # активные заявки
    app.add_handler(MessageHandler(filters.TEXT & filters.Regex(r"^🟦 Активные заявки$"), active_requests))
    app.add_handler(CallbackQueryHandler(view_supplier, pattern=r"^view_supplier:\d+$"))
    app.add_handler(CallbackQueryHandler(view_user, pattern=r"^view_user:\d+$"))
    app.add_handler(CallbackQueryHandler(back_supplier, pattern=r"^back_supplier$"))
    app.add_handler(CallbackQueryHandler(back_user, pattern=r"^back_user$"))

    # заявка: принять/отказ
    app.add_handler(CallbackQueryHandler(req_accept, pattern=r"^req_accept:\d+$"))
    app.add_handler(CallbackQueryHandler(req_reject, pattern=r"^req_reject:\d+$"))

    # заявка: статусы поставщика
    app.add_handler(CallbackQueryHandler(req_status_menu, pattern=r"^req_status:\d+$"))
    app.add_handler(CallbackQueryHandler(req_set_status_simple, pattern=r"^req_set_status:\d+:(ASSEMBLING|DELAYED)$"))

    req_ship_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(req_ship_start, pattern=r"^req_ship:\d+$")],
        states={SHIP_CAR_INPUT: [MessageHandler(filters.TEXT & ~filters.COMMAND, req_ship_save)]},
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True,
    )
    app.add_handler(req_ship_conv)

    req_onroute_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(req_onroute_start, pattern=r"^req_onroute:\d+$")],
        states={ONROUTE_ETA_INPUT: [MessageHandler(filters.TEXT & ~filters.COMMAND, req_onroute_save)]},
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True,
    )
    app.add_handler(req_onroute_conv)

    # заявка: уточнить (conv)
    req_question_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(req_question_start, pattern=r"^req_question:\d+$")],
        states={REQ_Q_INPUT: [MessageHandler(filters.TEXT & ~filters.COMMAND, req_question_save)]},
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True,
    )
    app.add_handler(req_question_conv)

    # ответ по заявке (conv)
    answer_req_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(user_answer_req_start, pattern=r"^user_answer_req:\d+$")],
        states={REQ_ANSWER_INPUT: [MessageHandler(filters.TEXT & ~filters.COMMAND, user_answer_req_save)]},
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True,
    )
    app.add_handler(answer_req_conv)

    # закрыть
    app.add_handler(CallbackQueryHandler(user_close, pattern=r"^user_close:\d+$"))

    # недовоз (conv)
    shortage_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(user_shortage_start, pattern=r"^user_shortage:\d+$")],
        states={UNDL_INPUT: [MessageHandler(filters.TEXT & ~filters.COMMAND, user_shortage_save)]},
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True,
    )
    app.add_handler(shortage_conv)

    # дополнение (conv)
    additems_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(user_additems_start, pattern=r"^user_additems:\d+$")],
        states={ADD_ITEMS_INPUT: [MessageHandler(filters.TEXT & ~filters.COMMAND, user_additems_save)]},
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True,
    )
    app.add_handler(additems_conv)

    # дополнение: принять/отказ
    app.add_handler(CallbackQueryHandler(add_accept, pattern=r"^add_accept:\d+$"))
    app.add_handler(CallbackQueryHandler(add_reject, pattern=r"^add_reject:\d+$"))

    # дополнение: уточнить (conv)
    add_question_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(add_question_start, pattern=r"^add_question:\d+$")],
        states={ADD_Q_INPUT: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_question_save)]},
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True,
    )
    app.add_handler(add_question_conv)

    # ответ по дополнению: выбор + ответ (2 шага)
    app.add_handler(CallbackQueryHandler(user_answer_add_choose, pattern=r"^user_answer_add:\d+$"))
    answer_add_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(user_answer_add_start, pattern=r"^user_answer_add_pick:\d+$")],
        states={ADD_ANSWER_INPUT: [MessageHandler(filters.TEXT & ~filters.COMMAND, user_answer_add_save)]},
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True,
    )
    app.add_handler(answer_add_conv)

    # напоминания: Пн–Пт, 08:00..18:00 каждые 2 часа (Мск)
    try:
        msk = ZoneInfo("Europe/Moscow")
    except ZoneInfoNotFoundError:
        from datetime import timezone, timedelta
        msk = timezone(timedelta(hours=3))  # MSK = UTC+3
        logger.warning("ZoneInfo Europe/Moscow not found. Falling back to fixed UTC+3 timezone.")

    hours = [8, 10, 12, 14, 16, 18]
    weekdays = (0, 1, 2, 3, 4)
    # JobQueue в PTB ставится опционально (extra "job-queue").
    # Если зависимость не установлена, не падаем — просто отключаем напоминания.
    if app.job_queue is None:
        logger.warning(
            'JobQueue недоступен. Установи: pip install "python-telegram-bot[job-queue]==21.6". '
            'Напоминания отключены.'
        )
    else:
        for h in hours:
            app.job_queue.run_daily(
                remind_open_requests,
                time=dtime(hour=h, minute=0, tzinfo=msk),
                days=weekdays,
                name=f"remind_open_{h:02d}00_msk",
            )

        # ежедневный бэкап базы в 03:00 по МСК
        app.job_queue.run_daily(
            backup_db_job,
            time=dtime(hour=3, minute=0, tzinfo=msk),
            name="daily_db_backup_0300_msk",
        )

    app.run_polling()


if __name__ == "__main__":
    main()
