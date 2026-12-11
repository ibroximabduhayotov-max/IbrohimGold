import json
import os
import struct
import time
import urllib.request
import zlib
from pathlib import Path
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from aiogram import Bot, Dispatcher, types
from aiogram.filters import CommandStart
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo, MenuButtonWebApp

BOT_TOKEN = os.getenv("BOT_TOKEN")
APP_URL = "https://ibrohim-gold-dayx.vercel.app"
HTML_PATH = Path(__file__).parent.parent / "app.html"

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
app = FastAPI()

_ICON_CACHE: bytes | None = None
_RATES_CACHE: dict = {"ts": 0.0, "payload": None}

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
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack("!IIBBBBB", w, h, 8, 6, 0, 0, 0)
    _ICON_CACHE = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b"")
    return _ICON_CACHE

def fetch_cbu_rates(force: bool = False) -> dict:
    now = time.time()
    if not force and _RATES_CACHE["payload"] and (now - _RATES_CACHE["ts"] < 900):
        return _RATES_CACHE["payload"]

    rates = {"UZS": 1.0, "USD": 12140.0, "EUR": 13150.0, "RUB": 146.5}
    diffs = {"USD": 0.0, "EUR": 0.0, "RUB": 0.0}
    rate_date = ""

    try:
        req = urllib.request.Request(
            "https://cbu.uz/ru/arkhiv-kursov-valyut/json/",
            headers={"User-Agent": "Mozilla/5.0"}
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            items = json.loads(resp.read().decode("utf-8"))
        for item in items:
            ccy = item.get("Ccy")
            if ccy in ("USD", "EUR", "RUB"):
                rates[ccy] = float(item.get("Rate", rates[ccy]))
                diffs[ccy] = float(item.get("Diff", 0.0))
                if not rate_date:
                    rate_date = item.get("Date", "")
        payload = {"ok": True, "rates": rates, "diffs": diffs, "date": rate_date}
        _RATES_CACHE["ts"] = now
        _RATES_CACHE["payload"] = payload
        return payload
    except Exception:
        if _RATES_CACHE["payload"]:
            return _RATES_CACHE["payload"]
        return {"ok": False, "rates": rates, "diffs": diffs, "date": rate_date}

@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    try:
        await bot.set_chat_menu_button(
            chat_id=message.chat.id,
            menu_button=MenuButtonWebApp(text="Gold Finance", web_app=WebAppInfo(url=APP_URL))
        )
    except Exception:
        pass

    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="👑 Открыть Gold Finance", web_app=WebAppInfo(url=APP_URL))
    ]])
    await message.answer(
        "Добро пожаловать в **Gold Finance**!\nОткрой чёрно-золотой кошелёк кнопкой ниже или в меню слева:",
        reply_markup=kb,
        parse_mode="Markdown"
    )

@dp.message()
async def fallback_handler(message: types.Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="👑 Открыть Gold Finance", web_app=WebAppInfo(url=APP_URL))
    ]])
    await message.answer("Управляй счетами, историей, долгами и бюджетом в приложении:", reply_markup=kb)

@app.get("/", response_class=HTMLResponse)
@app.get("/app", response_class=HTMLResponse)
async def web_app():
    if HTML_PATH.exists():
        return HTML_PATH.read_text(encoding="utf-8")
    return "<h1>Файл app.html не найден</h1>"

@app.get("/api/rates")
async def get_rates(force: int = 0):
    return JSONResponse(fetch_cbu_rates(force=bool(force)))

@app.get("/manifest.json")
async def manifest():
    return JSONResponse({
        "name": "Gold Finance",
        "short_name": "Gold Finance",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#09090B",
        "theme_color": "#09090B",
        "icons": [{"src": "/apple-touch-icon.png", "sizes": "180x180", "type": "image/png"}]
    })

@app.get("/apple-touch-icon.png")
async def apple_icon():
    return Response(content=get_gold_icon_png(), media_type="image/png")

@app.get("/health")
async def health():
    return {"ok": True}

@app.post("/api/webhook")
async def telegram_webhook(request: Request):
    data = await request.json()
    update = types.Update.model_validate(data, context={"bot": bot})
    await dp.feed_update(bot, update)
    return {"ok": True}
