"""Telegram registration and cabinet, moderation, and support conversations."""

import logging
import re
from datetime import date
from secrets import token_hex

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, StateFilter
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyKeyboardRemove

from refit.storage import database as db
from refit.storage import seller_store as store

logger = logging.getLogger(__name__)

STATUS = {
    "pending": "На модерации",
    "reviewing": "Рассматривается",
    "needs_revision": "Требуется доработка",
    "rejected": "Отклонена",
    "awaiting_payment": "Ожидается оплата",
    "approved": "Одобрена",
    "pending_payment": "Ожидается оплата",
    "active": "Активна",
    "expired": "Истекла",
    "suspended": "Приостановлена",
}
VIEWS = {
    "review": "На модерации",
    "payments": "Ожидают оплаты и продления",
    "applications": "Заявки",
    "dialogs": "Диалоги",
    "subscriptions": "Подписки",
    "sellers": "Продавцы",
}
FIELDS = (
    ("shop", "Введите название магазина.", 100),
    ("username", "Отправьте ссылку на публичный Telegram-канал или его @username.", 120),
    ("representative", "Введите имя представителя магазина.", 100),
    ("assortment", "Опишите ассортимент.", 500),
    ("city", "Укажите город или отправьте «-».", 100),
    ("comment", "Добавьте комментарий или отправьте «-».", 500),
)


class SellerFlow(StatesGroup):
    role = State()
    form = State()
    consent = State()
    dialog = State()
    reason = State()
    payment = State()
    confirm = State()


def keyboard(*buttons):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=data)] for label, data in buttons
        ]
    )


def is_content(message: Message) -> bool:
    return not (message.text or "").startswith("/")


async def role_menu(message, state):
    await state.set_state(SellerFlow.role)
    await message.answer(
        "Как вы будете пользоваться ReConsultant?",
        reply_markup=keyboard(
            ("Я покупатель", "s3:role:buyer"),
            ("Я продавец", "s3:role:seller"),
        ),
    )


async def seller_home(message):
    await message.answer("Кабинет продавца", reply_markup=ReplyKeyboardRemove())
    await message.answer(
        "Выберите действие.",
        reply_markup=keyboard(
            ("Подать заявку на канал", "s3:new"),
            ("Мои каналы и заявки", "s3:list:mine"),
            ("Меню покупателя", "s3:buyer"),
        ),
    )


async def deliver(bot, user_id, text, markup=None, *, kind="text", file_id=None):
    try:
        if kind == "photo":
            await bot.send_photo(user_id, file_id, caption=text, reply_markup=markup)
        elif kind == "document":
            await bot.send_document(user_id, file_id, caption=text, reply_markup=markup)
        else:
            await bot.send_message(user_id, text, reply_markup=markup)
        return True
    except TelegramAPIError as exc:
        logger.warning("Доставка сообщения S3 не удалась (%s)", type(exc).__name__)
        return False


