import asyncio
import html
import json
import logging
from decimal import Decimal, InvalidOperation
from typing import Optional
from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, Message, PreCheckoutQuery, SuccessfulPayment
from bot.config import config
from bot.database.models import Order, User
from bot.database.db import (
    create_order,
    get_main_course_tariff,
    get_order_by_id,
    get_tariff_by_code,
    get_tariff_by_id,
    get_user_by_id,
    get_user_by_tg_id,
    mark_order_as_paid,
    update_order_provider_id,
    user_has_paid_order,
)
from bot.keyboards.inline import (
    get_autumn_tariff_keyboard,
    get_course_access_keyboard,
    get_start_registration_keyboard,
    get_tariff_detail_keyboard,
    get_tariffs_keyboard,
    get_yookassa_pay_keyboard,
)
from bot.keyboards.reply import get_main_menu_keyboard
from bot.services.yookassa import create_yookassa_payment, get_yookassa_payment

logger = logging.getLogger(__name__)
router = Router()


def parse_order_payload(payload: str) -> Optional[int]:
    """Разобрать только payload строго заданного вида order:<positive integer>."""
    parts = payload.split(":")
    if len(parts) != 2 or parts[0] != "order" or not parts[1].isdigit():
        return None
    order_id = int(parts[1])
    return order_id if order_id > 0 else None


def telegram_payment_matches_order(
    order: Order, owner_telegram_id: Optional[int], payer_telegram_id: int,
    total_amount: int, currency: str
) -> bool:
    """Проверить владельца заказа, статус, валюту и сумму Telegram Payments."""
    return (
        order.status == "pending"
        and owner_telegram_id == payer_telegram_id
        and currency == "RUB"
        and total_amount == order.amount * 100
    )


def yookassa_payment_matches_order(payment_data: dict, order: Order, payment_id: str) -> bool:
    """Сопоставить успешный платеж ЮKassa с сохранённым заказом."""
    amount = payment_data.get("amount") or {}
    metadata = payment_data.get("metadata") or {}
    try:
        amount_matches = Decimal(str(amount.get("value"))) == Decimal(order.amount)
    except (InvalidOperation, TypeError, ValueError):
        amount_matches = False

    return (
        order.status == "pending"
        and payment_data.get("id") == payment_id
        and payment_data.get("status") == "succeeded"
        and payment_data.get("paid") is True
        and str(metadata.get("order_id")) == str(order.id)
        and amount.get("currency") == "RUB"
        and amount_matches
    )


def get_support_payment_note() -> str:
    """Текст заботы с контактом куратора для вопросов по оплате и программе."""
    sup = config.formatted_support
    if sup:
        return (
            f"\n\n💬 <i>Возникли вопросы по оплате, счёт для юрлица или вопросы по программе? "
            f"Напишите нашему куратору {sup}, и мы с радостью поможем!</i>"
        )
    return ""


def format_tariff_offer_text(tariff) -> str:
    """Сформировать карточку основного тарифа с актуальными описанием и ценой."""
    sup_note = get_support_payment_note()
    title = html.escape(tariff.title or "")
    description = html.escape(tariff.description or "")
    price_formatted = f"{tariff.price_rub:,}".replace(",", " ")
    return (
        f"<b>{title}</b>\n\n"
        f"{description}\n\n"
        f"💰 <b>Стоимость:</b> {price_formatted} ₽"
        f"{sup_note}"
    )


@router.message(F.text.in_({"🎓 Оплатить обучение", "🎓 Выбрать тариф и оплатить", "🍁 Оплатить обучение"}))
@router.message(Command("tariffs", "pay"))
async def show_tariffs_list(message: Message):
    """Показать экран оплаты основного курса без лишних промежуточных списков."""
    main_tariff = await get_main_course_tariff()
    if not main_tariff:
        await message.answer("В данный момент нет доступных для записи тарифов. Попробуйте позже.")
        return

    text = format_tariff_offer_text(main_tariff)

    is_admin = message.from_user.id in config.admin_id_list
    test_tariff_id = None
    if is_admin:
        test_tariff = await get_tariff_by_code("test_1rub")
        if test_tariff:
            test_tariff_id = test_tariff.id

    keyboard = get_autumn_tariff_keyboard(
        tariff_id=main_tariff.id,
        price_rub=main_tariff.price_rub,
        is_admin=is_admin,
        test_tariff_id=test_tariff_id
    )
    await message.answer(text, reply_markup=keyboard, parse_mode="HTML")


