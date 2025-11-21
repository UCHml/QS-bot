import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone

import requests
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import (
    Message,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    CallbackQuery,
)
from dotenv import load_dotenv

import gspread
from oauth2client.service_account import ServiceAccountCredentials

# ── Базовая инициализация ────────────────────────────────────────────────────
logging.basicConfig(level=logging.INFO)
load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
GOOGLE_CREDS_FILE = os.getenv("GOOGLE_CREDS", "credentials.json")
CANDIDATES_SHEET_NAME = os.getenv("CANDIDATES_SHEET", "QS_Candidates")
CLIENTS_SHEET_NAME = os.getenv("CLIENTS_SHEET", "QS_Clients")

NOTION_TOKEN = os.getenv("NOTION_TOKEN")
NOTION_CANDIDATES_DB = os.getenv("NOTION_CANDIDATES_DB")
NOTION_CLIENTS_DB = os.getenv("NOTION_CLIENTS_DB")
CANDIDATES_SHEET_ID = os.getenv("CANDIDATES_SHEET_ID")
CLIENTS_SHEET_ID = os.getenv("CLIENTS_SHEET_ID")

ALLOWED_USERS = [int(x.strip()) for x in os.getenv("ALLOWED_USERS", "").split(",") if x.strip()]
VALID_STATUSES = {"replied", "no_answer", "interview", "rejected", "offer"}

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is not set in .env")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# ── Google Sheets client ─────────────────────────────────────────────────────
scope = [
    "https://spreadsheets.google.com/feeds",
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.file",
]
creds = ServiceAccountCredentials.from_json_keyfile_name(GOOGLE_CREDS_FILE, scope)
gc = gspread.authorize(creds)

# Подключаемся по ID, если есть, иначе по имени (fallback)
if CANDIDATES_SHEET_ID:
    candidates_ws = gc.open_by_key(CANDIDATES_SHEET_ID).sheet1
else:
    candidates_ws = gc.open(CANDIDATES_SHEET_NAME).sheet1

if CLIENTS_SHEET_ID:
    clients_ws = gc.open_by_key(CLIENTS_SHEET_ID).sheet1
else:
    clients_ws = gc.open(CLIENTS_SHEET_NAME).sheet1


# ── Helpers ──────────────────────────────────────────────────────────────────
def utcnow_str() -> str:
    # timezone-aware, чтобы не было DeprecationWarning
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def today_date_str() -> str:
    """Дата в формате DD.MM.YYYY (для 'Дата последнего контакта' в таблице)."""
    return datetime.now(timezone.utc).strftime("%d.%m.%Y")


def user_allowed(uid: int) -> bool:
    return not ALLOWED_USERS or uid in ALLOWED_USERS


def extract_args(message: Message) -> str:
    """
    Возвращает всё после первой команды.
    Пример:
      "/add_candidate A; B; C" -> "A; B; C"
    """
    if not message.text:
        return ""
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        return ""
    return parts[1].strip()


def _to_number_or_none(value: str):
    """Пытаемся привести строку к float для Notion number."""
    if not value:
        return None
    try:
        v = value.replace(" ", "").replace(",", ".")
        return float(v)
    except Exception:
        return None


def _to_notion_date_from_ddmmyyyy(value: str):
    """Пробуем преобразовать 'DD.MM.YYYY' в ISO-формат 'YYYY-MM-DD' для Notion date."""
    if not value:
        return None
    try:
        d = datetime.strptime(value, "%d.%m.%Y").date()
        return d.isoformat()
    except Exception:
        return None


# ── Notion helpers ───────────────────────────────────────────────────────────
def notion_create_page(database_id: str, properties: dict) -> bool:
    """
    Создаёт страницу в Notion. Возвращает True/False по результату.
    """
    if not NOTION_TOKEN or not database_id:
        return False

    headers = {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": "2022-06-28",
        "Content-Type": "application/json",
    }
    data = {"parent": {"database_id": database_id}, "properties": properties}

    try:
        resp = requests.post(
            "https://api.notion.com/v1/pages",
            headers=headers,
            json=data,
            timeout=7,
        )
        if resp.status_code >= 300:
            logging.warning(f"Notion error: {resp.status_code} {resp.text}")
            return False
        return True
    except Exception as e:
        logging.warning(f"Notion request failed: {e}")
        return False


