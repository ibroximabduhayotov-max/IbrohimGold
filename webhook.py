import os
import re
import json
import time
import html
import base64
import random
import struct
import zlib
import asyncio
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    WebAppInfo,
    MenuButtonWebApp,
    CallbackQuery,
)

BOT_TOKEN = os.getenv("BOT_TOKEN")
APP_URL = "https://ibrohim-gold-dayx.vercel.app"
HTML_PATH = Path(__file__).parent.parent / "app.html"

REDIS_URL = (
    os.getenv("KV_REST_API_URL")
    or os.getenv("STORAGE_REST_API_URL")
    or os.getenv("UPSTASH_REDIS_REST_URL")
)
REDIS_TOKEN = (
    os.getenv("KV_REST_API_TOKEN")
    or os.getenv("STORAGE_REST_API_TOKEN")
    or os.getenv("UPSTASH_REDIS_REST_TOKEN")
)

TZ_TASHKENT = timezone(timedelta(hours=5))
NO_CACHE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
}

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
app = FastAPI()

_ICON_CACHE: bytes | None = None
_RATES_CACHE: dict | None = None


# ── Redis ─────────────────────────────────────────────────────────────────────

def _redis_cmd_sync(cmd: list):
    if not REDIS_URL or not REDIS_TOKEN:
        return None
    req = urllib.request.Request(
        REDIS_URL,
        data=json.dumps(cmd).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {REDIS_TOKEN}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
        return payload.get("result")


async def redis_get(key: str):
    return await asyncio.to_thread(_redis_cmd_sync, ["GET", key])


async def redis_set(key: str, value: str, ex: int | None = None):
    cmd = ["SET", key, value]
    if ex:
        cmd.extend(["EX", str(int(ex))])
    return await asyncio.to_thread(_redis_cmd_sync, cmd)


async def redis_del(key: str):
    return await asyncio.to_thread(_redis_cmd_sync, ["DEL", key])


# ── Wallet State ──────────────────────────────────────────────────────────────

def default_wallet_state(wallet_key: str) -> dict:
    return {
        "walletKey": wallet_key,
        "lang": "ru",
        "updatedAt": int(time.time() * 1000),
        "hideBal": False,
        "rates": {"UZS": 1, "USD": 12138.78, "RUB": 146.66, "EUR": 13146.00},
        "rateMeta": {
            "USD": {"diff": "0", "date": ""},
            "EUR": {"diff": "0", "date": ""},
            "RUB": {"diff": "0", "date": ""},
        },
        "accounts": [
            {"id": "a1", "name": "Наличные UZS", "cur": "UZS", "init": 0, "on": True},
            {"id": "a2", "name": "Карта UZS", "cur": "UZS", "init": 0, "on": True},
            {"id": "a3", "name": "Наличные USD", "cur": "USD", "init": 0, "on": True},
            {"id": "a4", "name": "Наличные RUB", "cur": "RUB", "init": 0, "on": True},
        ],
        "txs": [],
        "debts": [],
        "deletedIds": [],
        "goals": [],
        "planned": [],
        "loyalty": [],
        "budget": 0,
    }


def generate_wallet_key() -> str:
    return f"GF-{random.randint(1000, 9999)}-{random.randint(1000, 9999)}"


async def get_or_create_tg_wallet_key(tg_id: int | str) -> str:
    tg_map_key = f"gf:tg:{tg_id}"
    existing = await redis_get(tg_map_key)
    if existing and str(existing).startswith("GF-"):
        return str(existing)
    for _ in range(8):
        candidate = generate_wallet_key()
        if not await redis_get(f"gf:wallet:{candidate}"):
            await redis_set(tg_map_key, candidate)
            await redis_set(
                f"gf:wallet:{candidate}",
                json.dumps(default_wallet_state(candidate), ensure_ascii=False),
            )
            return candidate
    fallback = generate_wallet_key()
    await redis_set(tg_map_key, fallback)
    return fallback


async def load_wallet(wallet_key: str) -> dict:
    raw = await redis_get(f"gf:wallet:{wallet_key}")
    if raw:
        try:
            data = json.loads(raw)
            data["walletKey"] = wallet_key
            data.setdefault("deletedIds", [])
            data.setdefault("txs", [])
            data.setdefault("debts", [])
            data.setdefault("goals", [])
            data.setdefault("accounts", default_wallet_state(wallet_key)["accounts"])
            return data
        except Exception:
            pass
    fresh = default_wallet_state(wallet_key)
    await redis_set(f"gf:wallet:{wallet_key}", json.dumps(fresh, ensure_ascii=False))
    return fresh


async def save_wallet(wallet_key: str, data: dict, existing: dict | None = None) -> dict:
    del_set = set(str(x) for x in data.get("deletedIds", []))
    if existing:
        del_set.update(str(x) for x in existing.get("deletedIds", []))
        active_ids = {str(t.get("id")) for t in data.get("txs", [])} | {
            str(d.get("id")) for d in data.get("debts", [])
        }
        existing_ids = {str(t.get("id")) for t in existing.get("txs", [])} | {
            str(d.get("id")) for d in existing.get("debts", [])
        }
        if int(data.get("updatedAt") or 0) >= int(existing.get("updatedAt") or 0):
            restored = active_ids - existing_ids
            del_set -= restored

    live_credit_ids = {
        f"cd_{a.get('id')}" for a in data.get("accounts", []) if a.get("kind") == "credit"
    }
    del_set -= live_credit_ids
    data["deletedIds"] = list(del_set)[-500:]
    data["txs"] = [t for t in data.get("txs", []) if str(t.get("id")) not in del_set]
    data["debts"] = [
        d for d in data.get("debts", [])
        if str(d.get("id")) in live_credit_ids or str(d.get("id")) not in del_set
    ]
    data["walletKey"] = wallet_key

    prev_ts = max(
        int(data.get("updatedAt") or 0),
        int((existing or {}).get("updatedAt") or 0),
    )
    now_ms = int(time.time() * 1000)
    data["updatedAt"] = max(now_ms, prev_ts + 1)

    await redis_set(f"gf:wallet:{wallet_key}", json.dumps(data, ensure_ascii=False))
    return data


# ── Helpers ───────────────────────────────────────────────────────────────────

def is_credit_acc(a: dict | None) -> bool:
    return bool(a and a.get("kind") == "credit")


def is_credit_debt(d: dict | None) -> bool:
    return bool(d and (d.get("isCredit") or str(d.get("id", "")).startswith("cd_")))


def _norm_dir(d_dir: str | None) -> str:
    if d_dir in ("in", "owe"):
        return "in"
    return "out"


def get_debt_name(d: dict) -> str:
    return str(d.get("person") or d.get("name") or "").strip()


def get_debt_cur(d: dict, accounts: list[dict] | None = None) -> str:
    if accounts and d.get("accId"):
        acc = next((a for a in accounts if str(a.get("id")) == str(d.get("accId"))), None)
        if acc and acc.get("cur"):
            return str(acc["cur"])
    return str(d.get("cur") or d.get("accCur") or "UZS")


def get_debt_orig_and_rem(d: dict) -> tuple[float, float, float]:
    """Returns (orig, paid, remaining) supporting both v5.9+ (origAmount/amount=rem) and legacy (amount/paid)."""
    if "origAmount" in d:
        rem = max(0.0, float(d.get("amount") or 0))
        orig = max(rem, float(d.get("origAmount") or rem))
        paid = max(0.0, round(orig - rem, 2))
        return orig, paid, rem
    orig = max(0.0, float(d.get("amount") or 0))
    paid = max(0.0, float(d.get("paid") or 0))
    rem = max(0.0, round(orig - paid, 2))
    return orig, paid, rem


def h(val: object) -> str:
    return html.escape(str(val or ""), quote=False)


def fmt_num(n: float) -> str:
    return f"{round(float(n or 0)):,}".replace(",", " ")


def now_tashkent_str() -> str:
    return datetime.now(TZ_TASHKENT).strftime("%Y-%m-%dT%H:%M")


def normalize_text(text: str) -> str:
    return re.sub(r"[‘’ʻʼ`´]", "'", text.strip())


def _next_id(wallet: dict, offset: int = 0) -> int:
    used = {str(t.get("id")) for t in wallet.get("txs", [])}
    used.update(str(d.get("id")) for d in wallet.get("debts", []))
    for d in wallet.get("debts", []):
        for ev in d.get("history", []) or []:
            used.add(str(ev.get("id")))
    cand = int(time.time() * 1000) + offset
    while str(cand) in used:
        cand += 1
    return cand


def _parse_amount(num_raw: str, mult_raw: str = "") -> float:
    s = num_raw.replace(" ", "")
    if "," in s and "." in s:
        if s.rfind(".") > s.rfind(","):
            s = s.replace(",", "")
        else:
            s = s.replace(".", "").replace(",", ".")
    elif re.match(r"^\d{1,3}([.,]\d{3})+$", s):
        s = re.sub(r"[.,]", "", s)
    else:
        s = s.replace(",", ".")
    val = float(s)
    m = (mult_raw or "").lower().strip()
    if m:
        if re.match(r"^(млн|mln|миллион|million|лям)", m):
            val *= 1_000_000.0
        else:
            val *= 1_000.0
    return val


def _extract_amount_and_currency(
    raw_text: str,
) -> tuple[float | None, str | None, bool, tuple[int, int]]:
    amt_field = re.search(
        r"(?:Сумма|Summa|Miqdor)\s*:\s*(\d{1,3}(?:[\s.,]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)",
        raw_text,
        re.IGNORECASE,
    )
    low = raw_text.lower()
    is_bank_notif = bool(
        re.search(
            r"\b(?:spisanie|списание|oplata|оплата|platezh|платеж|платёж|pokupka|покупка|xarid|to'lov|tolov|chiqim|kirim|popolnenie|пополнение|zachislenie|зачисление|kirimi|uzcard|humo|visauzum|card|karta|карта|balans|ostatok|остаток|доступно|qoldiq|miqdor|summa|сумма)\b",
            low,
        )
        and (":" in raw_text or "*" in raw_text)
    )

    if amt_field:
        num_val = _parse_amount(amt_field.group(1))
        span = amt_field.span()
    else:
        no_bal = re.sub(
            r"(?:Остаток|Qoldiq|Баланс|Balans|Доступно)\s*:?\s*\d[\d\s.,]*",
            " ",
            raw_text,
            flags=re.IGNORECASE,
        )
        sanitized = re.sub(r"\*{1,4}\d{4}", " ", no_bal)
        sanitized = re.sub(r"\b\d{1,2}\.\d{1,2}\.\d{2,4}\b", " ", sanitized)
        sanitized = re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", " ", sanitized)
        m = re.search(
            r"(?<!\d)(\d{1,3}(?:[\s.,]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)\s*"
            r"(млн\.?|mln\.?|миллион\w*|million\w*|лям\w*|к|k|тыс\.?|тысяч[иа]?|тыщ\w*|ming|минг)?(?=$|\s|[^\w])",
            sanitized,
            re.IGNORECASE,
        )
        if not m:
            num_val = None
            span = (0, 0)
        else:
            num_val = _parse_amount(m.group(1), m.group(2) or "")
            span = (0, 0)

    if num_val is not None and num_val <= 0:
        num_val = None

    explicit_cur = None
    if re.search(r"\$|\b(?:usd|доллар\w*|бакс\w*|dollar\w*)\b", low):
        explicit_cur = "USD"
    elif re.search(r"€|\b(?:eur|евро|euro)\b", low):
        explicit_cur = "EUR"
    elif re.search(r"₽|\b(?:rub|рубл\w*|ruble\w*)\b", low):
        explicit_cur = "RUB"
    elif re.search(r"\b(?:uzs|сум\w*|so'm|som|сўм)\b", low):
        explicit_cur = "UZS"

    return num_val, explicit_cur, is_bank_notif, span


def choose_account(
    accounts: list[dict],
    cur: str,
    raw_text: str,
    is_bank_notif: bool = False,
) -> dict:
    low = raw_text.lower()
    card_match = re.search(r"\*{1,4}(\d{4})", raw_text)
    card_last4 = card_match.group(1) if card_match else ""

    want_card = is_bank_notif or bool(
        re.search(
            r"\b(?:карт\w*|на карт\w*|с карт\w*|uzcard|humo|visa|mastercard|безнал\w*|терминал\w*|karta|kartaga|kartadan|card|uzum\s*bank|hamkor\w*|tbc)\b",
            low,
        )
    )
    want_cash = bool(
        re.search(r"\b(?:налич\w*|кеш|кэш|нал|naqd|нақд|cash)\b", low)
    ) and not is_bank_notif

    if card_last4:
        for a in accounts:
            if card_last4 in a.get("name", ""):
                return a

    for a in accounts:
        aname = a.get("name", "").lower()
        if a.get("cur") == cur:
            if want_cash and ("налич" in aname or "naqd" in aname or "cash" in aname):
                return a
            if want_card and any(
                k in aname
                for k in ("карт", "uzcard", "humo", "visa", "hamkor", "tez", "uzum", "tbc", "card")
            ):
                return a

    for a in accounts:
        if a.get("cur") == cur:
            return a

    return accounts[0] if accounts else {"id": "a1", "name": "Наличные UZS", "cur": cur}


# ── Categories (All Expense & Income Categories; NO Goals) ────────────────────

EXPENSE_CAT_RULES = [
    (
        "🤲",
        "Пожертвования",
        r"\b(?:пожертвован\w*|закят\w*|закот\w*|закат\w*|zakot|zakat|садака|садақа|sadaqa|эхсон|эҳсон|ehson|exson|фитр|fitr|хайрия|xayriya|hayriya|благотворит\w*|милостын\w*|донат\w*|donat\w*|charity|donation)\b",
    ),
    (
        "📱",
        "Связь и подписки",
        r"\b(?:яндекс\s*(?:плюс|подписк\w*|музык\w*|станц\w*)|yandex\s*(?:plus|sub|music)|кинопоиск|kinopoisk|netflix|нетфликс|абонент\w*|подписк\w*|тариф\w*|симк\w*|сим[\s-]*карт\w*|связь|мобил\w*\s*(?:связ\w*|интернет\w*)?|beeline|билайн|ucell|юселл|uzmobile|узмобайл|mobiuz|мобиуз|humans|хьюманс|perfectum|вайфай|wi-?fi|интернет\w*|узонлайн|uzonline|sarkor|turon|comnet|youtube\s*prem\w*|ютуб\s*прем\w*|spotify|спотифай|apple\s*music|telegram\s*prem\w*|телеграм\s*прем\w*|тг\s*прем\w*|icloud|chatgpt|gpt|gemini|claude|adguard|vpn|впн|paynet|пайнет|баланс\s*(?:телефон\w*|сим\w*|номер\w*))\b",
    ),
    (
        "🎓",
        "Учёба",
        r"\b(?:контракт\w*|kontrakt|контакт\s+(?:за\s+)?уч[её]б\w*|учеб\w*|учёб\w*|o'qish|oqish|ўқиш|универ\w*|институт\w*|академи\w*|репетитор\w*|курс\w*|kurs\w*|книг\w*|kitob\w*|китоб\w*|тетрад\w*|daftar\w*|дафтар\w*|ручк\w*|ruchka|карандаш\w*|qalam|блокнот\w*|канцтовар\w*|распечатк\w*|ксерокс\w*|семинар\w*|tuition|university|course|study|books?)\b",
    ),
    (
        "🇨🇳",
        "Китай и Карго",
        r"\b(?:кита[йяею]\w*|xitoy|хитой|china|карго|kargo|cargo|pinduoduo|пиндуодуо|pdd|taobao|таобао|1688|poizon|пойзон|dewu|aliexpress|алиэкспресс|temu|тему|shein|wildberries|wb|ozon|озон|посылк\w*|posilka|tez_?china|доставк\w*\s+(?:вес\w*|кита\w*|карго|товар\w*))\b",
    ),
    (
        "👕",
        "Одежда",
        r"\b(?:одежд\w*|обув\w*|куртк\w*|пуховик\w*|пальто|кроссовк\w*|кеды|ботинк\w*|туфл\w*|тапочк\w*|брюк\w*|штан\w*|джинс\w*|рубашк\w*|футболк\w*|поло|худи|свитшот\w*|свитер\w*|кофт\w*|костюм\w*|пиджак\w*|ремен\w*|шапк\w*|кепк\w*|перчатк\w*|шарф\w*|носк\w*|бель[её]|kiyim|кийим|oyoq\s*kiyim|krossovka|shim|ko'ylak|koylak|kurtka|futbolka|jinsi|paypoq|clothes|shoes|jacket|sneakers|shirt|pants|wear)\b",
    ),
    (
        "🚕",
        "Транспорт",
        r"\b(?:такси|taxi|яндекс(?:\s*го|\s*такси)?|yandex(?:\s*go|\s*taxi)?|uklon|my\s*taxi|метро|metro|автобус\w*|avtobus\w*|маршрутк\w*|bus|atto|атто|toshshahartrans|бензин\w*|benzin|проезд\w*|транспорт\w*|дорог\w*|yo'l|yol|йўл|парковк\w*|заправк\w*|мойк\w*\s*авто|штраф\w*|метан|пропан|авиабилет\w*|билет\w*|поезд\w*|самол[её]т\w*|fuel|transport)\b",
    ),
    (
        "🍔",
        "Еда",
        r"\b(?:еда|еду|обед\w*|ужин\w*|завтрак\w*|перекус\w*|ланч\w*|кофе|kofe|кафе|ресторан\w*|столов\w*|чайхан\w*|choyxona|фастфуд|продукт\w*|базар\w*|bozor|бозор|рынок|хлеб\w*|нон|non|леп[её]шк\w*|напит\w*|вода|воды|сув|suv|кол[ауы]|пепси|pepsi|fanta|сок\w*|чай|шаурм\w*|лаваш|донер\w*|плов\w*|ош|osh|самс\w*|сомс\w*|somsa|лагман\w*|lag'?mon|манты|шашлык\w*|шурп\w*|бургер\w*|пицц\w*|торт\w*|сладост\w*|шоколад\w*|морожен\w*|фрукт\w*|овощ\w*|мяс\w*|куриц\w*|молок\w*|яйц\w*|сыр|масл\w*|рис|сахар\w*|колбас\w*|ovqat|овқат|tushlik|nonushta|ichimlik|korzinka|корзинка|makro|макро|havas|хавас|baraka|барака|safia|сафия|evos|эвос|oqtepa|октепа|bellissimo|kfc|кфс|feed\s*up|les\s*ailes|max\s*way|street\s*77|dodo|food|lunch|dinner|breakfast|coffee|grocery|groceries|cafe|restaurant|burger|pizza|plov|water)\b",
    ),
    (
        "🏠",
        "Дом",
        r"\b(?:дом|дома|дому|домом|квартир\w*|аренд\w*|ijara|ижара|квартплат\w*|коммунал\w*|kommunal|свет|электрич\w*|tok|газ|gaz|отоплен\w*|жкх|ремонт\w*|мебел\w*|mebel|посуд\w*|хозтовар\w*|бытов\w*\s*хими\w*|порошок|мыло|шампун\w*|салфетк\w*|уборк\w*|uy|уй|rent|home|house|utilities|furniture|cleaning)\b",
    ),
    (
        "💇‍♂️",
        "Уход и спорт",
        r"\b(?:стрижк\w*|парикмах\w*|барбер\w*|sartarosh|barber|haircut|массаж|спортзал|спорт\w*|зал|фитнес|gym|тренировк\w*|бассейн\w*|спа|spa|косметик\w*|парфюм|духи|маникюр|уход|fitness|workout|sport)\b",
    ),
    (
        "💊",
        "Здоровье",
        r"\b(?:аптек\w*|aptek\w*|dorixona|дорихона|лекарств\w*|таблетк\w*|витамин\w*|dori|дори|врач\w*|доктор\w*|shifokor|больниц\w*|клиник\w*|поликлиник\w*|анализ\w*|узи|мрт|стоматолог\w*|зубн\w*|зуб\w*|tish|очки|линз\w*|здоров\w*|salomatlik|pharmacy|medicine|doctor|hospital|dentist|health|clinic)\b",
    ),
    (
        "💳",
        "Оплата долга",
        r"\b(?:кредит\w*|рассрочк\w*|насия|nasiya|ипотек\w*|uzum\s*nasiya|alif\s*nasiya|alif\s*shop|погашен\w*\s*кредит\w*)\b",
    ),
    (
        "🛍",
        "Покупки",
        r"\b(?:покупк\w*|магазин\w*|magazin|do'kon|dokon|дўкон|маркет|техник\w*|телефон\w*|айфон|iphone|чехол\w*|зарядк\w*|наушник\w*|ноутбук\w*|компьютер\w*|гаджет\w*|парфюм|духи|косметик\w*|стрижк\w*|парикмах\w*|барбер\w*|sartarosh|подар\w*|sovg'a|sovga|совға|цветы|игрушк\w*|uzum\s*market|узум\s*маркет|yandex\s*market|яндекс\s*маркет|olx|олх|xarid|харид|shopping|shop|store|phone|electronics|barber|haircut|gift)\b",
    ),
]

INCOME_CAT_RULES = [
    ("💸", "Кешбэк", r"\b(?:к[еэ]шб[еэ]к\w*|cashback|keshbek|кешбек)\b"),
    ("💼", "Зарплата", r"\b(?:зарплат\w*|зп|оклад\w*|получк\w*|oylik|ойлик|ish\s*haqi|маош|salary|wage|paycheck)\b"),
    ("🤝", "Аванс", r"\b(?:аванс\w*|avans|предоплат\w*)\b"),
    (
        "💰",
        "Продажи",
        r"\b(?:продаж\w*|продал\w*|выручк\w*|комисси\w*|процент\w*|бонус\w*\s+с\s+продаж\w*|фриланс\w*|freelance|подработк\w*|шабашк\w*|sotdim|sotuv|сотув|сотувдан|клиент\w*\s+оплат\w*|оплатил\w*\s+заказ\w*|sale|sold)\b",
    ),
    (
        "🎁",
        "Подарок",
        r"\b(?:подарил\w*|в\s*подарок|получил\w*\s*подарок|подарок\s+от|sovg'a\s*berishdi|gift\s*from|received\s*gift)\b",
    ),
    ("↩️", "Возврат", r"\b(?:возврат\w*|вернул\w*\s+за|отмен\w*\s+заказ\w*|refund|qaytarish)\b"),
]

ALLOWED_EXP_CATS = {cat: ico for ico, cat, _ in EXPENSE_CAT_RULES} | {
    "Прочее": "🧩",
    "Выдача долга": "📤",
    "Оплата долга": "💳",
}
ALLOWED_INC_CATS = {cat: ico for ico, cat, _ in INCOME_CAT_RULES} | {
    "Другое": "✨",
    "Взял в долг": "🤲",
    "Возврат долга": "📥",
}


def _detect_subcat(cat: str, low: str) -> str:
    if cat == "Пожертвования":
        if re.search(r"закят|закот|закат|zakot|zakat", low):
            return "Закят (Zakot)"
        if re.search(r"фитр|fitr", low):
            return "Фитр-садака (Fitr)"
        if re.search(r"садака|садақа|sadaqa", low):
            return "Садака (Sadaqa)"
        if re.search(r"эхсон|эҳсон|ehson|exson|помощ|yordam", low):
            return "Помощь / Эхсон (Ehson)"
        return "Благотворительность"
    if cat == "Кешбэк":
        if re.search(r"uzum|узум", low):
            return "Uzum Bank"
        if re.search(r"hamkor|хамкор", low):
            return "Hamkorbank"
        if re.search(r"tbc|тбс", low):
            return "TBC Bank"
        if re.search(r"alif|алиф", low):
            return "Alif"
        if re.search(r"payme|пейми|click|клик", low):
            return "Payme / Click"
        return ""
    if cat == "Связь и подписки":
        if re.search(r"яндекс\s*(?:плюс|подписк\w*|музык\w*|станц\w*)|yandex\s*(?:plus|sub|music)", low):
            return "Яндекс Плюс"
        if re.search(r"кинопоиск|kinopoisk", low):
            return "Кинопоиск"
        if re.search(r"netflix|нетфликс", low):
            return "Netflix"
        if re.search(r"youtube|ютуб|spotify|спотифай|apple\s*music", low):
            return "YouTube / Музыка"
        if re.search(r"telegram|телеграм|тг\s*прем|chatgpt|gpt|gemini|claude|icloud|vpn|впн|adguard", low):
            return "Telegram / AI"
        if re.search(r"вайфай|wi-?fi|домашн\w*\s*интернет|узонлайн|uzonline|sarkor|turon|comnet", low):
            return "Интернет / Wi-Fi"
        if re.search(r"сим|тариф|баланс|мобил|paynet|пайнет|beeline|билайн|ucell|юселл|uzmobile|узмобайл|mobiuz|мобиуз|humans|хьюманс|perfectum", low):
            return "Сим-карта / Тариф"
        return "Подписка / Тариф"
    if cat == "Учёба":
        if re.search(r"контракт|kontrakt|контакт\s+(?:за\s+)?уч[её]б|tuition", low):
            return "Контракт"
        if re.search(r"ручк|ruchka|тетрад|daftar|дафтар|карандаш|qalam|блокнот|канцтовар|распечатк|ксерокс", low):
            return "Тетрадь и ручка"
        if re.search(r"курс|kurs|книг|kitob|китоб|репетитор", low):
            return "Курсы и книги"
    if cat == "Китай и Карго":
        if re.search(r"карго|kargo|cargo|доставк|вес", low):
            return "Оплата карго"
        return "Товар из Китая"
    if cat == "Оплата долга":
        if re.search(r"uzum\s*nasiya", low):
            return "Uzum Nasiya"
        if re.search(r"alif", low):
            return "Alif Nasiya"
        if re.search(r"кредит|ипотек", low):
            return "Кредит"
        if re.search(r"рассрочк|насия|nasiya", low):
            return "Рассрочка"
    return ""


# ── Debt Parsing & Matching ───────────────────────────────────────────────────

_NAME_STOPWORDS = {
    "в", "у", "на", "за", "по", "от", "из", "со", "до", "ко", "к", "с", "и", "я", "мне", "меня", "себе", "ему", "ей", "им",
    "долг", "долга", "долги", "долгу", "долгом", "вдолг", "должен", "должна",
    "взял", "взяла", "занял", "заняла", "одолжил", "одолжила", "дал", "дала",
    "отдал", "отдала", "вернул", "вернула", "вернули", "погасил", "погасила", "оплатил", "оплатила", "закрыл", "закрыла",
    "оплата", "выплата", "возврат", "заём", "займ", "кредит", "рассрочка", "полностью", "весь", "всю", "часть", "остаток",
    "наличными", "наличные", "наличка", "нал", "картой", "карту", "карты", "карте", "безнал", "налич",
    "сум", "сумов", "сума", "uzs", "usd", "eur", "rub", "доллар", "долларов", "доллара", "бакс", "баксов", "рубл", "рублей", "евро", "so'm", "som", "сўм",
    "тыс", "тысяч", "тысячи", "тыщ", "млн", "mln", "миллион", "миллиона", "миллионов", "million", "лям", "лямов", "ming", "минг", "k", "к",
    "qarz", "qarzni", "qarzim", "qarzimni", "oldim", "berdim", "qaytardim", "qaytardi", "qaytdi", "toladim", "to'ladim", "uzdim", "yopdi", "yopdim", "men", "menga",
    "қарз", "қарзни", "қарзимни", "олдим", "бердим", "қайтардим", "қайтарди", "тўладим", "уздим", "мен", "менга",
    "borrowed", "lent", "loaned", "loan", "debt", "from", "to", "me", "repaid", "paid", "back", "closed", "full", "all",
    "uzcard", "humo", "visa", "cash", "card", "сегодня", "вчера", "позавчера", "только", "что", "ещё", "еще", "через", "счет", "счёт", "всчет", "всчёт",
}

_HONORIFICS = {"ака", "опа", "ука", "aka", "opa", "uka", "брат", "сестра", "дост", "дўст"}


def _clean_person_name(fragment: str) -> str:
    s = re.sub(r"\d[\d\s.,]*", " ", fragment)
    s = re.sub(r"[\$€₽+\-.,:;!?/\\|()\[\]{}\"']+", " ", s)
    tokens = []
    for raw_tok in s.split():
        low = raw_tok.lower().strip()
        if not low or low in _NAME_STOPWORDS:
            continue
        if len(low) > 4:
            if low.endswith(("дан", "dan")):
                raw_tok = raw_tok[:-3]
                low = raw_tok.lower()
            elif low.endswith(("га", "ga", "ка", "ka", "қа", "qa", "ни", "ni")) and low not in _HONORIFICS:
                raw_tok = raw_tok[:-2]
                low = raw_tok.lower()
        if low in _NAME_STOPWORDS:
            continue
        tokens.append(raw_tok.capitalize() if low not in _HONORIFICS else low)
    if not tokens:
        return ""
    return " ".join(tokens[:3]).strip()


def _name_stem(word: str) -> str:
    w = word.lower().strip()
    if w in _HONORIFICS or len(w) <= 3:
        return w
    for suf in (
        "ович", "евна", "дан", "dan", "ому", "ему", "ой", "ею", "ую",
        "га", "ga", "ка", "ka", "қа", "qa", "а", "я", "у", "ю", "е", "и", "ы", "ом", "ем",
    ):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            return w[:-len(suf)]
    return w


def find_matching_debts(
    debts: list[dict],
    target_dir: str,
    person_hint: str = "",
    raw_text: str = "",
    cur: str | None = None,
    only_open: bool = True,
    accounts: list[dict] | None = None,
) -> list[dict]:
    want_dir = _norm_dir(target_dir)
    pool = [
        d for d in debts
        if not is_credit_debt(d)
        and _norm_dir(d.get("dir")) == want_dir
        and (not only_open or not d.get("closed"))
    ]
    if not pool:
        return []

    def _matches(dname: str, candidate: str) -> bool:
        dn_low = dname.lower().strip()
        c_low = candidate.lower().strip()
        if not dn_low or not c_low:
            return False
        if dn_low == c_low or dn_low in c_low or c_low in dn_low:
            return True
        dn_words = [_name_stem(w) for w in dn_low.split() if w not in _HONORIFICS]
        c_words = [_name_stem(w) for w in c_low.split() if w not in _HONORIFICS]
        return bool(dn_words and c_words and dn_words[0] == c_words[0] and len(dn_words[0]) >= 3)

    matches = [d for d in pool if _matches(get_debt_name(d), person_hint)] if person_hint else []
    if not matches and raw_text:
        low_text = normalize_text(raw_text).lower()
        text_stems = {_name_stem(w) for w in re.findall(r"[a-zа-яёўқғҳ']+", low_text)}
        for d in pool:
            dname = get_debt_name(d)
            if not dname:
                continue
            d_main = [w for w in dname.lower().split() if w not in _HONORIFICS]
            if dname.lower() in low_text or (
                d_main and len(_name_stem(d_main[0])) >= 3 and _name_stem(d_main[0]) in text_stems
            ):
                matches.append(d)

    if cur and matches:
        cur_matches = [d for d in matches if get_debt_cur(d, accounts) == cur]
        if cur_matches:
            matches = cur_matches
    return matches


def detect_debt_intent(raw_text: str, debts: list[dict]) -> dict | None:
    norm = normalize_text(raw_text)
    low = norm.lower()

    if (
        re.search(r"\b(?:кредит\w*|рассрочк\w*|насия|nasiya|ипотек\w*|uzum\s*nasiya|alif\s*nasiya)\b", low)
        and not re.search(r"\b(?:у|от)\s+[а-яёa-z]", low)
    ):
        return None

    if re.search(r"возврат\w*\s+за\b|отмен\w*\s+заказ|refund|магазин\w*\s+вернул|ozon|wildberries|uzum\s*market", low):
        return None

    close_all = bool(
        re.search(r"\b(?:полностью|весь|всю|закрыл\w*|закрыли|yopdi|yopdim|uzdim|уздим|full\s*debt|closed)\b", low)
    )

    m_borrow_ru = re.search(
        r"(?:занял\w*|взял\w*\s+(?:в\s*долг|долг)|в\s*долг\s+взял\w*|одолжил\w*\s+у|получил\w*\s+(?:в\s*долг|займ|за[её]м)\s+от|займ\s+у|за[её]м\s+у|в\s*долг\s+у|должен(?:\s+стал)?)\s+(?:у\s+|от\s+)?(.+)",
        low,
    )
    m_borrow_uz = re.search(
        r"([a-zа-яёўқғҳ']+(?:\s+(?:ака|опа|ука|aka|opa|uka))?(?:дан|dan))\s+(?:қарз|qarz)\s+(?:олдим|oldim)|"
        r"(?:қарз|qarz)\s+(?:олдим|oldim)\s+([a-zа-яёўқғҳ']+(?:\s+(?:ака|опа|ука|aka|opa|uka))?(?:дан|dan))",
        low,
    )
    m_borrow_en = re.search(r"(?:borrowed|took\s+debt|took\s+loan)\b.*?\bfrom\s+(.+)", low)
    m_borrow_generic = re.search(
        r"\b(?:занял\w*|взял\w*\s+в\s*долг|в\s*долг\s+взял\w*|за[её]м|займ|qarz\s+oldim|қарз\s+олдим|borrowed)\b",
        low,
    )

    m_repay_owed_before = re.search(
        r"^(.+?)\s+(?:вернул[аи]?\s+(?:мне\s+)?(?:долг)?|отдал[аи]?\s+(?:мне\s+)?(?:долг)|погасил[аи]?\s+(?:долг|мне)|закрыл[аи]?\s+(?:свой\s+)?долг|qarz(?:imni)?\s+qaytardi|қарз(?:имни)?\s+қайтарди|qarzni\s+yopdi|repaid\s+me|paid\s+(?:me\s+)?back)",
        low,
    )
    m_repay_owed_after = re.search(
        r"(?:мне\s+вернул[аи]?(?:\s+долг)?|вернули\s+(?:мне\s+)?долг(?:\s+от)?|возврат\s+долга(?:\s+от)?|debt\s+returned(?:\s+from)?|получил\s+возврат\s+долга(?:\s+от)?|([a-zа-яёўқғҳ']+(?:дан|dan))\s+(?:қарз|qarz)\s+(?:қайтди|qaytdi))\s*(.*)",
        low,
    )

    m_repay_owe_ru = re.search(
        r"(?:отдал\w*\s+долг|вернул\w*\s+долг|погасил\w*\s+долг|оплатил\w*\s+долг|оплата\s+долга|выплата\s+долга|закрыл\w*\s+долг|погасил\w*|долг\s+отдал\w*|долг\s+вернул\w*)\s*(.*)",
        low,
    )
    m_repay_owe_name_mid = re.search(
        r"(?:отдал\w*|вернул\w*|выплатил\w*)\s+([a-zа-яёўқғҳ']+(?:\s+(?:ака|опа|ука|aka|opa|uka))?)\s+(?:долг|часть\s+долга|за\s+долг)",
        low,
    )
    m_repay_owe_uz = re.search(
        r"([a-zа-яёўқғҳ']+(?:\s+(?:ака|опа|ука|aka|opa|uka))?(?:га|ga|ка|ka|қа|qa))\s+(?:қарз\w*|qarz\w*)\s+(?:қайтардим|qaytardim|тўладим|toladim|to'ladim|уздим|uzdim|ёпдим|yopdim)|"
        r"(?:қарз\w*|qarz\w*)\s+(?:қайтардим|qaytardim|тўладим|toladim|to'ladim|уздим|uzdim|ёпдим|yopdim)\s*([a-zа-яёўқғҳ']*(?:\s+(?:ака|опа|ука|aka|opa|uka))?(?:га|ga|ка|ka|қа|qa)?)",
        low,
    )
    m_repay_owe_en = re.search(
        r"(?:repaid|paid\s+back|paid\s+debt)\s+(?:\d[\d\s.,]*\S*\s+)?(?:to\s+)?(.+)",
        low,
    )

    m_lend_ru = re.search(
        r"(?:дал\w*\s+(?:в\s*долг|долг)|отдал\w*\s+в\s*долг|одолжил\w*(?!\s+у\b)|в\s*долг\s+дал\w*|в\s*долг(?=\s+[a-zа-яёўқғҳ']))\s*(.+)",
        low,
    )
    m_lend_ru_rev = re.search(r"^(.+?)\s+(?:взял\w*\s+у\s+меня\s+в\s*долг|дал\s+в\s*долг)", low)
    m_lend_uz = re.search(
        r"([a-zа-яёўқғҳ']+(?:\s+(?:ака|опа|ука|aka|opa|uka))?(?:га|ga|ка|ka|қа|qa))\s+(?:қарз|qarz)\s+(?:бердим|berdim)|"
        r"(?:қарз|qarz)\s+(?:бердим|berdim)\s*([a-zа-яёўқғҳ']*(?:\s+(?:ака|опа|ука|aka|opa|uka))?(?:га|ga|ка|ka|қа|qa)?)",
        low,
    )
    m_lend_en = re.search(r"(?:lent|loaned)\b(?:\s+\d[\d\s.,]*\S*)?\s*(?:to\s+)?(.+)", low)

    if m_borrow_ru or m_borrow_uz or m_borrow_en:
        action = "borrow"
        if m_borrow_ru:
            person_chunk = m_borrow_ru.group(1)
        elif m_borrow_uz:
            person_chunk = m_borrow_uz.group(1) or m_borrow_uz.group(2) or ""
        else:
            person_chunk = m_borrow_en.group(1)
    elif m_repay_owed_before and not re.match(
        r"^(?:я|мне|уже|сегодня|вчера|оплат\w*|вернул\w*|отдал\w*|погасил\w*|закрыл\w*)\b",
        m_repay_owed_before.group(1).strip(),
    ):
        action = "repay_owed"
        person_chunk = m_repay_owed_before.group(1)
    elif m_repay_owed_after:
        action = "repay_owed"
        person_chunk = m_repay_owed_after.group(1) or m_repay_owed_after.group(2) or ""
    elif m_repay_owe_name_mid:
        action = "repay_owe"
        person_chunk = m_repay_owe_name_mid.group(1)
    elif m_repay_owe_ru or m_repay_owe_uz or m_repay_owe_en:
        action = "repay_owe"
        if m_repay_owe_ru:
            person_chunk = m_repay_owe_ru.group(1)
        elif m_repay_owe_uz:
            person_chunk = m_repay_owe_uz.group(1) or m_repay_owe_uz.group(2) or ""
        else:
            person_chunk = m_repay_owe_en.group(1)
    elif m_lend_ru_rev:
        action = "lend"
        person_chunk = m_lend_ru_rev.group(1)
    elif m_lend_ru or m_lend_uz or m_lend_en:
        action = "lend"
        if m_lend_ru:
            person_chunk = m_lend_ru.group(1)
        elif m_lend_uz:
            person_chunk = m_lend_uz.group(1) or m_lend_uz.group(2) or ""
        else:
            person_chunk = m_lend_en.group(1)
    elif m_borrow_generic:
        action = "borrow"
        person_chunk = low
    else:
        m_plain_ret = re.search(r"^(.+?)\s+(?:вернул[аи]?|отдал[аи]?|qaytardi|қайтарди)\b", low)
        if m_plain_ret:
            cand = _clean_person_name(m_plain_ret.group(1))
            if cand and find_matching_debts(debts, "owed", cand, raw_text):
                return {"action": "repay_owed", "person": cand, "close_all": close_all}
        m_plain_give = re.search(r"^(?:я\s+)?(?:отдал\w*|вернул\w*)\s+(.+)", low)
        if m_plain_give:
            cand = _clean_person_name(m_plain_give.group(1))
            if cand and find_matching_debts(debts, "owe", cand, raw_text):
                return {"action": "repay_owe", "person": cand, "close_all": close_all}
        if re.search(r"\b(?:долг|qarz|қарз|debt)\b", low):
            if re.search(r"\b(?:вернул\w*|qaytardi|қайтарди)\b", low):
                return {"action": "repay_owed", "person": _clean_person_name(low), "close_all": close_all}
            return {"action": "repay_owe", "person": _clean_person_name(low), "close_all": close_all}
        return None

    person = _clean_person_name(person_chunk)
    if not person and debts:
        target_dir = "owe" if action in ("borrow", "repay_owe") else "owed"
        matched = find_matching_debts(debts, target_dir, "", raw_text)
        if len(matched) == 1:
            person = get_debt_name(matched[0])
    if not person and action in ("borrow", "lend"):
        person = _clean_person_name(norm)

    return {"action": action, "person": person, "close_all": close_all}


# ── Note Cleanup ──────────────────────────────────────────────────────────────

def _clean_note(raw_text: str, amt_span: tuple[int, int] = (0, 0)) -> str:
    note_txt = re.sub(
        r"(?:Остаток|Qoldiq|Баланс|Balans|Доступно)\s*:?.*$",
        "",
        raw_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if amt_span != (0, 0):
        note_txt = note_txt[: amt_span[0]] + " " + note_txt[amt_span[1] :]
    else:
        note_txt = re.sub(r"\d[\d\s.,]*", " ", note_txt)
    note_txt = re.sub(r"\*{1,4}\d{4}", " ", note_txt)
    note_txt = re.sub(r"\b\d{1,2}\.\d{1,2}\.\d{2,4}\b", " ", note_txt)
    note_txt = re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", " ", note_txt)
    note_txt = re.sub(
        r"\b(?:расход|доход|сум|сумов|сума|so'm|som|сўм|uzs|usd|eur|rub|доллар\w*|бакс\w*|рубл\w*|евро|"
        r"млн|mln|миллион\w*|million\w*|лям\w*|тыс|тысяч[иа]?|тыщ\w*|ming|минг|k|к|"
        r"наличными|наличные|наличка|нал|нақд|naqd|картой|на\s+карту|с\s+карты|kartaga|kartadan|"
        r"spisanie|списание|oplata|оплата|platezh|платеж|платёж|pokupka|покупка|xarid|to'lov|tolov|"
        r"chiqim|kirim|popolnenie|пополнение|zachislenie|зачисление|kirimi|miqdor|summa|сумма|"
        r"uzcard|humo|card|karta|карта|tashkent|uzb|uz|на|за|по|в|из|со|и|у|от|типа|столько|то|суммы|либо|cash)\b",
        " ",
        note_txt,
        flags=re.IGNORECASE,
    )
    note_txt = re.sub(r"[\$€₽+\-.,:;!?/\\|]+", " ", note_txt)
    note_txt = re.sub(r"\s+", " ", note_txt).strip()
    if note_txt:
        note_txt = note_txt[0].upper() + note_txt[1:]
    return note_txt


# ── Deterministic Transaction Parser (No Goals!) ─────────────────────────────

def parse_transaction_text(
    text: str,
    accounts: list[dict],
    debts: list[dict] | None = None,
    allow_debts: bool = True,
) -> dict | None:
    raw_text = normalize_text(text)
    if not raw_text:
        return None

    num_val, explicit_cur, is_bank_notif, span = _extract_amount_and_currency(raw_text)
    cur = explicit_cur or "UZS"

    if allow_debts and not is_bank_notif:
        debt_info = detect_debt_intent(raw_text, debts or [])
        if debt_info is not None:
            action = debt_info["action"]
            close_all = debt_info["close_all"]
            person = debt_info["person"]
            if num_val is not None or (close_all and action in ("repay_owe", "repay_owed")):
                chosen_acc = choose_account(accounts, cur, raw_text, False)
                return {
                    "kind": "debt",
                    "action": action,
                    "person": person,
                    "amount": num_val,
                    "explicit_cur": explicit_cur,
                    "cur": cur,
                    "close_all": close_all,
                    "accId": chosen_acc["id"],
                    "accName": chosen_acc["name"],
                    "accCur": chosen_acc["cur"],
                    "note": _clean_note(raw_text, span),
                    "date": now_tashkent_str(),
                }

    if num_val is None:
        return None

    low = raw_text.lower()

    is_gift_inc = bool(
        re.search(r"\b(?:подарил\w*|в\s*подарок|получил\w*\s*подарок|подарок\s+от|sovg'a\s*berishdi|gift\s*from)\b", low)
    )
    is_inc = raw_text.startswith("+") or is_gift_inc or bool(
        re.search(
            r"\b(?:доход|зарплат\w*|зп|оклад\w*|аванс\w*|пришл\w*|поступлен\w*|возврат\w*|продал\w*|продаж\w*|"
            r"заработал\w*|получил\w*|к[еэ]шб[еэ]к\w*|cashback|keshbek|popolnenie|пополнение|"
            r"zachislenie|зачисление|kirimi|kirim|oylik|ойлик|маош|выручк\w*|фриланс\w*|freelance|"
            r"подработк\w*|шабашк\w*|sotdim|sotuv|сотув|refund|salary|income|received|tushum|pul\s+keldi|pul\s+tushdi)\b",
            low,
        )
    )
    if raw_text.startswith("-"):
        is_inc = False
    elif re.search(r"\b(?:купил\w*|потратил\w*|оплатил\w*)\s+подар", low):
        is_inc = False

    tx_type = "inc" if is_inc else "exp"
    chosen_acc = choose_account(accounts, cur, raw_text, is_bank_notif)

    if tx_type == "exp":
        ico, cat = "🧩", "Прочее"
        for r_ico, r_cat, pattern in EXPENSE_CAT_RULES:
            if re.search(pattern, low):
                ico, cat = r_ico, r_cat
                break
    else:
        ico, cat = "✨", "Другое"
        for r_ico, r_cat, pattern in INCOME_CAT_RULES:
            if re.search(pattern, low):
                ico, cat = r_ico, r_cat
                break

    subcat = _detect_subcat(cat, low)
    note_txt = _clean_note(raw_text, span)

    if subcat:
        if note_txt and subcat.lower() not in note_txt.lower():
            final_note = f"{subcat} • {note_txt}"
        else:
            final_note = note_txt or subcat
    else:
        final_note = note_txt

    return {
        "kind": "tx",
        "id": int(time.time() * 1000),
        "type": tx_type,
        "amount": num_val,
        "accId": chosen_acc["id"],
        "accName": chosen_acc["name"],
        "accCur": chosen_acc["cur"],
        "toAccId": "",
        "ico": ico,
        "cat": cat,
        "subcat": subcat,
        "note": final_note,
        "date": now_tashkent_str(),
    }


# ── Gemini AI Helpers (Voice + Smart Fallback Parser) ─────────────────────────

def transcribe_voice_gemini(audio_bytes: bytes) -> str:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return ""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    payload = {
        "contents": [
            {
                "parts": [
                    {
                        "text": (
                            "Расшифруй голосовое сообщение о расходе, доходе или долге (на русском или узбекском языке). "
                            "Числа и суммы пиши цифрами (например: 50300 или 3500000). "
                            "Верни ТОЛЬКО распознанный текст без кавычек и пояснений."
                        )
                    },
                    {
                        "inline_data": {
                            "mime_type": "audio/ogg",
                            "data": base64.b64encode(audio_bytes).decode("utf-8"),
                        }
                    },
                ]
            }
        ]
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return data["candidates"][0]["content"]["parts"][0]["text"].strip()


def parse_text_gemini(raw_text: str, accounts: list[dict], debts: list[dict]) -> dict | None:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None
    open_debts = [
        {
            "dir": _norm_dir(d.get("dir")),
            "name": get_debt_name(d),
            "cur": get_debt_cur(d, accounts),
            "remaining": round(get_debt_orig_and_rem(d)[2], 2),
        }
        for d in debts
        if not d.get("closed") and not is_credit_debt(d)
    ]
    exp_cats = [c for _, c, _ in EXPENSE_CAT_RULES] + ["Прочее"]
    inc_cats = [c for _, c, _ in INCOME_CAT_RULES] + ["Другое"]
    acc_hint_list = [f"{a.get('name')} ({a.get('cur')})" for a in accounts]

    prompt = (
        "Ты парсер финансовых записей для Telegram-бота Gold Finance (RU / UZ латиница и кириллица / EN).\n"
        "ЦЕЛИ (goals) НЕ ПОДДЕРЖИВАЮТСЯ — никогда не выбирай категорию 'Цели'.\n"
        f"Категории расходов (exp): {', '.join(exp_cats)}\n"
        f"Категории доходов (inc): {', '.join(inc_cats)}\n"
        f"Доступные счета: {', '.join(acc_hint_list)}\n"
        f"Открытые долги (owe = я должен, owed = мне должны): {json.dumps(open_debts, ensure_ascii=False)}\n\n"
        "Если сообщение про личный долг между людьми, верни kind='debt' и action:\n"
        "- 'borrow' (я занял / взял в долг -> я должен, dir='owe', доход)\n"
        "- 'lend' (я дал в долг / одолжил -> мне должны, dir='owed', расход)\n"
        "- 'repay_owe' (я вернул / оплатил свой долг -> расход)\n"
        "- 'repay_owed' (мне вернули долг -> доход)\n"
        "Если имя совпадает по смыслу/падежу с одним из открытых долгов, используй точное имя из списка.\n"
        "Для кредитов/рассрочек (Uzum Nasiya, Alif, банк) используй kind='tx', type='exp', cat='Оплата долга'.\n"
        "Если это НЕ финансовая операция или нет суммы (и нет фразы закрытия долга целиком), верни {\"kind\": \"none\"}.\n\n"
        "Верни ТОЛЬКО валидный JSON без markdown:\n"
        "{\"kind\":\"tx|debt|none\",\"type\":\"exp|inc\",\"action\":\"borrow|lend|repay_owe|repay_owed|\",\"person\":\"\",\"close_all\":false,\"amount\":0,\"cur\":\"UZS|USD|EUR|RUB|\",\"pay_method\":\"cash|card|\",\"cat\":\"\",\"subcat\":\"\",\"note\":\"\"}\n\n"
        f"Сообщение: {raw_text}"
    )

    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.0, "responseMimeType": "application/json"},
    }
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            txt = data["candidates"][0]["content"]["parts"][0]["text"].strip()
            txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt, flags=re.IGNORECASE)
            parsed = json.loads(txt)
    except Exception:
        return None

    kind = parsed.get("kind")
    if kind not in ("tx", "debt"):
        return None

    amount = parsed.get("amount")
    try:
        amount = float(amount) if amount is not None else None
    except Exception:
        amount = None
    if amount is not None and amount <= 0:
        amount = None

    explicit_cur = parsed.get("cur") if parsed.get("cur") in ("UZS", "USD", "EUR", "RUB") else None
    cur = explicit_cur or "UZS"
    pay_method = parsed.get("pay_method") or ""
    hint_text = raw_text + (
        " наличные" if pay_method == "cash" else " картой" if pay_method == "card" else ""
    )
    chosen_acc = choose_account(accounts, cur, hint_text, False)

    if kind == "debt":
        action = parsed.get("action")
        if action not in ("borrow", "lend", "repay_owe", "repay_owed"):
            return None
        close_all = bool(parsed.get("close_all"))
        if amount is None and not (close_all and action in ("repay_owe", "repay_owed")):
            return None
        return {
            "kind": "debt",
            "action": action,
            "person": str(parsed.get("person") or "").strip(),
            "amount": amount,
            "explicit_cur": explicit_cur,
            "cur": cur,
            "close_all": close_all,
            "accId": chosen_acc["id"],
            "accName": chosen_acc["name"],
            "accCur": chosen_acc["cur"],
            "note": str(parsed.get("note") or "").strip(),
            "date": now_tashkent_str(),
        }

    if amount is None:
        return None
    tx_type = "inc" if parsed.get("type") == "inc" else "exp"
    cat = str(parsed.get("cat") or "").strip()
    if tx_type == "exp":
        if cat not in ALLOWED_EXP_CATS:
            cat = "Прочее"
        ico = ALLOWED_EXP_CATS[cat]
    else:
        if cat not in ALLOWED_INC_CATS:
            cat = "Другое"
        ico = ALLOWED_INC_CATS[cat]

    subcat = str(parsed.get("subcat") or "").strip() or _detect_subcat(cat, raw_text.lower())
    note = str(parsed.get("note") or "").strip()
    return {
        "kind": "tx",
        "id": int(time.time() * 1000),
        "type": tx_type,
        "amount": amount,
        "accId": chosen_acc["id"],
        "accName": chosen_acc["name"],
        "accCur": chosen_acc["cur"],
        "toAccId": "",
        "ico": ico,
        "cat": cat,
        "subcat": subcat,
        "note": note,
        "date": now_tashkent_str(),
    }


