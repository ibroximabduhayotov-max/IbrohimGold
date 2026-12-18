import os
import re
import json
import time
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


async def redis_set(key: str, value: str):
    return await asyncio.to_thread(_redis_cmd_sync, ["SET", key, value])


def default_wallet_state(wallet_key: str) -> dict:
    return {
        "walletKey": wallet_key,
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
            data.setdefault("accounts", default_wallet_state(wallet_key)["accounts"])
            data.setdefault("txs", [])
            data.setdefault("debts", [])
            data.setdefault("deletedIds", [])
            data.setdefault("goals", [])
            data.setdefault("planned", [])
            data.setdefault("loyalty", [])
            data.setdefault("budget", 0)
            data.setdefault("rates", {"UZS": 1, "USD": 12138.78, "RUB": 146.66, "EUR": 13146.00})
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

    data["deletedIds"] = list(del_set)[-500:]
    data["txs"] = [t for t in data.get("txs", []) if str(t.get("id")) not in del_set]
    data["debts"] = [d for d in data.get("debts", []) if str(d.get("id")) not in del_set]
    data["walletKey"] = wallet_key

    prev_ts = max(
        int(data.get("updatedAt") or 0),
        int((existing or {}).get("updatedAt") or 0),
    )
    now_ms = int(time.time() * 1000)
    data["updatedAt"] = max(now_ms, prev_ts + 1)

    await redis_set(f"gf:wallet:{wallet_key}", json.dumps(data, ensure_ascii=False))
    return data


def get_gold_icon_png() -> bytes:
    global _ICON_CACHE
    if _ICON_CACHE is not None:
        return _ICON_CACHE
    w = h = 180
    cx = cy = w / 2
    raw = bytearray()
    for y in range(h):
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

    ihdr = struct.pack("!IIBBBBB", w, h, 8, 6, 0, 0, 0)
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


def fmt_num(n: float) -> str:
    val = round(float(n or 0), 2)
    if abs(val - round(val)) < 1e-9:
        return f"{int(round(val)):,}".replace(",", " ")
    int_p, dec_p = f"{val:.2f}".split(".")
    return f"{int(int_p):,}".replace(",", " ") + "." + dec_p


def md_escape(text: str) -> str:
    return re.sub(r"([_*`\[\]])", r"\\\1", str(text or ""))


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
    if m.startswith(("млн", "миллион", "mln")):
        val *= 1_000_000.0
    elif m:
        val *= 1_000.0
    return val


def _extract_amount_and_span(raw_text: str) -> tuple[float | None, tuple[int, int] | None, bool]:
    amt_field = re.search(
        r"(?:Сумма|Summa|Miqdor)\s*:\s*(\d{1,3}(?:[\s.,]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)",
        raw_text,
        re.IGNORECASE,
    )
    if amt_field:
        return _parse_amount(amt_field.group(1)), amt_field.span(), True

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
        r"(?<!\d)(\d{1,3}(?:[\s.,]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)\s*(млн\.?|миллион[а-я]*|mln|к|k|тыс\.?|тысяч[иа]?)?(?=$|\s|[^\w\d]|сум|uzs|usd|eur|rub)",
        sanitized,
        re.IGNORECASE,
    )
    if not m:
        return None, None, False
    val = _parse_amount(m.group(1), (m.group(2) or "").lower())
    return (val if val > 0 else None), (0, 0), False


def _pick_account_and_currency(raw_text: str, low: str, accounts: list[dict], is_bank_notif: bool = False):
    card_match = re.search(r"\*{1,4}(\d{4})", raw_text)
    card_last4 = card_match.group(1) if card_match else ""

    if re.search(r"\$|usd|доллар|бакс", low):
        cur = "USD"
    elif re.search(r"€|eur|евро", low):
        cur = "EUR"
    elif re.search(r"₽|rub|рубл", low):
        cur = "RUB"
    else:
        cur = "UZS"

    want_card = is_bank_notif or bool(
        re.search(r"\b(карт\w*|uzcard|humo|visa|mastercard|безнал\w*|терминал\w*)\b", low)
    )
    want_cash = bool(re.search(r"\b(налич\w*|кеш|кэш|нал)\b", low)) and not is_bank_notif

    chosen_acc = None
    if card_last4:
        for a in accounts:
            if card_last4 in a.get("name", ""):
                chosen_acc = a
                break
    if not chosen_acc:
        for a in accounts:
            aname = a.get("name", "").lower()
            if a.get("cur") == cur:
                if want_cash and "налич" in aname:
                    chosen_acc = a
                    break
                if want_card and any(k in aname for k in ("карт", "uzcard", "humo", "visa", "hamkor", "tez", "uzum")):
                    chosen_acc = a
                    break
    if not chosen_acc:
        for a in accounts:
            if a.get("cur") == cur:
                chosen_acc = a
                break
    if not chosen_acc and accounts:
        chosen_acc = accounts[0]
    return chosen_acc, cur