def notion_candidate_props(
    name,
    contacts,
    specialization,
    stack,
    level,
    status,
    desired_salary,
    min_salary,
    location,
    work_format,
    last_contact,
    cadence,
    notes,
    added_by,
):
    """
    Маппинг кандидата в свойства Notion.
    Имена свойств 1-в-1 как в Google Sheets, типы подогнаны под схему Notion.
    """
    props = {
        "Имя кандидата": {"title": [{"text": {"content": name}}]},
        "Контакты (LinkedIn / Email / Telegram)": {
            "rich_text": [{"text": {"content": contacts}}]
        },
        # timezone-aware datetime, без DeprecationWarning
        "Timestamp": {"date": {"start": datetime.now(timezone.utc).isoformat()}},
        "Кто добавил": {"rich_text": [{"text": {"content": added_by}}]},
    }

    if specialization:
        props["Специализация"] = {"select": {"name": specialization}}

    # ✅ Стек технологий как multi_select
    if stack:
        options = []
        # Разбиваем по запятым и слэшам
        for part in stack.replace("/", ",").split(","):
            val = part.strip()
            if val:
                options.append({"name": val})
        if options:
            props["Стек технологий"] = {"multi_select": options}

    if level:
        props["Уровень"] = {"select": {"name": level}}

    # ✅ Зарплаты как number
    if desired_salary:
        num = _to_number_or_none(desired_salary)
        if num is not None:
            props["Желаемая зарплата ($)"] = {"number": num}

    if min_salary:
        num = _to_number_or_none(min_salary)
        if num is not None:
            props["Минимальная зарплата ($)"] = {"number": num}

    if location:
        props["Локация"] = {
            "rich_text": [{"text": {"content": location}}]
        }

    # ✅ Формат работы как select
    if work_format:
        props["Формат работы"] = {"select": {"name": work_format}}

    # ✅ Дата последнего контакта как date
    if last_contact:
        iso = _to_notion_date_from_ddmmyyyy(last_contact)
        if iso:
            props["Дата последнего контакта"] = {"date": {"start": iso}}

    if cadence:
        props["Каденс (дні)"] = {
            "rich_text": [{"text": {"content": cadence}}]
        }

    if status:
        props["Статус"] = {"select": {"name": status}}

    if notes:
        props["Комментарий"] = {
            "rich_text": [{"text": {"content": notes}}]
        }

    return props


def notion_client_props(
    company,
    client_name,
    contact,
    position,
    fmt,
    direction,
    interest,
    notes,
    status,
    last_contact,
    cadence,
    tg_user,
):
    """
    Маппинг клиента в свойства Notion.
    """
    props = {
        "Компания": {"title": [{"text": {"content": company}}]},
        "Кто добавил": {"rich_text": [{"text": {"content": tg_user}}]},
        "Created": {"date": {"start": datetime.now(timezone.utc).isoformat()}},
    }

    if client_name:
        props["Имя клиента"] = {
            "rich_text": [{"text": {"content": client_name}}]
        }

    if contact:
        props["Контакт (LinkedIn / Email / Telegram)"] = {
            "rich_text": [{"text": {"content": contact}}]
        }

    if position:
        props["Должность"] = {
            "rich_text": [{"text": {"content": position}}]
        }

    if fmt:
        props["Формат (аутстафф / success fee)"] = {
            "select": {"name": fmt}
        }

    if direction:
        props["Направление (ML / Software / GenAI)"] = {
            "rich_text": [{"text": {"content": direction}}]
        }

    if interest:
        props["Интерес проявлен? (да/нет)"] = {
            "select": {"name": interest}
        }

    if notes:
        props["Комментарий"] = {
            "rich_text": [{"text": {"content": notes}}]
        }

    if last_contact:
        props["Последний контакт"] = {
            "rich_text": [{"text": {"content": last_contact}}]
        }

    if cadence:
        props["Каденс (дні)"] = {
            "rich_text": [{"text": {"content": cadence}}]
        }

    if status:
        props["Статус"] = {"select": {"name": status}}

    return props


# ✅ Notion bulk-archive helper (для delete_* команд)
def notion_archive_pages_by_filter(database_id: str, filter_body: dict) -> int:
    """
    Ищет страницы в базе Notion по фильтру и помечает их archived = true.
    Возвращает количество успешно заархивированных страниц.
    """
    if not NOTION_TOKEN or not database_id:
        return 0

    headers = {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": "2022-06-28",
        "Content-Type": "application/json",
    }

    url = f"https://api.notion.com/v1/databases/{database_id}/query"
    total = 0
    start_cursor = None

    while True:
        payload = {"filter": filter_body}
        if start_cursor:
            payload["start_cursor"] = start_cursor

        resp = requests.post(url, headers=headers, json=payload, timeout=7)
        if resp.status_code != 200:
            logging.warning(f"Notion query error: {resp.status_code} {resp.text}")
            break

        data = resp.json()
        results = data.get("results", [])
        if not results:
            break

        for page in results:
            page_id = page.get("id")
            if not page_id:
                continue
            r2 = requests.patch(
                f"https://api.notion.com/v1/pages/{page_id}",
                headers=headers,
                json={"archived": True},
                timeout=7,
            )
            if r2.status_code < 300:
                total += 1
            else:
                logging.warning(f"Notion archive error: {r2.status_code} {r2.text}")

        if not data.get("has_more"):
            break

        start_cursor = data.get("next_cursor")

    return total