# ── Debt Execution Helpers ────────────────────────────────────────────────────

def apply_debt_create_or_add(
    wallet: dict,
    debt_dir: str,
    person: str,
    amount: float,
    acc: dict,
    note: str,
    date_str: str,
) -> dict:
    cur = acc.get("cur") or "UZS"
    norm_dir = _norm_dir(debt_dir)
    debts = wallet.setdefault("debts", [])
    accounts = wallet.get("accounts", [])
    existing_matches = find_matching_debts(debts, norm_dir, person, person, cur=cur, only_open=True, accounts=accounts)
    now_ms = int(time.time() * 1000)
    tx_id = _next_id(wallet, 0)

    is_borrow = norm_dir == "in"
    label_verb = "Взял в долг" if is_borrow else "Выдача долга"
    tx_type = "inc" if is_borrow else "exp"
    ico = "🤲" if is_borrow else "📤"
    cat = "Взял в долг" if is_borrow else "Выдача долга"
    clean_name = person.strip() or ("Кредитор" if is_borrow else "Должник")

    if existing_matches:
        debt = existing_matches[0]
        debt_id = debt["id"]
        debt_op = "issue"
        orig, paid, rem = get_debt_orig_and_rem(debt)
        new_rem = round(rem + amount, 2)
        new_orig = round(orig + amount, 2)
        debt["dir"] = norm_dir
        debt["person"] = get_debt_name(debt) or clean_name
        debt["amount"] = new_rem
        debt["origAmount"] = new_orig
        debt["closed"] = False
        debt["updatedAt"] = now_ms
        hist_id = f"h_{now_ms}_{random.randint(100, 999)}"
        debt.setdefault("history", []).insert(0, {
            "id": hist_id,
            "txId": tx_id,
            "kind": "issue",
            "amount": round(amount, 2),
            "payAmount": round(amount, 2),
            "payCur": cur,
            "accId": acc["id"],
            "date": date_str,
            "note": note,
        })
        display_name = get_debt_name(debt)
        remaining = new_rem
        op_out = "add"
    else:
        debt_id = _next_id(wallet, 5)
        hist_id = f"h_{now_ms}_{random.randint(100, 999)}"
        debt_op = "issue"
        debt = {
            "id": debt_id,
            "dir": norm_dir,
            "person": clean_name,
            "phone": "",
            "amount": round(amount, 2),
            "origAmount": round(amount, 2),
            "accId": acc["id"],
            "from": date_str[:10],
            "to": "",
            "note": note,
            "closed": False,
            "updatedAt": now_ms,
            "history": [{
                "id": hist_id,
                "txId": tx_id,
                "kind": "issue",
                "amount": round(amount, 2),
                "payAmount": round(amount, 2),
                "payCur": cur,
                "accId": acc["id"],
                "date": date_str,
                "note": note,
            }],
        }
        debts.insert(0, debt)
        display_name = clean_name
        remaining = round(amount, 2)
        op_out = "create"

    tx_note = f"{display_name}" + (
        f" • {note}" if note and note.lower() != display_name.lower() else ""
    )
    tx_record = {
        "id": tx_id,
        "type": tx_type,
        "amount": round(amount, 2),
        "accId": acc["id"],
        "toAccId": "",
        "ico": ico,
        "cat": cat,
        "subcat": display_name,
        "debtId": debt_id,
        "debtOp": debt_op,
        "debtDelta": round(amount, 2),
        "debtCur": cur,
        "note": tx_note,
        "date": date_str,
    }
    wallet.setdefault("txs", []).insert(0, tx_record)

    return {
        "tx": tx_record,
        "debt": debt,
        "op": op_out,
        "remaining": remaining,
        "accName": acc.get("name", ""),
        "cur": cur,
    }


