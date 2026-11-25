"""Expiry checks and seller reminders, run by the bot even when Telethon is offline."""
import asyncio
import logging

import seller_store as store
from seller import deliver, keyboard

logger = logging.getLogger(__name__)


async def check_subscriptions(bot):
    now = store.utcnow()
    for subscription in store.subscriptions_due(now):
        days = store.reminder_days(subscription, now)
        if days is None:
            continue
        number = subscription["application_id"]
        text = (
            f"Срок подписки @{subscription['username']} заканчивается в течение {days} дн. "
            f"Оплачено до {subscription['expires_at']} UTC. Для продления напишите администратору."
        )
        if await deliver(bot, subscription["seller_id"], text,
                         keyboard(("Обсудить продление", f"s3:history:s:{number}"))):
            store.record_reminder(subscription, days)


async def monitor_subscriptions(bot):
    while True:
        try:
            await check_subscriptions(bot)
        except Exception:
            logger.exception("Ошибка при проверке подписок")
        await asyncio.sleep(300)
