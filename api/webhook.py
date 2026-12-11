import os
from fastapi import FastAPI, Request
from aiogram import Bot, Dispatcher, types
from aiogram.filters import CommandStart

dp = Dispatcher()

@dp.message(CommandStart())
async def start_cmd(message: types.Message):
    await message.answer("Привет! Бот успешно работает на Vercel!")

@dp.message()
async def echo_msg(message: types.Message):
    if message.text:
        await message.answer(f"Ты написал: {message.text}")

app = FastAPI()

@app.get("/{path:path}")
async def check():
    return {"ok": True}

@app.post("/{path:path}")
async def telegram_webhook(request: Request):
    token = os.environ.get("BOT_TOKEN")
    bot = Bot(token=token)
    try:
        data = await request.json()
        update = types.Update(**data)
        await dp.feed_update(bot, update)
    finally:
        await bot.session.close()
    return {"ok": True}