def apply_debt_repay(
    wallet: dict,
    debt: dict,
    amount: float | None,
    acc: dict,
    note: str,
    date_str: str,
) -> dict:
    accounts = wallet.get("accounts", [])
    norm_dir = _norm_dir(debt.get("dir"))
    is_borrow = norm_dir == "in"
    debt_cur = get_debt_cur(debt, accounts) or acc.get("cur") or "UZS"
    orig, paid, remaining = get_debt_orig_and_rem(debt)

    pay_amt = remaining if (amount is None or amount <= 0) else round(float(amount), 2)
    applied = min(pay_amt, remaining)
    overpay = max(0.0, round(pay_amt - remaining, 2))

    now_ms = int(time.time() * 1000)
    tx_id = _next_id(wallet, 0)
    hist_id = f"h_{now_ms}_{random.randint(100, 999)}"

    new_rem = max(0.0, round(remaining - applied, 2))
    is_closed = new_rem <= 1e-6
    if is_closed:
        new_rem = 0.0
    debt["dir"] = norm_dir
    debt["person"] = get_debt_name(debt) or "Без имени"
    debt["origAmount"] = orig
    debt["amount"] = new_rem
    debt["closed"] = is_closed
    debt["updatedAt"] = now_ms

    display_name = get_debt_name(debt) or "Без имени"
    debt.setdefault("history", []).insert(0, {
        "id": hist_id,
        "txId": tx_id,
        "kind": "repay",
        "amount": applied,
        "payAmount": pay_amt,
        "payCur": acc.get("cur") or debt_cur,
        "accId": acc["id"],
        "date": date_str,
        "note": note,
    })

    tx_type = "exp" if is_borrow else "inc"
    ico = "💳" if is_borrow else "📥"
    cat = "Оплата долга" if is_borrow else "Возврат долга"
    tx_note = (
        f"{display_name}"
        + (" (закрыт)" if is_closed else "")
        + (f" • {note}" if note and note.lower() != display_name.lower() else "")
    )

    tx_record = {
        "id": tx_id,
        "type": tx_type,
        "amount": pay_amt,
        "accId": acc["id"],
        "toAccId": "",
        "ico": ico,
        "cat": cat,
        "subcat": display_name,
        "debtId": debt["id"],
        "debtOp": "repay",
        "debtDelta": applied,
        "debtCur": debt_cur,
        "note": tx_note,
        "date": date_str,
    }
    wallet.setdefault("txs", []).insert(0, tx_record)

    return {
        "tx": tx_record,
        "debt": debt,
        "applied": applied,
        "overpay": overpay,
        "remaining": new_rem,
        "closed": is_closed,
        "accName": acc.get("name", ""),
        "cur": debt_cur,
    }