@router.callback_query(F.data == "show_all_tariffs")
async def callback_show_tariffs(callback: CallbackQuery):
    """Возврат к экрану оплаты по кнопке."""
    await callback.answer()
    main_tariff = await get_main_course_tariff()
    if not main_tariff:
        await callback.message.edit_text("В данный момент нет доступных для записи тарифов.")
        return

    text = format_tariff_offer_text(main_tariff)

    is_admin = callback.from_user.id in config.admin_id_list
    test_tariff_id = None
    if is_admin:
        test_tariff = await get_tariff_by_code("test_1rub")
        if test_tariff:
            test_tariff_id = test_tariff.id

    keyboard = get_autumn_tariff_keyboard(
        tariff_id=main_tariff.id,
        price_rub=main_tariff.price_rub,
        is_admin=is_admin,
        test_tariff_id=test_tariff_id
    )
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")


@router.message(Command("test_pay", "test"))
async def cmd_test_pay(message: Message, bot: Bot):
    """Запустить тестовую оплату на 1 рубль только для администратора."""
    if message.from_user.id not in config.admin_id_list:
        await message.answer("⛔️ Эта команда доступна только администратору.")
        return

    user = await get_user_by_tg_id(message.from_user.id)
    if not user or not (user.phone and user.email):
        await message.answer(
            "⚠️ <b>Для проведения тестовой оплаты необходимо сначала заполнить контакты в боте!</b>\n\n"
            "Нажмите кнопку ниже для быстрой регистрации:",
            reply_markup=get_start_registration_keyboard(),
            parse_mode="HTML"
        )
        return

    test_tariff = await get_tariff_by_code("test_1rub")
    if not test_tariff or not test_tariff.is_active or test_tariff.price_rub != 1:
        await message.answer("❌ Тестовый тариф на 1 рубль не найден в базе данных.")
        return

    await send_tariff_invoice(bot=bot, chat_id=user.telegram_id, user=user, tariff=test_tariff)


@router.callback_query(F.data.startswith("view_tariff:"))
async def view_tariff_detail(callback: CallbackQuery):
    """Детальный просмотр выбранного тарифа."""
    await callback.answer()
    try:
        tariff_id = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        return

    tariff = await get_tariff_by_id(tariff_id)
    if not tariff:
        await callback.message.answer("Тариф не найден или более не активен.")
        return

    if tariff.code == "test_1rub":
        sup_note = get_support_payment_note()
        text = (
            f"🧪 <b>{html.escape(tariff.title or '')}</b>\n\n"
            f"{html.escape(tariff.description or '')}\n\n"
            f"💰 <b>Стоимость:</b> 1 рубль"
            f"{sup_note}"
        )
    else:
        text = format_tariff_offer_text(tariff)

    await callback.message.edit_text(
        text,
        reply_markup=get_tariff_detail_keyboard(tariff.id, tariff.price_rub),
        parse_mode="HTML"
    )