# ── Sheets mappers ───────────────────────────────────────────────────────────
def safe_append_candidate_row(*args, **kwargs) -> bool:
    try:
        append_candidate_row(*args, **kwargs)
        return True
    except Exception as e:
        logging.warning(f"Google Sheets (candidates) append failed: {e}")
        return False


def safe_append_client_row(*args, **kwargs) -> bool:
    try:
        append_client_row(*args, **kwargs)
        return True
    except Exception as e:
        logging.warning(f"Google Sheets (clients) append failed: {e}")
        return False


def append_candidate_row(
    ws,
    timestamp,
    name,
    contacts,
    specialization,
    stack,
    level,
    status,
    desired_salary,
    min_salary,
    location,
    work_format,
    notes,
    added_by,
    last_contact,
    cadence,
):
    """
    Маппинг под структуру кандидатов:

    A  Имя кандидата
    B  Контакты (LinkedIn / Email / Telegram)
    C  Специализация
    D  Стек технологий
    E  Уровень
    F  Желаемая зарплата ($)
    G  Минимальная зарплата ($)
    H  Локация
    I  Формат работы
    J  Дата последнего контакта
    K  Каденс (дні)
    L  Фоллоу-ап 1 (дата)      (формула)
    M  Фоллоу-ап 2 (дата)      (формула)
    N  Фоллоу-ап 3 (дата)      (формула)
    O  Следующий фоллоу-ап     (формула)
    P  Статус
    Q  Клиент
    R  Ссылка на профиль PDF
    S  Комментарий
    T  Calendar Event ID
    U  Кто добавил
    V  Timestamp
    """
    row_len = 22  # A..V
    row = [""] * row_len

    mapping = {
        "name": 1,              # A
        "contacts": 2,          # B
        "specialization": 3,    # C
        "stack": 4,             # D
        "level": 5,             # E
        "desired_salary": 6,    # F
        "min_salary": 7,        # G
        "location": 8,          # H
        "work_format": 9,       # I
        "last_contact": 10,     # J
        "cadence": 11,          # K
        "status": 16,           # P
        "notes": 19,            # S
        "added_by": 21,         # U
        "timestamp": 22,        # V
    }

    row[mapping["name"] - 1] = name
    row[mapping["contacts"] - 1] = contacts
    row[mapping["specialization"] - 1] = specialization
    row[mapping["stack"] - 1] = stack
    row[mapping["level"] - 1] = level
    row[mapping["desired_salary"] - 1] = desired_salary
    row[mapping["min_salary"] - 1] = min_salary
    row[mapping["location"] - 1] = location
    row[mapping["work_format"] - 1] = work_format
    row[mapping["last_contact"] - 1] = last_contact
    row[mapping["cadence"] - 1] = cadence
    row[mapping["status"] - 1] = status
    row[mapping["notes"] - 1] = notes
    row[mapping["added_by"] - 1] = added_by
    row[mapping["timestamp"] - 1] = timestamp

    ws.append_row(row)


