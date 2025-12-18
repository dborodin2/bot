# keyboards.py
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
from aiogram.utils.keyboard import InlineKeyboardBuilder
from app_config import app_conf
from db_helpers import get_active_tariffs

async def get_main_keyboard(is_trial_available: bool, has_active_sub: bool, sub_uuid: str = None):
    builder = InlineKeyboardBuilder()

    # Кнопка "Подключиться" теперь открывает Web App
    connect_url = app_conf.get('connect_page_url', 'https://vpn.example.com')
    if sub_uuid:
        full_url = f"{connect_url.rstrip('/')}/sub/{sub_uuid}"
    else:
        full_url = f"{connect_url.rstrip('/')}/sub/"
    builder.row(InlineKeyboardButton(
        text="🔗 Подключиться",
        web_app=WebAppInfo(url=full_url)
    ))

    # Добавляем кнопку "Настройки" для всех пользователей
    builder.row(
        InlineKeyboardButton(
            text="⚙️ Настройки",
            callback_data="settings_menu"
        )
    )

    # Реферальная программа (callback)
    btn_renew_sub = app_conf.get('btn_renew_sub', '🔄 Продлить')
    builder.row(
        InlineKeyboardButton(
            text=btn_renew_sub,
            callback_data="renew_choose_payment"
        ),
        InlineKeyboardButton(
            text=app_conf.get('btn_referral', '🎁 Реферальная программа'),
            callback_data='referral_program'
        )
    )

    # Ряд: О сервисе + Поддержка
    builder.row(
        InlineKeyboardButton(
            text=app_conf.get('btn_about_service', 'ℹ️ О сервисе'),
            callback_data="about_service"
        ),
        InlineKeyboardButton(
            text=app_conf.get('btn_support', '💬 Поддержка'),
            callback_data="support"
        )
    )

    # Отдельной строкой — "Наш канал" (если задана ссылка)
    channel_link = app_conf.get('bot_channel_link', '').strip() if app_conf.get('bot_channel_link') else ''
    if channel_link:
        builder.row(
            InlineKeyboardButton(
            text="☁️Отзывы", url="https://t.me/b2RayVPN_feedback"),

            InlineKeyboardButton(
                text=app_conf.get('btn_bot_channel', '📣 Наш канал'),
                url=channel_link
            )
        )
        
    

    return builder.as_markup()

  


def get_payment_keyboard(payment_id: str, payment_url: str):
    builder = InlineKeyboardBuilder()
    # Добавляем кнопку "Оплатить" с прямой ссылкой на сайт YooKassa
    builder.row(InlineKeyboardButton(
        text="💳 Оплатить",
        url=payment_url
    ))
    builder.row(InlineKeyboardButton(
        text=app_conf.get('btn_back_to_main', '⬅️ Назад'),
        callback_data="back_to_main"
    ))
    return builder.as_markup()

def get_back_to_main_keyboard():
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(
        text=app_conf.get('btn_back_to_main', '⬅️ Назад'),
        callback_data="back_to_main"
    ))
    return builder.as_markup()

def get_success_with_referral_keyboard():
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text=app_conf.get('btn_referral_free_days', '🎁 Бесплатные дни'),
            callback_data='referral_program'
        )
    )
    builder.row(
        InlineKeyboardButton(
            text=app_conf.get('btn_back_to_main', '⬅️ Назад'),
            callback_data='back_to_main'
        )
    )
    return builder.as_markup()

def get_about_service_keyboard(subscription_mode: str = 'one'):
    """
    Клавиатура для страницы о сервисе.
    Динамически показывает опции в зависимости от режима подписки.
    """
    builder = InlineKeyboardBuilder()

    # Динамические кнопки: Пользовательское соглашение и Политика конфиденциальности
    user_agreement_link = (app_conf.get('web_user_agreement_link') or '').strip()
    privacy_policy_link = (app_conf.get('web_privacy_policy_link') or '').strip()
    if user_agreement_link:
        builder.row(InlineKeyboardButton(
            text=app_conf.get('btn_user_agreement', '📄 Пользовательское соглашение'),
            url=user_agreement_link
        ))
    if privacy_policy_link:
        builder.row(InlineKeyboardButton(
            text=app_conf.get('btn_privacy_policy', '🔒 Политика конфиденциальности'),
            url=privacy_policy_link
        ))

    builder.row(
        InlineKeyboardButton(
            text=app_conf.get('btn_back_to_main', '⬅️ Назад'),
            callback_data="back_to_main"
        )
    )
    return builder.as_markup()

# УДАЛЕНО: get_renew_keyboard() - синхронная функция с блокирующими вызовами
# Используйте get_renew_keyboard_async() вместо неё