def _detect_subcat(cat: str, low: str) -> str:
    if cat == "Пожертвования":
        if re.search(r"закят|закот|закат|zakot", low):
            return "Закят (Zakot)"
        if re.search(r"фитр|fitr", low):
            return "Фитр-садака (Fitr)"
        if re.search(r"садака|садақа|sadaqa", low):
            return "Садака (Sadaqa)"
        if re.search(r"эхсон|эҳсон|ehson|помощ", low):
            return "Помощь / Эхсон (Ehson)"
        return "Благотворительность"
    if cat == "Кешбэк":
        if re.search(r"uzum|узум", low):
            return "Uzum Bank"
        if re.search(r"hamkor|хамкор", low):
            return "Hamkorbank"
        if re.search(r"tbc|тбс", low):
            return "TBC Bank"
        if re.search(r"payme|пейми|click|клик", low):
            return "Payme / Click"
        return ""
    if cat == "Связь и подписки":
        if re.search(r"яндекс\s*(плюс|подписк\w*|музык\w*)|yandex\s*(plus|sub|music)", low):
            return "Яндекс Плюс"
        if re.search(r"кинопоиск|kinopoisk", low):
            return "Кинопоиск"
        if re.search(r"netflix|нетфликс", low):
            return "Netflix"
        if re.search(r"youtube|ютуб|spotify|спотифай|apple\s*music", low):
            return "YouTube / Музыка"
        if re.search(r"telegram|телеграм|chatgpt|gpt|gemini|icloud", low):
            return "Telegram / AI"
        if re.search(r"вайфай|wi-?fi|домашн\w*\s*интернет|узонлайн|uzonline|sarkor|turon", low):
            return "Интернет / Wi-Fi"
        if re.search(r"сим|тариф|баланс|мобил|beeline|билайн|ucell|юселл|uzmobile|узмобайл|mobiuz|мобиуз|humans|хьюманс", low):
            return "Сим-карта / Тариф"
        return "Подписка / Тариф"
    if cat == "Учёба":
        if re.search(r"контракт|контакт\s+(?:за\s+)?уч[её]б", low):
            return "Контракт"
        if re.search(r"ручк|тетрад|карандаш|блокнот|канцтовар|распечатк", low):
            return "Тетрадь и ручка"
    if cat == "Китай и Карго":
        if re.search(r"карго|cargo|доставк|вес", low):
            return "Оплата карго"
        return "Товар из Китая"
    return ""


def _match_active_debt(debts: list[dict], expected_dir: str, low_text: str) -> tuple[dict | None, list[dict]]:
    candidates = [d for d in debts if not d.get("closed") and d.get("dir") == expected_dir]
    if not candidates:
        return None, []

    tokens = re.findall(r"[а-яёa-zўқғҳ']+", low_text)
    best = None
    best_score = 0
    for d in candidates:
        pname = str(d.get("person") or "").strip().lower()
        if not pname:
            continue
        score = 0
        if re.search(rf"(?<!\w){re.escape(pname)}(?!\w)", low_text):
            score = 3
        elif pname in low_text and len(pname) >= 3:
            score = 2
        else:
            stem = pname[:-1] if len(pname) >= 4 else pname
            if len(stem) >= 3:
                for tok in tokens:
                    if tok.startswith(stem) or (len(tok) >= 3 and pname.startswith(tok)):
                        score = 1
                        break
        if score > best_score:
            best_score = score
            best = d

    if best and best_score > 0:
        return best, candidates
    if len(candidates) == 1:
        return candidates[0], candidates
    return None, candidates


