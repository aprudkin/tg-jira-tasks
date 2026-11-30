import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand

from bot.config import settings
from bot.handlers import tasks
from bot.healthcheck import start_health_server
from bot.middlewares.auth import AuthMiddleware
from bot.services.notifications import notification_service

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
# The SDK can log HTTP payloads and URLs. Use the bot's sanitized diagnostics instead.
logging.getLogger("jira").propagate = False
logger = logging.getLogger(__name__)

# Команды для регистрации в меню Telegram
BOT_COMMANDS = [
    BotCommand(command="start", description="Показать справку"),
    BotCommand(command="inprog", description="Задачи в работе"),
    BotCommand(command="todo", description="Задачи в бэклоге"),
    BotCommand(command="waiting", description="Задачи в ожидании"),
    BotCommand(command="sprint", description="Задачи в спринте"),
    BotCommand(command="recent", description="Обновлённые за 24ч"),
    BotCommand(command="watching", description="Отслеживаемые задачи"),
    BotCommand(command="byme", description="Созданные мной"),
    BotCommand(command="stats", description="Статистика"),
    BotCommand(command="sync", description="Включить уведомления"),
    BotCommand(command="unsync", description="Отключить уведомления"),
    BotCommand(command="track", description="Следить за коллегой: user [эмодзи] [мин]"),
    BotCommand(command="untrack", description="Перестать следить: user"),
    BotCommand(command="tracks", description="Список отслеживаемых коллег"),
    BotCommand(command="silent", description="Отключить звук от пользователя"),
    BotCommand(command="unsilent", description="Включить звук от пользователя"),
]


async def main() -> None:
    """Точка входа в приложение."""
    # Ошибка локального состояния должна проявиться до обращения к Telegram.
    state_error = notification_service.state_load_error
    if state_error is not None:
        raise state_error

    # Создание бота с настройками по умолчанию
    bot = Bot(token=settings.telegram_token)
    dp = Dispatcher()

    # Регистрация команд в меню Telegram
    await bot.set_my_commands(BOT_COMMANDS)
    logger.info("Bot commands registered")

    # Регистрация middleware и роутеров
    dp.message.middleware(AuthMiddleware())
    dp.include_router(tasks.router)

    # Запуск сервиса уведомлений
    notification_service.start(bot)

    logger.info("Starting bot...")
    try:
        async with await start_health_server():
            await dp.start_polling(bot)
    finally:
        # Остановка сервиса уведомлений
        await notification_service.stop()
        # Корректное завершение сессии бота
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