def append_client_row(
    ws,
    company,
    client_name,
    contact,
    position,
    fmt,
    direction,
    interest,
    notes,
    status,
    added_by,
    last_contact,
    cadence,
    timestamp,
):
    """
    Маппинг под структуру клиентов:

    A  Компания
    B  Имя клиента
    C  Контакт (LinkedIn / Email / Telegram)
    D  Должность
    E  Формат (аутстафф / success fee)
    F  Направление (ML / Software / GenAI)
    G  Интерес проявлен? (Yes/No)
    H  Комментарий
    I  Последний контакт
    J  Фоллоу-ап 1 (дата)     (формула)
    K  Фоллоу-ап 2 (дата)     (формула)
    L  Фоллоу-ап 3 (дата)     (формула)
    M  Каденс (дні)
    N  Следующий фоллоу-ап    (формула)
    O  Статус
    P  Ссылка на переписку
    Q  PDF кандидатов
    R  Calendar Event ID
    S  InterestRank
    T  Кто добавил
    U  Timestamp
    """
    row_len = 21  # A..U
    row = [""] * row_len

    mapping = {
        "company": 1,        # A
        "client_name": 2,    # B
        "contact": 3,        # C
        "position": 4,       # D
        "format": 5,         # E
        "direction": 6,      # F
        "interest": 7,       # G
        "notes": 8,          # H
        "last_contact": 9,   # I
        "cadence": 13,       # M
        "status": 15,        # O
        "added_by": 20,      # T
        "timestamp": 21,     # U
    }

    row[mapping["company"] - 1] = company
    row[mapping["client_name"] - 1] = client_name
    row[mapping["contact"] - 1] = contact
    row[mapping["position"] - 1] = position
    row[mapping["format"] - 1] = fmt
    row[mapping["direction"] - 1] = direction
    row[mapping["interest"] - 1] = interest
    row[mapping["notes"] - 1] = notes
    row[mapping["last_contact"] - 1] = last_contact
    row[mapping["cadence"] - 1] = cadence
    row[mapping["status"] - 1] = status
    row[mapping["added_by"] - 1] = added_by
    row[mapping["timestamp"] - 1] = timestamp

    ws.append_row(row)


# ── Handlers ─────────────────────────────────────────────────────────────────

@dp.message(Command(commands=["start", "help"]))
async def cmd_start(message: Message):
    if not user_allowed(message.from_user.id):
        return await message.answer("⛔️ Нет доступа.")

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="👤 Добавить кандидата",
                    switch_inline_query_current_chat="/add_candidate ; ; ; ; ; ; ; ; ; ; "
                )
            ],
            [
                InlineKeyboardButton(
                    text="🤝 Добавить клиента",
                    switch_inline_query_current_chat="/add_client ; ; ; ; ; ; ; ; "
                )
            ],
            [
                InlineKeyboardButton(
                    text="📅 Мои добавления сегодня",
                    switch_inline_query_current_chat="/today"
                )
            ],
            [
                InlineKeyboardButton(
                    text="📘 Помощь / Команды",
                    callback_data="qs_help"
                )
            ],
        ]
    )

    text = (
        "📘 Помощь / Команды\n\n"
        "1) Добавить кандидата:\n"
        "/add_candidate Имя; Контакты; Специализация; Стек; Уровень; Статус; "
        "Желаемая; Мин; Локация; Формат; [Комментарий]\n"
        "Пример:\n"
        "/add_candidate Andrii K.; https://www.linkedin.com/in/andrii-ml/; ML Engineer; ML/GenAI; Senior; replied; 6000; 4500; Германия, Берлин; Remote/Hybrid; Сильный прод ML, готов к созвону\n\n"
        "2) Массово добавить кандидатов:\n"
        "/add_candidates + список строк в таком же формате\n"
        "Пример:\n"
        "/add_candidates\n"
        "Andrii K.; https://www.linkedin.com/in/andrii-ml/; ML Engineer; ML/GenAI; Senior; replied; 6000; 4500; Германия, Берлин; Remote/Hybrid; Сильный прод ML, готов к созвону\n"
        "Ivan P.; https://www.linkedin.com/in/ivan-dev/; Backend Engineer; Python/Django; Middle; no_answer; 3000; 2500; Польша, Варшава; Remote; Хороший опыт в финтехе\n\n"
        "3) Добавить клиента:\n"
        "/add_client Компания; Имя клиента; Контакт; Должность; Формат; "
        "Направление; Интерес(Yes/No); [Комментарий]; [Статус]\n"
        "Пример:\n"
        "/add_client FintechCorp; Anna S.; https://www.linkedin.com/in/anna-hr/; HR Director; outstaff; ML; Yes; Ищут 2 ML инженеров; warm\n\n"
        "4) Массово добавить клиентов:\n"
        "/add_clients + список строк\n"
        "Пример:\n"
        "/add_clients\n"
        "FintechCorp; Anna S.; https://www.linkedin.com/in/anna-hr/; HR Director; outstaff; ML; Yes; Ищут 2 ML инженеров; warm\n"
        "ProductCo; John D.; https://www.linkedin.com/in/john-head-of-talent/; Head of Talent; success fee; Software; No; Пока просто познакомились; cold\n\n"
        "5) Удалить кандидата:\n"
        "/delete_candidate Имя\n"
        "Пример: /delete_candidate Andrii K.\n\n"
        "6) Удалить нескольких кандидатов:\n"
        "/delete_candidates Имя1; Имя2; Имя3\n"
        "Пример: /delete_candidates Andrii K.; Ivan P.; Maria L.\n\n"
        "7) Посмотреть свои добавления за сегодня:\n"
        "/today\n\n"
        "Все записи автоматически уходят в Google Sheets и (если нет ошибок) в Notion."
    )

    await message.answer(text, reply_markup=kb)