def _clean_debt_person_and_note(raw_text: str, is_uz: bool = False) -> tuple[str, str]:
    s = re.sub(r"\*{1,4}\d{4}", " ", raw_text)
    s = re.sub(r"\b\d{1,2}\.\d{1,2}\.\d{2,4}\b", " ", s)
    s = re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", " ", s)
    s = re.sub(
        r"\d[\d\s.,]*(?:млн\.?|миллион[а-я]*|mln|к|k|тыс\.?|тысяч[иа]?)?",
        " ",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(
        r"\b(на\s+карту|с\s+карты|на\s+сч[её]т|со\s+сч[её]та|наличными|наличные|наличка|наличкой|картой|карта|кеш|кэш|нал|uzcard|humo|visa|mastercard|hamkor\w*|uzum\w*|сум|сумов|сума|uzs|usd|eur|rub|доллар\w*|рубл\w*|евро|бакс\w*|только\s+что|сегодня|вчера|позавчера|сейчас|уже|утром|днём|днем|вечером|плюс|минус|мне|себе|ему|ей|нам|им|я|мы|деньги|денег)\b",
        " ",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"[\$€₽+\-.,:;!?/\\|\"'()]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()

    note = ""
    reason_m = re.search(r"\b(?:за|для|на)\s+([а-яёa-zўқғҳ'].+)$", s, re.IGNORECASE)
    if reason_m:
        note = reason_m.group(0).strip()
        s = (s[:reason_m.start()] + " ").strip()

    explicit_person = ""
    prep_m = re.search(r"\b(?:у|от)\s+([а-яёa-zўқғҳ']+)", s, re.IGNORECASE)
    if prep_m:
        cand = prep_m.group(1).strip()
        if cand.lower() not in {"долг", "долга", "в", "с", "на"}:
            explicit_person = cand

    cleaned = re.sub(
        r"\b(взял\w*|занял\w*|дал\w*|одолжил\w*|вернул\w*|отдал\w*|погасил\w*|оплатил\w*|выплатил\w*|закрыл\w*|получил\w*|передал\w*|перевел\w*|перевёл\w*|скинул\w*|возврат\w*|оплат\w*|погашен\w*|долг\w*|в\s+долг|часть|частично|полностью|қарз\w*|qarz\w*|олдим|олди|бердим|берди|қайтардим|қайтарди|тўладим|туладим|oldim|oldi|berdim|berdi|qaytardim|qaytardi|to'?ladim|у|от|в|к|по|с|со|из|и|на|за|для)\b",
        " ",
        s,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    person = explicit_person if explicit_person else cleaned
    if is_uz and person and len(person) >= 5:
        p_low = person.lower()
        if p_low.endswith(("дан", "dan")) and p_low not in {"богдан", "руслан", "жардан"}:
            person = person[:-3]
        elif p_low.endswith(("га", "ga")) and not re.match(r"^(ольг|инг|марго|олг)", p_low):
            person = person[:-2]

    person_words = person.split()[:2]
    person = " ".join(w[0].upper() + w[1:] for w in person_words if w)
    if len(person) > 32:
        person = person[:32].strip()
    return person, note


def parse_debt_action(raw_text: str, accounts: list[dict], debts: list[dict]) -> dict | None:
    text = raw_text.strip()
    low = text.lower()

    is_bank_notif = bool(
        re.search(
            r"\b(spisanie|списание|oplata|оплата|platezh|платеж|платёж|pokupka|покупка|xarid|to'lov|tolov|chiqim|kirim|popolnenie|пополнение|zachislenie|зачисление|kirimi|uzcard|humo|visauzum|balans|ostatok|остаток|доступно|qoldiq|miqdor|summa|сумма)\b",
            low,
        )
    )
    has_explicit_debt_word = bool(re.search(r"\b(в\s+долг|долг\w*|қарз\w*|qarz\w*)\b", low))
    if is_bank_notif and not has_explicit_debt_word:
        return None
    if re.search(r"кредит\w*|рассрочк\w*|ипотек\w*", low) and not re.search(r"\b(в\s+долг|қарз\w*|qarz\w*)\b", low):
        return None

    is_uz = bool(re.search(r"\b(қарз\w*|qarz\w*|олдим|бердим|қайтардим|қайтарди|тўладим|oldim|berdim|qaytardim|qaytardi|to'?ladim)\b", low))

    action = ""
    debt_dir = ""

    # 1. Кто-то вернул долг МНЕ (repay, dir='out', tx='inc')
    lead_stripped = re.sub(
        r"^(?:сегодня|вчера|позавчера|утром|днём|днем|вечером|только\s+что|уже|сейчас)\s+",
        "",
        low,
    )
    name_returned = bool(
        re.match(
            r"^(?!(?:я|мы|ты|он|она|они|только|уже|сегодня|вчера|сейчас|вернул\w*|отдал\w*|погасил\w*|закрыл\w*|оплатил\w*|перев[её]л\w*)\b)[а-яёa-zўқғҳ']+\s+(?:мне\s+)?(?:вернул|отдал|погасил|закрыл|скинул)\w*\b",
            lead_stripped,
        )
    )
    if (
        re.search(r"\b(вернули\s+долг|мне\s+вернул\w*|отдали\s+долг|погасили\s+долг|возврат\s+долга|получил\w*\s+(?:возврат\s+)?долг\w*|қарз\w*\s+қайтарди\b|qarz\w*\s+qaytardi\b)\b", low)
        or (re.search(r"\b(вернул\w*|возврат\w*)\b", low) and has_explicit_debt_word and re.search(r"\bот\s+[а-яёa-zўқғҳ']+", low))
        or (name_returned and has_explicit_debt_word)
        or (text.startswith("+") and has_explicit_debt_word)
    ):
        action = "repay"
        debt_dir = "out"

    # 2. Я вернул / оплатил СВОЙ долг (repay, dir='in', tx='exp')
    elif (
        re.search(r"\b(вернул\w*\s+долг|отдал\w*\s+долг|погасил\w*\s+долг|оплатил\w*\s+долг|выплатил\w*\s+долг|закрыл\w*\s+долг|оплата\s+долга|погашение\s+долга|қарз\w*\s+қайтардим|қарз\w*\s+т[ўу]ладим|qarz\w*\s+qaytardim|qarz\w*\s+to'?ladim)\b", low)
        or (has_explicit_debt_word and re.search(r"\b(вернул\w*|отдал\w*|погасил\w*|выплатил\w*|оплатил\w*|закрыл\w*)\b", low))
    ):
        action = "repay"
        debt_dir = "in"

    # 3. Я взял в долг (create, dir='in', tx='inc')
    elif (
        re.search(r"\b(взял\w*\s+(?:в\s+)?долг|занял\w*\s+(?:в\s+долг|у\s+)|одолжил\w*\s+(?:[\d\s.,кkтысмлн$€₽]+\s+)?у\s+|қарз\w*\s+олдим|qarz\w*\s+oldim|қарз\w*\s+берди\b|qarz\w*\s+berdi\b)\b", low)
        or re.search(r"\b(взял\w*|занял\w*)\b.*\bв\s+долг\b", low)
        or (re.search(r"\bзанял\w*\b", low) and not re.search(r"\bдал\w*\b", low))
    ):
        action = "create"
        debt_dir = "in"

    # 4. Я дал в долг (create, dir='out', tx='exp')
    elif (
        re.search(r"\b(дал\w*\s+(?:в\s+)?долг|одолжил\w*|қарз\w*\s+бердим|qarz\w*\s+berdim)\b", low)
        or (re.search(r"\bдал\w*\b", low) and has_explicit_debt_word)
    ):
        action = "create"
        debt_dir = "out"

    else:
        return None

    amount, _, _ = _extract_amount_and_span(text)
    if not amount or amount <= 0:
        return None

    chosen_acc, cur = _pick_account_and_currency(text, low, accounts, is_bank_notif=False)
    person, note = _clean_debt_person_and_note(text, is_uz=is_uz)

    matched_debt = None
    candidates = []
    if action == "repay":
        matched_debt, candidates = _match_active_debt(debts, debt_dir, low)
        if matched_debt and not person:
            person = str(matched_debt.get("person") or "")

    return {
        "action": action,
        "dir": debt_dir,
        "amount": amount,
        "accId": chosen_acc["id"] if chosen_acc else "a1",
        "accName": chosen_acc["name"] if chosen_acc else "Наличные UZS",
        "accCur": chosen_acc["cur"] if chosen_acc else cur,
        "person": person or "Без имени",
        "note": note,
        "matchedDebt": matched_debt,
        "candidates": candidates,
        "date": datetime.now(TZ_TASHKENT).strftime("%Y-%m-%dT%H:%M"),
        "dateOnly": datetime.now(TZ_TASHKENT).strftime("%Y-%m-%d"),
    }


def parse_transaction_text(text: str, accounts: list[dict], goals: list[dict] | None = None) -> dict | None:
    raw_text = text.strip()
    num_val, amt_span, is_amt_field = _extract_amount_and_span(raw_text)
    if not num_val or num_val <= 0:
        return None

    low = raw_text.lower()
    is_bank_notif = bool(
        re.search(
            r"\b(spisanie|списание|oplata|оплата|platezh|платеж|платёж|pokupka|покупка|xarid|to'lov|tolov|chiqim|kirim|popolnenie|пополнение|zachislenie|зачисление|kirimi|uzcard|humo|visauzum|card|karta|карта|balans|ostatok|остаток|доступно|qoldiq|miqdor|summa|сумма)\b",
            low,
        )
    )

    is_inc = raw_text.startswith("+") or bool(
        re.search(
            r"\b(доход|зарплат\w*|зп|аванс\w*|пришл\w*|поступлен\w*|подар\w*|возврат\w*|вернул\w*|продал\w*|продаж\w*|заработал\w*|получил\w*|к[еэ]шб[еэ]к\w*|cashback|popolnenie|пополнение|zachislenie|зачисление|kirimi|kirim)\b",
            low,
        )
    )
    tx_type = "inc" if is_inc else "exp"
    chosen_acc, cur = _pick_account_and_currency(raw_text, low, accounts, is_bank_notif=is_bank_notif)

    if tx_type == "exp":
        cat_rules = [
            ("🎯", "Цели", r"\bцел[ьи]\b|копилк\w*|накоплен\w*|отложил\w*"),
            (
                "🤲",
                "Пожертвования",
                r"пожертвован\w*|закят\w*|закот\w*|закат\w*|zakot|садака|садақа|sadaqa|эхсон|эҳсон|ehson|фитр|fitr|хайрия|xayriya|благотворит\w*",
            ),
            (
                "📱",
                "Связь и подписки",
                r"яндекс\s*(плюс|подписк\w*|музык\w*)|yandex\s*(plus|sub|music)|кинопоиск|kinopoisk|netflix|нетфликс|абонент\w*|подписк\w*|тариф\w*|симк\w*|сим[\s-]*карт\w*|связь|баланс|мобил\w*|beeline|билайн|ucell|юселл|uzmobile|узмобайл|mobiuz|мобиуз|humans|хьюманс|вайфай|wi-?fi|интернет|узонлайн|uzonline|youtube\s*prem|ютуб\s*прем|spotify|телеграм\s*прем",
            ),
            (
                "🎓",
                "Учёба",
                r"контракт\w*|контакт\s+(?:за\s+)?уч[её]б\w*|учеб\w*|учёб\w*|универ\w*|институт\w*|курс\w*|книг\w*|тетрад\w*|ручк\w*|карандаш\w*|блокнот\w*|канцтовар\w*|распечатк\w*",
            ),
            (
                "🇨🇳",
                "Китай и Карго",
                r"кита[йяею]\w*|карго|cargo|pinduoduo|пиндуодуо|taobao|таобао|aliexpress|алиэкспресс|посылк\w*",
            ),
            (
                "👕",
                "Одежда",
                r"одежд\w*|обув\w*|куртк\w*|кроссовк\w*|ботинк\w*|туфл\w*|брюк\w*|штан\w*|джинс\w*|рубашк\w*|футболк\w*|свитер\w*|костюм\w*|шапк\w*|носк\w*",
            ),
            (
                "🚕",
                "Транспорт",
                r"такси|яндекс|yandex|метро|автобус|bus|avtobus|atto|атто|toshshahartrans|бензин|проезд|транспорт|дорог|парковк",
            ),
            (
                "🍔",
                "Еда",
                r"еда|обед|ужин|завтрак|перекус|кофе|кафе|ресторан|столов\w*|продукт\w*|хлеб\w*|нон|лепешк\w*|напит\w*|вода|сув|кол[ауы]|пепси|сок\w*|чай|шаурм\w*|плов|самс\w*|лагман|манты|бургер|пицц\w*|корзинк\w*|korzinka|макро|makro|хавас|havas|safia|evos|oqtepa|bellissimo|kfc",
            ),
            ("💸", "Переводы", r"\bp2p\b|perevod|перевод"),
            ("💳", "Оплата долга", r"долг|кредит|рассрочк"),
            ("🏠", "Дом", r"дом|квартир|аренд|коммунал|свет|газ|ремонт|мебел|посуд"),
            ("💊", "Здоровье", r"аптек|лекарств|врач|больниц|здоров|стоматолог"),
            ("🛍", "Покупки", r"покупк\w*|магазин|телефон|техник|подарок|uzum"),
        ]
        ico, cat = "🧩", "Прочее"
    else:
        cat_rules = [
            ("💸", "Кешбэк", r"к[еэ]шб[еэ]к\w*|cashback"),
            ("💼", "Зарплата", r"зарплат|зп"),
            ("🤝", "Аванс", r"аванс"),
            ("💰", "Продажи", r"продаж|продал|клиент"),
            ("🎁", "Подарок", r"подар"),
            ("↩️", "Возврат", r"возврат|вернул"),
        ]
        ico, cat = "✨", "Другое"

    for r_ico, r_cat, pattern in cat_rules:
        if re.search(pattern, low):
            ico, cat = r_ico, r_cat
            break

    matched_goal = None
    if tx_type == "exp" and goals:
        for gl in goals:
            gname = str(gl.get("name", "")).strip()
            if gname and gname.lower() in low:
                matched_goal = gl
                ico, cat = "🎯", "Цели"
                break
        if cat == "Цели" and not matched_goal and len(goals) == 1:
            matched_goal = goals[0]

    subcat = matched_goal["name"] if matched_goal else _detect_subcat(cat, low)

    note_txt = re.sub(
        r"(?:Остаток|Qoldiq|Баланс|Balans|Доступно)\s*:?.*$",
        "",
        raw_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if is_amt_field and amt_span:
        note_txt = note_txt[:amt_span[0]] + " " + note_txt[amt_span[1]:]
    else:
        note_txt = re.sub(
            r"\d[\d\s.,]*(?:млн\.?|миллион[а-я]*|mln|к|k|тыс\.?|тысяч[иа]?)?",
            " ",
            note_txt,
            flags=re.IGNORECASE,
        )
    note_txt = re.sub(r"\*{1,4}\d{4}", " ", note_txt)
    note_txt = re.sub(r"\b\d{1,2}\.\d{1,2}\.\d{2,4}\b", " ", note_txt)
    note_txt = re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", " ", note_txt)
    note_txt = re.sub(
        r"\b(расход|доход|сум|сумов|сума|uzs|usd|eur|rub|доллар\w*|рубл\w*|евро|наличными|наличные|наличка|картой|на карту|с карты|spisanie|списание|oplata|оплата|platezh|платеж|платёж|pokupka|покупка|xarid|to'lov|tolov|chiqim|kirim|popolnenie|пополнение|zachislenie|зачисление|kirimi|miqdor|summa|сумма|uzcard|humo|card|karta|карта|tashkent|uzb|uz|на|за|по|в|из|со|и|типа|столько|то|суммы|либо)\b",
        " ",
        note_txt,
        flags=re.IGNORECASE,
    )
    note_txt = re.sub(r"[\$€₽+\-.,:;!?/\\|]+", " ", note_txt)
    note_txt = re.sub(r"\s+", " ", note_txt).strip()
    if note_txt:
        note_txt = note_txt[0].upper() + note_txt[1:]

    if matched_goal:
        final_note = f"Цель: {matched_goal['name']}"
    elif subcat:
        if note_txt and subcat.lower() not in note_txt.lower():
            final_note = f"{subcat} • {note_txt}"
        else:
            final_note = note_txt or subcat
    else:
        final_note = note_txt

    return {
        "id": int(time.time() * 1000),
        "type": tx_type,
        "amount": num_val,
        "accId": chosen_acc["id"] if chosen_acc else "a1",
        "accName": chosen_acc["name"] if chosen_acc else "Наличные UZS",
        "accCur": chosen_acc["cur"] if chosen_acc else cur,
        "toAccId": "",
        "ico": ico,
        "cat": cat,
        "subcat": subcat,
        "goalId": matched_goal["id"] if matched_goal else "",
        "note": final_note,
        "date": datetime.now(TZ_TASHKENT).strftime("%Y-%m-%dT%H:%M"),
    }


def wallet_kb(wallet_key: str, undo_tx_id: int | None = None) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text="👑 Открыть Gold Finance",
                web_app=WebAppInfo(url=f"{APP_URL}?key={wallet_key}&v=57"),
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


async def process_and_reply_tx(message: types.Message, raw_text: str, voice_prefix: str = ""):
    wallet_key = await get_or_create_tg_wallet_key(message.from_user.id)
    wallet = await load_wallet(wallet_key)
    accounts = wallet.get("accounts", [])
    debts = wallet.get("debts", [])

    debt_parsed = parse_debt_action(raw_text, accounts, debts)
    if debt_parsed:
        base_id = int(time.time() * 1000)
        tx_id = base_id
        amount = debt_parsed["amount"]
        acc_id = debt_parsed["accId"]
        acc_name = debt_parsed["accName"]
        acc_cur = debt_parsed["accCur"]
        person = debt_parsed["person"]
        note = debt_parsed["note"]

        if debt_parsed["action"] == "create":
            debt_id = base_id + 1
            is_borrow = debt_parsed["dir"] == "in"
            debt_record = {
                "id": debt_id,
                "dir": debt_parsed["dir"],
                "person": person,
                "phone": "",
                "amount": amount,
                "origAmount": amount,
                "accId": acc_id,
                "from": debt_parsed["dateOnly"],
                "to": "",
                "note": note,
                "closed": False,
            }
            tx_record = {
                "id": tx_id,
                "type": "inc" if is_borrow else "exp",
                "amount": amount,
                "accId": acc_id,
                "toAccId": "",
                "ico": "↙" if is_borrow else "↗",
                "cat": "Взял в долг" if is_borrow else "Выдача долга",
                "subcat": "",
                "debtId": debt_id,
                "debtOp": "create",
                "note": f"{person} • {note}" if note else person,
                "date": debt_parsed["date"],
            }
            wallet.setdefault("debts", []).insert(0, debt_record)
            wallet.setdefault("txs", []).insert(0, tx_record)
            await save_wallet(wallet_key, wallet, existing=wallet)

            sign = "+" if is_borrow else "-"
            title = "Долг взят и записан!" if is_borrow else "Выдача долга записана!"
            note_line = f"\n📝 Заметка: _{md_escape(note)}_" if note else ""
            await message.answer(
                f"{voice_prefix}✅ **{title}**\n"
                f"{tx_record['ico']} Категория: **{tx_record['cat']}**\n"
                f"👤 С кем: **{md_escape(person)}**\n"
                f"💵 Сумма: **{sign}{fmt_num(amount)} {acc_cur}**\n"
                f"💳 Счёт: **{md_escape(acc_name)}**"
                f"{note_line}\n"
                f"📌 Карточка добавлена в раздел «Долги» и в Историю.",
                reply_markup=wallet_kb(wallet_key, undo_tx_id=tx_id),
                parse_mode="Markdown",
            )
            return

        # action == "repay"
        is_paying_my_debt = debt_parsed["dir"] == "in"
        tx_type = "exp" if is_paying_my_debt else "inc"
        ico = "💳" if is_paying_my_debt else "↩️"
        cat = "Оплата долга" if is_paying_my_debt else "Возврат"
        matched = debt_parsed["matchedDebt"]
        debt_info_line = ""
        debt_id_val = ""
        debt_op_val = ""
        debt_delta_val = None
        note_person = str(matched.get("person") if matched else person)

        if matched:
            rates = wallet.get("rates", {})
            debt_acc = next((a for a in accounts if a.get("id") == matched.get("accId")), None)
            debt_cur = debt_acc.get("cur", "UZS") if debt_acc else "UZS"
            if debt_cur == acc_cur:
                paid_in_debt_cur = amount
            else:
                pay_rate = float(rates.get(acc_cur, 1) or 1)
                debt_rate = float(rates.get(debt_cur, 1) or 1)
                paid_in_debt_cur = amount * pay_rate / debt_rate

            prev_amt = float(matched.get("amount") or 0)
            if not matched.get("origAmount"):
                matched["origAmount"] = prev_amt
            new_amt = max(0.0, round(prev_amt - paid_in_debt_cur, 2))
            debt_delta_val = round(prev_amt - new_amt, 2)
            matched["amount"] = new_amt
            if new_amt <= 0:
                matched["closed"] = True

            debt_id_val = matched["id"]
            debt_op_val = "repay"
            esc_name = md_escape(matched.get("person", ""))
            if new_amt <= 0:
                over_txt = (
                    f" (переплата ~{fmt_num(paid_in_debt_cur - prev_amt)} {debt_cur})"
                    if paid_in_debt_cur > prev_amt + 0.01
                    else ""
                )
                debt_info_line = f"\n🤝 Долг ({esc_name}) **полностью закрыт!**{over_txt}"
            else:
                debt_info_line = (
                    f"\n🤝 Долг ({esc_name}): было **{fmt_num(prev_amt)} {debt_cur}** "
                    f"→ осталось **{fmt_num(new_amt)} {debt_cur}**"
                )
        elif debt_parsed["candidates"]:
            names = ", ".join(md_escape(str(d.get("person", ""))) for d in debt_parsed["candidates"][:5])
            debt_info_line = (
                f"\nℹ️ Операция записана без привязки к карточке — активных долгов несколько ({names}). "
                f"Укажи имя точнее или обнови остаток в приложении."
            )
        else:
            debt_info_line = "\nℹ️ Активный долг для списания не найден — записано только в Историю."

        tx_record = {
            "id": tx_id,
            "type": tx_type,
            "amount": amount,
            "accId": acc_id,
            "toAccId": "",
            "ico": ico,
            "cat": cat,
            "subcat": "",
            "debtId": debt_id_val,
            "debtOp": debt_op_val,
            "note": f"{note_person} • {note}" if note else note_person,
            "date": debt_parsed["date"],
        }
        if debt_delta_val is not None:
            tx_record["debtDelta"] = debt_delta_val

        wallet.setdefault("txs", []).insert(0, tx_record)
        await save_wallet(wallet_key, wallet, existing=wallet)

        sign = "-" if tx_type == "exp" else "+"
        title = "Оплата долга записана!" if is_paying_my_debt else "Возврат долга записан!"
        await message.answer(
            f"{voice_prefix}✅ **{title}**\n"
            f"{ico} Категория: **{cat}**\n"
            f"💵 Сумма: **{sign}{fmt_num(amount)} {acc_cur}**\n"
            f"💳 Счёт: **{md_escape(acc_name)}**"
            f"{debt_info_line}",
            reply_markup=wallet_kb(wallet_key, undo_tx_id=tx_id),
            parse_mode="Markdown",
        )
        return

    parsed = parse_transaction_text(raw_text, accounts, wallet.get("goals", []))
    if not parsed:
        await message.answer(
            f"{voice_prefix}Укажи сумму и назначение, например:\n"
            "• `контракт за учёбу 3500000 наличные`\n"
            "• `кешбэк 50300 uzum`\n"
            "• `закят 150000 картой`\n"
            "• `цель ноутбук 50000 картой`\n"
            "• `взял в долг 500000 у Али`\n"
            "• `дал в долг 200000 Сардору`\n"
            "• `отдал долг 100000 Али`\n"
            "• `Али вернул долг 200000`",
            reply_markup=wallet_kb(wallet_key),
            parse_mode="Markdown",
        )
        return

    if parsed.get("goalId"):
        rates = wallet.get("rates", {})
        uzs_add = parsed["amount"] * float(rates.get(parsed["accCur"], 1))
        for gl in wallet.get("goals", []):
            if str(gl.get("id")) == str(parsed["goalId"]):
                gl["saved"] = float(gl.get("saved") or 0) + uzs_add
                break

    tx_record = {
        "id": parsed["id"],
        "type": parsed["type"],
        "amount": parsed["amount"],
        "accId": parsed["accId"],
        "toAccId": "",
        "ico": parsed["ico"],
        "cat": parsed["cat"],
        "subcat": parsed.get("subcat", ""),
        "goalId": parsed.get("goalId", ""),
        "note": parsed["note"],
        "date": parsed["date"],
    }
    wallet.setdefault("txs", []).insert(0, tx_record)
    await save_wallet(wallet_key, wallet, existing=wallet)

    sign = "+" if parsed["type"] == "inc" else "-"
    title = "Доход записан" if parsed["type"] == "inc" else "Расход записан"
    sub_tag = f" ({md_escape(parsed['subcat'])})" if parsed.get("subcat") else ""
    note_line = f"\n📝 Заметка: _{md_escape(parsed['note'])}_" if parsed["note"] else ""

    await message.answer(
        f"{voice_prefix}✅ **{title}!**\n"
        f"{parsed['ico']} Категория: **{parsed['cat']}{sub_tag}**\n"
        f"💵 Сумма: **{sign}{fmt_num(parsed['amount'])} {parsed['accCur']}**\n"
        f"💳 Счёт: **{md_escape(parsed['accName'])}**"
        f"{note_line}",
        reply_markup=wallet_kb(wallet_key, undo_tx_id=parsed["id"]),
        parse_mode="Markdown",
    )


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    wallet_key = await get_or_create_tg_wallet_key(message.from_user.id)
    try:
        await bot.set_chat_menu_button(
            chat_id=message.chat.id,
            menu_button=MenuButtonWebApp(
                text="Меню",
                web_app=WebAppInfo(url=f"{APP_URL}?key={wallet_key}&v=57"),
            ),
        )
    except Exception:
        pass

    await message.answer(
        f"👑 **Добро пожаловать в Gold Finance!**\n\n"
        f"Твой личный облачный кабинет активирован.\n"
        f"🔑 **Ключ кошелька:** `{wallet_key}`\n\n"
        f"✍️ **Примеры быстрого учёта (текстом или голосом):**\n"
        f"• `кешбэк 50300 uzum` (доход)\n"
        f"• `закят 150000 картой` или `садака 20000`\n"
        f"• `цель ноутбук 50000 наличные`\n"
        f"• `взял в долг 500000 у Али`\n"
        f"• `дал в долг 200000 Сардору`\n"
        f"• `отдал долг 100000 Али` или `Али вернул долг 200000`\n"
        f"• `/debts` — список активных долгов",
        reply_markup=wallet_kb(wallet_key),
        parse_mode="Markdown",
    )


@dp.message(Command("key"))
async def cmd_key(message: types.Message):
    wallet_key = await get_or_create_tg_wallet_key(message.from_user.id)
    await message.answer(
        f"🔑 Твой личный ключ кошелька:\n`{wallet_key}`\n\n"
        f"Нажми на него, чтобы скопировать и вставить в приложении.",
        reply_markup=wallet_kb(wallet_key),
        parse_mode="Markdown",
    )


@dp.message(Command("debts"))
async def cmd_debts(message: types.Message):
    wallet_key = await get_or_create_tg_wallet_key(message.from_user.id)
    wallet = await load_wallet(wallet_key)
    accounts = wallet.get("accounts", [])
    active = [d for d in wallet.get("debts", []) if not d.get("closed")]
    if not active:
        await message.answer(
            "🤝 Активных долгов сейчас нет.",
            reply_markup=wallet_kb(wallet_key),
        )
        return

    lines = ["🤝 **Активные долги:**\n"]
    for d in active[:20]:
        acc = next((a for a in accounts if a.get("id") == d.get("accId")), None)
        cur = acc.get("cur", "UZS") if acc else "UZS"
        icon = "↗" if d.get("dir") == "out" else "↙"
        tag = "Выдал" if d.get("dir") == "out" else "Взял"
        lines.append(f"{icon} **{md_escape(d.get('person', ''))}** ({tag}): **{fmt_num(d.get('amount', 0))} {cur}**")

    await message.answer(
        "\n".join(lines),
        reply_markup=wallet_kb(wallet_key),
        parse_mode="Markdown",
    )


@dp.callback_query(F.data.startswith("undo:"))
async def cb_undo(query: CallbackQuery):
    parts = query.data.split(":")
    if len(parts) != 3:
        return await query.answer("Ошибка отмены")
    _, wallet_key, tx_id_str = parts
    wallet = await load_wallet(wallet_key)
    removed_tx = next((t for t in wallet.get("txs", []) if str(t.get("id")) == tx_id_str), None)
    if not removed_tx:
        return await query.answer("Запись уже была удалена")

    del_ids = set(str(x) for x in wallet.get("deletedIds", []))
    del_ids.add(tx_id_str)
    undo_msg = "🗑 **Операция отменена и удалена из кошелька.**"

    if removed_tx.get("goalId"):
        acc = next((a for a in wallet.get("accounts", []) if a.get("id") == removed_tx.get("accId")), None)
        cur = acc.get("cur", "UZS") if acc else "UZS"
        uzs_val = float(removed_tx.get("amount") or 0) * float(wallet.get("rates", {}).get(cur, 1))
        for gl in wallet.get("goals", []):
            if str(gl.get("id")) == str(removed_tx.get("goalId")):
                if removed_tx.get("goalOp") == "withdraw":
                    gl["saved"] = float(gl.get("saved") or 0) + uzs_val
                else:
                    gl["saved"] = max(0.0, float(gl.get("saved") or 0) - uzs_val)
                break

    debt_id = removed_tx.get("debtId")
    debt_op = removed_tx.get("debtOp")
    if debt_id and debt_op == "create":
        debt_id_str = str(debt_id)
        wallet["debts"] = [d for d in wallet.get("debts", []) if str(d.get("id")) != debt_id_str]
        del_ids.add(debt_id_str)
        undo_msg = "🗑 **Долг и операция отменены и удалены из кошелька.**"
    elif debt_id and debt_op == "repay":
        for d in wallet.get("debts", []):
            if str(d.get("id")) == str(debt_id):
                restore = (
                    float(removed_tx["debtDelta"])
                    if removed_tx.get("debtDelta") is not None
                    else float(removed_tx.get("amount") or 0)
                )
                d["amount"] = round(float(d.get("amount") or 0) + restore, 2)
                if d["amount"] > 0:
                    d["closed"] = False
                break
        undo_msg = "🗑 **Оплата долга отменена, остаток долга восстановлен.**"

    wallet["txs"] = [t for t in wallet.get("txs", []) if str(t.get("id")) != tx_id_str]
    wallet["deletedIds"] = list(del_ids)[-500:]
    await save_wallet(wallet_key, wallet, existing=wallet)
    await query.message.edit_text(undo_msg, parse_mode="Markdown")
    await query.answer("Удалено")


@dp.message(F.voice)
async def voice_tx_handler(message: types.Message):
    try:
        file_info = await bot.get_file(message.voice.file_id)
        buf = await bot.download_file(file_info.file_path)
        recognized = await asyncio.to_thread(transcribe_voice_gemini, buf.read())
    except Exception:
        recognized = ""

    if not recognized:
        await message.answer("⚠️ Не удалось распознать голосовое сообщение. Попробуй сказать чётче или напиши текстом.")
        return

    await process_and_reply_tx(message, recognized, voice_prefix=f"🎙 _{md_escape(recognized)}_\n\n")


@dp.message(F.text)
async def text_tx_handler(message: types.Message):
    await process_and_reply_tx(message, message.text)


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
    parsed = parse_transaction_text(
        text, wallet.get("accounts", []), wallet.get("goals", [])
    )
    if not parsed:
        return JSONResponse({"ok": False, "error": "unrecognized"}, status_code=422, headers=NO_CACHE_HEADERS)
    if parsed.get("goalId"):
        rates = wallet.get("rates", {})
        uzs_add = parsed["amount"] * float(rates.get(parsed["accCur"], 1))
        for gl in wallet.get("goals", []):
            if str(gl.get("id")) == str(parsed["goalId"]):
                gl["saved"] = float(gl.get("saved") or 0) + uzs_add
                break
    tx_record = {
        "id": parsed["id"],
        "type": parsed["type"],
        "amount": parsed["amount"],
        "accId": parsed["accId"],
        "toAccId": "",
        "ico": parsed["ico"],
        "cat": parsed["cat"],
        "subcat": parsed.get("subcat", ""),
        "goalId": parsed.get("goalId", ""),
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
        "version": "5.7-debts",
        "redis": bool(REDIS_URL and REDIS_TOKEN),
        "gemini": bool(os.getenv("GEMINI_API_KEY")),
    }


@app.post("/api/webhook")
async def telegram_webhook(request: Request):
    data = await request.json()
    update = types.Update.model_validate(data, context={"bot": bot})
    await dp.feed_update(bot, update)
    return {"ok": True}