def create_router():
    from refit.telegram.bot import admin_ids, buyer_home, is_admin, safe_answer

    router = Router(name="seller")
    router.message.filter(F.chat.type == "private", F.from_user)
    router.callback_query.filter(F.from_user)
    router.callback_query.filter(F.message.chat.type == "private")

    def owner(user_id, admin):
        if admin and not is_admin(user_id):
            raise store.SellerError("Нужны права администратора.")
        return None if admin else user_id

    async def listing(message, view, user_id, cursor=None):
        if view == "mine":
            rows = await db.run(store.listing, "applications", user_id, cursor)
        else:
            owner(user_id, True)
            rows = (
                await db.run(store.sellers, cursor)
                if view == "sellers"
                else await db.run(store.listing, view, before=cursor)
            )
        if view == "sellers":
            buttons = [
                (f"{r['telegram_id']} · заявок {r['total']}", f"s3:owner:{r['telegram_id']}")
                for r in rows[:8]
            ]
        else:
            scope = "a" if view != "mine" else "s"
            buttons = [
                (
                    f"#{r['id']} @{r['username']} · {STATUS[r['subscription_status'] or r['status']]}",
                    f"s3:app:{scope}:{r['id']}",
                )
                for r in rows[:8]
            ]
        if len(rows) > 8:
            boundary = rows[7]["telegram_id" if view == "sellers" else "id"]
            buttons.append(("Далее", f"s3:list:{view}:{boundary}"))
        if view == "mine":
            buttons.append(("Подать заявку на канал", "s3:new"))
        else:
            buttons.append(("Меню администратора", "s3:admin"))
        await message.answer(
            VIEWS.get(view, "Мои каналы и заявки") if rows else "Записей пока нет.",
            reply_markup=keyboard(*buttons) if buttons else None,
        )

    async def show_application(message, app, admin):
        number = app["id"]
        scope = "a" if admin else "s"
        text = (
            f"Заявка №{number} · {STATUS[app['status']]}\n"
            f"{app['shop']} · https://t.me/{app['username']}\n"
            f"Представитель: {app['representative']}\n"
            f"Ассортимент: {app['assortment']}\n"
            f"Город: {app['city'] or '—'}\nКомментарий: {app['comment'] or '—'}"
        )
        if admin:
            text += f"\nTelegram ID продавца: {app['seller_id']}"
        if app["reason"]:
            text += f"\nПричина решения: {app['reason']}"
        if app["subscription_status"]:
            text += f"\nПодписка: {STATUS[app['subscription_status']]}"
        if app["expires_at"]:
            text += f"\nОплачено до {app['expires_at']} UTC"
        if app["last_error"]:
            text += f"\nСлушатель: {app['last_error']}"
        buttons = [("Переписка", f"s3:history:{scope}:{number}")]
        if admin and app["status"] in {"pending", "reviewing"}:
            if app["status"] == "pending":
                buttons.append(("Взять в работу", f"s3:decision:reviewing:{number}"))
            buttons.extend(
                (
                    ("Одобрить канал", f"s3:decision:awaiting_payment:{number}"),
                    ("Вернуть на доработку", f"s3:decision:needs_revision:{number}"),
                    ("Отклонить", f"s3:decision:rejected:{number}"),
                )
            )
        if admin and app["status"] in {"awaiting_payment", "approved"}:
            label = (
                "Подтвердить поступление оплаты"
                if app["status"] == "awaiting_payment"
                else "Записать продление"
            )
            buttons.append((label, f"s3:payment:{number}"))
        if app["channel_id"]:
            buttons.append(("История оплат", f"s3:receipts:{scope}:{number}"))
        if not admin and app["channel_id"]:
            buttons.append(("Статистика за 30 дней", f"s3:stats:{number}"))
        if not admin and app["status"] in {"rejected", "needs_revision"}:
            buttons.append(("Подать заявку повторно", f"s3:resubmit:{number}"))
        if admin:
            buttons.append(("Ко всем заявкам", "s3:list:applications"))
        else:
            buttons.extend(
                (
                    ("Мои каналы и заявки", "s3:list:mine"),
                    ("Подать заявку на другой канал", "s3:new"),
                )
            )
        await message.answer(text, reply_markup=keyboard(*buttons))

    async def notify_decision(message, number, status, user_id, reason=None):
        text = f"Заявка №{number} · {STATUS[status]}."
        if reason:
            text += f"\nПричина: {reason}"
        if status == "awaiting_payment":
            text += "\nОбсудите стоимость и реквизиты в переписке по заявке."
        sent = await deliver(
            message.bot, user_id, text, keyboard(("Открыть заявку", f"s3:app:s:{number}"))
        )
        buttons = [("Ко всем заявкам", "s3:list:applications")]
        result = f"Заявка №{number} · {STATUS[status]}."
        if status == "awaiting_payment":
            result = f"Канал по заявке №{number} одобрен. После получения денег подтвердите оплату."
            buttons.insert(0, ("Подтвердить поступление оплаты", f"s3:payment:{number}"))
        if not sent:
            result += "\nTelegram не доставил уведомление продавцу."
        await message.answer(result, reply_markup=keyboard(*buttons))

    async def next_field(message, state, step):
        if step == len(FIELDS):
            await state.set_state(SellerFlow.consent)
            await message.answer(
                "Условия размещения. Администратор проверяет публичный канал и согласует стоимость. "
                "Подписка оформляется на каждый канал отдельно. Товары видны в течение оплаченного периода.",
                reply_markup=keyboard(
                    ("Согласен и отправляю заявку", "s3:submit"), ("Отмена", "s3:cancel")
                ),
            )
            return
        await state.update_data(step=step)
        await message.answer(FIELDS[step][1])

    async def open_cabinet(message, user_id, state):
        await db.run(store.choose_role, user_id, "seller")
        await state.clear()
        await seller_home(message)

    @router.message(Command("seller"))
    async def cabinet(message, state):
        await open_cabinet(message, message.from_user.id, state)

    @router.message(Command("buyer"))
    async def buyer(message, state):
        await db.run(store.choose_role, message.from_user.id, "buyer")
        await buyer_home(message, message.from_user.id, state)

    async def show_admin(message):
        counts = await db.run(store.admin_counts)
        labels = {
            "review": f"На модерации · {counts['review']}",
            "payments": f"Оплаты и продления · новых к оплате: {counts['unpaid']}",
        }
        await message.answer(
            "Администрирование каналов",
            reply_markup=keyboard(
                *[(labels.get(view, label), f"s3:list:{view}") for view, label in VIEWS.items()]
            ),
        )

    @router.message(Command("admin", *VIEWS))
    async def admin_menu(message, state, command):
        if not is_admin(message.from_user.id):
            await message.answer("Нужны права администратора.")
            return
        await state.clear()
        if command.command == "admin":
            await show_admin(message)
        else:
            await listing(message, command.command, message.from_user.id)

    @router.message(StateFilter(*SellerFlow.__all_states__), Command("cancel"))
    async def cancel(message, state):
        await state.clear()
        await message.answer("Действие отменено. Откройте /start, /seller или /admin.")

    @router.callback_query(SellerFlow.role, F.data.in_({"s3:role:buyer", "s3:role:seller"}))
    async def role(callback, state):
        await safe_answer(callback)
        selected = callback.data.rsplit(":", 1)[1]
        if selected == "buyer":
            await db.run(store.choose_role, callback.from_user.id, "buyer")
            await buyer_home(callback.message, callback.from_user.id, state)
        else:
            await open_cabinet(callback.message, callback.from_user.id, state)

    @router.callback_query(SellerFlow.consent, F.data == "s3:submit")
    async def submit(callback, state):
        await safe_answer(callback)
        try:
            number = await db.run(store.submit, callback.from_user.id, await state.get_data())
        except store.SellerError as exc:
            await callback.message.answer(
                str(exc), reply_markup=keyboard(("Новая анкета", "s3:new"))
            )
            return
        await state.clear()
        await callback.message.answer(
            f"Заявка №{number} принята на модерацию.",
            reply_markup=keyboard(
                ("Открыть заявку", f"s3:app:s:{number}"),
                ("Кабинет", "s3:home"),
            ),
        )
        app = await db.run(store.application, number, callback.from_user.id)
        for admin_id in admin_ids():
            await deliver(
                callback.bot,
                admin_id,
                f"Новая заявка №{number} на канал @{app['username']}.",
                keyboard(("Рассмотреть", f"s3:app:a:{number}")),
            )

    @router.message(SellerFlow.form, is_content)
    async def form(message, state):
        step = (await state.get_data())["step"]
        key, prompt, limit = FIELDS[step]
        value = (message.text or "").strip()
        if not value or len(value) > limit or (step < 4 and value == "-"):
            await message.answer(f"{prompt} Максимум {limit} символов.")
            return
        if key == "username":
            value = store.channel_name(value)
            if not value:
                await message.answer(prompt)
                return
        await state.update_data(**{key: value if value != "-" else None})
        await next_field(message, state, step + 1)

    @router.message(SellerFlow.reason, is_content)
    async def reason(message, state):
        if not is_admin(message.from_user.id):
            await state.clear()
            return
        value = (message.text or "").strip()
        if not 1 <= len(value) <= 600:
            await message.answer("Введите причину длиной до 600 символов.")
            return
        data = await state.get_data()
        try:
            user_id = await db.run(
                store.moderate, data["application"], message.from_user.id, data["decision"], value
            )
        except store.SellerError as exc:
            await message.answer(str(exc))
            await state.clear()
            return
        await state.clear()
        await notify_decision(message, data["application"], data["decision"], user_id, value)

    @router.message(SellerFlow.payment, is_content)
    async def payment(message, state):
        if not is_admin(message.from_user.id):
            await state.clear()
            return
        try:
            reference, amount, payment_date, period = (message.text or "").split()
            if not re.fullmatch(r"[0-9]{1,7}(?:[.,][0-9]{1,2})?", amount):
                raise ValueError
            rubles, _, fraction = amount.replace(",", ".").partition(".")
            details = {
                "reference": reference,
                "amount": int(rubles) * 100 + int(fraction.ljust(2, "0")),
                "paid_on": date.fromisoformat(payment_date).isoformat(),
                "months": int(period),
                "confirmation": token_hex(8),
            }
        except ValueError:
            await message.answer("Формат: номер_платежа сумма_в_рублях ГГГГ-ММ-ДД число_месяцев")
            return
        data = await state.update_data(**details)
        await state.set_state(SellerFlow.confirm)
        await message.answer(
            f"Заявка №{data['application']}. Платёж {reference}, {amount} ₽, "
            f"дата {details['paid_on']}, месяцев {details['months']}.",
            reply_markup=keyboard(
                ("Записать оплату", f"s3:confirm:{details['confirmation']}:{data['application']}"),
                ("Отмена", "s3:cancel"),
            ),
        )

    @router.message(SellerFlow.dialog, is_content)
    async def dialog_message(message, state):
        data = await state.get_data()
        number, admin = data["application"], data["admin"]
        kind, file_id = "text", None
        if message.photo:
            kind, file_id = "photo", message.photo[-1].file_id
        elif message.document:
            kind, file_id = "document", message.document.file_id
        elif not message.text:
            await message.answer("Можно отправить текст, фотографию или документ.")
            return
        body = message.text or message.caption or ""
        try:
            owner(message.from_user.id, admin)
            recipient = await db.run(
                store.save_message,
                number,
                message.from_user.id,
                admin,
                body,
                kind,
                file_id,
                message.message_id,
            )
        except store.SellerError as exc:
            await state.clear()
            await message.answer(str(exc))
            return
        if recipient is None:
            return
        recipients = {recipient} if admin else admin_ids()
        scope = "s" if admin else "a"
        markup = keyboard(
            ("Открыть переписку", f"s3:history:{scope}:{number}"),
            ("Ответить", f"s3:reply:{scope}:{number}"),
        )
        label = "Администратор" if admin else "Продавец"
        preview = f"Диалог №{number} · {label}\n{body[:900]}"
        deliveries = [
            await deliver(message.bot, user_id, preview, markup, kind=kind, file_id=file_id)
            for user_id in recipients
        ]
        await message.answer(
            "Сообщение сохранено."
            if any(deliveries)
            else "Сообщение сохранено в истории. Telegram не доставил уведомление."
        )

    async def show_history(message, number, admin, actor, before):
        app, rows = await db.run(store.history, number, actor, before)
        scope = "a" if admin else "s"
        if rows:
            for row in reversed(rows[:8]):
                label = "Администратор" if row["from_admin"] else "Продавец"
                prefix = f"{row['created_at']} UTC · {label}\n"
                if row["kind"] == "text":
                    body = row["body"]
                    for part in range(0, len(body), 3800):
                        await message.answer(prefix + body[part : part + 3800])
                else:
                    cap = prefix + row["body"]
                    if row["kind"] == "photo":
                        await message.answer_photo(row["file_id"], caption=cap[:1024])
                    else:
                        await message.answer_document(row["file_id"], caption=cap[:1024])
                    if len(cap) > 1024:
                        await message.answer(cap[1024:])
        buttons = [("К заявке", f"s3:app:{scope}:{number}")]
        if len(rows) > 8:
            buttons.append(
                ("Более ранние сообщения", f"s3:history:{scope}:{number}:{rows[7]['id']}")
            )
        if app["is_open"]:
            buttons.append(("Написать", f"s3:reply:{scope}:{number}"))
        if admin:
            buttons.append(
                (
                    "Закрыть" if app["is_open"] else "Открыть снова",
                    f"s3:dialog:{0 if app['is_open'] else 1}:{number}",
                )
            )
        status = "Открыт" if app["is_open"] else "Закрыт"
        await message.answer(
            f"Диалог №{number} · {status}" + ("" if rows else "\nСообщений пока нет."),
            reply_markup=keyboard(*buttons),
        )

    @router.callback_query(F.data.startswith("s3:"))
    async def actions(callback, state):
        await safe_answer(callback)
        user_id, message = callback.from_user.id, callback.message
        _, action, *args = callback.data.split(":")
        try:
            if action == "cancel":
                await state.clear()
                await message.answer("Действие отменено.")
            elif action == "admin":
                owner(user_id, True)
                await state.clear()
                await show_admin(message)
            elif action == "home":
                await open_cabinet(message, user_id, state)
            elif action == "buyer":
                await buyer_home(message, user_id, state)
            elif action in {"new", "resubmit"}:
                if not await db.run(store.has_seller_profile, user_id):
                    raise store.SellerError("Анкета доступна продавцу.")
                previous = (
                    await db.run(store.application, int(args[0]), user_id)
                    if action == "resubmit"
                    else None
                )
                await state.clear()
                await state.set_state(SellerFlow.form)
                if previous:
                    await message.answer(
                        f"Повторная заявка на @{previous['username']}. Заполните актуальные данные."
                    )
                await next_field(message, state, 0)
            elif action == "list":
                view = args[0]
                if view not in {*VIEWS, "mine"}:
                    return
                await state.clear()
                await listing(message, view, user_id, int(args[1]) if len(args) > 1 else None)
            elif action == "owner":
                owner(user_id, True)
                seller_id = int(args[0])
                cursor = int(args[1]) if len(args) > 1 else None
                rows = await db.run(store.listing, "applications", seller_id, cursor)
                buttons = [
                    (f"#{r['id']} @{r['username']}", f"s3:app:a:{r['id']}") for r in rows[:8]
                ]
                if len(rows) > 8:
                    buttons.append(("Далее", f"s3:owner:{seller_id}:{rows[7]['id']}"))
                await message.answer(
                    f"Заявки продавца {seller_id}",
                    reply_markup=keyboard(*buttons) if buttons else None,
                )
            elif action in {"app", "history", "reply"}:
                admin = args[0] == "a"
                actor, number = owner(user_id, admin), int(args[1])
                if action == "app":
                    await show_application(
                        message, await db.run(store.application, number, actor), admin
                    )
                elif action == "history":
                    await show_history(
                        message, number, admin, actor, int(args[2]) if len(args) > 2 else None
                    )
                elif (await db.run(store.application, number, actor))["is_open"]:
                    await state.set_data({"application": number, "admin": admin})
                    await state.set_state(SellerFlow.dialog)
                    await message.answer(
                        f"Диалог №{number}. Отправьте текст, фото или документ. Для выхода /cancel."
                    )
                else:
                    raise store.SellerError("Диалог закрыт.")
            elif action == "receipts":
                admin, number = args[0] == "a", int(args[1])
                actor = owner(user_id, admin)
                scope = "a" if admin else "s"
                rows = await db.run(
                    store.payments, number, actor, int(args[2]) if len(args) > 2 else None
                )
                lines = [f"Оплаты по заявке №{number}"]
                buttons = [("К заявке", f"s3:app:{scope}:{number}")]
                for row in rows[:8]:
                    rubles, kopecks = divmod(row["amount_kopecks"], 100)
                    lines.append(
                        f"{row['paid_on']} · {row['reference']} · {rubles}.{kopecks:02} ₽ · "
                        f"{row['months']} мес. · до {row['expires_at']} UTC"
                    )
                if len(rows) > 8:
                    buttons.append(
                        ("Более ранние оплаты", f"s3:receipts:{scope}:{number}:{rows[7]['id']}")
                    )
                await message.answer("\n".join(lines), reply_markup=keyboard(*buttons))
            elif action == "stats":
                number = int(args[0])
                available, counts = await db.run(store.statistics, number, user_id)
                views, clicks = counts.get("card_view", 0), counts.get("click", 0)
                conversion = f"{clicks / views:.1%}" if views else "—"
                await message.answer(
                    f"Канал в заявке №{number} · последние 30 дней\n"
                    f"Товаров в каталоге сейчас: {available}\nПоказы: {views}\nПереходы: {clicks}\n"
                    f"Переходы / показы: {conversion}\nДобавления в избранное: {counts.get('fav_add', 0)}\n"
                    f"Отзывы: {counts.get('feedback', 0)}\nУведомления: {counts.get('notify', 0)}"
                )
            elif action in {"decision", "dialog", "payment", "confirm"}:
                owner(user_id, True)
                number = int(args[-1])
                app = await db.run(store.application, number)
                if action == "dialog":
                    await db.run(store.set_dialog, number, args[0] == "1")
                    await message.answer("Статус диалога обновлён.")
                elif action == "decision":
                    decision = args[0]
                    if decision in {"rejected", "needs_revision"}:
                        await state.set_data({"application": number, "decision": decision})
                        await state.set_state(SellerFlow.reason)
                        await message.answer("Укажите причину. Она будет отправлена продавцу.")
                        return
                    chat_id = None
                    if decision == "awaiting_payment":
                        try:
                            chat = await callback.bot.get_chat("@" + app["username"])
                        except TelegramAPIError:
                            await message.answer(
                                f"Бот не смог проверить @{app['username']} через Telegram. Откройте ссылку в карточке "
                                "и проверьте, что канал публичный и продавец им управляет. "
                                "После ручного одобрения слушатель проверит канал перед загрузкой товаров.",
                                reply_markup=keyboard(
                                    (
                                        "Канал проверен вручную. Одобрить",
                                        f"s3:decision:manual:{number}",
                                    ),
                                    ("К заявке", f"s3:app:a:{number}"),
                                    ("К модерации", "s3:list:review"),
                                ),
                            )
                            return
                        if (
                            chat.type != "channel"
                            or (chat.username or "").lower() != app["username"]
                        ):
                            raise store.SellerError(
                                "Указанный адрес должен вести на публичный канал."
                            )
                        chat_id = chat.id
                    elif decision == "manual":
                        decision = "awaiting_payment"
                    recipient = await db.run(
                        store.moderate, number, user_id, decision, chat_id=chat_id
                    )
                    await notify_decision(message, number, decision, recipient)
                elif action == "payment":
                    if app["status"] not in {"awaiting_payment", "approved"}:
                        raise store.SellerError("Сначала одобрите заявку.")
                    await state.set_data({"application": number})
                    await state.set_state(SellerFlow.payment)
                    await message.answer(
                        f"Оплата по заявке №{number} · @{app['username']}\n"
                        "Введите номер операции, сумму в рублях, дату оплаты и число месяцев.\n"
                        f"Пример: BANK_{number} 1500.00 {store.utcnow().date().isoformat()} 1\n"
                        "Затем нажмите «Записать оплату».",
                        reply_markup=keyboard(("Ко всем заявкам", "s3:list:applications")),
                    )
                else:
                    data = await state.get_data()
                    if (
                        await state.get_state() != SellerFlow.confirm.state
                        or data.get("application") != number
                        or data.get("confirmation") != args[0]
                    ):
                        await message.answer(
                            "Эта форма оплаты устарела. Откройте заявку, чтобы проверить оплату или заполнить форму заново.",
                            reply_markup=keyboard(
                                ("Открыть заявку", f"s3:app:a:{number}"),
                                ("Ко всем заявкам", "s3:list:applications"),
                            ),
                        )
                        return
                    try:
                        recipient, expires = await db.run(
                            store.confirm_payment,
                            number,
                            user_id,
                            data["reference"],
                            data["amount"],
                            date.fromisoformat(data["paid_on"]),
                            data["months"],
                        )
                    except store.SellerError:
                        await state.set_state(SellerFlow.payment)
                        raise
                    await state.clear()
                    result = (
                        f"Оплата по заявке №{number} записана. Подписка действует до {expires} UTC."
                    )
                    markup = keyboard(
                        ("Открыть заявку", f"s3:app:a:{number}"),
                        ("Ко всем заявкам", "s3:list:applications"),
                    )
                    try:
                        await message.edit_text(result, reply_markup=markup)
                    except TelegramAPIError:
                        await message.answer(result, reply_markup=markup)
                    await deliver(
                        callback.bot,
                        recipient,
                        f"Подписка @{app['username']} оплачена до {expires} UTC.",
                        keyboard(
                            ("Открыть заявку", f"s3:app:s:{number}"),
                            ("Подать заявку на другой канал", "s3:new"),
                        ),
                    )
            elif action in {"role", "submit"}:
                await message.answer("Этот шаг завершён или отменён. Откройте /start.")
        except (store.SellerError, IndexError, ValueError) as exc:
            await message.answer(
                str(exc) if isinstance(exc, store.SellerError) else "Кнопка устарела."
            )

    return router