def rollback_tx(wallet: dict, tx_id_str: str) -> tuple[bool, str]:
    removed_tx = next((t for t in wallet.get("txs", []) if str(t.get("id")) == tx_id_str), None)
    if not removed_tx:
        return False, ""

    extra_msg = ""
    debt_id = removed_tx.get("debtId")
    debt_op = removed_tx.get("debtOp")
    debt_delta = float(removed_tx.get("debtDelta") or removed_tx.get("amount") or 0)

    del_ids = set(str(x) for x in wallet.get("deletedIds", []))

    if debt_id:
        debt = next((d for d in wallet.get("debts", []) if str(d.get("id")) == str(debt_id)), None)
        if debt:
            if isinstance(debt.get("history"), list):
                debt["history"] = [
                    ev for ev in debt["history"] if str(ev.get("txId")) != tx_id_str
                ]

            if debt_op == "create":
                if float(debt.get("paid") or 0) <= 1e-6 and float(debt.get("amount") or 0) <= debt_delta + 1e-6:
                    wallet["debts"] = [d for d in wallet.get("debts", []) if str(d.get("id")) != str(debt_id)]
                    del_ids.add(str(debt_id))
                    extra_msg = f"Карточка долга «{debt.get('name', '')}» удалена."
                else:
                    debt["amount"] = max(float(debt.get("paid") or 0), round(float(debt.get("amount") or 0) - debt_delta, 2))
                    debt["closed"] = float(debt.get("paid") or 0) >= float(debt["amount"]) - 1e-6
                    extra_msg = f"Сумма долга «{debt.get('name', '')}» уменьшена."
            elif debt_op == "add":
                debt["amount"] = max(float(debt.get("paid") or 0), round(float(debt.get("amount") or 0) - debt_delta, 2))
                debt["closed"] = float(debt.get("paid") or 0) >= float(debt["amount"]) - 1e-6
                extra_msg = f"Прибавка к долгу «{debt.get('name', '')}» отменена."
            elif debt_op == "repay":
                debt["paid"] = max(0.0, round(float(debt.get("paid") or 0) - debt_delta, 2))
                debt["closed"] = debt["paid"] >= float(debt.get("amount") or 0) - 1e-6
                extra_msg = f"Оплата по долгу «{debt.get('name', '')}» возвращена в остаток."

            debt["updatedAt"] = int(time.time() * 1000)

    wallet["txs"] = [t for t in wallet.get("txs", []) if str(t.get("id")) != tx_id_str]
    del_ids.add(tx_id_str)
    wallet["deletedIds"] = list(del_ids)[-500:]
    return True, extra_msg