async def get_renew_keyboard_async():
    """Асинхронный вариант генерации клавиатуры продления по активным тарифам."""
    try:
        tariffs = await get_active_tariffs()
    except Exception:
        tariffs = None

    if not tariffs:
        sub_days = app_conf.get('subscription_days', 30)
        sub_price = app_conf.get('subscription_price', 0.0)
        sub_currency = app_conf.get('subscription_currency', 'RUB')
        price_display = int(sub_price) if float(sub_price) == int(sub_price) else sub_price
        builder = InlineKeyboardBuilder()
        builder.row(
            InlineKeyboardButton(
                text=app_conf.get('btn_renew_sub', '🔄 Продлить подписку').format(
                    days=sub_days,
                    price=price_display,
                    currency=sub_currency
                ),
                callback_data="renew_sub"
            )
        )
        builder.row(InlineKeyboardButton(
            text=app_conf.get('btn_activate_code', '🎟️ Оплатить кодом'),
            callback_data="activate_promo_code_prompt"
        ))
        return builder.as_markup()

    builder = InlineKeyboardBuilder()
    for tariff in tariffs:
        try:
            price = float(tariff['price'])
            price_display = int(price) if float(price).is_integer() else price
        except Exception:
            price_display = tariff['price']
        tariff_name = tariff['name'] if tariff['name'] else f"{tariff['days']} дней"
        builder.row(InlineKeyboardButton(
            text=f"💳 {tariff_name} - {price_display} {tariff['currency']}",
            callback_data=f"renew_sub_{tariff['days']}_{tariff['price']}"
        ))
    builder.row(InlineKeyboardButton(
        text=app_conf.get('btn_activate_code', '🎟️ Оплатить кодом'),
        callback_data="activate_promo_code_prompt"
    ))
    return builder.as_markup()

async def get_tariffs_keyboard():
    tariffs = await get_active_tariffs()
    buttons = []
    if tariffs:
        for tariff in tariffs:
            price_display = int(tariff['price']) if tariff['price'].is_integer() else tariff['price']
            tariff_name = tariff['name'] if tariff['name'] else f"{tariff['days']} дней"
            buttons.append([InlineKeyboardButton(
                text=f"💳 {tariff_name} - {price_display} {tariff['currency']}",
                callback_data=f"renew_sub_{tariff['days']}_{tariff['price']}"
            )])
    buttons.append([InlineKeyboardButton(
        text=app_conf.get('btn_back_to_main', '⬅️ Назад'),
        callback_data="back_to_main"
    )])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def get_servers_keyboard(servers: list, current_server_id: int = None):
    """
    Генерирует клавиатуру выбора сервера.
    servers: список словарей серверов (из настроек)
    current_server_id: id текущего сервера пользователя
    """
    builder = InlineKeyboardBuilder()
    for server in servers:
        text = server.get('name', f"Сервер {server.get('id')}")
        if current_server_id and server['id'] == current_server_id:
            text = f"✅ {text} (текущий)"
        builder.row(InlineKeyboardButton(
            text=text,
            callback_data=f"choose_server_{server['id']}"
        ))
    builder.row(InlineKeyboardButton(
        text="⬅️ Назад",
        callback_data="settings_menu"
    ))
    return builder.as_markup()

def get_cryptobot_payment_keyboard(payment_url: str, invoice_id: int):
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="💎 Оплатить", url=payment_url))
    builder.row(InlineKeyboardButton(text="🔍 Проверить платеж", callback_data=f"check_crypto_payment_{invoice_id}"))
    builder.row(InlineKeyboardButton(text="⬅️ Назад", callback_data="back_to_main"))
    return builder.as_markup()

def get_yoomoney_payment_keyboard(payment_url: str, payment_id: str):
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="💰 Оплатить", url=payment_url))
    builder.row(InlineKeyboardButton(text="⬅️ Назад", callback_data="back_to_main"))
    return builder.as_markup()

def get_settings_menu_keyboard(subscription_mode: str = 'one'):
    """
    Клавиатура для меню настроек.
    Показывает доступные опции в зависимости от режима подписки.
    """
    builder = InlineKeyboardBuilder()

    # Если режим 'one', показываем кнопку смены сервера
    if subscription_mode == 'one':
        builder.row(
            InlineKeyboardButton(
                text="🌐 Сменить сервер",
                callback_data="change_server"
            )
        )
    # Если режим 'multi', не показываем никаких кнопок управления режимом
    
    # Кнопка истории платежей для всех пользователей
    builder.row(
        InlineKeyboardButton(
            text="💳 История платежей",
            callback_data="payment_history"
        )
    )
        
    builder.row(
        InlineKeyboardButton(
            text="⬅️ Назад",
            callback_data="back_to_main"
        )
    )
    return builder.as_markup()

def get_captcha_keyboard(correct_answer: str, wrong_answers: list):
    """
    Создает клавиатуру с вариантами ответов для защиты от ботов.
    correct_answer: правильный ответ
    wrong_answers: список неправильных ответов
    """
    builder = InlineKeyboardBuilder()
    
    # Создаем список всех ответов и перемешиваем их
    all_answers = [correct_answer] + wrong_answers
    import random
    random.shuffle(all_answers)
    
    # Создаем кнопки для каждого ответа
    for answer in all_answers:
        builder.row(InlineKeyboardButton(
            text=answer,
            callback_data=f"captcha_answer_{answer}"
        ))
    
    return builder.as_markup()