@dp.message(Command("add_candidate"))
async def add_candidate(message: Message):
    if not user_allowed(message.from_user.id):
        return await message.answer("⛔️ Нет доступа.")

    args = extract_args(message)
    if not args:
        return await message.answer(
            "Формат: /add_candidate Имя; Контакты; Специализация; Стек; "
            "Уровень; Статус; Желаемая зп; Мин зп; Локация; Формат; [Комментарий]"
        )

    parts = [p.strip() for p in args.split(";")]
    if len(parts) < 6:
        return await message.answer(
            "Нужно минимум 6 полей: Имя; Контакты; Специализация; Стек; "
            "Уровень; Статус; дальше поля опциональны."
        )

    name = parts[0]
    contacts = parts[1]
    specialization = parts[2]
    stack = parts[3]
    level = parts[4]
    status = parts[5]

    desired_salary = parts[6] if len(parts) > 6 else ""
    min_salary = parts[7] if len(parts) > 7 else ""
    location = parts[8] if len(parts) > 8 else ""
    work_format = parts[9] if len(parts) > 9 else ""
    notes = parts[10] if len(parts) > 10 else ""

    if status not in VALID_STATUSES:
        return await message.answer(
            f"Недопустимый статус: {status}\n"
            f"Разрешены: {', '.join(sorted(VALID_STATUSES))}"
        )

    timestamp = utcnow_str()
    last_contact = today_date_str()
    default_cadence = "2, 7, 14"
    added_by = f"{message.from_user.full_name} ({message.from_user.id})"

    # Google Sheets
    ok_sheet = safe_append_candidate_row(
        candidates_ws,
        timestamp,
        name,
        contacts,
        specialization,
        stack,
        level,
        status,
        desired_salary,
        min_salary,
        location,
        work_format,
        notes,
        added_by,
        last_contact,
        default_cadence,
    )

    # Notion
    ok_notion = notion_create_page(
        NOTION_CANDIDATES_DB,
        notion_candidate_props(
            name,
            contacts,
            specialization,
            stack,
            level,
            status,
            desired_salary,
            min_salary,
            location,
            work_format,
            last_contact,
            default_cadence,
            notes,
            added_by,
        ),
    )

    if ok_sheet and ok_notion:
        msg = "✅ Кандидат сохранён в Google Sheets и Notion."
    elif ok_sheet and not ok_notion:
        msg = "⚠️ Кандидат сохранён только в Google Sheets. В Notion произошла ошибка (см. логи)."
    elif not ok_sheet and ok_notion:
        msg = "⚠️ Кандидат сохранён только в Notion. В Google Sheets произошла ошибка."
    else:
        msg = "⛔️ Кандидата не удалось сохранить ни в Google Sheets, ни в Notion."

    await message.answer(msg)