@router.callback_query(F.data.startswith("buy_tariff:") | F.data.startswith("confirm_buy_tariff:"))
async def buy_tariff(callback: CallbackQuery, bot: Bot):
    """Формирование и отправка счета на оплату через ЮKassa."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    await callback.answer()
    try:
        tariff_id = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        return

    user = await get_user_by_tg_id(callback.from_user.id)
    if not user or not (user.phone and user.email):
        await callback.message.answer(
            "⚠️ <b>Для оформления заказа и формирования чека необходима регистрация!</b>\n\n"
            "Пожалуйста, укажите ваши контакты (ФИО, телефон и email) перед оплатой.",
            reply_markup=get_start_registration_keyboard(),
            parse_mode="HTML"
        )
        return

    tariff = await get_tariff_by_id(tariff_id)
    if not tariff or not tariff.is_active:
        await callback.message.answer("Тариф не найден.")
        return

    if tariff.code == "test_1rub" and callback.from_user.id not in config.admin_id_list:
        await callback.answer("⛔️ Этот тариф доступен только администратору.", show_alert=True)
        return

    # Защита от случайной повторной оплаты курса
    has_paid = await user_has_paid_order(user.id)
    is_confirmed = callback.data.startswith("confirm_buy_tariff:")

    if has_paid and not is_confirmed:
        confirm_keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="✅ Да, оплатить повторно", callback_data=f"confirm_buy_tariff:{tariff.id}")],
                [InlineKeyboardButton(text="⬅️ Отмена / Назад", callback_data="show_all_tariffs")]
            ]
        )
        await callback.message.answer(
            "⚠️ <b>Внимание: вы уже являетесь участником курса!</b>\n\n"
            f"У вас уже активирован оплаченный доступ. Вы действительно хотите оформить покупку по тарифу «{html.escape(tariff.title)}» повторно?",
            reply_markup=confirm_keyboard,
            parse_mode="HTML"
        )
        return

    await send_tariff_invoice(bot=bot, chat_id=user.telegram_id, user=user, tariff=tariff)


async def send_tariff_invoice(bot: Bot, chat_id: int, user: User, tariff):
    """
    Единая функция создания заказа и отправки инвойса:
    1. Если заданы YOOKASSA_SHOP_ID и YOOKASSA_SECRET_KEY -> создает ссылку через прямой API ЮKassa.
    2. Если задан PAYMENT_PROVIDER_TOKEN -> отправляет нативный счет Telegram Payments (BotFather).
    """
    sup = config.formatted_support

    # Проверяем, настроена ли хотя бы одна платёжная система
    if not config.is_yookassa_direct and (not config.PAYMENT_PROVIDER_TOKEN or "YOUR_" in config.PAYMENT_PROVIDER_TOKEN):
        care = f" Напишите нашему куратору: {sup}" if sup else ""
        await bot.send_message(
            chat_id=chat_id,
            text=(
                f"⚠️ <b>Платежная система временно настраивается администратором.</b>\n"
                f"Пожалуйста, свяжитесь с поддержкой через раздел «Помощь».{care}"
            ),
            parse_mode="HTML"
        )
        logger.warning("Ни прямой API ЮKassa, ни PAYMENT_PROVIDER_TOKEN не настроены!")
        return

    # Создаем заказ в базе данных
    order = await create_order(user_id=user.id, tariff_id=tariff.id, amount=tariff.price_rub)

    # ---------------------------------------------------------
    # ВАРИАНТ 1: Прямой официальный API ЮKassa (ShopID + SecretKey)
    # ---------------------------------------------------------
    if config.is_yookassa_direct:
        bot_info = await bot.get_me()
        bot_username = bot_info.username or "bot"
        return_url = f"https://t.me/{bot_username}"

        payment_data = await create_yookassa_payment(
            amount_rub=tariff.price_rub,
            description=f"Обучение: {tariff.title}",
            order_id=order.id,
            user_email=user.email or "client@example.com",
            user_phone=user.phone or "+79990000000",
            return_url=return_url
        )

        if not payment_data or "confirmation" not in payment_data:
            care = f" Напишите нашему куратору: {sup}" if sup else ""
            await bot.send_message(
                chat_id=chat_id,
                text=(
                    f"❌ Не удалось сформировать счет на оплату в ЮKassa.{care}\n"
                    "Пожалуйста, попробуйте позже или обратитесь в службу заботы."
                ),
                parse_mode="HTML"
            )
            return

        payment_id = payment_data.get("id")
        confirmation_url = payment_data["confirmation"].get("confirmation_url")

        # Сохраняем ID платежа ЮKassa в заказе
        await update_order_provider_id(order.id, payment_id)

        msg_text = (
            "💳 <b>Счет на оплату обучения сформирован!</b>\n\n"
            f"<b>Тариф:</b> {html.escape(tariff.title)}\n"
            f"💰 <b>Сумма к оплате:</b> <b>{tariff.price_rub} ₽</b>\n"
            f"👤 <b>Ученик:</b> {user.full_name} (<code>{user.email}</code>)\n\n"
            "Нажмите кнопку <b>«Оплатить на сайте ЮKassa»</b> ниже, чтобы безопасно совершить платёж.\n"
            "<i>(Доступны СБП, любые банковские карты, SberPay, T-Pay)</i>\n\n"
            "После оплаты нажмите кнопку <b>«🔄 Проверить оплату»</b> 👇"
        )

        await bot.send_message(
            chat_id=chat_id,
            text=msg_text,
            reply_markup=get_yookassa_pay_keyboard(
                pay_url=confirmation_url,
                order_id=order.id,
                price_rub=tariff.price_rub
            ),
            parse_mode="HTML"
        )

        if sup:
            await bot.send_message(
                chat_id=chat_id,
                text=(
                    f"💬 <i>Если при оплате возникнут сложности или нужен счёт для юрлица — "
                    f"напишите нашему куратору {sup}, и мы обязательно поможем!</i>"
                ),
                parse_mode="HTML"
            )

        # Запускаем фоновый автоматический опрос статуса в ЮKassa
        asyncio.create_task(
            poll_yookassa_payment(
                bot=bot,
                order_id=order.id,
                payment_id=payment_id,
                user_id=user.id
            )
        )
        return

    # ---------------------------------------------------------
    # ВАРИАНТ 2: Нативные Telegram Payments через BotFather
    # ---------------------------------------------------------
    clean_digits = "".join(filter(str.isdigit, user.phone or ""))
    if len(clean_digits) == 11 and clean_digits.startswith("8"):
        normalized_phone = f"+7{clean_digits[1:]}"
    elif len(clean_digits) == 11 and clean_digits.startswith("7"):
        normalized_phone = f"+{clean_digits}"
    elif user.phone and user.phone.startswith("+"):
        normalized_phone = user.phone
    else:
        normalized_phone = f"+{clean_digits}" if clean_digits else "+79990000000"

    receipt_data = {
        "receipt": {
            "items": [
                {
                    "description": f"Обучение: {tariff.title}"[:128],
                    "quantity": "1.00",
                    "amount": {
                        "value": f"{tariff.price_rub:.2f}",
                        "currency": "RUB"
                    },
                    "vat_code": 1
                }
            ],
            "customer": {
                "email": user.email,
                "phone": normalized_phone
            }
        }
    }

    prices = [
        LabeledPrice(
            label=f"{tariff.title}"[:32],
            amount=tariff.price_rub * 100
        )
    ]

    try:
        await bot.send_invoice(
            chat_id=chat_id,
            title=f"Оплата: {tariff.title}"[:32],
            description=(
                f"Доступ к онлайн-курсу по тарифу «{tariff.title}». "
                f"Ученик: {user.full_name} ({user.email})."
            )[:255],
            payload=f"order:{order.id}",
            provider_token=config.PAYMENT_PROVIDER_TOKEN,
            currency="RUB",
            prices=prices,
            start_parameter=f"pay_tariff_{tariff.id}",
            provider_data=json.dumps(receipt_data)
        )
        if sup:
            await bot.send_message(
                chat_id=chat_id,
                text=(
                    f"💬 <i>Если при оплате картой возникнут трудности или вам удобен другой способ расчёта (перевод, СБП, счёт) — "
                    f"напишите нашему куратору {sup}, мы с радостью поможем завершить оформление вручную!</i>"
                ),
                parse_mode="HTML"
            )
    except Exception as e:
        logger.exception("Ошибка при отправке инвойса ЮKassa: %s", e)
        care = f" Напишите нашему куратору: {sup}" if sup else ""
        await bot.send_message(
            chat_id=chat_id,
            text=(
                f"❌ Не удалось сформировать счет на оплату.{care}\n"
                "Пожалуйста, обратитесь в службу заботы."
            ),
            parse_mode="HTML"
        )


@router.callback_query(F.data.startswith("check_pay:"))
async def callback_check_payment(callback: CallbackQuery, bot: Bot):
    """Ручная проверка статуса оплаты по нажатию кнопки «Проверить оплату»."""
    try:
        order_id = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        await callback.answer("Ошибка в номере заказа.")
        return

    order = await get_order_by_id(order_id)
    if not order:
        await callback.answer("Заказ не найден.", show_alert=True)
        return

    user = await get_user_by_id(order.user_id)
    if not user or user.telegram_id != callback.from_user.id:
        logger.warning("Пользователь %s попытался проверить чужой заказ %s", callback.from_user.id, order_id)
        await callback.answer("Этот заказ не найден среди ваших оплат.", show_alert=True)
        return

    if order.status == "paid":
        await callback.answer("✅ Этот заказ уже успешно оплачен! Доступ открыт.", show_alert=True)
        return
    if order.status != "pending":
        await callback.answer("Этот заказ больше не ожидает оплаты. Создайте новый заказ из меню.", show_alert=True)
        return

    if not order.provider_payment_charge_id:
        await callback.answer("Счёт ещё формируется или данные устарели.", show_alert=True)
        return

    payment_data = await get_yookassa_payment(order.provider_payment_charge_id)
    if not payment_data:
        await callback.answer("⚠️ Не удалось получить ответ от ЮKassa. Попробуйте через 10 секунд.", show_alert=True)
        return

    status = payment_data.get("status")
    if yookassa_payment_matches_order(payment_data, order, order.provider_payment_charge_id):
        await callback.answer("🎉 Оплата подтверждена!")
        await grant_successful_access(
            bot=bot,
            user=user,
            order=order,
            provider_charge_id=order.provider_payment_charge_id,
        )
    elif payment_data.get("status") == "succeeded":
        logger.error("Параметры платежа ЮKassa не совпали с заказом %s", order_id)
        await notify_invalid_successful_payment(
            bot, order_id, user.telegram_id, "Параметры платежа ЮKassa не совпали", "ЮKassa"
        )
        await callback.answer(
            "Платёж найден, но его данные не совпали с заказом. Доступ пока не активирован; обратитесь в поддержку.",
            show_alert=True
        )
    elif status in ("pending", "waiting_for_capture"):
        await callback.answer(
            "⏳ Оплата ещё не поступила.\nЕсли вы только что оплатили заказ, подождите 10-15 секунд и нажмите кнопку снова.",
            show_alert=True
        )
    elif status == "canceled":
        await callback.answer(
            "❌ Платёж отменён или истёк срок действия счёта. Пожалуйста, оформите заказ заново.",
            show_alert=True
        )
    else:
        await callback.answer(f"Статус платежа: {status}. Ожидаем подтверждения от банка.", show_alert=True)


async def poll_yookassa_payment(bot: Bot, order_id: int, payment_id: str, user_id: int):
    """Фоновый периодический опрос ЮKassa на случай, если ученик не нажал кнопку."""
    for _ in range(35):  # 35 проверок по 15 секунд = около 8.5 минут
        await asyncio.sleep(15)
        try:
            order = await get_order_by_id(order_id)
            if not order or order.status != "pending":
                return

            payment_data = await get_yookassa_payment(payment_id)
            if not payment_data:
                continue

            status = payment_data.get("status")
            if yookassa_payment_matches_order(payment_data, order, payment_id):
                user = await get_user_by_id(user_id)
                if user and user.id == order.user_id:
                    await grant_successful_access(
                        bot=bot,
                        user=user,
                        order=order,
                        provider_charge_id=payment_id,
                    )
                return
            elif status == "succeeded":
                logger.error("Параметры платежа ЮKassa не совпали с заказом %s", order_id)
                user = await get_user_by_id(user_id)
                if user and user.id == order.user_id:
                    await notify_invalid_successful_payment(
                        bot, order_id, user.telegram_id, "Параметры платежа ЮKassa не совпали", "ЮKassa"
                    )
                return
            elif status == "canceled":
                logger.info("Платёж %s отменён.", payment_id)
                return
        except Exception as e:
            logger.error("Ошибка при фоновом опросе ЮKassa для заказа %s: %s", order_id, e)


async def grant_successful_access(
    bot: Bot,
    user: User,
    order: Order,
    provider_charge_id: str,
    telegram_charge_id: Optional[str] = None,
):
    """Единая функция активации доступа после оплаты (и для ЮKassa API, и для BotFather)."""
    # Всегда отправляем выдачу и ссылки владельцу в личный чат, а не в чат исходной кнопки.
    target_chat_id = user.telegram_id

    # Условный атомарный переход защищает от повторного grant при polling + callback/update.
    order_id = order.id
    order = await mark_order_as_paid(
        order_id=order_id,
        telegram_payment_charge_id=telegram_charge_id,
        provider_payment_charge_id=provider_charge_id
    )
    if not order:
        logger.info("Заказ %s уже обработан или не находится в pending", order_id)
        return

    tariff = await get_tariff_by_id(order.tariff_id) if order else None
    tariff_title = html.escape(tariff.title) if tariff else "Курс"

    # Генерация персональной ссылки на канал
    invite_link = config.CHANNEL_INVITE_LINK
    if config.CHANNEL_ID:
        try:
            student_label = f"Ученик {user.telegram_id}"
            if user and user.full_name:
                student_label += f" ({user.full_name[:15]})"
            link_obj = await bot.create_chat_invite_link(
                chat_id=config.CHANNEL_ID,
                name=student_label,
                member_limit=1
            )
            invite_link = link_obj.invite_link
            logger.info("Создан одноразовый инвайт для %s: %s", user.telegram_id, invite_link)
        except Exception as e:
            logger.warning(
                "Не удалось создать одноразовый инвайт в канале %s (%s). Используется статическая ссылка.",
                config.CHANNEL_ID, e
            )

    # 1. Обновляем главное меню ученика
    try:
        await bot.send_message(
            chat_id=target_chat_id,
            text="✅ <b>Оплата принята! Главное меню обновлено.</b>",
            reply_markup=get_main_menu_keyboard(is_registered=True, has_access=True),
            parse_mode="HTML"
        )
    except Exception as e:
        logger.error("Не удалось отправить обновленное меню: %s", e)

    # 2. Поздравительное сообщение с кнопкой входа в закрытый канал
    congrats_text = (
        "🎉🎉🎉 <b>ОПЛАТА УСПЕШНО ПРОШЛА!</b>\n\n"
        f"Поздравляем, <b>{user.full_name or 'Ученик'}</b>!\n"
        f"Вы успешно зачислены на курс: <b>«{tariff_title}»</b>.\n\n"
        f"💳 Сумма оплаты: <b>{order.amount} ₽</b>\n"
        f"🧾 Чек отправлен на ваш email: <code>{user.email or 'указанный при регистрации'}</code>\n\n"
        "👉 <b>Нажмите на кнопку ниже, чтобы войти в закрытый канал курса и начать обучение:</b>"
    )

    try:
        await bot.send_message(
            chat_id=target_chat_id,
            text=congrats_text,
            reply_markup=get_course_access_keyboard(invite_link),
            parse_mode="HTML"
        )
    except Exception as e:
        logger.error("Не удалось отправить поздравление ученику: %s", e)

    # 3. Уведомление администраторам с быстрой ссылкой на профиль ученика
    user_mention = f"<a href=\"tg://user?id={user.telegram_id}\">{user.full_name or 'Ученик'}</a>"
    username_str = f"@{user.username}" if user.username else "отсутствует"

    admin_notify_text = (
        "🔥 <b>НОВАЯ ОПЛАТА КУРСА!</b>\n\n"
        f"• <b>Заказ №:</b> {order.id}\n"
        f"• <b>Тариф:</b> {tariff_title}\n"
        f"• <b>Сумма:</b> {order.amount} ₽\n"
        f"• <b>Ученик:</b> {user_mention}\n"
        f"• <b>Телефон:</b> {user.phone or 'Не указан'}\n"
        f"• <b>Email:</b> {user.email or 'Не указан'}\n"
        f"• <b>Telegram:</b> {username_str} (ID: <code>{user.telegram_id}</code>)\n"
        f"• <b>ID ЮKassa:</b> <code>{provider_charge_id}</code>"
    )

    for admin_id in config.admin_id_list:
        try:
            await bot.send_message(admin_id, admin_notify_text, parse_mode="HTML")
        except Exception as e:
            logger.error("Не удалось отправить уведомление админу %s: %s", admin_id, e)


@router.pre_checkout_query()
async def process_pre_checkout_query(pre_checkout_query: PreCheckoutQuery, bot: Bot):
    """Предварительная валидация перед проведением платежа (для BotFather Telegram Payments)."""
    payload = pre_checkout_query.invoice_payload

    order_id = parse_order_payload(payload)
    if order_id is None:
        await bot.answer_pre_checkout_query(
            pre_checkout_query.id,
            ok=False,
            error_message="Неверный идентификатор заказа."
        )
        return

    try:
        order = await get_order_by_id(order_id)
        owner = await get_user_by_id(order.user_id) if order else None
        if not order or not owner:
            await bot.answer_pre_checkout_query(
                pre_checkout_query.id,
                ok=False,
                error_message="Заказ не найден в системе."
            )
            return

        if not telegram_payment_matches_order(
            order=order,
            owner_telegram_id=owner.telegram_id,
            payer_telegram_id=pre_checkout_query.from_user.id,
            total_amount=pre_checkout_query.total_amount,
            currency=pre_checkout_query.currency,
        ):
            await bot.answer_pre_checkout_query(
                pre_checkout_query.id,
                ok=False,
                error_message="Заказ устарел или его данные не совпадают. Создайте новый заказ из меню бота."
            )
            return

        await bot.answer_pre_checkout_query(pre_checkout_query.id, ok=True)

    except Exception as e:
        logger.exception("Ошибка при pre_checkout_query: %s", e)
        await bot.answer_pre_checkout_query(
            pre_checkout_query.id,
            ok=False,
            error_message="Произошла техническая ошибка при проверке заказа."
        )


async def notify_invalid_successful_payment(
    bot: Bot, order_id: Optional[int], telegram_id: int, reason: str,
    payment_provider: str = "Telegram Payments",
) -> None:
    """Сообщить администраторам о подтверждённом, но не сопоставленном платеже."""
    logger.critical(
        "Требует ручной проверки успешный платёж (%s): order_id=%s telegram_id=%s reason=%s",
        payment_provider, order_id, telegram_id, reason
    )
    text = (
        f"⚠️ Требуется ручная проверка платежа ({payment_provider}).\n"
        f"Заказ: {order_id if order_id is not None else 'не определён'}\n"
        f"Telegram ID плательщика: {telegram_id}\n"
        f"Причина: {reason}"
    )
    for admin_id in config.admin_id_list:
        try:
            await bot.send_message(admin_id, text)
        except Exception:
            logger.exception("Не удалось оповестить администратора %s о платеже на проверке", admin_id)
    try:
        await bot.send_message(
            telegram_id,
            "Платёж поступил, но не удалось автоматически сопоставить его с заказом. "
            "Доступ пока не активирован; администратор получил уведомление и проверит платёж."
        )
    except Exception:
        logger.exception("Не удалось уведомить плательщика %s о ручной проверке", telegram_id)


@router.message(F.successful_payment)
async def process_successful_payment(message: Message, bot: Bot):
    """Обработка успешной оплаты через нативные платежи Telegram Payments."""
    payment: SuccessfulPayment = message.successful_payment
    payload = payment.invoice_payload

    order_id = parse_order_payload(payload)
    if order_id is None:
        logger.error("Получена оплата с неизвестным payload: %s", payload)
        await notify_invalid_successful_payment(bot, None, message.from_user.id, "Некорректный payload")
        return

    order = await get_order_by_id(order_id)
    if not order:
        await notify_invalid_successful_payment(bot, order_id, message.from_user.id, "Заказ не найден")
        return

    user = await get_user_by_tg_id(message.from_user.id)
    if not user or user.id != order.user_id:
        logger.error("Плательщик %s не является владельцем заказа %s", message.from_user.id, order_id)
        await notify_invalid_successful_payment(bot, order_id, message.from_user.id, "Плательщик не владелец заказа")
        return

    if order.status != "pending":
        logger.warning("Повторный successful_payment для заказа %s со статусом %s", order_id, order.status)
        return
    if payment.currency != "RUB" or payment.total_amount != order.amount * 100:
        logger.error("Сумма/валюта Telegram Payments не совпала с заказом %s", order_id)
        await notify_invalid_successful_payment(bot, order_id, message.from_user.id, "Сумма или валюта не совпала")
        return

    tg_charge_id = payment.telegram_payment_charge_id
    provider_charge_id = payment.provider_payment_charge_id

    # Вызываем единую процедуру выдачи доступа
    await grant_successful_access(
        bot=bot,
        user=user,
        order=order,
        provider_charge_id=provider_charge_id,
        telegram_charge_id=tg_charge_id,
    )
