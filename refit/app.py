"""
Точка входа: запускает бот (диалог с пользователем) и слушатель каналов
(Telethon) одновременно в одном event loop.

Запуск: python -m refit
"""

import asyncio
import logging

from refit import stats
from refit.storage import database as db
from refit.telegram.bot import alert_admins, create_bot, run_bot_polling
from refit.telegram.listener import (
    CHANNELS,
    LISTENER_ALERT_SEC,
    create_client,
    run_listener,
    start_client,
)

RETRY_LISTENER_SEC = 60

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("main")


async def listener_with_retries(bot, client=None):
    """
    Чтение каналов. Если подключиться к Telegram не получилось (прокси заблокирован,
    пропал интернет) — бот продолжает работать, а сюда раз в минуту пробуем снова.
    """
    down_since = None
    alerted = False
    while True:
        if client is None:
            stats.set_listener_connected(False)
            down_since = down_since or asyncio.get_running_loop().time()
            try:
                client = await start_client(create_client(), allow_login=False)
                logger.info("Подключение к каналам восстановлено")
                if alerted:
                    await alert_admins(bot, "🟢 Слушатель каналов снова на связи.")
                down_since, alerted = None, False
            except ConnectionError:
                logger.warning(
                    "Каналы пока недоступны, следующая попытка через %s с", RETRY_LISTENER_SEC
                )
                if (
                    not alerted
                    and asyncio.get_running_loop().time() - down_since >= LISTENER_ALERT_SEC
                ):
                    alerted = True
                    await alert_admins(
                        bot,
                        "🔴 Слушатель каналов не может подключиться к Telegram: новые посты "
                        "не загружаются. Проверьте прокси/VPN. Бот и каталог работают.",
                    )
                await asyncio.sleep(RETRY_LISTENER_SEC)
                continue
            except RuntimeError as exc:  # нет входа в Telegram — без пользователя не исправить
                logger.error("%s", exc)
                await alert_admins(bot, f"🔴 Слушатель каналов остановлен: {exc}")
                return
        try:
            await run_listener(client, bot)
            return
        finally:
            await client.disconnect()


async def main():
    await db.run(db.init_db)
    await db.run(db.seed_channels, CHANNELS)

    # 1. Сначала авторизуем Telethon. Если нужен код из Telegram — его спросят в консоли,
    #    и это не будет мешать боту, потому что бот ещё не запущен.
    client = None
    try:
        client = await start_client(create_client())
    except ConnectionError as exc:
        logger.error("%s", exc)
        logger.error(
            "Запускаю бота без чтения каналов: каталог покажет уже сохранённые посты. "
            "Подключиться к каналам буду пробовать раз в %s с.",
            RETRY_LISTENER_SEC,
        )

    # 2. Один экземпляр бота на всё приложение: им же слушатель шлёт уведомления
    #    (через тот же прокси / TELEGRAM_BASE_URL, что и сам бот).
    bot = create_bot()

    try:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(run_bot_polling(bot))
            tasks.create_task(listener_with_retries(bot, client))
    finally:
        await bot.session.close()


def run():
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Остановлено пользователем")
    finally:
        db.close_pools()