# ✅ bulk add candidates
@dp.message(Command("add_candidates"))
async def add_candidates_bulk(message: Message):
    if not user_allowed(message.from_user.id):
        return await message.answer("⛔️ Нет доступа.")

    args = extract_args(message)
    if not args:
        return await message.answer(
            "Формат:\n"
            "/add_candidates\n"
            "Имя; Контакты; Спец; Стек; Уровень; Статус; Желаемая; Мин; Локация; Формат; [Комментарий]\n"
            "Имя2; ..."
        )

    lines = [l.strip() for l in args.split("\n") if l.strip()]
    if not lines:
        return await message.answer("Список пуст. Укажи строки с кандидатами.")

    added_by = f"{message.from_user.full_name} ({message.from_user.id})"
    added_sheet = 0
    added_notion = 0
    skipped = []

    for line in lines:
        parts = [p.strip() for p in line.split(";")]
        if len(parts) < 6:
            skipped.append((line, "меньше 6 полей"))
            continue

        name = parts[0]
        contacts = parts[1]
        specialization = parts[2]
        stack = parts[3]
        level = parts[4]
        status = parts[5]

        desired_salary = parts[6] if len(parts) > 6 else ""
        min_salary = parts[7] if len(parts) > 7 else ""
        location = parts[8] if len(parts) > 8 else ""
        work_format = parts[9] if len(parts) > 9 else ""
        notes = parts[10] if len(parts) > 10 else ""

        if not name:
            skipped.append((line, "нет имени"))
            continue
        if status not in VALID_STATUSES:
            skipped.append((line, f"некорректный статус '{status}'"))
            continue

        timestamp = utcnow_str()
        last_contact = today_date_str()
        default_cadence = "2, 7, 14"

        ok_sheet = safe_append_candidate_row(
            candidates_ws,
            timestamp,
            name,
            contacts,
            specialization,
            stack,
            level,
            status,
            desired_salary,
            min_salary,
            location,
            work_format,
            notes,
            added_by,
            last_contact,
            default_cadence,
        )
        if ok_sheet:
            added_sheet += 1

        ok_notion = notion_create_page(
            NOTION_CANDIDATES_DB,
            notion_candidate_props(
                name,
                contacts,
                specialization,
                stack,
                level,
                status,
                desired_salary,
                min_salary,
                location,
                work_format,
                last_contact,
                default_cadence,
                notes,
                added_by,
            ),
        )
        if ok_notion:
            added_notion += 1

    msg = (
        f"✅ Кандидаты: сохранено в Google Sheets — {added_sheet}, "
        f"в Notion — {added_notion}."
    )
    if skipped:
        details = "\n".join(f"- {line} ({reason})" for line, reason in skipped[:10])
        msg += f"\n⚠️ Пропущено строк: {len(skipped)}.\n{details}"
        if len(skipped) > 10:
            msg += "\n... (часть пропусков скрыта)"
    await message.answer(msg)


@dp.message(Command("add_client"))
async def add_client(message: Message):
    if not user_allowed(message.from_user.id):
        return await message.answer("⛔️ Нет доступа.")

    args = extract_args(message)
    if not args:
        return await message.answer(
            "Формат: /add_client Компания; Имя клиента; Контакт; Должность; "
            "Формат; Направление; Интерес(Yes/No); [Комментарий]; [Статус]"
        )

    parts = [p.strip() for p in args.split(";")]

    if len(parts) < 7:
        return await message.answer(
            "Нужно минимум 7 полей: Компания; Имя клиента; Контакт; "
            "Должность; Формат; Направление; Интерес(Yes/No)"
        )

    company = parts[0]
    client_name = parts[1]
    contact = parts[2]
    position = parts[3]
    fmt = parts[4]
    direction = parts[5]
    interest = parts[6]
    notes = parts[7] if len(parts) > 7 else ""
    status = parts[8] if len(parts) > 8 else ""

    last_contact = today_date_str()
    default_cadence = "2, 7, 14"
    timestamp = utcnow_str()
    added_by = f"{message.from_user.full_name} ({message.from_user.id})"

    ok_sheet = safe_append_client_row(
        clients_ws,
        company,
        client_name,
        contact,
        position,
        fmt,
        direction,
        interest,
        notes,
        status,
        added_by,
        last_contact,
        default_cadence,
        timestamp,
    )

    ok_notion = notion_create_page(
        NOTION_CLIENTS_DB,
        notion_client_props(
            company,
            client_name,
            contact,
            position,
            fmt,
            direction,
            interest,
            notes,
            status,
            last_contact,
            default_cadence,
            added_by,
        ),
    )

    if ok_sheet and ok_notion:
        msg = "✅ Клиент сохранён в Google Sheets и Notion."
    elif ok_sheet and not ok_notion:
        msg = "⚠️ Клиент сохранён только в Google Sheets. В Notion произошла ошибка."
    elif not ok_sheet and ok_notion:
        msg = "⚠️ Клиент сохранён только в Notion. В Google Sheets произошла ошибка."
    else:
        msg = "⛔️ Клиента не удалось сохранить ни в Google Sheets, ни в Notion."

    await message.answer(msg)


