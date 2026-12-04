"""Точка входа: запуск Telegram-бота с фоновым мониторингом ВК и TikTok."""
import asyncio
import logging
import signal

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation

from bot.handlers import router, setup_deps
from core.config import Config
from core.database import Database
from core.monitor import StoriesMonitor
from utils.logger import setup_logger

logger = logging.getLogger("vk_stories_bot")


async def main():
    """Главная функция запуска бота."""
    setup_logger()
    logger.info("Запуск %s…", Config.BOT_NAME)

    errors = Config.validate()
    if errors:
        for message in errors:
            logger.error(message)
        raise SystemExit("Отсутствуют обязательные настройки — заполните .env (см. .env.example)")

    # База данных
    db = Database()
    await db.connect()

    # Бот с HTML-разметкой по умолчанию
    bot = Bot(
        token=Config.TG_BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage(), events_isolation=SimpleEventIsolation())
    dp.include_router(router)

    # Фоновый монитор (ВК + TikTok)
    monitor = StoriesMonitor(bot=bot, db=db)
    setup_deps(db, monitor)
    monitor_started = False

    # Плановое завершение
    stop_event = asyncio.Event()

    async def _shutdown(sig):
        logger.info("Получен сигнал %s, завершаю работу…", sig)
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, lambda s=sig: asyncio.create_task(_shutdown(s)))
        except NotImplementedError:
            # Windows: add_signal_handler недоступен — полагаемся на KeyboardInterrupt
            break

    try:
        await monitor.reload_vk_settings()
        monitor.start()
        monitor_started = True
        # Сброс старого webhook (если был) и запуск long polling
        await bot.delete_webhook(drop_pending_updates=True)
        poll_task = asyncio.create_task(
            dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
        )
        await stop_event.wait()
        poll_task.cancel()
        try:
            await poll_task
        except asyncio.CancelledError:
            pass
    except (KeyboardInterrupt, SystemExit):
        logger.info("Остановка по команде пользователя…")
    except Exception:  # noqa: BLE001
        if not monitor_started:
            raise
        logger.exception("Критическая ошибка при работе бота")
    finally:
        if monitor_started:
            monitor.stop()
        await db.close()
        await bot.session.close()
        logger.info("Бот остановлен")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Бот остановлен пользователем")
