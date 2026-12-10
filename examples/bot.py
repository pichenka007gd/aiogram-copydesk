import asyncio
import os
from enum import StrEnum
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart

from aiogram_copydesk import Copydesk, editor_router


class Action(StrEnum):
    OPEN = "open"


async def main():
    ui = Copydesk(Path(__file__).with_name("screens.json"), "state")
    dp = Dispatcher()
    app = Router()
    dp.include_routers(editor_router(ui, {int(os.environ["ADMIN_ID"])}), app)

    @app.message(CommandStart())
    async def start(msg):
        await ui.send(msg, "main_menu", fields={"section": "Каталог"}, actions={"open": Action.OPEN})

    @app.callback_query(F.data == Action.OPEN)
    async def open_section(call):
        await call.answer("Каталог открыт")

    try:
        async with Bot(os.environ["BOT_TOKEN"]) as bot:
            await dp.start_polling(bot)
    finally:
        ui.close()


if __name__ == "__main__":
    asyncio.run(main())