# ✅ bulk add clients
@dp.message(Command("add_clients"))
async def add_clients_bulk(message: Message):
    if not user_allowed(message.from_user.id):
        return await message.answer("⛔️ Нет доступа.")

    args = extract_args(message)
    if not args:
        return await message.answer(
            "Формат:\n"
            "/add_clients\n"
            "Компания; Имя; Контакт; Должность; Формат; Направление; Интерес; [Комментарий]; [Статус]\n"
            "Компания2; ..."
        )

    lines = [l.strip() for l in args.split("\n") if l.strip()]
    if not lines:
        return await message.answer("Список пуст. Укажи строки с клиентами.")

    added_by = f"{message.from_user.full_name} ({message.from_user.id})"
    added_sheet = 0
    added_notion = 0
    skipped = []

    for line in lines:
        parts = [p.strip() for p in line.split(";")]
        if len(parts) < 7:
            skipped.append((line, "меньше 7 полей"))
            continue

        company = parts[0]
        client_name = parts[1]
        contact = parts[2]
        position = parts[3]
        fmt = parts[4]
        direction = parts[5]
        interest = parts[6]
        notes = parts[7] if len(parts) > 7 else ""
        status = parts[8] if len(parts) > 8 else ""

        if not company or not client_name:
            skipped.append((line, "нет компании или имени клиента"))
            continue

        last_contact = today_date_str()
        default_cadence = "2, 7, 14"
        timestamp = utcnow_str()

        ok_sheet = safe_append_client_row(
            clients_ws,
            company,
            client_name,
            contact,
            position,
            fmt,
            direction,
            interest,
            notes,
            status,
            added_by,
            last_contact,
            default_cadence,
            timestamp,
        )
        if ok_sheet:
            added_sheet += 1

        ok_notion = notion_create_page(
            NOTION_CLIENTS_DB,
            notion_client_props(
                company,
                client_name,
                contact,
                position,
                fmt,
                direction,
                interest,
                notes,
                status,
                last_contact,
                default_cadence,
                added_by,
            ),
        )
        if ok_notion:
            added_notion += 1

    msg = (
        f"✅ Клиенты: сохранено в Google Sheets — {added_sheet}, "
        f"в Notion — {added_notion}."
    )
    if skipped:
        details = "\n".join(f"- {line} ({reason})" for line, reason in skipped[:10])
        msg += f"\n⚠️ Пропущено строк: {len(skipped)}.\n{details}"
        if len(skipped) > 10:
            msg += "\n... (часть пропусков скрыта)"

    await message.answer(msg)


@dp.message(Command("delete_candidate"))
async def delete_candidate(message: Message):
    if not user_allowed(message.from_user.id):
        return await message.answer("⛔️ Нет доступа.")

    args = extract_args(message)
    if not args:
        return await message.answer("Формат: /delete_candidate Имя кандидата")

    name = args.strip()
    if not name:
        return await message.answer("Формат: /delete_candidate Имя кандидата")

    # Google Sheets
    rows = candidates_ws.get_all_values()
    to_delete = []
    for idx, row in enumerate(rows[1:], start=2):
        if len(row) > 0 and row[0].strip().lower() == name.lower():
            to_delete.append(idx)

    for row_index in reversed(to_delete):
        candidates_ws.delete_rows(row_index)

    # Notion
    notion_deleted = 0
    if NOTION_CANDIDATES_DB:
        filter_body = {
            "property": "Имя кандидата",
            "title": {"equals": name},
        }
        notion_deleted = notion_archive_pages_by_filter(
            NOTION_CANDIDATES_DB, filter_body
        )

    if not to_delete and notion_deleted == 0:
        return await message.answer(f"Кандидаты с именем '{name}' не найдены.")

    await message.answer(
        f"🗑 Удалено кандидатов с именем '{name}': "
        f"{len(to_delete)} в Google Sheets, {notion_deleted} в Notion."
    )


@dp.message(Command("delete_candidates"))
async def delete_candidates(message: Message):
    if not user_allowed(message.from_user.id):
        return await message.answer("⛔️ Нет доступа.")

    args = extract_args(message)
    if not args:
        return await message.answer(
            "Формат: /delete_candidates Имя1; Имя2; Имя3"
        )

    names = [n.strip() for n in args.split(";") if n.strip()]
    if not names:
        return await message.answer(
            "Формат: /delete_candidates Имя1; Имя2; Имя3"
        )

    name_lowers = [n.lower() for n in names]

    # Google Sheets
    rows = candidates_ws.get_all_values()
    to_delete = []
    for idx, row in enumerate(rows[1:], start=2):
        if not row:
            continue
        candidate_name = (row[0] or "").strip().lower()
        if candidate_name in name_lowers:
            to_delete.append(idx)

    for row_index in reversed(to_delete):
        candidates_ws.delete_rows(row_index)

    # Notion
    total_notion_deleted = 0
    if NOTION_CANDIDATES_DB:
        for name in names:
            filter_body = {
                "property": "Имя кандидата",
                "title": {"equals": name},
            }
            total_notion_deleted += notion_archive_pages_by_filter(
                NOTION_CANDIDATES_DB, filter_body
            )

    if not to_delete and total_notion_deleted == 0:
        return await message.answer(
            f"По указанным именам ничего не найдено: {', '.join(names)}"
        )

    await message.answer(
        f"🗑 Массовое удаление завершено.\n"
        f"Google Sheets: удалено строк — {len(to_delete)}.\n"
        f"Notion: заархивировано страниц — {total_notion_deleted}."
    )