# ── Icons & CBU Rates ─────────────────────────────────────────────────────────

def get_gold_icon_png() -> bytes:
    global _ICON_CACHE
    if _ICON_CACHE is not None:
        return _ICON_CACHE
    w = h_px = 180
    cx = cy = w / 2
    raw = bytearray()
    for y in range(h_px):
        raw.append(0)
        for x in range(w):
            dx, dy = x - cx, y - cy
            d2 = dx * dx + dy * dy
            diamond = abs(dx) + abs(dy)
            if (50 * 50 <= d2 <= 64 * 64) or (12 <= diamond <= 28):
                raw.extend((245, 200, 76, 255))
            else:
                raw.extend((9, 9, 11, 255))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack("!I", len(data))
            + tag
            + data
            + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack("!IIBBBBB", w, h_px, 8, 6, 0, 0, 0)
    _ICON_CACHE = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + chunk(b"IEND", b"")
    )
    return _ICON_CACHE


def _fetch_cbu_sync() -> dict:
    req = urllib.request.Request(
        "https://cbu.uz/ru/arkhiv-kursov-valyut/json/",
        headers={"User-Agent": "Mozilla/5.0"},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        items = json.loads(resp.read().decode("utf-8"))
    rates = {"UZS": 1.0}
    meta = {}
    for item in items:
        ccy = item.get("Ccy")
        if ccy in ("USD", "EUR", "RUB"):
            rates[ccy] = float(item.get("Rate", 0))
            meta[ccy] = {
                "diff": str(item.get("Diff", "0")),
                "date": str(item.get("Date", "")),
            }
    return {"ok": True, "rates": rates, "meta": meta}


# ── Keyboards & Formatting ────────────────────────────────────────────────────

def wallet_kb(wallet_key: str, undo_tx_id: int | None = None) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text="👑 Открыть Gold Finance",
                web_app=WebAppInfo(url=f"{APP_URL}?key={wallet_key}&v=60"),
            )
        ]
    ]
    if undo_tx_id:
        rows.append(
            [
                InlineKeyboardButton(
                    text="↩️ Отменить эту запись",
                    callback_data=f"undo:{wallet_key}:{undo_tx_id}",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def format_debt_reply(res: dict, kind: str, voice_prefix: str = "") -> str:
    debt = res["debt"]
    d_name = h(get_debt_name(debt))
    d_cur = h(res["cur"])
    total, paid, _ = get_debt_orig_and_rem(debt)
    rem = res["remaining"]
    acc_name = h(res["accName"])
    tx_amt = float(res["tx"]["amount"])

    if kind == "borrow":
        head = "Занял (добавлено к долгу)" if res["op"] == "add" else "Новый долг (я должен)"
        sign, ico, cat_line = "+", "🤲", "Взял в долг"
        rem_label = f"Я должен всего: <b>{fmt_num(rem)} {d_cur}</b>"
    elif kind == "lend":
        head = "Одолжил (добавлено к долгу)" if res["op"] == "add" else "Новый долг (мне должны)"
        sign, ico, cat_line = "-", "📤", "Выдача долга"
        rem_label = f"Мне должны всего: <b>{fmt_num(rem)} {d_cur}</b>"
    elif kind == "repay_owe":
        head = "Долг закрыт!" if res["closed"] else "Оплата долга записана"
        sign, ico, cat_line = "-", "💳", "Оплата долга"
        rem_label = (
            "Статус: <b>Погашен полностью (0)</b>"
            if res["closed"]
            else f"Осталось вернуть: <b>{fmt_num(rem)} {d_cur}</b> (оплачено {fmt_num(paid)} из {fmt_num(total)})"
        )
    else:
        head = "Долг возвращён полностью!" if res["closed"] else "Возврат долга записан"
        sign, ico, cat_line = "+", "📥", "Возврат долга"
        rem_label = (
            "Статус: <b>Закрыт полностью (0)</b>"
            if res["closed"]
            else f"Мне ещё должны: <b>{fmt_num(rem)} {d_cur}</b> (вернули {fmt_num(paid)} из {fmt_num(total)})"
        )

    overpay_line = ""
    if res.get("overpay", 0) > 0:
        overpay_line = (
            f"\n⚠️ Переплата: <b>{fmt_num(res['overpay'])} {d_cur}</b> "
            f"(в долге списано {fmt_num(res['applied'])} {d_cur})"
        )

    return (
        f"{voice_prefix}✅ <b>{head}</b>\n"
        f"{ico} Категория: <b>{cat_line}</b> • <b>{d_name}</b>\n"
        f"💵 Сумма: <b>{sign}{fmt_num(tx_amt)} {d_cur}</b>\n"
        f"💳 Счёт: <b>{acc_name}</b>\n"
        f"📌 {rem_label}{overpay_line}"
    )


def format_tx_reply(parsed: dict, voice_prefix: str = "") -> str:
    sign = "+" if parsed["type"] == "inc" else "-"
    title = "Доход записан" if parsed["type"] == "inc" else "Расход записан"
    sub_tag = f" ({h(parsed['subcat'])})" if parsed.get("subcat") else ""
    note_line = f"\n📝 Заметка: <i>{h(parsed['note'])}</i>" if parsed.get("note") else ""
    return (
        f"{voice_prefix}✅ <b>{title}!</b>\n"
        f"{h(parsed['ico'])} Категория: <b>{h(parsed['cat'])}{sub_tag}</b>\n"
        f"💵 Сумма: <b>{sign}{fmt_num(parsed['amount'])} {h(parsed['accCur'])}</b>\n"
        f"💳 Счёт: <b>{h(parsed['accName'])}</b>{note_line}"
    )


# ── Core Message Processor ────────────────────────────────────────────────────

async def process_and_reply_tx(message: types.Message, raw_text: str, voice_prefix: str = ""):
    user_id = message.from_user.id
    wallet_key = await get_or_create_tg_wallet_key(user_id)
    wallet = await load_wallet(wallet_key)
    accounts = wallet.get("accounts", [])
    debts = wallet.get("debts", [])

    parsed = parse_transaction_text(raw_text, accounts, debts, allow_debts=True)

    has_debt_word = bool(
        re.search(
            r"\b(?:долг\w*|займ\w*|за[её]м\w*|занял\w*|одолжил\w*|вернул\w*|отдал\w*|погасил\w*|qarz\w*|қарз\w*|borrowed|lent|repaid|debt)\b",
            raw_text.lower(),
        )
    )
    need_gemini = bool(
        os.getenv("GEMINI_API_KEY", "").strip()
        and (
            parsed is None
            or (parsed.get("kind") == "tx" and parsed.get("cat") in ("Прочее", "Другое"))
            or (parsed.get("kind") == "debt" and not parsed.get("person"))
            or (has_debt_word and parsed.get("kind") != "debt")
        )
    )
    if need_gemini:
        ai_parsed = await asyncio.to_thread(parse_text_gemini, raw_text, accounts, debts)
        if ai_parsed is not None:
            parsed = ai_parsed

    if not parsed:
        await message.answer(
            f"{voice_prefix}Не понял сумму или операцию. Примеры:\n"
            "• <code>обед 35000</code> / <code>такси 18к</code>\n"
            "• <code>контракт 3.5 млн наличные</code>\n"
            "• <code>кешбэк 50300 uzum</code> / <code>зарплата 5 млн</code>\n"
            "• <code>дал в долг Али 200к</code> / <code>занял у Бобура 50$</code>\n"
            "• <code>Али вернул долг 100к</code> / <code>отдал долг Бобуру 50$</code>\n\n"
            "Все категории и примеры: /cats",
            reply_markup=wallet_kb(wallet_key),
            parse_mode="HTML",
        )
        return

    # ── Branch A: Debt Operation ──
    if parsed.get("kind") == "debt":
        action = parsed["action"]
        person = (parsed.get("person") or "").strip()
        amount = parsed.get("amount")
        explicit_cur = parsed.get("explicit_cur")
        raw_cur = parsed.get("cur") or "UZS"
        note = parsed.get("note") or ""
        date_str = parsed.get("date") or now_tashkent_str()

        if action in ("borrow", "lend"):
            debt_dir = "owe" if action == "borrow" else "owed"
            if not person:
                ex = "занял у Али 200к" if action == "borrow" else "дал в долг Али 200к"
                await message.answer(
                    f"{voice_prefix}Укажи имя человека, например:\n• <code>{ex}</code>",
                    reply_markup=wallet_kb(wallet_key),
                    parse_mode="HTML",
                )
                return
            acc = choose_account(accounts, raw_cur, raw_text, False)
            res = apply_debt_create_or_add(wallet, debt_dir, person, amount, acc, note, date_str)
            await save_wallet(wallet_key, wallet, existing=wallet)
            await message.answer(
                format_debt_reply(res, action, voice_prefix),
                reply_markup=wallet_kb(wallet_key, undo_tx_id=res["tx"]["id"]),
                parse_mode="HTML",
            )
            return

        target_dir = "owe" if action == "repay_owe" else "owed"
        matches = find_matching_debts(
            debts, target_dir, person, raw_text, cur=explicit_cur, only_open=True
        )

        if len(matches) == 1:
            debt = matches[0]
            debt_cur = debt.get("cur") or raw_cur
            acc = choose_account(accounts, debt_cur, raw_text, False)
            if amount is None and not parsed.get("close_all"):
                await message.answer(
                    f"{voice_prefix}Укажи сумму или напиши <code>закрыл долг {h(debt.get('name', ''))}</code>.",
                    reply_markup=wallet_kb(wallet_key),
                    parse_mode="HTML",
                )
                return
            res = apply_debt_repay(wallet, debt, amount, acc, note, date_str)
            await save_wallet(wallet_key, wallet, existing=wallet)
            await message.answer(
                format_debt_reply(res, action, voice_prefix),
                reply_markup=wallet_kb(wallet_key, undo_tx_id=res["tx"]["id"]),
                parse_mode="HTML",
            )
            return

        open_pool = matches if len(matches) > 1 else [
            d for d in debts if d.get("dir") == target_dir and not d.get("closed")
        ]
        if open_pool and amount is not None:
            token = f"{random.randint(100000, 999999)}{int(time.time()) % 100}"
            pending_payload = {
                "uid": user_id,
                "key": wallet_key,
                "action": action,
                "target_dir": target_dir,
                "amount": amount,
                "explicit_cur": explicit_cur,
                "raw_text": raw_text,
                "note": note,
                "date": date_str,
                "debt_ids": [str(d.get("id")) for d in open_pool[:6]],
            }
            await redis_set(f"gf:pend:{token}", json.dumps(pending_payload, ensure_ascii=False), ex=600)

            rows = []
            for idx, d in enumerate(open_pool[:6]):
                rem = max(0.0, float(d.get("amount") or 0) - float(d.get("paid") or 0))
                label = f"{d.get('name', 'Без имени')} • ост. {fmt_num(rem)} {d.get('cur', 'UZS')}"
                rows.append([InlineKeyboardButton(text=label[:60], callback_data=f"dp:{token}:{idx}")])
            plain_label = (
                "Записать как обычный расход"
                if action == "repay_owe"
                else "Записать как обычный доход"
            )
            rows.append([InlineKeyboardButton(text=plain_label, callback_data=f"dp:{token}:x")])

            title_pick = "Кому ты возвращаешь долг?" if action == "repay_owe" else "От кого вернулся долг?"
            await message.answer(
                f"{voice_prefix}❓ <b>{title_pick}</b>\n"
                f"Сумма: <b>{fmt_num(amount)} {h(explicit_cur or 'по валюте долга')}</b>\n"
                "Выбери нужную карточку:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                parse_mode="HTML",
            )
            return

        if amount is not None:
            acc = choose_account(accounts, raw_cur, raw_text, False)
            tx_type = "exp" if action == "repay_owe" else "inc"
            ico = "💳" if action == "repay_owe" else "📥"
            cat = "Оплата долга" if action == "repay_owe" else "Возврат долга"
            tx_id = _next_id(wallet, 0)
            tx_record = {
                "id": tx_id,
                "type": tx_type,
                "amount": amount,
                "accId": acc["id"],
                "toAccId": "",
                "ico": ico,
                "cat": cat,
                "subcat": person,
                "note": note or (person if person else cat),
                "date": date_str,
            }
            wallet.setdefault("txs", []).insert(0, tx_record)
            await save_wallet(wallet_key, wallet, existing=wallet)
            warn = (
                f"\nℹ️ <i>Открытая карточка долга{' «' + h(person) + '»' if person else ''} не найдена — записано как операция без привязки.</i>"
            )
            await message.answer(
                format_tx_reply(
                    {**tx_record, "accName": acc["name"], "accCur": acc["cur"]},
                    voice_prefix,
                ) + warn,
                reply_markup=wallet_kb(wallet_key, undo_tx_id=tx_id),
                parse_mode="HTML",
            )
            return

        await message.answer(
            f"{voice_prefix}Не нашёл открытый долг{' для «' + h(person) + '»' if person else ''}. Список активных долгов: /debts",
            reply_markup=wallet_kb(wallet_key),
            parse_mode="HTML",
        )
        return

    # ── Branch B: Regular Expense / Income (NO Goals!) ──
    tx_id = _next_id(wallet, 0)
    tx_record = {
        "id": tx_id,
        "type": parsed["type"],
        "amount": parsed["amount"],
        "accId": parsed["accId"],
        "toAccId": "",
        "ico": parsed["ico"],
        "cat": parsed["cat"],
        "subcat": parsed.get("subcat", ""),
        "note": parsed["note"],
        "date": parsed["date"],
    }
    wallet.setdefault("txs", []).insert(0, tx_record)
    await save_wallet(wallet_key, wallet, existing=wallet)

    await message.answer(
        format_tx_reply(parsed, voice_prefix),
        reply_markup=wallet_kb(wallet_key, undo_tx_id=tx_id),
        parse_mode="HTML",
    )


# ── Telegram Handlers ─────────────────────────────────────────────────────────

@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    wallet_key = await get_or_create_tg_wallet_key(message.from_user.id)
    try:
        await bot.set_chat_menu_button(
            chat_id=message.chat.id,
            menu_button=MenuButtonWebApp(
                text="Меню",
                web_app=WebAppInfo(url=f"{APP_URL}?key={wallet_key}&v=60"),
            ),
        )
    except Exception:
        pass

    await message.answer(
        f"👑 <b>Добро пожаловать в Gold Finance!</b>\n\n"
        f"🔑 <b>Ключ кошелька:</b> <code>{h(wallet_key)}</code>\n\n"
        "✍️ <b>Пиши текстом или голосом — все расходы, доходы и долги:</b>\n"
        "• <code>обед 35000</code> / <code>такси 18к</code>\n"
        "• <code>контракт 3.5 млн наличные</code>\n"
        "• <code>карго 180000</code> / <code>яндекс плюс 25000</code>\n"
        "• <code>закят 150000 картой</code> / <code>садака 20000</code>\n"
        "• <code>зарплата 5 млн</code> / <code>кешбэк 50300 uzum</code>\n"
        "• <code>дал в долг Али 200к</code> / <code>занял у Бобура 50$</code>\n"
        "• <code>Али вернул 100к</code> / <code>отдал долг Бобуру 50$</code>\n\n"
        "📋 Команды: /debts • /balance • /today • /cats • /key",
        reply_markup=wallet_kb(wallet_key),
        parse_mode="HTML",
    )


@dp.message(Command("key"))
async def cmd_key(message: types.Message):
    wallet_key = await get_or_create_tg_wallet_key(message.from_user.id)
    await message.answer(
        f"🔑 Твой личный ключ кошелька:\n<code>{h(wallet_key)}</code>\n\n"
        "Нажми на него, чтобы скопировать и вставить в приложении.",
        reply_markup=wallet_kb(wallet_key),
        parse_mode="HTML",
    )


@dp.message(Command("cats"))
async def cmd_cats(message: types.Message):
    wallet_key = await get_or_create_tg_wallet_key(message.from_user.id)
    await message.answer(
        "<b>Все категории, которые понимает бот (RU / UZ / EN):</b>\n\n"
        "<b>📉 Расходы:</b>\n"
        "🍔 Еда — <code>обед 35000</code>, <code>кофе 18к</code>, <code>корзинка 120000</code>\n"
        "🚕 Транспорт — <code>такси 20к</code>, <code>автобус 2000</code>, <code>атто 50к</code>\n"
        "🎓 Учёба — <code>контракт 3.5 млн</code>, <code>тетрадь и ручка 25к</code>\n"
        "🇨🇳 Китай и Карго — <code>карго 180к</code>, <code>pinduoduo 200к</code>\n"
        "📱 Связь и подписки — <code>яндекс плюс 25к</code>, <code>beeline 45к</code>\n"
        "👕 Одежда — <code>кроссовки 450к</code>, <code>куртка 600к</code>\n"
        "🏠 Дом — <code>аренда 300$</code>, <code>свет 90к</code>\n"
        "💊 Здоровье — <code>аптека 75к</code>, <code>стоматолог 300к</code>\n"
        "🛍 Покупки — <code>подарок маме 200к</code>, <code>uzum market 150к</code>\n"
        "🤲 Пожертвования — <code>закят 150к</code>, <code>садака 20к</code>, <code>эхсон 100к</code>\n"
        "💇‍♂️ Уход и спорт — <code>барбер 80к</code>, <code>зал 300к</code>\n"
        "💳 Кредит / рассрочка — <code>uzum nasiya 350к</code>\n"
        "🧩 Прочее — любая другая сумма и слово\n\n"
        "<b>📈 Доходы:</b>\n"
        "💼 Зарплата — <code>зарплата 5 млн</code>, <code>oylik 4 mln</code>\n"
        "🤝 Аванс — <code>аванс 1 млн</code>\n"
        "💸 Кешбэк — <code>кешбэк 50300 uzum</code>\n"
        "💰 Продажи — <code>продал телефон 2 млн</code>, <code>фриланс 100$</code>\n"
        "🎁 Подарок — <code>подарили 300к</code>\n"
        "↩️ Возврат — <code>возврат за заказ 85к</code>\n"
        "✨ Другое — <code>доход 200к</code>, <code>+150000</code>\n\n"
        "<b>🔄 Все 4 вида долгов:</b>\n"
        "🤝 Я занял — <code>занял у Али 200к</code>, <code>Alidan qarz oldim 200k</code>\n"
        "📤 Я одолжил — <code>дал в долг Бобуру 50$</code>, <code>Boburga qarz berdim 50$</code>\n"
        "💳 Я вернул — <code>отдал долг Али 100к</code>, <code>закрыл долг Али</code>\n"
        "↩️ Мне вернули — <code>Бобур вернул 25$</code>, <code>мне вернули долг 100к</code>\n\n"
        "<i>Суммы можно писать как <code>50к</code>, <code>1.5 млн</code>, <code>200 000</code>, <code>100$</code>, <code>наличные</code> / <code>картой</code>.</i>",
        reply_markup=wallet_kb(wallet_key),
        parse_mode="HTML",
    )


@dp.message(Command("debts"))
async def cmd_debts(message: types.Message):
    wallet_key = await get_or_create_tg_wallet_key(message.from_user.id)
    wallet = await load_wallet(wallet_key)
    open_debts = [d for d in wallet.get("debts", []) if not d.get("closed")]
    accs = wallet.get("accounts", [])
    if not open_debts:
        await message.answer(
            "📭 <b>Активных долгов нет.</b>",
            reply_markup=wallet_kb(wallet_key),
            parse_mode="HTML",
        )
        return

    owe_list = [d for d in open_debts if _norm_dir(d.get("dir")) == "in"]
    owed_list = [d for d in open_debts if _norm_dir(d.get("dir")) == "out"]

    lines = ["<b>📋 Активные долги:</b>\n"]
    if owe_list:
        lines.append("<b>🔴 Я должен:</b>")
        for d in owe_list:
            tot, pd, rem = get_debt_orig_and_rem(d)
            cur = h(get_debt_cur(d, accs))
            tag = " 💳" if is_credit_debt(d) else ""
            lines.append(f"• {h(get_debt_name(d))}{tag}: <b>{fmt_num(rem)} {cur}</b> <i>(из {fmt_num(tot)})</i>")
        lines.append("")
    if owed_list:
        lines.append("<b>🟢 Мне должны:</b>")
        for d in owed_list:
            tot, pd, rem = get_debt_orig_and_rem(d)
            cur = h(get_debt_cur(d, accs))
            tag = " 💳" if is_credit_debt(d) else ""
            lines.append(f"• {h(get_debt_name(d))}{tag}: <b>{fmt_num(rem)} {cur}</b> <i>(из {fmt_num(tot)})</i>")

    await message.answer("\n".join(lines), reply_markup=wallet_kb(wallet_key), parse_mode="HTML")


@dp.message(Command("balance"))
async def cmd_balance(message: types.Message):
    wallet_key = await get_or_create_tg_wallet_key(message.from_user.id)
    wallet = await load_wallet(wallet_key)
    accounts = wallet.get("accounts", [])
    rates = wallet.get("rates", {"UZS": 1, "USD": 12138.78, "RUB": 146.66, "EUR": 13146.00})
    bals = {a["id"]: float(a.get("init") or 0) for a in accounts}
    acc_map = {a["id"]: a for a in accounts}

    for tx in wallet.get("txs", []):
        aid = tx.get("accId")
        amt = float(tx.get("amount") or 0)
        tt = tx.get("type")
        if aid not in bals:
            continue
        if tt == "inc":
            bals[aid] += amt
        elif tt == "exp":
            bals[aid] -= amt
        elif tt in ("tr", "transfer"):
            bals[aid] -= amt
            toid = tx.get("toAccId")
            if toid in bals:
                to_amt = float(tx.get("toAmount") or 0)
                if not to_amt:
                    c_from = acc_map[aid].get("cur", "UZS")
                    c_to = acc_map[toid].get("cur", "UZS")
                    uzs_val = amt * float(rates.get(c_from, 1))
                    to_amt = uzs_val / max(float(rates.get(c_to, 1)), 1e-6)
                bals[toid] += to_amt

    lines = ["<b>💰 Баланс по счетам:</b>\n"]
    total_uzs = 0.0
    for a in accounts:
        if not a.get("on", True):
            continue
        b = bals.get(a["id"], 0.0)
        cur = a.get("cur", "UZS")
        total_uzs += b * float(rates.get(cur, 1))
        lines.append(f"• {h(a.get('name', ''))}: <b>{fmt_num(b)} {h(cur)}</b>")
    lines.append(f"\n📊 Итого (~в UZS): <b>{fmt_num(total_uzs)} UZS</b>")
    await message.answer("\n".join(lines), reply_markup=wallet_kb(wallet_key), parse_mode="HTML")


@dp.message(Command("today"))
async def cmd_today(message: types.Message):
    wallet_key = await get_or_create_tg_wallet_key(message.from_user.id)
    wallet = await load_wallet(wallet_key)
    today_prefix = datetime.now(TZ_TASHKENT).strftime("%Y-%m-%d")
    acc_map = {a["id"]: a for a in wallet.get("accounts", [])}
    rates = wallet.get("rates", {"UZS": 1, "USD": 12138.78, "RUB": 146.66, "EUR": 13146.00})

    today_txs = [t for t in wallet.get("txs", []) if str(t.get("date", "")).startswith(today_prefix)]
    if not today_txs:
        await message.answer(
            f"📅 За сегодня ({today_prefix}) операций пока нет.",
            reply_markup=wallet_kb(wallet_key),
            parse_mode="HTML",
        )
        return

    inc_uzs = exp_uzs = 0.0
    cat_totals: dict[str, float] = {}
    for t in today_txs:
        cur = acc_map.get(t.get("accId"), {}).get("cur", "UZS")
        val = float(t.get("amount") or 0) * float(rates.get(cur, 1))
        if t.get("type") == "inc":
            inc_uzs += val
        elif t.get("type") == "exp":
            exp_uzs += val
            key = f"{t.get('ico', '🧩')} {t.get('cat', 'Прочее')}"
            cat_totals[key] = cat_totals.get(key, 0.0) + val

    lines = [
        f"<b>📅 Сводка за {today_prefix}</b> ({len(today_txs)} оп.):\n",
        f"📈 Доходы: <b>+{fmt_num(inc_uzs)} UZS</b>",
        f"📉 Расходы: <b>-{fmt_num(exp_uzs)} UZS</b>",
    ]
    if cat_totals:
        lines.append("\n<b>Расходы по категориям:</b>")
        for k, v in sorted(cat_totals.items(), key=lambda x: -x[1]):
            lines.append(f"• {h(k)}: <b>{fmt_num(v)} UZS</b>")
    await message.answer("\n".join(lines), reply_markup=wallet_kb(wallet_key), parse_mode="HTML")


@dp.callback_query(F.data.startswith("dp:"))
async def cb_debt_pick(query: CallbackQuery):
    parts = query.data.split(":")
    if len(parts) != 3:
        return await query.answer("Ошибка выбора")
    _, token, choice = parts
    raw_pend = await redis_get(f"gf:pend:{token}")
    if not raw_pend:
        await query.message.edit_text("⏳ Время выбора истекло. Отправь сообщение ещё раз.")
        return await query.answer("Истекло")

    pend = json.loads(raw_pend)
    if pend.get("uid") != query.from_user.id:
        return await query.answer("Не твоя операция", show_alert=True)

    await redis_del(f"gf:pend:{token}")
    wallet_key = pend["key"]
    wallet = await load_wallet(wallet_key)
    accounts = wallet.get("accounts", [])
    action = pend["action"]
    amount = float(pend["amount"])
    note = pend.get("note", "")
    date_str = pend.get("date") or now_tashkent_str()
    raw_text = pend.get("raw_text", "")
    explicit_cur = pend.get("explicit_cur")

    if choice == "x":
        cur = explicit_cur or "UZS"
        acc = choose_account(accounts, cur, raw_text, False)
        tx_type = "exp" if action == "repay_owe" else "inc"
        ico = "💳" if action == "repay_owe" else "📥"
        cat = "Оплата долга" if action == "repay_owe" else "Возврат долга"
        tx_id = _next_id(wallet, 0)
        tx_record = {
            "id": tx_id,
            "type": tx_type,
            "amount": amount,
            "accId": acc["id"],
            "toAccId": "",
            "ico": ico,
            "cat": cat,
            "subcat": "",
            "note": note or cat,
            "date": date_str,
        }
        wallet.setdefault("txs", []).insert(0, tx_record)
        await save_wallet(wallet_key, wallet, existing=wallet)
        await query.message.edit_text(
            format_tx_reply({**tx_record, "accName": acc["name"], "accCur": acc["cur"]}),
            reply_markup=wallet_kb(wallet_key, undo_tx_id=tx_id),
            parse_mode="HTML",
        )
        return await query.answer("Записано")

    try:
        idx = int(choice)
        debt_id = pend["debt_ids"][idx]
    except Exception:
        return await query.answer("Ошибка выбора")

    debt = next((d for d in wallet.get("debts", []) if str(d.get("id")) == str(debt_id)), None)
    if not debt:
        await query.message.edit_text("⚠️ Эта карточка долга уже удалена.")
        return await query.answer("Не найдено")

    debt_cur = get_debt_cur(debt, accounts) or explicit_cur or "UZS"
    acc = choose_account(accounts, debt_cur, raw_text, False)
    res = apply_debt_repay(wallet, debt, amount, acc, note, date_str)
    await save_wallet(wallet_key, wallet, existing=wallet)
    await query.message.edit_text(
        format_debt_reply(res, action),
        reply_markup=wallet_kb(wallet_key, undo_tx_id=res["tx"]["id"]),
        parse_mode="HTML",
    )
    await query.answer("Готово")


@dp.callback_query(F.data.startswith("undo:"))
async def cb_undo(query: CallbackQuery):
    parts = query.data.split(":")
    if len(parts) != 3:
        return await query.answer("Ошибка отмены")
    _, wallet_key, tx_id_str = parts
    wallet = await load_wallet(wallet_key)
    ok, extra_msg = rollback_tx(wallet, tx_id_str)
    if ok:
        await save_wallet(wallet_key, wallet, existing=wallet)
        extra_line = f"\n{h(extra_msg)}" if extra_msg else ""
        await query.message.edit_text(
            f"🗑 <b>Операция отменена и удалена из кошелька.</b>{extra_line}",
            parse_mode="HTML",
        )
        await query.answer("Удалено")
    else:
        await query.answer("Запись уже была удалена")


@dp.message(F.voice)
async def voice_tx_handler(message: types.Message):
    try:
        file_info = await bot.get_file(message.voice.file_id)
        buf = await bot.download_file(file_info.file_path)
        recognized = await asyncio.to_thread(transcribe_voice_gemini, buf.read())
    except Exception:
        recognized = ""

    if not recognized:
        await message.answer(
            "⚠️ Не удалось распознать голосовое сообщение. Попробуй сказать чётче или напиши текстом."
        )
        return

    await process_and_reply_tx(message, recognized, voice_prefix=f"🎙 <i>{h(recognized)}</i>\n\n")


@dp.message(F.text)
async def text_tx_handler(message: types.Message):
    await process_and_reply_tx(message, message.text)


# ── FastAPI Routes ────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
@app.get("/app", response_class=HTMLResponse)
async def web_app():
    if HTML_PATH.exists():
        return HTMLResponse(
            content=HTML_PATH.read_text(encoding="utf-8"),
            headers=NO_CACHE_HEADERS,
        )
    return HTMLResponse("<h1>Файл app.html не найден</h1>", headers=NO_CACHE_HEADERS)


@app.get("/api/tg-auth")
async def api_tg_auth(tg_id: str):
    if not tg_id or not tg_id.isdigit():
        return JSONResponse({"ok": False, "error": "invalid tg_id"}, status_code=400, headers=NO_CACHE_HEADERS)
    wallet_key = await get_or_create_tg_wallet_key(tg_id)
    wallet = await load_wallet(wallet_key)
    return JSONResponse({"ok": True, "walletKey": wallet_key, "state": wallet}, headers=NO_CACHE_HEADERS)


@app.post("/api/new-wallet")
async def api_new_wallet():
    for _ in range(8):
        candidate = generate_wallet_key()
        if not await redis_get(f"gf:wallet:{candidate}"):
            fresh = default_wallet_state(candidate)
            await save_wallet(candidate, fresh)
            return JSONResponse({"ok": True, "walletKey": candidate, "state": fresh}, headers=NO_CACHE_HEADERS)
    fallback = generate_wallet_key()
    fresh = default_wallet_state(fallback)
    await save_wallet(fallback, fresh)
    return JSONResponse({"ok": True, "walletKey": fallback, "state": fresh}, headers=NO_CACHE_HEADERS)


@app.api_route("/api/sms", methods=["GET", "POST"])
async def api_sms(request: Request):
    key = request.query_params.get("key", "")
    text = request.query_params.get("text", "")
    if request.method == "POST":
        try:
            body = await request.json()
            key = body.get("key", key)
            text = body.get("text", text)
        except Exception:
            pass
    clean_key = (key or "").strip().upper()
    if not re.match(r"^GF-\d{4}-\d{4}$", clean_key) or not text:
        return JSONResponse({"ok": False, "error": "bad params"}, status_code=400, headers=NO_CACHE_HEADERS)
    wallet = await load_wallet(clean_key)
    parsed = parse_transaction_text(text, wallet.get("accounts", []), allow_debts=False)
    if not parsed or parsed.get("kind") != "tx":
        return JSONResponse({"ok": False, "error": "unrecognized"}, status_code=422, headers=NO_CACHE_HEADERS)
    tx_id = _next_id(wallet, 0)
    tx_record = {
        "id": tx_id,
        "type": parsed["type"],
        "amount": parsed["amount"],
        "accId": parsed["accId"],
        "toAccId": "",
        "ico": parsed["ico"],
        "cat": parsed["cat"],
        "subcat": parsed.get("subcat", ""),
        "note": parsed["note"],
        "date": parsed["date"],
    }
    wallet.setdefault("txs", []).insert(0, tx_record)
    await save_wallet(clean_key, wallet, existing=wallet)
    return JSONResponse({"ok": True, "tx": tx_record}, headers=NO_CACHE_HEADERS)


@app.get("/api/sync")
async def api_sync_get(key: str):
    clean_key = (key or "").strip().upper()
    if not re.match(r"^GF-\d{4}-\d{4}$", clean_key):
        return JSONResponse({"ok": False, "error": "invalid key"}, status_code=400, headers=NO_CACHE_HEADERS)
    raw = await redis_get(f"gf:wallet:{clean_key}")
    if not raw:
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404, headers=NO_CACHE_HEADERS)
    data = json.loads(raw)
    data.setdefault("deletedIds", [])
    return JSONResponse({"ok": True, "state": data}, headers=NO_CACHE_HEADERS)


@app.post("/api/sync")
async def api_sync_post(request: Request):
    body = await request.json()
    clean_key = (body.get("key") or "").strip().upper()
    incoming = body.get("state")
    if not re.match(r"^GF-\d{4}-\d{4}$", clean_key) or not isinstance(incoming, dict):
        return JSONResponse({"ok": False, "error": "bad payload"}, status_code=400, headers=NO_CACHE_HEADERS)

    raw_existing = await redis_get(f"gf:wallet:{clean_key}")
    existing = json.loads(raw_existing) if raw_existing else None

    if existing:
        ex_ts = int(existing.get("updatedAt") or 0)
        in_ts = int(incoming.get("updatedAt") or 0)
        if in_ts and ex_ts and in_ts < ex_ts:
            return JSONResponse(
                {"ok": True, "stale": True, "state": existing, "updatedAt": ex_ts},
                headers=NO_CACHE_HEADERS,
            )

    saved = await save_wallet(clean_key, incoming, existing=existing)
    return JSONResponse(
        {"ok": True, "updatedAt": saved["updatedAt"], "state": saved},
        headers=NO_CACHE_HEADERS,
    )


@app.get("/api/rates")
async def get_rates():
    global _RATES_CACHE
    now = time.time()
    if _RATES_CACHE and (now - _RATES_CACHE["ts"] < 1800):
        return _RATES_CACHE["data"]
    try:
        data = await asyncio.to_thread(_fetch_cbu_sync)
        _RATES_CACHE = {"ts": now, "data": data}
        return data
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.get("/manifest.json")
async def manifest():
    return JSONResponse(
        {
            "name": "Gold Finance",
            "short_name": "Gold Finance",
            "start_url": "/",
            "display": "standalone",
            "background_color": "#09090B",
            "theme_color": "#09090B",
            "icons": [
                {
                    "src": "/apple-touch-icon.png",
                    "sizes": "180x180",
                    "type": "image/png",
                }
            ],
        },
        headers=NO_CACHE_HEADERS,
    )


@app.get("/apple-touch-icon.png")
async def apple_icon():
    return Response(content=get_gold_icon_png(), media_type="image/png")


@app.get("/health")
async def health():
    return {
        "ok": True,
        "version": "6.0-sync",
        "redis": bool(REDIS_URL and REDIS_TOKEN),
        "gemini": bool(os.getenv("GEMINI_API_KEY")),
    }


@app.post("/api/webhook")
async def telegram_webhook(request: Request):
    data = await request.json()
    update = types.Update.model_validate(data, context={"bot": bot})
    await dp.feed_update(bot, update)
    return {"ok": True}