@dp.message(Command("today"))
async def today_cmd(message: Message):
    if not user_allowed(message.from_user.id):
        return await message.answer("⛔️ Нет доступа.")

    now_utc = datetime.now(timezone.utc)
    kyiv_date = (now_utc + timedelta(hours=3)).date()
    tg_id = str(message.from_user.id)

    cand_rows = candidates_ws.get_all_values()
    items = []

    for row in cand_rows[1:]:
        if len(row) < 22:
            continue
        ts = row[21]  # V: Timestamp
        try:
            dt = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
        except Exception:
            continue

        added_by = row[20] if len(row) > 20 else ""
        if (dt + timedelta(hours=3)).date() == kyiv_date and tg_id in added_by:
            name = row[0] if len(row) > 0 else "?"
            specialization = row[2] if len(row) > 2 else "?"
            level = row[4] if len(row) > 4 else "?"
            status = row[15] if len(row) > 15 else "?"
            items.append(f"👤 {name} ({specialization}, {level}) [{status}]")

    if not items:
        return await message.answer("Сегодня вы не добавляли кандидатов.")

    await message.answer(
        "📅 Ваши сегодняшние кандидаты:\n" + "\n".join(f"- {x}" for x in items)
    )


@dp.callback_query(F.data == "qs_help")
async def qs_help_callback(callback_query: CallbackQuery):
    if not user_allowed(callback_query.from_user.id):
        return await callback_query.answer("Нет доступа", show_alert=True)

    help_text = (
        "📘 Помощь / Команды\n\n"
        "1) Добавить кандидата:\n"
        "/add_candidate Имя; Контакты; Специализация; Стек; Уровень; Статус; "
        "Желаемая; Мин; Локация; Формат; [Комментарий]\n"
        "Пример:\n"
        "/add_candidate Andrii K.; https://www.linkedin.com/in/andrii-ml/; ML Engineer; ML/GenAI; Senior; replied; 6000; 4500; Германия, Берлин; Remote/Hybrid; Сильный прод ML, готов к созвону\n\n"
        "2) Массово добавить кандидатов:\n"
        "/add_candidates + список строк в таком же формате\n"
        "Пример:\n"
        "/add_candidates\n"
        "Andrii K.; https://www.linkedin.com/in/andrii-ml/; ML Engineer; ML/GenAI; Senior; replied; 6000; 4500; Германия, Берлин; Remote/Hybrid; Сильный прод ML, готов к созвону\n"
        "Ivan P.; https://www.linkedin.com/in/ivan-dev/; Backend Engineer; Python/Django; Middle; no_answer; 3000; 2500; Польша, Варшава; Remote; Хороший опыт в финтехе\n\n"
        "3) Добавить клиента:\n"
        "/add_client Компания; Имя клиента; Контакт; Должность; Формат; "
        "Направление; Интерес(Yes/No); [Комментарий]; [Статус]\n"
        "Пример:\n"
        "/add_client FintechCorp; Anna S.; https://www.linkedin.com/in/anna-hr/; HR Director; outstaff; ML; Yes; Ищут 2 ML инженеров; warm\n\n"
        "4) Массово добавить клиентов:\n"
        "/add_clients + список строк\n"
        "Пример:\n"
        "/add_clients\n"
        "FintechCorp; Anna S.; https://www.linkedin.com/in/anna-hr/; HR Director; outstaff; ML; Yes; Ищут 2 ML инженеров; warm\n"
        "ProductCo; John D.; https://www.linkedin.com/in/john-head-of-talent/; Head of Talent; success fee; Software; No; Пока просто познакомились; cold\n\n"
        "5) Удалить кандидата:\n"
        "/delete_candidate Имя\n"
        "Пример: /delete_candidate Andrii K.\n\n"
        "6) Удалить нескольких кандидатов:\n"
        "/delete_candidates Имя1; Имя2; Имя3\n"
        "Пример: /delete_candidates Andrii K.; Ivan P.; Maria L.\n\n"
        "7) Посмотреть свои добавления за сегодня:\n"
        "/today\n\n"
        "Все записи автоматически уходят в Google Sheets и (если нет ошибок) в Notion."
    )

    await callback_query.answer()
    await callback_query.message.answer(help_text)


# ── Запуск ───────────────────────────────────────────────────────────────────
async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
