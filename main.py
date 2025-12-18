import httpx
import asyncio
import logging
import os
import math
import time
from datetime import datetime, timedelta, timezone 
import uuid as py_uuid
import json
import html
from typing import Optional, Dict
import pytz

# Импортируем необходимые модули aiogram для работы с Telegram Bot API
from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo, MenuButtonWebApp, MenuButtonDefault
from aiogram.types.input_file import FSInputFile
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.filters import CommandStart, StateFilter
import hashlib
from aiohttp import web
from aiogram.enums import ParseMode
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.utils.markdown import hcode
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramForbiddenError, TelegramNotFound, TelegramAPIError
from aiogram.types import LabeledPrice, PreCheckoutQuery

# Импортируем YooKassa для работы с платежами
from yookassa import Configuration as YKConfig, Payment as YKPayment
from yookassa.domain.request.payment_request_builder import PaymentRequestBuilder

# Импортируем YooMoney для работы с платежами
from yoomoney import Quickpay, Client

# Импортируем внутренние модули проекта
from app_config import app_conf # Менеджер настроек
import keyboards # Клавиатуры для Telegram
import db_helpers # Работа с базой данных
from x_ui_manager import xui_manager_instance # Работа с X-UI
import admin # Админские команды и обработчики
from subscription_manager import grant_subscription, get_subscription_link, get_server_config, activate_multi_server_mode, _update_server_loads_periodically
from tg_sender import get_bot_token

from loguru import logger
import aiosqlite
from config import DATABASE_NAME
import sys
import os
import hashlib

# Отключаем SSL-предупреждения
import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# --- Логирование в файл ---
LOGS_DIR = os.path.join(os.path.dirname(__file__), 'logs')
os.makedirs(LOGS_DIR, exist_ok=True)
logger.remove()
logger.add(sys.stdout, level="INFO")
logger.add(os.path.join(LOGS_DIR, "bot.log"), rotation="10 MB", retention="10 days", encoding="utf-8", level="INFO")

# --- Инициализация бота и диспетчера ---
bot_token = os.getenv("BOT_TOKEN", get_bot_token())
bot = Bot(token=bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
storage = MemoryStorage()
dp = Dispatcher(storage=storage, bot=bot)

# Словарь для хранения активных задач проверки платежей
active_payment_checkers = {}

# --- Вспомогательная функция для сохранения настроек в БД (асинхронно) ---
async def set_setting_value(key: str, value: str) -> None:
    try:
        # Если значение не меняется — не трогаем БД и не перезагружаем кэш
        try:
            current_val = app_conf.get(key, None)
            if current_val == value:
                return
        except Exception:
            pass
        async with aiosqlite.connect(DATABASE_NAME, timeout=30) as db:
            await db.execute("PRAGMA journal_mode=WAL;")
            await db.execute("PRAGMA synchronous=NORMAL;")
            await db.execute("PRAGMA busy_timeout=30000;")
            await db.execute("PRAGMA foreign_keys=ON;")
            # Обновляем, если есть; иначе вставляем
            cur = await db.execute("UPDATE settings SET value = ? WHERE key = ?", (value, key))
            if cur.rowcount == 0:
                await db.execute(
                    "INSERT OR IGNORE INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (key, value, '')
                )
            await db.commit()
        # Обновляем кэш настроек
        try:
            await app_conf.load_settings()
        except Exception:
            pass
    except Exception as e:
        logger.warning(f"set_setting_value error for {key}: {e}")

# Определяет корректный limit_ip для пользователя, чтобы не сбрасывать в "без лимита"
async def _resolve_limit_ip_for_user(user_id: int) -> int:
    try:
        active_sub = await db_helpers.get_active_subscription(user_id)
        if active_sub and isinstance(active_sub.get('limit_ip'), (int, float)):
            return int(active_sub.get('limit_ip') or 0)
        last_sub = await db_helpers.get_last_subscription(user_id)
        if last_sub and isinstance(last_sub.get('limit_ip'), (int, float)):
            return int(last_sub.get('limit_ip') or 0)
    except Exception:
        pass
    # Фолбэк — 1 устройство
    return 1

# --- Хэш файла для инвалидации кеша file_id ---
def _file_sha256(path: str) -> str:
    try:
        h = hashlib.sha256()
        with open(path, 'rb') as f:
            for chunk in iter(lambda: f.read(8192), b''):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return ''

# --- Состояния FSM для aiogram ---
class PromoCodeActivation(StatesGroup):
    waiting_for_code = State()

class StepByStepGuide(StatesGroup):
    step1 = State()
    step2 = State()
    step3 = State()
    step4 = State()
    step5 = State()

class BotProtection(StatesGroup):
    waiting_for_answer = State()

# --- Вспомогательные функции ---
async def check_user_blocked(user_id: int) -> bool:
    """Проверяет, заблокирован ли пользователь"""
    try:
        user_data = await db_helpers.get_user(user_id)
        if user_data:
            is_blocked = user_data['is_blocked'] if 'is_blocked' in user_data.keys() else 0
            return bool(is_blocked)
    except Exception as e:
        logger.error(f"Ошибка проверки блокировки пользователя {user_id}: {e}")
    return False

def generate_captcha_question():
    """Генерирует простой математический вопрос для защиты от ботов"""
    import random
    operations = [
        ('+', lambda a, b: a + b),
        ('-', lambda a, b: a - b),
        ('*', lambda a, b: a * b)
    ]
    
    # Выбираем операцию
    op_symbol, op_func = random.choice(operations)
    
    # Генерируем числа (для умножения используем меньшие числа)
    if op_symbol == '*':
        a = random.randint(2, 9)
        b = random.randint(2, 9)
    elif op_symbol == '-':
        # Для вычитания гарантируем положительный результат
        a = random.randint(5, 20)
        b = random.randint(1, a - 1)
    else:  # сложение
        a = random.randint(1, 20)
        b = random.randint(1, 20)
    
    # Вычисляем правильный ответ
    correct_answer = op_func(a, b)
    
    # Формируем вопрос
    question = f"{a} {op_symbol} {b} = ?"
    
    logger.info(f"[CAPTCHA] Сгенерирован вопрос: {question}, правильный ответ: {correct_answer}")
    
    return question, str(correct_answer)

async def send_blocked_message(user_id: int, query: CallbackQuery = None):
    """Отправляет сообщение о блокировке"""
    blocked_text = "🚫 <b>Ваш аккаунт заблокирован</b>\n\nОбратитесь в поддержку для разрешения ситуации."
    support_link = app_conf.get('support_link')
    if support_link:
        blocked_text += f"\n\n💬 <a href='{support_link}'>Связаться с поддержкой</a>"
    
    if query:
        try:
            await query.message.edit_text(blocked_text, disable_web_page_preview=True)
            await query.answer("Ваш аккаунт заблокирован")
        except:
            await bot.send_message(user_id, blocked_text, disable_web_page_preview=True)
    else:
        await bot.send_message(user_id, blocked_text, disable_web_page_preview=True)

async def process_successful_payment(telegram_user_id: int, payment_id: str, payment_metadata: Optional[dict] = None):
    # Проверяем блокировку пользователя
    if await check_user_blocked(telegram_user_id):
        logger.warning(f"Попытка обработки платежа {payment_id} для заблокированного пользователя {telegram_user_id}")
        await db_helpers.update_payment_status(payment_id, "blocked")
        await send_blocked_message(telegram_user_id)
        return False
        
    logger.info(f"Обработка успешного платежа {payment_id} для пользователя {telegram_user_id}")
    db_payment_info = await db_helpers.get_payment(payment_id)
    if db_payment_info and db_payment_info[4] == "succeeded":
        logger.info(f"Платеж {payment_id} уже был обработан как 'succeeded'.")
        # Повторно отправляем сообщение об успехе, если пользователь нажал кнопку проверки еще раз
        active_sub = await db_helpers.get_active_subscription(telegram_user_id)
        if active_sub:
            server_conf = await get_server_config(active_sub['current_server_id'])
            sub_link = "N/A"
            if server_conf and active_sub['xui_client_uuid']:
                sub_link = get_subscription_link(server_conf, active_sub['xui_client_uuid'])
            
            days_paid = app_conf.get('subscription_days', 30)
            if payment_metadata and 'subscription_days' in payment_metadata:
                days_paid = payment_metadata['subscription_days']

            expiry_date = active_sub['subscription_end_date']
            moscow = pytz.timezone('Europe/Moscow')
            local_expiry_date = expiry_date.astimezone(moscow) if expiry_date.tzinfo else expiry_date
            await bot.send_message(
                telegram_user_id,
                app_conf.get('text_payment_success').format(
                    days=days_paid, expiry_date=local_expiry_date.strftime('%d.%m.%Y %H:%M %Z'),
                    sub_link=hcode(sub_link) if sub_link != "N/A" else sub_link
                ),
                reply_markup=keyboards.get_success_with_referral_keyboard()
            )
            # Партнёрская программа: начисление и уведомление для YooKassa (уже обработанный платёж)
            try:
                invited_by = await db_helpers.get_invited_by(telegram_user_id)
                method = await db_helpers.get_invited_by_method(telegram_user_id)
                if invited_by and method == 'partner':
                    amount_rub = float(db_payment_info[2] or 0)
                    currency = (db_payment_info[3] or '').upper()
                    if currency == 'RUB':
                        settings_all = await db_helpers.load_all_settings()
                        percent = int(settings_all.get('partner_percent_rub') or '10')
                        bonus = round(amount_rub * percent / 100, 2)
                        if bonus > 0:
                            async with aiosqlite.connect(DATABASE_NAME, timeout=30) as db:
                                await db.execute("PRAGMA journal_mode=WAL;")
                                await db.execute("PRAGMA synchronous=NORMAL;")
                                await db.execute("PRAGMA busy_timeout=30000;")
                                await db.execute("PRAGMA foreign_keys=ON;")
                                await db.execute("UPDATE users SET partner_balance_rub = COALESCE(partner_balance_rub,0) + ? WHERE telegram_id = ?", (bonus, invited_by))
                                await db.commit()
                            try:
                                await db_helpers.log_partner_accrual(invited_by, telegram_user_id, payment_id, amount_rub, 'RUB', percent, bonus)
                            except Exception:
                                pass
                            try:
                                await bot.send_message(
                                    invited_by,
                                    f"💰 Партнёрское начисление: +{bonus} ₽ за оплату приглашённого",
                                    reply_markup=keyboards.get_back_to_main_keyboard()
                                )
                            except Exception:
                                pass
            except Exception as e:
                logger.error(f"Партнёрское начисление (YooKassa, повтор) ошибка: {e}")
            # --- Реферальная система: бонус пригласившему за первый платёж друга ---
        invited_by = await db_helpers.get_invited_by(telegram_user_id)
        invited_by_method = await db_helpers.get_invited_by_method(telegram_user_id)
        if invited_by and (invited_by_method or '') != 'partner':
                # Проверяем, что бонус ещё не начислялся за этого пользователя
                already_given = await db_helpers.is_referral_payment_bonus_given(invited_by, telegram_user_id)
                if not already_given:
                    inviter = await db_helpers.get_user(invited_by)
                    if inviter:
                        ref_bonus_days = int(app_conf.get('ref_bonus_on_payment_days', 7))
                        inviter_limit_ip = await _resolve_limit_ip_for_user(invited_by)
                        await grant_subscription(invited_by, ref_bonus_days, is_trial=False, limit_ip=inviter_limit_ip)
                        await db_helpers.mark_referral_payment_bonus_given(invited_by, telegram_user_id)
                        try:
                            await bot.send_message(
                                invited_by,
                                app_conf.get('text_ref_bonus_on_payment').format(days=ref_bonus_days),
                                reply_markup=keyboards.get_back_to_main_keyboard()
                            )
                        except Exception as e:
                            logger.warning(f"Не удалось отправить сообщение пригласившему {invited_by}: {e}")
        return True

    await db_helpers.update_payment_status(payment_id, "succeeded")
    
    days_to_add = app_conf.get('subscription_days', 30)
    price_to_use = None
    limit_ip = 0
    if payment_metadata and 'subscription_days' in payment_metadata:
        days_to_add = payment_metadata['subscription_days']
        price_to_use = float(payment_metadata.get('price', 0)) if 'price' in payment_metadata else None
        # Получаем лимит устройств из тарифа
        active_tariffs = await db_helpers.get_active_tariffs()
        if price_to_use is not None:
            for tariff in active_tariffs:
                if tariff['days'] == days_to_add and float(tariff['price']) == price_to_use:
                    limit_ip = tariff.get('limit_ip', 0)
                    break
        else:
            for tariff in active_tariffs:
                if tariff['days'] == days_to_add:
                    limit_ip = tariff.get('limit_ip', 0)
                    break
    
    subscription_data = await grant_subscription(telegram_user_id, days_to_add, is_trial=False, limit_ip=limit_ip)
    
    if subscription_data:
        moscow = pytz.timezone('Europe/Moscow')
        local_expiry_date = subscription_data['expiry_date'].astimezone(moscow)
        
        # Отправляем основное сообщение об успешном платеже
        await bot.send_message(
            telegram_user_id,
            app_conf.get('text_payment_success').format(
                days=days_to_add, expiry_date=local_expiry_date.strftime('%d.%m.%Y %H:%M %Z'),
                sub_link=hcode(subscription_data['sub_link'])
            ),
            reply_markup=keyboards.get_success_with_referral_keyboard()
        )
        # Партнёрская программа: начисление и уведомление для YooKassa (основная ветка)
        try:
            db_payment_info2 = await db_helpers.get_payment(payment_id)
            invited_by = await db_helpers.get_invited_by(telegram_user_id)
            method = await db_helpers.get_invited_by_method(telegram_user_id)
            if invited_by and method == 'partner' and db_payment_info2:
                amount_rub = float(db_payment_info2[2] or 0)
                currency = (db_payment_info2[3] or '').upper()
                if currency == 'RUB':
                    settings_all = await db_helpers.load_all_settings()
                    percent = int(settings_all.get('partner_percent_rub') or '10')
                    bonus = round(amount_rub * percent / 100, 2)
                    if bonus > 0:
                        async with aiosqlite.connect(DATABASE_NAME, timeout=30) as db:
                            await db.execute("PRAGMA journal_mode=WAL;")
                            await db.execute("PRAGMA synchronous=NORMAL;")
                            await db.execute("PRAGMA busy_timeout=30000;")
                            await db.execute("PRAGMA foreign_keys=ON;")
                            await db.execute("UPDATE users SET partner_balance_rub = COALESCE(partner_balance_rub,0) + ? WHERE telegram_id = ?", (bonus, invited_by))
                            await db.commit()
                        try:
                            await db_helpers.log_partner_accrual(invited_by, telegram_user_id, payment_id, amount_rub, 'RUB', percent, bonus)
                        except Exception:
                            pass
                        try:
                            await bot.send_message(
                                invited_by,
                                f"💰 Партнёрское начисление: +{bonus} ₽ за оплату приглашённого",
                                reply_markup=keyboards.get_back_to_main_keyboard()
                            )
                        except Exception:
                            pass
        except Exception as e:
            logger.error(f"Партнёрское начисление (YooKassa) ошибка: {e}")
        
        # --- Реферальная система: бонус пригласившему за первый платёж друга ---
        invited_by = await db_helpers.get_invited_by(telegram_user_id)
        invited_by_method = await db_helpers.get_invited_by_method(telegram_user_id)
        if invited_by and (invited_by_method or '') != 'partner':
            logger.info(f"[REFERRAL] YooKassa: проверка реферального бонуса для пользователя {telegram_user_id}, приглашен {invited_by}")
            # Проверяем, что бонус ещё не начислялся за этого пользователя
            already_given = await db_helpers.is_referral_payment_bonus_given(invited_by, telegram_user_id)
            if not already_given:
                inviter = await db_helpers.get_user(invited_by)
                if inviter:
                    ref_bonus_days = int(app_conf.get('ref_bonus_on_payment_days', 7))
                    inviter_limit_ip = await _resolve_limit_ip_for_user(invited_by)
                    await grant_subscription(invited_by, ref_bonus_days, is_trial=False, limit_ip=inviter_limit_ip)
                    await db_helpers.mark_referral_payment_bonus_given(invited_by, telegram_user_id)
                    logger.info(f"[REFERRAL] YooKassa: начислен бонус {ref_bonus_days} дней пользователю {invited_by} за оплату {telegram_user_id}")
                    try:
                        await bot.send_message(
                            invited_by,
                            app_conf.get('text_ref_bonus_on_payment').format(days=ref_bonus_days),
                            reply_markup=keyboards.get_back_to_main_keyboard()
                        )
                    except Exception as e:
                        logger.warning(f"Не удалось отправить сообщение пригласившему {invited_by}: {e}")
            else:
                logger.info(f"[REFERRAL] YooKassa: бонус уже был начислен пользователю {invited_by} за {telegram_user_id}")
        else:
            logger.info(f"[REFERRAL] YooKassa: пользователь {telegram_user_id} не приглашен никем")
        return True
    else:
        logger.error(f"Не удалось выдать подписку после успешного платежа {payment_id}")
        await bot.send_message(telegram_user_id, app_conf.get('text_error_creating_user'))
        return False

async def show_main_menu(message_or_query: Message | CallbackQuery, edit_message: bool = False):
    user_id = message_or_query.from_user.id
    user_name = message_or_query.from_user.first_name or ""
    real_username = message_or_query.from_user.username or None

    await db_helpers.add_user(user_id, user_name, real_username) 
    user_db_data = await db_helpers.get_user(user_id)
    
    # Проверяем, заблокирован ли пользователь
    try:
        is_blocked = user_db_data['is_blocked'] if user_db_data and 'is_blocked' in user_db_data.keys() else 0
        is_blocked = bool(is_blocked)
    except (KeyError, TypeError):
        is_blocked = False
        
    if is_blocked:
        blocked_text = "🚫 <b>Ваш аккаунт заблокирован</b>\n\nОбратитесь в поддержку для разрешения ситуации."
        support_link = app_conf.get('support_link')
        if support_link:
            blocked_text += f"\n\n💬 <a href='{support_link}'>Связаться с поддержкой</a>"
        
        target_message = message_or_query.message if isinstance(message_or_query, CallbackQuery) else message_or_query
        
        if edit_message and isinstance(message_or_query, CallbackQuery):
            try:
                await target_message.edit_text(blocked_text, disable_web_page_preview=True)
            except Exception as e:
                if "message is not modified" not in str(e).lower():
                    await bot.send_message(user_id, blocked_text, disable_web_page_preview=True)
        else:
            await target_message.answer(blocked_text, disable_web_page_preview=True)
        
        if isinstance(message_or_query, CallbackQuery):
            try: await message_or_query.answer("Ваш аккаунт заблокирован")
            except: pass
        return
    
    active_sub = await db_helpers.get_active_subscription(user_id)
    has_active_sub = active_sub is not None
    is_trial_used = bool(user_db_data[5]) if user_db_data else True

    # Получаем uuid для кнопки "Подключиться" и для кнопки меню
    sub_uuid = None
    if active_sub and active_sub.get('xui_client_uuid'):
        sub_uuid = active_sub['xui_client_uuid']
    else:
        # Если нет активной, пробуем взять последнюю (даже если истекла)
        last_sub = await db_helpers.get_last_subscription(user_id)
        if last_sub and last_sub.get('xui_client_uuid'):
            sub_uuid = last_sub['xui_client_uuid']

    # --- Установка кнопки меню (Menu Button) ---
    try:
        if sub_uuid:
            connect_url = app_conf.get('connect_page_url', 'https://vpn.example.com')
            full_url = f"{connect_url.rstrip('/')}/sub/{sub_uuid}"
            await bot.set_chat_menu_button(
                chat_id=user_id,
                menu_button=MenuButtonWebApp(
                    text=app_conf.get('btn_menu_my_subscription', 'Моя подписка'),
                    web_app=WebAppInfo(url=full_url)
                )
            )
        else:
            await bot.set_chat_menu_button(chat_id=user_id, menu_button=MenuButtonDefault())
    except Exception as e:
        logger.error(f"Не удалось установить кнопку меню для {user_id}: {e}")

    kbd = await keyboards.get_main_keyboard(not is_trial_used and not has_active_sub, has_active_sub, sub_uuid=sub_uuid)

    safe_user_name = html.escape(user_name)
    text_to_send = app_conf.get('text_welcome_message').format(user_name=safe_user_name, project_name=app_conf.get('project_name'))
    
    if active_sub:
        # Словарь для русских названий месяцев в родительном падеже
        months_ru = {
            1: "января", 2: "февраля", 3: "марта", 4: "апреля", 5: "мая", 6: "июня",
            7: "июля", 8: "августа", 9: "сентября", 10: "октября", 11: "ноября", 12: "декабря"
        }

        server_conf = await get_server_config(active_sub['current_server_id'])
        sub_link = "N/A"
        if server_conf and active_sub['xui_client_uuid']:
            sub_link = get_subscription_link(server_conf, active_sub['xui_client_uuid'])

        expiry_date = active_sub['subscription_end_date']
        moscow = pytz.timezone('Europe/Moscow')
        local_expiry_date = expiry_date.astimezone(moscow) if expiry_date.tzinfo else expiry_date

        # Форматируем дату в новый, более читаемый формат
        formatted_expiry_date = (
            f"{local_expiry_date.day} {months_ru.get(local_expiry_date.month, '')} {local_expiry_date.year} г."
        )

        # Лимит устройств теперь из БД
        limit_ip = active_sub.get('limit_ip', 0) if isinstance(active_sub, dict) else 0
        limit_ip_display = str(limit_ip) if limit_ip > 0 else 'Без лимита'
        
        text_to_send += "\n\n" + app_conf.get('text_subscription_info').format(
            status="Активна ✅",
            expiry_date=formatted_expiry_date,
            sub_link=hcode(sub_link) if sub_link != "N/A" else sub_link,
            limit_ip=limit_ip_display
        )
    elif is_trial_used and not has_active_sub:
         # Показываем стандартный текст для пользователей без активной подписки
         text_to_send += "\n\n" + app_conf.get('text_subscription_expired_main')
    elif not is_trial_used and not has_active_sub:
        text_to_send += "\n\n" + "🎁 Вы можете получить пробный период, если еще не использовали его, или приобрести подписку."

    target_message = message_or_query.message if isinstance(message_or_query, CallbackQuery) else message_or_query
    
    if edit_message and isinstance(message_or_query, CallbackQuery):
        try:
            await target_message.edit_text(text_to_send, reply_markup=kbd)
        except Exception as e:
            if "message is not modified" not in str(e).lower():
                logger.warning(f"Не удалось отредактировать сообщение для {user_id}: {e}. Отправка нового.")
                await bot.send_message(user_id, text_to_send, reply_markup=kbd)
    else:
        await target_message.answer(text_to_send, reply_markup=kbd)

    if isinstance(message_or_query, CallbackQuery):
        try: await message_or_query.answer()
        except: pass

# --- Watchdog: периодически пишем, что event loop жив ---
async def watchdog():
    while True:
        logger.info("[WATCHDOG] Event loop is alive.")
        await asyncio.sleep(1600)

# --- Глобальный обработчик ошибок для aiogram ---
from aiogram.types import ErrorEvent
from aiogram.filters import ExceptionTypeFilter

# Используем декоратор для регистрации - это более современный и правильный подход
@dp.error(ExceptionTypeFilter(Exception))
async def global_error_handler(event: ErrorEvent):
    """
    Глобальный обработчик для всех необработанных исключений.
    Ловит абсолютно все ошибки в хендлерах.
    """
    # event.update - содержит объект Update, который вызвал ошибку
    # event.exception - содержит сам объект исключения
    logger.error("--- Глобальная необработанная ошибка ---")
    logger.error(f"Update: {event.update}")
    logger.error(f"Exception: {event.exception}")
    
    # Это выведет в лог полный traceback, что очень полезно для отладки
    logger.exception("Полный traceback:")

    return True # Сообщаем aiogram, что ошибка обработана и не нужно ее дальше передавать
# --- Логирование входа/выхода в каждый handler ---
# Пример для handle_start, остальные по аналогии
@dp.message(CommandStart())
async def handle_start(message: Message, state: FSMContext):
    logger.info(f"[HANDLER] handle_start: вход для user_id={message.from_user.id}")
    
    # Проверяем блокировку в самом начале
    if await check_user_blocked(message.from_user.id):
        await send_blocked_message(message.from_user.id)
        logger.info(f"[HANDLER] handle_start: выход для заблокированного user_id={message.from_user.id}")
        return
    
    # --- Реферальная система и партнёрская программа: обработка /start <ref> ---
    ref_id = None
    is_partner_ref = False
    if message.text:
        parts = message.text.strip().split()
        if len(parts) > 1:
            arg = parts[1]
            if arg.isdigit():
                ref_id = int(arg)
                if ref_id == message.from_user.id:
                    ref_id = None
            elif arg.startswith('par_'):
                # Партнёрская реферальная ссылка
                code = arg[4:]
                try:
                    import aiosqlite
                    from config import DATABASE_NAME
                    async with aiosqlite.connect(DATABASE_NAME, timeout=30) as db:
                        await db.execute("PRAGMA journal_mode=WAL;")
                        await db.execute("PRAGMA synchronous=NORMAL;")
                        await db.execute("PRAGMA busy_timeout=30000;")
                        await db.execute("PRAGMA foreign_keys=ON;")
                        async with db.execute("SELECT telegram_id FROM users WHERE partner_ref_code = ?", (code,)) as cursor:
                            row = await cursor.fetchone()
                            if row:
                                cand = int(row[0])
                                if cand != message.from_user.id:
                                    ref_id = cand
                                    is_partner_ref = True
                except Exception as e:
                    logger.error(f"Ошибка обработки par_ кода: {e}")
    
    user_name = message.from_user.first_name or ""
    real_username = message.from_user.username or None
    await db_helpers.add_user(message.from_user.id, user_name, real_username)
    user_db_data = await db_helpers.get_user(message.from_user.id)
    
    # Если пользователь новый и invited_by ещё не установлен, сохраняем
    if ref_id:
        # Партнёрские приглашения не ограничиваем дневным лимитом
        if not is_partner_ref:
            max_per_day = int(app_conf.get('referral_limit_per_day', 3))
            can_invite = await db_helpers.can_invite_more_today(ref_id, max_per_day=max_per_day)
            current_count = await db_helpers.get_referrals_count_today(ref_id)
            logger.info(f"Проверка лимита рефералов для {ref_id}: текущих рефералов = {current_count}, может пригласить = {can_invite}")
            if not can_invite:
                logger.warning(f"Пользователь {ref_id} превысил лимит рефералов на сегодня ({max_per_day}). Текущих рефералов: {current_count}")
                ref_id = None
        
        current_invited_by = await db_helpers.get_invited_by(message.from_user.id)
        current_method = await db_helpers.get_invited_by_method(message.from_user.id)
        if ref_id:
            if is_partner_ref:
                if not current_invited_by:
                    await db_helpers.set_invited_by_with_method(message.from_user.id, ref_id, 'partner')
                    logger.info(f"Установлена ПАРТНЁРСКАЯ связь: {message.from_user.id} приглашен пользователем {ref_id}")
                elif current_invited_by == ref_id and current_method != 'partner':
                    # Дообновляем метод для существующей связи
                    await db_helpers.set_invited_by_with_method(message.from_user.id, ref_id, 'partner')
                    logger.info(f"Обновлён метод связи на 'partner' для {message.from_user.id}, пригласивший {ref_id}")
            else:
                if not current_invited_by:
                    await db_helpers.set_invited_by_with_method(message.from_user.id, ref_id, 'referral')
                    logger.info(f"Установлена реферальная связь (referral): {message.from_user.id} приглашен пользователем {ref_id}")
        elif not can_invite:
            logger.info(f"Реферальная связь НЕ установлена для {message.from_user.id} из-за превышения лимита пользователем {ref_id}")
    
    is_trial_used = bool(user_db_data[5]) if user_db_data else True
    active_sub = await db_helpers.get_active_subscription(message.from_user.id)
    
    # --- Защита от ботов для новых пользователей ---
    bot_protection_enabled = app_conf.get('bot_protection_enabled', True)
    
    # Если пользователь новый (не использовал триал) и у него нет активной подписки
    if not is_trial_used and not active_sub:
        if bot_protection_enabled:
            # Генерируем контрольный вопрос
            question, correct_answer = generate_captcha_question()
            
            # Генерируем неправильные ответы
            import random
            wrong_answers = []
            correct_num = int(correct_answer)
            attempts = 0
            while len(wrong_answers) < 3 and attempts < 10:
                # Генерируем числа близкие к правильному ответу
                wrong_answer = correct_num + random.randint(-5, 5)
                if wrong_answer != correct_num and wrong_answer > 0 and str(wrong_answer) not in wrong_answers:
                    wrong_answers.append(str(wrong_answer))
                attempts += 1
            
            # Если не удалось сгенерировать достаточно неправильных ответов, добавляем случайные
            while len(wrong_answers) < 3:
                random_answer = random.randint(1, 50)
                if str(random_answer) != correct_answer and str(random_answer) not in wrong_answers:
                    wrong_answers.append(str(random_answer))
            
            # Сохраняем данные в состоянии
            await state.update_data(
                ref_id=ref_id,
                correct_answer=correct_answer,
                question=question
            )
            
            # Сначала отправляем видео-инструкцию отдельным сообщением (если доступно)
            video_path = os.path.join(os.path.dirname(__file__), 'ins.mp4')
            try:
                cached_file_id = app_conf.get('ins_video_file_id', '')
                file_exists = os.path.isfile(video_path)
                if not file_exists:
                    # Файл удален — очищаем кеш и не отправляем видео
                    if cached_file_id:
                        try:
                            await set_setting_value('ins_video_file_id', '')
                            await set_setting_value('ins_video_hash', '')
                        except Exception:
                            pass
                else:
                    current_hash = _file_sha256(video_path)
                    saved_hash = app_conf.get('ins_video_hash', '')
                    if saved_hash and current_hash != saved_hash:
                        cached_file_id = ''
                    if cached_file_id:
                        try:
                            await message.answer_video(
                                video=cached_file_id,
                                caption='📹 Пожалуйста, внимательно посмотрите короткую видео‑инструкцию перед началом!'
                            )
                        except Exception:
                            cached_file_id = ''
                    if not cached_file_id:
                        msg_video = await message.answer_video(
                            video=FSInputFile(video_path),
                            caption='📹 Пожалуйста, внимательно посмотрите короткую видео‑инструкцию перед началом!'
                        )
                        try:
                            if msg_video and getattr(msg_video, 'video', None) and msg_video.video.file_id:
                                await set_setting_value('ins_video_file_id', msg_video.video.file_id)
                                if current_hash:
                                    await set_setting_value('ins_video_hash', current_hash)
                        except Exception:
                            pass
            except Exception as e:
                logger.warning(f"Не удалось отправить видео ins.mp4: {e}")

            # Затем отправляем вопрос пользователю с кнопками
            protection_text = app_conf.get('bot_protection_text', '🤖 <b>Защита от ботов</b>\n\nДля продолжения решите простую задачу:\n\n<b>{question}</b>')
            kbd = keyboards.get_captcha_keyboard(correct_answer, wrong_answers)
            await message.answer(
                protection_text.format(question=question),
                reply_markup=kbd
            )
            
            # Устанавливаем состояние ожидания ответа
            await state.set_state(BotProtection.waiting_for_answer)
            logger.info(f"[HANDLER] handle_start: отправлен контрольный вопрос для user_id={message.from_user.id}")
            return
        else:
            # Защита от ботов отключена - выдаем триал автоматически
            logger.info(f"[HANDLER] handle_start: защита от ботов отключена, выдаем триал автоматически для user_id={message.from_user.id}")
            
            # Показываем последовательность прогресса
            progress_msg = await message.answer('⏳ Подготавливаем ваш пробный доступ...')
            try:
                import asyncio
                await asyncio.sleep(1.3)
                await progress_msg.edit_text('🌐 Выбираем для вас лучший сервер...')
                await asyncio.sleep(1.3)
                await progress_msg.edit_text(f'🔧 Активируем пробный период на {trial_days} дней...')
            except Exception:
                pass
            
            # Выдаем триал
            trial_days = app_conf.get('trial_days', 3)
            trial_limit_ip = app_conf.get('trial_limit_ip', 1)
            subscription_data = await grant_subscription(message.from_user.id, trial_days, is_trial=True, limit_ip=trial_limit_ip)
            
            if subscription_data:
                # --- Реферальная система: бонус пригласившему за регистрацию друга ---
                if ref_id:
                    # Устанавливаем реферальную связь
                    method = await db_helpers.get_invited_by_method(message.from_user.id)
                    if method == 'partner':
                        logger.info(f"Установлена ПАРТНЁРСКАЯ связь: {message.from_user.id} приглашен пользователем {ref_id}")
                    else:
                        await db_helpers.set_invited_by(message.from_user.id, ref_id)
                        logger.info(f"Установлена реферальная связь: {message.from_user.id} приглашен пользователем {ref_id}")
                    
                    # Начисляем бонус пригласившему
                    inviter = await db_helpers.get_user(ref_id)
                    if inviter:
                        ref_bonus_days = int(app_conf.get('ref_bonus_on_join_days', 3))
                        method = await db_helpers.get_invited_by_method(message.from_user.id)
                        if ref_bonus_days > 0 and method != 'partner':
                            # Проверяем, не был ли уже выдан бонус за регистрацию
                            bonus_already_given = await db_helpers.is_referral_payment_bonus_given(ref_id, message.from_user.id, bonus_type='join')
                            if not bonus_already_given:
                                # Продлеваем/создаем подписку пригласившему с корректным лимитом устройств
                                inviter_limit_ip = await _resolve_limit_ip_for_user(ref_id)
                                await grant_subscription(ref_id, ref_bonus_days, is_trial=False, limit_ip=inviter_limit_ip)
                                # Отмечаем, что бонус за регистрацию выдан
                                await db_helpers.mark_referral_payment_bonus_given(ref_id, message.from_user.id, bonus_type='join')
                                logger.info(f"Выдан реферальный бонус {ref_bonus_days} дней пользователю {ref_id} за приглашение {message.from_user.id}")
                                # Уведомляем пригласившего
                                try:
                                    await bot.send_message(
                                        ref_id,
                                        app_conf.get('text_ref_bonus_on_join').format(days=ref_bonus_days),
                                        reply_markup=keyboards.get_back_to_main_keyboard()
                                    )
                                except Exception as e:
                                    logger.warning(f"Не удалось отправить сообщение пригласившему {ref_id}: {e}")
                

                try:
                    import asyncio
                    # Сформируем текст из БД-шаблона text_trial_success (если задан)
                    try:
                        moscow = pytz.timezone('Europe/Moscow')
                        local_expiry_date = subscription_data['expiry_date'].astimezone(moscow)
                        months_ru = {1: "января", 2: "февраля", 3: "марта", 4: "апреля", 5: "мая", 6: "июня", 7: "июля", 8: "августа", 9: "сентября", 10: "октября", 11: "ноября", 12: "декабря"}
                        formatted_expiry = f"{local_expiry_date.day} {months_ru.get(local_expiry_date.month, '')} {local_expiry_date.year} г. {local_expiry_date.strftime('%H:%M %Z')}"
                    except Exception:
                        formatted_expiry = ""
                    tpl = app_conf.get('text_trial_success')
                    if tpl:
                        try:
                            await progress_msg.edit_text(
                                tpl.format(days=trial_days, expiry_date=formatted_expiry),
                                disable_web_page_preview=True
                            )
                            
                        except Exception:
                            await progress_msg.edit_text(f'✅ Готово!\n\nПробный период на {trial_days} дн активирован.')
                    else:
                        await progress_msg.edit_text(f'✅ Готово!\n\nПробный период на {trial_days} дн активирован.')
                    await asyncio.sleep(1.4)
                except Exception:
                    pass
                await show_main_menu(message)
                logger.info(f"[HANDLER] handle_start: триал выдан автоматически и показано главное меню для user_id={message.from_user.id}")
                return
            else:
                logger.error(f"[HANDLER] handle_start: не удалось выдать триал для user_id={message.from_user.id}")
                # Показываем сообщение об ошибке
                await message.answer(
                    app_conf.get('text_error_creating_user', '❌ <b>Ошибка создания пользователя</b>\n\nНе удалось создать пробный период. Попробуйте позже или обратитесь в поддержку.'),
                    reply_markup=keyboards.get_back_to_main_keyboard()
                )
                return
    
    # Если пользователь уже прошел защиту или у него есть подписка, продолжаем как обычно
    await show_main_menu(message)
    logger.info(f"[HANDLER] handle_start: выход для user_id={message.from_user.id}")

@dp.callback_query(F.data.startswith("captcha_answer_"))
async def handle_captcha_answer(query: CallbackQuery, state: FSMContext):
    """Обработчик ответов на контрольный вопрос"""
    logger.info(f"[HANDLER] handle_captcha_answer: вход для user_id={query.from_user.id}")
    
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        logger.info(f"[HANDLER] handle_captcha_answer: выход для заблокированного user_id={query.from_user.id}")
        return
    
    # Получаем данные из состояния
    data = await state.get_data()
    correct_answer = data.get('correct_answer')
    ref_id = data.get('ref_id')
    
    # ИСПРАВЛЕНИЕ: Если ref_id нет в состоянии, но реферальная связь уже установлена в БД - берем из БД
    if not ref_id:
        current_invited_by = await db_helpers.get_invited_by(query.from_user.id)
        if current_invited_by:
            ref_id = current_invited_by
            logger.info(f"[REFERRAL] ref_id восстановлен из БД: {ref_id} для пользователя {query.from_user.id}")
    
    # Получаем ответ пользователя
    user_answer = query.data.replace("captcha_answer_", "")

    # Анти-накрутка: если у пользователя уже есть активная подписка или триал уже использован — не выдаём повторно
    try:
        active_sub = await db_helpers.get_active_subscription(query.from_user.id)
    except Exception:
        active_sub = None
    try:
        user_row = await db_helpers.get_user(query.from_user.id)
        is_trial_used_now = bool(user_row['is_trial_used']) if user_row and 'is_trial_used' in user_row.keys() else False
    except Exception:
        is_trial_used_now = False
    if active_sub or is_trial_used_now:
        already_text = 'ℹ️ У вас уже активна подписка или пробный период был использован ранее, вернитесь в главное меню'
        try:
            await query.message.edit_text(already_text, reply_markup=keyboards.get_back_to_main_keyboard())
        except Exception:
            try:
                await query.message.edit_caption(already_text, reply_markup=keyboards.get_back_to_main_keyboard())
            except Exception:
                pass
        try:
            await state.clear()
        except Exception:
            pass
        logger.info(f"[HANDLER] handle_captcha_answer: триал не выдан повторно для user_id={query.from_user.id} (active_sub={bool(active_sub)}, is_trial_used={is_trial_used_now})")
        return
    
    if user_answer == correct_answer:
        
        # Выдаем триал
        trial_days = app_conf.get('trial_days', 3)
        trial_limit_ip = app_conf.get('trial_limit_ip', 1)
        subscription_data = await grant_subscription(query.from_user.id, trial_days, is_trial=True, limit_ip=trial_limit_ip)
        
        if subscription_data:
            # Короткий прогресс и переход в главное меню
            try:
                import asyncio
                await query.message.edit_text("🌍 Выбираем лучший сервер.🔍")
                await asyncio.sleep(0.4)
                await query.message.edit_text("🌎 Выбираем лучший сервер..🔍")
                await asyncio.sleep(0.4)
                await query.message.edit_text("🌏 Выбираем лучший сервер...🔍")
                await asyncio.sleep(0.4)
                try:
                    moscow = pytz.timezone('Europe/Moscow')
                    local_expiry_date = subscription_data['expiry_date'].astimezone(moscow)
                    months_ru = {1: "января", 2: "февраля", 3: "марта", 4: "апреля", 5: "мая", 6: "июня", 7: "июля", 8: "августа", 9: "сентября", 10: "октября", 11: "ноября", 12: "декабря"}
                    formatted_expiry = f"{local_expiry_date.day} {months_ru.get(local_expiry_date.month, '')} {local_expiry_date.year} г. {local_expiry_date.strftime('%H:%M %Z')}"
                except Exception:
                    formatted_expiry = ""
                tpl = app_conf.get('text_trial_success')
                if tpl:
                    try:
                        await query.message.edit_text(
                            tpl.format(days=trial_days, expiry_date=formatted_expiry),
                            disable_web_page_preview=True
                        )
                    except Exception:
                        # Фолбек, если шаблон несовместим
                        await query.message.edit_text(
                            (
                                f"<blockquote>🎉 <b>Поздравляем!</b>\n\n"
                                f"Ваш пробный доступ на <b>{trial_days} дн</b> успешно активирован.\n"
                                f"Пора подключиться и оценить скорость! 🚀</blockquote>\n\n"
                            )
                        )
                else:
                    await query.message.edit_text(
                        (
                            f"<blockquote>🎉 <b>Поздравляем!</b>\n\n"
                            f"Ваш пробный доступ на <b>{trial_days} дн</b> успешно активирован.\n"
                            f"Пора подключиться и оценить скорость! 🚀</blockquote>\n\n"
                        )
                    )
                await asyncio.sleep(1.4)
            except Exception:
                pass
            
            # --- Реферальная система: бонус пригласившему за регистрацию друга ---
            if ref_id:
                method = await db_helpers.get_invited_by_method(query.from_user.id)
                logger.info(f"[REFERRAL] Проверка бонуса за регистрацию: user_id={query.from_user.id}, ref_id={ref_id}, method={method}")
                if method == 'partner':
                    logger.info(f"Партнёрская привязка: пропускаем бонус за регистрацию для {ref_id}")
                else:
                    # Устанавливаем реферальную связь (если ещё не была)
                    current_inv = await db_helpers.get_invited_by(query.from_user.id)
                    if not current_inv:
                        await db_helpers.set_invited_by(query.from_user.id, ref_id)
                        logger.info(f"Установлена реферальная связь: {query.from_user.id} приглашен пользователем {ref_id}")
                    # Проверяем, не был ли уже выдан бонус за регистрацию
                    bonus_already_given = await db_helpers.is_referral_payment_bonus_given(ref_id, query.from_user.id, bonus_type='join')
                    if bonus_already_given:
                        logger.info(f"[REFERRAL] Бонус за регистрацию уже был выдан пользователю {ref_id} за {query.from_user.id}")
                    else:
                        # Начисляем бонус пригласившему
                        inviter = await db_helpers.get_user(ref_id)
                        if inviter:
                            ref_bonus_days = int(app_conf.get('ref_bonus_on_join_days', 3))
                            if ref_bonus_days > 0:
                                logger.info(f"[REFERRAL] Начисляем бонус {ref_bonus_days} дней пользователю {ref_id} за регистрацию {query.from_user.id}")
                                inviter_limit_ip = await _resolve_limit_ip_for_user(ref_id)
                                await grant_subscription(ref_id, ref_bonus_days, is_trial=False, limit_ip=inviter_limit_ip)
                                # Отмечаем, что бонус за регистрацию выдан
                                await db_helpers.mark_referral_payment_bonus_given(ref_id, query.from_user.id, bonus_type='join')
                                logger.info(f"[REFERRAL] ✅ Бонус {ref_bonus_days} дней успешно начислен пользователю {ref_id} за регистрацию {query.from_user.id}")
                                try:
                                    await bot.send_message(
                                        ref_id,
                                        app_conf.get('text_ref_bonus_on_join').format(days=ref_bonus_days),
                                        reply_markup=keyboards.get_back_to_main_keyboard()
                                    )
                                except Exception as e:
                                    logger.warning(f"Не удалось отправить сообщение пригласившему {ref_id}: {e}")
                            else:
                                logger.info(f"[REFERRAL] ref_bonus_on_join_days = 0, бонус не начисляется")
                        else:
                            logger.warning(f"[REFERRAL] Пригласивший {ref_id} не найден в БД")
            else:
                logger.info(f"[REFERRAL] ref_id отсутствует, бонус за регистрацию не начисляется для {query.from_user.id}")
        else:
            logger.error(f"Не удалось создать пробный XUI пользователя для {query.from_user.id} после прохождения защиты")
            try:
                await query.message.edit_text(app_conf.get('text_error_creating_user'), reply_markup=keyboards.get_back_to_main_keyboard())
            except Exception:
                try:
                    await query.message.edit_caption(app_conf.get('text_error_creating_user'), reply_markup=keyboards.get_back_to_main_keyboard())
                except Exception:
                    pass
            # Отвечаем на callback query, чтобы избежать зависания
            try:
                await query.answer("❌ Ошибка создания подписки", show_alert=True)
            except Exception:
                pass
            # Очищаем состояние и выходим, не показывая главное меню
            await state.clear()
            return
        
        # Очищаем состояние и показываем главное меню
        await state.clear()
        try:
            # Отправляем главное меню отдельным сообщением, чтобы финальное "Готово" осталось в истории
            # show_main_menu сам отвечает на callback query, поэтому не вызываем query.answer() здесь
            await show_main_menu(query)
        except Exception as e:
            logger.error(f"[HANDLER] handle_captcha_answer: ошибка при показе главного меню для {query.from_user.id}: {e}")
            # Пытаемся ответить на callback query даже при ошибке
            try:
                await query.answer()
            except:
                pass
        logger.info(f"[HANDLER] handle_captcha_answer: триал выдан, показано главное меню для user_id={query.from_user.id}")
    else:
        # Неправильный ответ - генерируем новый вопрос
        question, correct_answer = generate_captcha_question()
        
        # Генерируем неправильные ответы
        import random
        wrong_answers = []
        correct_num = int(correct_answer)
        attempts = 0
        while len(wrong_answers) < 3 and attempts < 10:
            # Генерируем числа близкие к правильному ответу
            wrong_answer = correct_num + random.randint(-5, 5)
            if wrong_answer != correct_num and wrong_answer > 0 and str(wrong_answer) not in wrong_answers:
                wrong_answers.append(str(wrong_answer))
            attempts += 1
        
        # Если не удалось сгенерировать достаточно неправильных ответов, добавляем случайные
        while len(wrong_answers) < 3:
            random_answer = random.randint(1, 50)
            if str(random_answer) != correct_answer and str(random_answer) not in wrong_answers:
                wrong_answers.append(str(random_answer))
        
        # Обновляем данные в состоянии (сохраняем ref_id)
        await state.update_data(
            ref_id=ref_id,  # Сохраняем ref_id для следующей попытки
            correct_answer=correct_answer,
            question=question
        )
        
        # Отправляем новый вопрос
        wrong_text = app_conf.get('bot_protection_wrong_text', '❌ <b>Неправильно!</b>\n\nПопробуйте еще раз:\n\n<b>{question}</b>')
        try:
            await query.message.edit_text(
                wrong_text.format(question=question),
                reply_markup=keyboards.get_captcha_keyboard(correct_answer, wrong_answers)
            )
        except Exception:
            try:
                await query.message.edit_caption(
                    wrong_text.format(question=question),
                    reply_markup=keyboards.get_captcha_keyboard(correct_answer, wrong_answers)
                )
            except Exception:
                pass
        logger.info(f"[HANDLER] handle_captcha_answer: новый вопрос отправлен для user_id={query.from_user.id}")
    
    logger.info(f"[HANDLER] handle_captcha_answer: выход для user_id={query.from_user.id}")

@dp.callback_query(F.data == "back_to_main")
async def cq_back_to_main(query: CallbackQuery, state: FSMContext):
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    await state.clear()
    await show_main_menu(query, edit_message=True)

@dp.callback_query(F.data == "about_service")
async def cq_about_service(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    sub = await db_helpers.get_active_subscription(query.from_user.id)
    mode = sub.get('subscription_mode', 'one') if sub else 'one'
    
    # Скрываем опции, если нет активной подписки
    if not sub:
        kbd = keyboards.get_back_to_main_keyboard()
    else:
        kbd = keyboards.get_about_service_keyboard(subscription_mode=mode)
        
    await query.message.edit_text(
        app_conf.get('text_about_service').format(project_name=app_conf.get('project_name')),
        reply_markup=kbd
    )
    await query.answer()

@dp.callback_query(F.data == "support")
async def cq_support(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    
    user_id = query.from_user.id
    support_link = app_conf.get('support_link', '')
    
    # Формируем сообщение с инструкцией
    user_id_text = f"Вот мой ID {user_id}"
    support_text = (
        "💬 <b>Поддержка</b>\n\n"
        "Для того, чтобы мы быстро вас нашли, скопируйте ваш ID заранее и отправьте в поддержку с проблемой, которая у вас случилась.\n\n"
        "📋 <b>Ваш ID для копирования:</b>\n\n"
        f"<blockquote>{hcode(user_id_text)}</blockquote>\n\n"
        "👇 Нажмите на текст выше, чтобы скопировать ваш ID, затем перейдите в поддержку."
    )
    
    # Создаем клавиатуру
    builder = InlineKeyboardBuilder()
    
    # Кнопка со ссылкой на поддержку (если есть)
    if support_link:
        builder.row(
            InlineKeyboardButton(
                text="💬 Перейти в поддержку",
                url=support_link
            )
        )
    
    # Кнопка "Назад"
    builder.row(
        InlineKeyboardButton(
            text="⬅️ Назад",
            callback_data="back_to_main"
        )
    )
    
    try:
        await query.message.edit_text(
            support_text,
            reply_markup=builder.as_markup(),
            parse_mode=ParseMode.HTML
        )
    except Exception as e:
        logger.error(f"Ошибка при редактировании сообщения поддержки: {e}")
        await query.message.answer(
            support_text,
            reply_markup=builder.as_markup(),
            parse_mode=ParseMode.HTML
        )
    
    await query.answer()

@dp.callback_query(F.data == "settings_menu")
async def cq_settings_menu(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    sub = await db_helpers.get_active_subscription(query.from_user.id)
    mode = sub.get('subscription_mode', 'one') if sub else 'one'
    
    if not sub:
        await query.answer("❌ У вас нет активной подписки для настройки.", show_alert=True)
        return
    
    kbd = keyboards.get_settings_menu_keyboard(subscription_mode=mode)
    
    # Получаем информацию о текущем сервере
    current_server_name = "Неизвестно"
    if mode == 'one':
        servers = app_conf.get('xui_servers', [])
        current_server = next((s for s in servers if s['id'] == sub['current_server_id']), None)
        if current_server:
            current_server_name = current_server.get('name', f'Сервер {sub["current_server_id"]}')
    
    # Формируем текст в зависимости от режима
    if mode == 'one':
        mode_text = f"🌐 <b>Режим подписки:</b> Один сервер\n📍 <b>Текущий сервер:</b> {current_server_name}"
    else:
        # Для режима multi просто показываем режим без списка серверов
        mode_text = f"🌏 <b>Режим подписки:</b> Мульти-сервер (локации)"
    
    await query.message.edit_text(
        "⚙️ <b>Настройки подписки</b>\n\n"
        f"{mode_text}\n\n"
        "Здесь вы можете управлять параметрами вашей подписки:\n\n"
        "📊 <b>История платежей</b> - просмотр всех успешных платежей\n\n"
        "💡 <i>Выберите подходящий вариант в зависимости от ваших потребностей.</i>",
        reply_markup=kbd
    )
    await query.answer()

@dp.callback_query(F.data == "payment_history")
async def cq_payment_history(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    user_id = query.from_user.id
    
    # Получаем только успешные платежи пользователя
    payments = await db_helpers.get_user_successful_payments(user_id)
    
    if not payments:
        await query.message.edit_text(
            "💳 <b>История платежей</b>\n\n"
            "У вас пока нет успешных платежей.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="settings_menu")]
            ])
        )
        await query.answer()
        return
    
    # Формируем текст с историей платежей
    text = "💳 <b>История успешных платежей</b>\n\n"
    
    for i, payment in enumerate(payments[:10], 1):  # Показываем последние 10 платежей
        payment_id, telegram_id, amount, currency, status, created_at, metadata_json = payment
        
        # Форматируем дату
        try:
            created_date = datetime.fromisoformat(created_at)
            moscow = pytz.timezone('Europe/Moscow')
            local_date = created_date.astimezone(moscow)
            date_str = local_date.strftime('%d.%m.%Y %H:%M')
        except:
            date_str = "Неизвестно"
        
        text += f"{i}. ✅ <b>{amount} {currency}</b>\n"
        text += f"   ID: <code>{payment_id}</code>\n"
        text += f"   Дата: {date_str}\n\n"
    
    if len(payments) > 10:
        text += f"... и еще {len(payments) - 10} платежей"
    
    kbd = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="settings_menu")]
    ])
    
    await query.message.edit_text(text, reply_markup=kbd)
    await query.answer()

@dp.callback_query(F.data.startswith("my_referrals"))
async def cq_my_referrals(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return

    user_id = query.from_user.id
    # Получаем всех рефералов
    rows = await db_helpers.get_referrals(user_id)

    if not rows:
        from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        back_kbd = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="referral_program")]])
        await query.message.edit_text("У вас пока нет рефералов.", reply_markup=back_kbd)
        await query.answer()
        return

    # Пагинация по 5
    page_size = 5
    # Пробуем извлечь страницу из callback_data вида my_referrals:2
    current_page = 1
    if ":" in (query.data or ""):
        try:
            current_page = max(1, int(query.data.split(":", 1)[1]))
        except Exception:
            current_page = 1

    total = len(rows)
    total_pages = (total + page_size - 1) // page_size
    start = (current_page - 1) * page_size
    end = start + page_size
    page_rows = rows[start:end]

    # Формируем текст
    lines = ["👥 <b>Мои рефералы</b>", f"Всего: {total}", ""]
    for r in page_rows:
        tid = r.get('telegram_id') if isinstance(r, dict) else r[0]
        uname_raw = r.get('username') if isinstance(r, dict) else (r[1] or '')
        uname = (uname_raw or '')[:8]
        created = r.get('created_at') if isinstance(r, dict) else (r[2] or '')
        uname_disp = f"Ник: {uname}" if uname else "Никнейм: пусто"
        lines.append(f"• ID: {hcode(str(tid))} | {uname_disp}")
    lines.append("")
    lines.append(f"Стр. {current_page}/{total_pages}")

    # Клавиатура: Назад + пагинация при необходимости
    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    buttons = []
    nav = []
    if current_page > 1:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"my_referrals:{current_page-1}"))
    if current_page < total_pages:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"my_referrals:{current_page+1}"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="referral_program")])
    kbd = InlineKeyboardMarkup(inline_keyboard=buttons)

    await query.message.edit_text("\n".join(lines), reply_markup=kbd)
    await query.answer()

@dp.callback_query(F.data == "multi_server_info")
async def cq_multi_server_info(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    await query.answer("✅ Ваша подписка активна на всех доступных серверах!", show_alert=True)

@dp.callback_query(F.data == "activate_multi_server_confirm")
async def cq_activate_multi_server_confirm(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    # Получаем список всех серверов
    xui_servers = app_conf.get('xui_servers', [])
    
    if not xui_servers:
        await query.answer("❌ Нет доступных серверов для активации режима Локаций.", show_alert=True)
        return
    
    # Показываем сообщение о поиске серверов
    await query.message.edit_text("🔍 Ищем доступные сервера для режима Локаций...", reply_markup=None)
    
    # Функция для обновления прогресса
    async def update_progress(text):
        try:
            await query.message.edit_text(text, reply_markup=None)
        except Exception as e:
            # Игнорируем ошибки обновления сообщения
            pass
    
    # Проверяем доступность серверов
    available_servers = await check_servers_availability(xui_servers, progress_callback=update_progress)
    if not available_servers:
        await query.message.edit_text(
            "❌ Нет доступных серверов для активации режима Локаций.", 
            reply_markup=keyboards.get_back_to_main_keyboard()
        )
        return
    
    # Фильтруем только серверы с отмеченной локацией
    location_servers = [s for s in available_servers if s.get('is_location', False)]
    
    if not location_servers:
        await query.answer("❌ Нет доступных серверов для активации режима Локаций.", show_alert=True)
        return
    
    # Формируем список локаций
    locations_text = ""
    for i, server in enumerate(location_servers, 1):
        locations_text += f"📍 {server.get('name', f'Сервер {server.get('id')}')}\n"
    
    text = (
        "<b>Вы уверены, что хотите включить режим Локаций?</b>\n\n"
        "• Ваша подписка будет доступна на всех серверах с отмеченной локацией.\n"
        "• Вам не нужно будет менять конфигурацию подключения.\n"
        "• Вы всегда можете отключить режим Локаций в настройках.\n\n"
        "<b>Доступные локации:</b>\n"
        f"{locations_text}\n"
        "Это не займет много времени."
    )
    kbd = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Да, включить", callback_data="do_activate_multi_server"),
            InlineKeyboardButton(text="❌ Нет, назад", callback_data="settings_menu")
        ]
    ])
    await query.message.edit_text(text, reply_markup=kbd)
    await query.answer()

@dp.callback_query(F.data == "do_activate_multi_server")
async def cq_do_activate_multi_server(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    await query.message.edit_text("⏳ Включаем режим Локаций... Пожалуйста, подождите.", reply_markup=None)
    
    # Получаем количество серверов с локацией для информационного сообщения
    xui_servers = app_conf.get('xui_servers', [])
    
    # Функция для обновления прогресса
    async def update_progress(text):
        try:
            await query.message.edit_text(text, reply_markup=None)
        except Exception as e:
            # Игнорируем ошибки обновления сообщения
            pass
    
    # Проверяем доступность серверов
    available_servers = await check_servers_availability(xui_servers, progress_callback=update_progress)
    location_servers = [s for s in available_servers if s.get('is_location', False)]
    location_count = len(location_servers)
    
    success = await activate_multi_server_mode(query.from_user.id)
    
    if success:
        await query.message.edit_text(
            f"✅ <b>Режим Локаций успешно включен!</b>\n\n"
            f"Ваша подписка теперь активна на {location_count} серверах с отмеченной локацией. "
            "Чтобы изменения вступили в силу, нажмите обновить 🔄 в вашем VPN-клиенте.",
            reply_markup=keyboards.get_back_to_main_keyboard()
        )
    else:
        await query.message.edit_text(
            "❌ <b>Ошибка при включении режима.</b>\n\n"
            "Не удалось активировать режим Локаций. "
            "Возможно, у вас нет активной подписки или нет серверов с отмеченной локацией. "
            "Попробуйте позже или обратитесь в поддержку.",
            reply_markup=keyboards.get_back_to_main_keyboard()
        )
    await query.answer()

@dp.callback_query(F.data == "deactivate_multi_server_confirm")
async def cq_deactivate_multi_server_confirm(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    text = (
        "<b>Вы уверены, что хотите отключить режим Локаций?</b>\n\n"
        "• Ваша подписка останется только на текущем сервере.\n"
        "• Вы потеряете доступ к другим локациям.\n"
        "• Вы всегда можете снова активировать режим Локаций в настройках.\n\n"
        "Это не займет много времени."
    )
    kbd = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Да, отключить", callback_data="do_deactivate_multi_server"),
            InlineKeyboardButton(text="❌ Нет, назад", callback_data="settings_menu")
        ]
    ])
    await query.message.edit_text(text, reply_markup=kbd)
    await query.answer()

@dp.callback_query(F.data == "do_deactivate_multi_server")
async def cq_do_deactivate_multi_server(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    await query.message.edit_text("⏳ Отключаем режим Локаций... Пожалуйста, подождите.", reply_markup=None)
    
    # Получаем текущую подписку
    sub = await db_helpers.get_active_subscription(query.from_user.id)
    if not sub:
        await query.message.edit_text(
            "❌ <b>Ошибка:</b> Не найдена активная подписка.",
            reply_markup=keyboards.get_back_to_main_keyboard()
        )
        await query.answer()
        return
    
    try:
        # Получаем все серверы
        all_servers = app_conf.get('xui_servers', [])
        current_server_id = sub['current_server_id']
        
        # Фильтруем только серверы с отмеченной локацией
        location_servers = [s for s in all_servers if s.get('is_location', False)]
        logger.info(f"Деактивация мульти-серверного режима для {query.from_user.id}: найдено {len(location_servers)} серверов с локацией из {len(all_servers)} всего.")
        
        # Удаляем пользователя только с серверов с локацией, КРОМЕ текущего
        deleted_count = 0
        for server_conf in location_servers:
            if server_conf['id'] != current_server_id:
                try:
                    await xui_manager_instance.delete_xui_user(server_conf, sub['xui_client_uuid'])
                    deleted_count += 1
                    logger.info(f"Удален пользователь {query.from_user.id} с сервера {server_conf['name']} (локация) при деактивации режима Локаций")
                except Exception as e:
                    logger.warning(f"Не удалось удалить пользователя {query.from_user.id} с сервера {server_conf['name']}: {e}")
        
        # Переключаем режим обратно на 'one'
        await db_helpers.update_user_subscription_mode(query.from_user.id, 'one')
        
        await query.message.edit_text(
            f"✅ <b>Режим Локаций отключен!</b>\n\n"
            f"Ваша подписка теперь активна только на основном сервере.\n"
            f"Удалено копий с серверов с локацией: {deleted_count}\n\n"
            f"Чтобы изменения вступили в силу, нажмите обновить 🔄 в вашем VPN-клиенте.",
            reply_markup=keyboards.get_back_to_main_keyboard()
        )
        
    except Exception as e:
        logger.error(f"Ошибка при деактивации режима Локаций для пользователя {query.from_user.id}: {e}")
        await query.message.edit_text(
            "❌ <b>Ошибка при отключении режима Локаций.</b>\n\n"
            "Попробуйте позже или обратитесь в поддержку.",
            reply_markup=keyboards.get_back_to_main_keyboard()
        )
    
    await query.answer()

async def auto_check_payment_status(payment_id: str, user_id: int, payment_metadata: dict):
    start_time = datetime.now(timezone.utc)
    
    # Определяем тип платежа по ID в начале функции
    payment_type = None
    if payment_id.startswith("YOOMONEY_"):
        payment_type = "YooMoney"
        max_duration = timedelta(minutes=20)  # Увеличиваем время для YooMoney
    elif payment_id.startswith("CRYPTO_"):
        payment_type = "CryptoBot"
        max_duration = timedelta(minutes=60)
    elif payment_id.startswith("TGSTAR_"):
        payment_type = "TG Star"
        max_duration = timedelta(minutes=4)
    elif payment_id.startswith("PLATEGA_"):
        payment_type = "Platega"
        max_duration = timedelta(minutes=15)
    else:
        payment_type = "YooKassa"
        max_duration = timedelta(minutes=15)
    
    poll_interval = 10
    
    logger.info(f"Запуск автопроверки для платежа {payment_id}, пользователя {user_id}.")
    logger.info(f"Автопроверка: Платеж {payment_id} - {payment_type}")

    try:
        while datetime.now(timezone.utc) - start_time < max_duration:
            db_payment_info = await db_helpers.get_payment(payment_id)
            if not db_payment_info or db_payment_info[4] != "pending":
                logger.info(f"Автопроверка: Платеж {payment_id} больше не 'pending'. Остановка.")
                return

            # Проверяем статус платежа в зависимости от типа
            if payment_type == "YooMoney":
                # Для YooMoney НЕ используем автопроверку - платежи обрабатываются через webhook
                logger.info(f"Автопроверка: Платеж {payment_id} - YooMoney, автопроверка отключена (webhook)")
                return
            elif payment_type == "YooKassa":
                # Для YooKassa НЕ используем автопроверку - платежи обрабатываются через webhook
                logger.info(f"Автопроверка: Платеж {payment_id} - YooKassa, автопроверка отключена (webhook)")
                return
            elif payment_type == "Platega":
                # Для Platega НЕ используем автопроверку - платежи обрабатываются через webhook
                logger.info(f"Автопроверка: Платеж {payment_id} - Platega, автопроверка отключена (webhook)")
                return
                    
            elif payment_type == "CryptoBot":
                # Реальная автопроверка CryptoBot: опрос статуса инвойса
                token = app_conf.get('cryptobot_token')
                if not token:
                    logger.error("CryptoBot: отсутствует API-ключ, прерываем автопроверку")
                    return

                try:
                    invoice_id = payment_id.replace("CRYPTO_", "")
                    async with httpx.AsyncClient(timeout=15) as client:
                        response = await client.get(
                            'https://pay.crypt.bot/api/getInvoices',
                            headers={'Crypto-Pay-API-Token': token},
                            params={'invoice_ids': invoice_id}
                        )
                        response.raise_for_status()
                        data = response.json()

                    if not data.get('ok'):
                        logger.warning(f"CryptoBot getInvoices error: {data.get('error')}")
                        await asyncio.sleep(poll_interval)
                        continue

                    items = data.get('result', {}).get('items', [])
                    if not items:
                        await asyncio.sleep(poll_interval)
                        continue

                    invoice = items[0]
                    status = invoice.get('status')

                    if status == 'paid':
                        payload_str = (payment_metadata or {}).get('payload') or invoice.get('payload', '')
                        try:
                            user_id_str, tariff_id_str, days_str, limit_ip_str = payload_str.split('|')
                            paid_user_id = int(user_id_str)
                            days = int(days_str)
                            limit_ip = int(limit_ip_str)
                        except Exception:
                            logger.error(f"CryptoBot: некорректный payload '{payload_str}' для {payment_id}")
                            await db_helpers.update_payment_status(payment_id, "canceled")
                            return

                        # Защита от повторной обработки
                        db_payment = await db_helpers.get_payment(payment_id)
                        if db_payment and db_payment[4] == 'succeeded':
                            return

                        # Выдача подписки
                        subscription_data = await grant_subscription(paid_user_id, days, is_trial=False, limit_ip=limit_ip)
                        await db_helpers.update_payment_status(payment_id, 'succeeded')

                        # Реферальный бонус за первый платёж приглашённого
                        invited_by = await db_helpers.get_invited_by(paid_user_id)
                        method = await db_helpers.get_invited_by_method(paid_user_id)
                        if invited_by and method != 'partner' and not await db_helpers.is_referral_payment_bonus_given(invited_by, paid_user_id):
                            ref_bonus_days = int(app_conf.get('ref_bonus_on_payment_days', 7))
                            inviter_active_sub = await db_helpers.get_active_subscription(invited_by)
                            inviter_limit_ip = inviter_active_sub.get('limit_ip', 0) if inviter_active_sub else 0
                            await grant_subscription(invited_by, ref_bonus_days, is_trial=False, limit_ip=inviter_limit_ip)
                            await db_helpers.mark_referral_payment_bonus_given(invited_by, paid_user_id)
                            try:
                                await bot.send_message(
                                    invited_by,
                                    app_conf.get('text_ref_bonus_on_payment').format(days=ref_bonus_days),
                                    reply_markup=keyboards.get_back_to_main_keyboard()
                                )
                            except Exception as e:
                                logger.warning(f"Не удалось уведомить пригласившего {invited_by}: {e}")

                        # Уведомим плательщика: покажем новую дату окончания и ссылку
                        try:
                            if subscription_data and subscription_data.get('expiry_date'):
                                moscow = pytz.timezone('Europe/Moscow')
                                local_expiry_date = subscription_data['expiry_date'].astimezone(moscow)
                                sub_link = subscription_data.get('sub_link', 'N/A')
                                await bot.send_message(
                                    paid_user_id,
                                    app_conf.get('text_payment_success').format(
                                        days=days,
                                        expiry_date=local_expiry_date.strftime('%d.%m.%Y %H:%M %Z'),
                                        sub_link=hcode(sub_link) if sub_link != 'N/A' else sub_link
                                    ),
                                    reply_markup=keyboards.get_success_with_referral_keyboard()
                                )
                            else:
                                await bot.send_message(
                                    paid_user_id,
                                    "✅ Оплата через CryptoBot прошла успешно! Подписка активирована.",
                                    reply_markup=keyboards.get_success_with_referral_keyboard()
                                )
                        except Exception as e:
                            logger.warning(f"Не удалось уведомить пользователя {paid_user_id}: {e}")
                        return

                    elif status == 'active':
                        await asyncio.sleep(poll_interval)
                        continue
                    else:
                        await db_helpers.update_payment_status(payment_id, "canceled")
                        try:
                            await bot.send_message(user_id, app_conf.get('text_payment_canceled_or_failed'), reply_markup=keyboards.get_back_to_main_keyboard())
                        except Exception as send_err:
                            logger.error(f"Автопроверка CryptoBot: Не удалось уведомить {user_id} об отмене платежа: {send_err}")
                        return
                except Exception as e:
                    logger.error(f"CryptoBot автопроверка: ошибка {e}")
                    await asyncio.sleep(poll_interval * 2)
                    continue
                
            elif payment_type == "TG Star":
                # Для TG Star пока просто ждем (можно добавить проверку через API)
                logger.info(f"Автопроверка: Платеж {payment_id} - TG Star, ожидание...")
                await asyncio.sleep(20)  # Увеличиваем интервал для TG Star
                continue
                
            await asyncio.sleep(poll_interval)
        
        logger.warning(f"Автопроверка: Таймаут для платежа {payment_id}. Остался 'pending'.")

    finally:
        if payment_id in active_payment_checkers: del active_payment_checkers[payment_id]
        logger.info(f"Автопроверка для платежа {payment_id} завершена.")

@dp.callback_query(F.data == "activate_promo_code_prompt")
async def cq_activate_promo_code_prompt(query: CallbackQuery, state: FSMContext):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    await query.message.edit_text(app_conf.get('text_promo_code_prompt'), reply_markup=keyboards.get_back_to_main_keyboard())
    await state.set_state(PromoCodeActivation.waiting_for_code)
    await query.answer()

@dp.message(PromoCodeActivation.waiting_for_code)
async def process_promo_code_activation(message: Message, state: FSMContext):
    # Проверяем блокировку
    if await check_user_blocked(message.from_user.id):
        await state.clear()
        await send_blocked_message(message.from_user.id)
        return
        
    await state.clear()
    code = message.text.strip().upper()
    redeem = await db_helpers.redeem_promo_code(code, message.from_user.id)
    if not redeem.get('ok'):
        reason = redeem.get('error')
        if reason in ('not_found',):
            return await message.answer(app_conf.get('text_promo_code_invalid'), reply_markup=keyboards.get_back_to_main_keyboard())
        if reason in ('inactive', 'limit_reached', 'already_used_by_user'):
            return await message.answer(app_conf.get('text_promo_code_already_used'), reply_markup=keyboards.get_back_to_main_keyboard())
        return await message.answer(app_conf.get('text_error_general'), reply_markup=keyboards.get_back_to_main_keyboard())

    days_to_add = redeem.get('days') or app_conf.get('promo_code_subscription_days', 30)
    # Получаем текущий лимит устройств пользователя
    user = await db_helpers.get_active_subscription(message.from_user.id)
    current_limit_ip = user.get('limit_ip', 0) if user else 0
    subscription_data = await grant_subscription(message.from_user.id, days_to_add, is_trial=False, limit_ip=current_limit_ip)

    if subscription_data:
        # Отдельной фиксации не требуется — redeem уже учёл использование и лимиты
        moscow = pytz.timezone('Europe/Moscow')
        local_expiry_date = subscription_data['expiry_date'].astimezone(moscow)
        await message.answer(
            app_conf.get('text_promo_code_success').format(
                code=code, days=days_to_add, expiry_date=local_expiry_date.strftime('%d.%m.%Y %H:%M %Z')
            ),
            reply_markup=keyboards.get_back_to_main_keyboard()
        )
        await show_main_menu(message)
    else:
        await message.answer(app_conf.get('text_error_creating_user'), reply_markup=keyboards.get_back_to_main_keyboard())

@dp.callback_query(F.data.startswith("check_payment_"))
async def cq_check_payment(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    payment_id = query.data.split("_")[2]
    await query.answer(app_conf.get('text_payment_checking'), show_alert=False)

    payment_db_data = await db_helpers.get_payment(payment_id)
    payment_metadata_from_db = json.loads(payment_db_data[6]) if payment_db_data and payment_db_data[6] else None

    try:
        payment_info_yk = YKPayment.find_one(payment_id)
    except Exception as e:
        logger.error(f"Ошибка ручного запроса Yookassa для {payment_id}: {e}")
        return await query.answer(app_conf.get('text_error_general') + " Попробуйте позже.", show_alert=True)

    if not payment_info_yk:
        return await query.message.edit_text(app_conf.get('text_payment_not_found'), reply_markup=keyboards.get_back_to_main_keyboard())

    if payment_info_yk.status == "succeeded":
        await process_successful_payment(query.from_user.id, payment_id, payment_metadata_from_db)
    elif payment_info_yk.status == "pending":
        await query.answer(app_conf.get('text_payment_pending'), show_alert=True) 
    elif payment_info_yk.status in ["canceled", "failed"]:
        await db_helpers.update_payment_status(payment_id, "canceled")
        await query.message.edit_text(app_conf.get('text_payment_canceled_or_failed'), reply_markup=keyboards.get_back_to_main_keyboard())


@dp.callback_query(F.data.startswith("renew_tariff_yookassa_"))
async def cq_renew_tariff_yookassa(query: CallbackQuery):
    """Обрабатывает нажатие на конкретный тариф для оплаты через YooKassa."""
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    try:
        # Извлекаем ID тарифа из callback_data (например, из "renew_tariff_yookassa_1")
        tariff_id = int(query.data.split("_")[-1])
        tariff = await db_helpers.get_tariff_by_id(tariff_id)

        if not tariff:
            await query.answer("Ошибка: тариф не найден.", show_alert=True)
            logger.warning(f"Не найден тариф с ID {tariff_id} для пользователя {query.from_user.id}")
            return
    except (ValueError, IndexError):
        logger.error(f"Неверный формат callback_data для YooKassa: {query.data}")
        await query.answer("Ошибка в параметрах кнопки.", show_alert=True)
        return

    user_id = query.from_user.id
    idempotence_key = str(py_uuid.uuid4())
    
    days = tariff['days']
    price = float(tariff['price'])
    currency = tariff['currency']

    last_sub = await db_helpers.get_last_subscription(user_id)
    current_uuid = last_sub['xui_client_uuid'] if last_sub else None
    current_server_id = last_sub['current_server_id'] if last_sub else None

    payment_metadata = {
        "telegram_user_id": user_id, "subscription_days": days,
        "price": price, "limit_ip": tariff.get('limit_ip', 0),
        "bot_payment_uuid": idempotence_key, "is_renewal": bool(last_sub),
        "current_uuid": current_uuid, "current_server_id": current_server_id
    }

    email_domain = 'gmail.com'
    email = f"tg{user_id}@{email_domain}"

    # Флаг только СБП
    is_sbp_only = app_conf.get('yookassa_sbp_only', '0') == '1'

    builder = PaymentRequestBuilder()
    builder.set_amount({"value": f"{price:.2f}", "currency": currency}) \
        .set_capture(True) \
        .set_confirmation({"type": "redirect", "return_url": f"https://t.me/{(await bot.get_me()).username}"}) \
        .set_description(f"Оплата подписки: {tariff['name']}") \
        .set_metadata(payment_metadata) \
        .set_receipt({
            "customer": {"email": email},
            "items": [{
                "description": f"Подписка на telegram ({tariff['name']})",
                "quantity": "1.00",
                "amount": {"value": f"{price:.2f}", "currency": currency},
                "vat_code": 1,  # 1 = НДС не облагается
                "payment_mode": "full_payment",
                "payment_subject": "service"
            }]
        })

    # Применяем только СБП, если включено
    if is_sbp_only:
        try:
            builder.set_payment_method_data({"type": "sbp"})
        except Exception:
            pass
    
    try:
        payment_response = YKPayment.create(builder.build(), idempotence_key)
        if payment_response.confirmation and payment_response.confirmation.confirmation_url:
            yk_payment_id = payment_response.id
            await db_helpers.add_payment(
                payment_id=yk_payment_id, telegram_id=user_id, amount=price,
                currency=currency, metadata_json=json.dumps(payment_metadata)
            )
            price_str = int(price) if price == int(price) else f"{price:.2f}"
            limit_ip = int(tariff.get('limit_ip', 0) or 0)
            limit_ip_display = "∞" if limit_ip == 0 else str(limit_ip)
            description_text = ""
            if tariff.get('description') and tariff['description'].strip():
                description_text = f"\n{tariff['description'].strip()}\n"
            
            # Обновляем сообщение, показывая кнопку оплаты
            await query.message.edit_text(
                (
                    "💳 Оформление продления\n\n"
                    f"Срок: {days} дней\n"
                    f"Лимит устройств: {limit_ip_display}\n"
                    f"Стоимость: {price_str} {currency}"
                    f"{description_text}\n"
                    "Нажмите кнопку «Оплатить» ниже, чтобы перейти к оплате.\n\n"
                    "<blockquote>Ваш успешный платеж будет обработан до 5 минут</blockquote>"
                ),
                reply_markup=keyboards.get_payment_keyboard(
                    payment_id=yk_payment_id, 
                    payment_url=payment_response.confirmation.confirmation_url
                ),
                disable_web_page_preview=True,
                parse_mode="HTML"
            )
            
            # YooKassa теперь использует только webhook, polling не нужен
            logger.info(f"YooKassa: создан платеж {yk_payment_id} для пользователя {user_id}. Ожидаем webhook.")
        else:
            raise Exception("В ответе от YooKassa нет ссылки на оплату")
    except Exception as e:
        logger.error(f"Ошибка создания платежа YooKassa для user {user_id}: {e}")
        await query.message.edit_text(
            app_conf.get('text_error_general', "Произошла ошибка, попробуйте позже."), 
            reply_markup=keyboards.get_back_to_main_keyboard()
        )
    finally:
        await query.answer()

# --- Новый блок: выбор способа оплаты ---
@dp.callback_query(F.data == "renew_choose_payment")
async def cq_renew_choose_payment(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    # Формируем список кнопок методов оплаты на основе настроек
    payment_buttons = []

    
    if app_conf.get('show_payment_yookassa', '1') == '1':
        yk_text = app_conf.get('btn_payment_yookassa', '💳 YooKassa')
        payment_buttons.append([InlineKeyboardButton(text=yk_text, callback_data="renew_choose_yookassa")])
    
    if app_conf.get('show_payment_tgstar', '1') == '1':
        tgstar_text = app_conf.get('btn_payment_tgstar', '⭐️ TG Star')
        payment_buttons.append([InlineKeyboardButton(text=tgstar_text, callback_data="renew_choose_tgstar")])
    
    if app_conf.get('show_payment_cryptobot', '1') == '1':
        cb_text = app_conf.get('btn_payment_cryptobot', '💎 CryptoBot')
        payment_buttons.append([InlineKeyboardButton(text=cb_text, callback_data="renew_choose_cryptobot")])
    
    if app_conf.get('show_payment_yoomoney', '1') == '1':
        ym_text = app_conf.get('btn_payment_yoomoney', '💰 YooMoney')
        payment_buttons.append([InlineKeyboardButton(text=ym_text, callback_data="renew_choose_yoomoney")])

    if app_conf.get('show_payment_manual', '0') == '1':
        manual_text = app_conf.get('btn_payment_manual', '💸 CloudTips(СБП-Картой)')
        payment_buttons.append([InlineKeyboardButton(text=manual_text, callback_data="renew_choose_manual")])

    # Platega (СБП)
    if app_conf.get('show_payment_platega', '0') == '1':
        pl_text = app_conf.get('btn_payment_platega', '🏦 Platega (СБП)')
        payment_buttons.insert(0, [InlineKeyboardButton(text=pl_text, callback_data="renew_choose_platega")])
    
    if app_conf.get('show_payment_promo_code', '1') == '1':
        activate_code_text = app_conf.get('btn_activate_code', '🎟️ Оплатить кодом')
        payment_buttons.append([InlineKeyboardButton(text=activate_code_text, callback_data="activate_promo_code_prompt")])

    
    # Добавляем кнопку "Назад"
    payment_buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="back_to_main")])
    
    kbd = InlineKeyboardMarkup(inline_keyboard=payment_buttons)
    await query.message.edit_text("Выберите способ оплаты:", reply_markup=kbd)
    await query.answer()

@dp.callback_query(F.data == "renew_choose_platega")
async def cq_renew_choose_platega(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return

    # Получаем доступные методы оплаты из настроек
    enabled_methods_str = app_conf.get('platega_enabled_methods', '[2]')  # По умолчанию только СБП
    try:
        enabled_methods = json.loads(enabled_methods_str) if isinstance(enabled_methods_str, str) else enabled_methods_str
        if not isinstance(enabled_methods, list):
            enabled_methods = [2]  # Fallback на СБП
    except Exception:
        enabled_methods = [2]  # Fallback на СБП

    # Если доступен только один метод - сразу показываем тарифы
    if len(enabled_methods) == 1:
        method_id = enabled_methods[0]
        await cq_renew_platega_method(query, method_id, from_method_selection=False)
        return

    # Если методов несколько - показываем выбор метода оплаты
    method_names = {
        2: "СБП QR",
        10: "Карты (RUB)",
        11: "Карточный эквайринг",
        12: "Международный эквайринг",
        13: "Криптовалюта"
    }

    rows = []
    for method_id in enabled_methods:
        method_name = method_names.get(method_id, f"Метод {method_id}")
        rows.append([
            InlineKeyboardButton(
                text=f"💳 {method_name}",
                callback_data=f"renew_platega_method_{method_id}"
            )
        ])

    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data='renew_choose_payment')])
    kbd = InlineKeyboardMarkup(inline_keyboard=rows)
    await query.message.edit_text("Выберите метод оплаты Platega:", reply_markup=kbd)
    await query.answer()

@dp.callback_query(F.data.startswith("renew_platega_method_"))
async def cq_renew_platega_method(query: CallbackQuery, method_id: int = None, from_method_selection: bool = True):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return

    # Извлекаем method_id из callback_data, если не передан напрямую
    if method_id is None:
        try:
            method_id = int(query.data.split("_")[-1])
        except Exception:
            await query.answer("Ошибка параметров.", show_alert=True)
            return

    try:
        tariffs = await db_helpers.get_active_tariffs()
    except Exception:
        tariffs = []

    # Фильтруем по методу оплаты: Platega/both/all
    method = 'platega'
    method_ok = (method, 'both', 'all', None)
    filtered = [t for t in tariffs if t.get('payment_method') in method_ok]

    if not filtered:
        await query.message.edit_text("Нет доступных тарифов для Platega.", reply_markup=keyboards.get_back_to_main_keyboard())
        await query.answer()
        return

    # Показываем ТОЛЬКО тарифы с минимальным лимитом устройств, как и в других методах
    try:
        limits_all = [int(t.get('limit_ip', 0) or 0) for t in filtered]
        min_limit = min(limits_all) if limits_all else 0
    except Exception:
        min_limit = 0

    visible = [t for t in filtered if int(t.get('limit_ip', 0) or 0) == min_limit]
    try:
        visible.sort(key=lambda t: (float(t.get('price', 0) or 0), int(t.get('days', 0) or 0)))
    except Exception:
        pass

    rows = []
    for t in visible:
        try:
            price_val = float(t['price'])
            price_str = int(price_val) if price_val.is_integer() else price_val
        except Exception:
            price_str = t.get('price', '-')
        rows.append([
            InlineKeyboardButton(
                text=f"{t['name']} • {price_str} {t['currency']}",
                callback_data=f"renew_tariff_platega_{method_id}_{t['id']}"
            )
        ])

    # Если есть тарифы с большим лимитом устройств — показать кнопку повышения лимита
    try:
        limits = [int(t.get('limit_ip', 0) or 0) for t in filtered]
        higher_limits_exist = any(l > min_limit for l in limits)
    except Exception:
        higher_limits_exist = False
    if higher_limits_exist:
        rows.append([InlineKeyboardButton(text="⬆️ Увеличить лимит устройств", callback_data=f"renew_increase_limit_platega_{method_id}")])

    # Определяем, куда ведет кнопка "Назад"
    # Если пользователь пришел из выбора метода (from_method_selection=True) - возвращаем к выбору метода
    # Если пользователь пришел напрямую (один метод) - возвращаем к выбору способа оплаты
    if from_method_selection:
        back_callback = 'renew_choose_platega'
    else:
        back_callback = 'renew_choose_payment'
    
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=back_callback)])
    kbd = InlineKeyboardMarkup(inline_keyboard=rows)
    
    method_names = {
        2: "СБП QR",
        10: "Карты (RUB)",
        11: "Карточный эквайринг",
        12: "Международный эквайринг",
        13: "Криптовалюта"
    }
    method_name = method_names.get(method_id, f"Метод {method_id}")
    
    await query.message.edit_text(f"Выберите тариф для оплаты через Platega ({method_name}):", reply_markup=kbd)
    await query.answer()

@dp.callback_query(F.data.startswith("renew_tariff_platega_"))
async def cq_renew_tariff_platega(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return

    try:
        # Извлекаем method_id и tariff_id из callback_data
        # Формат: renew_tariff_platega_{method_id}_{tariff_id}
        parts = query.data.split("_")
        if len(parts) == 4:
            # Старый формат: renew_tariff_platega_{tariff_id} (для обратной совместимости)
            tariff_id = int(parts[-1])
            payment_method = 2  # По умолчанию СБП
        else:
            # Новый формат: renew_tariff_platega_{method_id}_{tariff_id}
            payment_method = int(parts[-2])
            tariff_id = int(parts[-1])
        
        tariff = await db_helpers.get_tariff_by_id(tariff_id)
        if not tariff:
            await query.answer("Тариф не найден.", show_alert=True)
            return
    except Exception as e:
        logger.error(f"Ошибка парсинга callback_data для Platega: {e}, data: {query.data}")
        await query.answer("Ошибка параметров.", show_alert=True)
        return

    # Разрешаем только тарифы Platega/both/all
    method_ok = ('platega', 'both', 'all', None)
    if tariff.get('payment_method') not in method_ok:
        await query.answer("Этот тариф недоступен для Platega.", show_alert=True)
        return

    user_id = query.from_user.id
    days = int(tariff['days'])
    try:
        price = float(tariff['price'])
    except Exception:
        price = float(app_conf.get('subscription_price', 0))
    currency = tariff.get('currency') or app_conf.get('subscription_currency', 'RUB')

    merchant_id = app_conf.get('platega_merchant_id')
    api_secret = app_conf.get('platega_api_secret')
    if not merchant_id or not api_secret:
        await query.message.edit_text("Platega: не настроены MerchantId или Secret в настройках.", reply_markup=keyboards.get_back_to_main_keyboard())
        await query.answer()
        return

    limit_ip = int(tariff.get('limit_ip') or app_conf.get('subscription_limit_ip', 0))

    # Локальный payment id и payload
    local_uuid = str(py_uuid.uuid4())
    payment_id = f"PLATEGA_{local_uuid}"
    payment_metadata = {
        "telegram_user_id": user_id,
        "subscription_days": days,
        "price": price,
        "limit_ip": limit_ip,
        "tariff_id": tariff_id,
        "cms_name": "platega_sbp",
        "payment_method": payment_method  # Сохраняем метод оплаты в метаданных
    }

    bot_username = (await bot.get_me()).username
    # Редиректы фиксируем на бота, без настроек в админке
    return_url = f"https://t.me/{bot_username}"
    failed_url = f"https://t.me/{bot_username}"

    payload = {
        "paymentMethod": payment_method,  # Используем выбранный метод оплаты
        "id": local_uuid,
        "paymentDetails": {"amount": price, "currency": currency},
        "description": f"Оплата подписки: {tariff['name']}",
        "return": return_url,
        "failedUrl": failed_url,
        "payload": f"{user_id}|{tariff_id}|{days}|{limit_ip}"
    }
    
    logger.info(f"Platega: создание платежа с методом {payment_method} для пользователя {user_id}, тариф {tariff_id}")

    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                "https://app.platega.io/transaction/process",
                headers={
                    "Content-Type": "application/json",
                    "X-MerchantId": str(merchant_id),
                    "X-Secret": str(api_secret),
                },
                json=payload
            )
            resp.raise_for_status()
            data = resp.json()
    except Exception as e:
        logger.error(f"Platega: ошибка создания транзакции: {e}")
        await query.message.edit_text(app_conf.get('text_error_general', 'Произошла ошибка, попробуйте позже.'), reply_markup=keyboards.get_back_to_main_keyboard())
        await query.answer()
        return

    redirect_url = data.get('redirect') or data.get('paymentLink') or data.get('url')
    if not redirect_url:
        await query.message.edit_text(app_conf.get('text_error_general', 'Не удалось получить ссылку оплаты.'), reply_markup=keyboards.get_back_to_main_keyboard())
        await query.answer()
        return

    # Сохраняем платёж
    try:
        await db_helpers.add_payment(payment_id, user_id, float(price), currency, json.dumps(payment_metadata, ensure_ascii=False))
    except Exception as e:
        logger.error(f"Platega: не удалось сохранить платеж в БД: {e}")

    # Кнопка оплатить
    kbd = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=app_conf.get('btn_pay_now', '💳 Оплатить'), url=redirect_url)],
        [InlineKeyboardButton(text=app_conf.get('btn_back_to_main', '⬅️ Назад'), callback_data='back_to_main')]
    ])
    try:
        price_val = float(price)
        price_str = int(price_val) if price_val.is_integer() else price_val
    except Exception:
        price_str = price
    limit_ip_display = "∞" if limit_ip == 0 else str(limit_ip)
    description_text = ""
    if tariff.get('description') and tariff['description'].strip():
        description_text = f"\n{tariff['description'].strip()}\n"
    
    await query.message.edit_text(
        (
            "💳 Оформление продления\n\n"
            f"Срок: {days} дней\n"
            f"Лимит устройств: {limit_ip_display}\n"
            f"Стоимость: {price_str} {currency}"
            f"{description_text}\n"
            "Нажмите кнопку «Оплатить» ниже, чтобы перейти к оплате.\n\n"
            "<blockquote>Ваш успешный платеж будет обработан до 5 минут</blockquote>"
        ),
        reply_markup=kbd,
        parse_mode="HTML"
    )

    # Platega теперь использует только webhook, polling не нужен
    logger.info(f"Platega: создан платеж {payment_id} для пользователя {user_id}. Ожидаем webhook.")
    await query.answer()

@dp.callback_query(F.data == "renew_choose_manual")
async def cq_renew_choose_manual(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    uid = query.from_user.id
    link30 = app_conf.get('manual_transfer_link_30')
    link60 = app_conf.get('manual_transfer_link_60')
    link90 = app_conf.get('manual_transfer_link_90')
    text = (
        "💸 Оплата CloudTips\n\n"
        "Скопируйте и вставьте <b>ваш ID</b> в комментарий к оплате, чтобы мы могли быстро продлить подписку.\n\n"
        f"<blockquote>Ваш ID: <code>{uid}</code></blockquote>\n\n"
        "Выберите один из вариантов оплаты ниже:"
    )
    kb_rows = []
    if link30:
        btn30_text = app_conf.get('btn_renew_30', 'Продлить на 30 дней')
        kb_rows.append([InlineKeyboardButton(text=btn30_text, url=link30)])
    if link60:
        btn60_text = app_conf.get('btn_renew_60', 'Продлить на 60 дней')
        kb_rows.append([InlineKeyboardButton(text=btn60_text, url=link60)])
    if link90:
        btn90_text = app_conf.get('btn_renew_90', 'Продлить на 90 дней')
        kb_rows.append([InlineKeyboardButton(text=btn90_text, url=link90)])
    # Кнопка подтверждения оплаты переводом
    kb_rows.append([InlineKeyboardButton(text="✅ Я оплатил", callback_data="manual_i_paid")])
    kb_rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="renew_choose_payment")])
    await query.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows))
    await query.answer()

@dp.callback_query(F.data == "manual_i_paid")
async def cq_manual_i_paid(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    user_id = query.from_user.id
    username = query.from_user.username or "без username"
    support_link = app_conf.get('support_link')
    # Сообщение пользователю
    msg = (
        "✅ Заявка принята!\n\n"
        "Ожидайте продления в течение 30 минут.\n"
        + (f"Если продление не произошло — обратитесь в поддержку: {support_link}" if support_link else "Если продление не произошло — обратитесь в поддержку.")
    )
    try:
        await query.message.edit_text(msg, reply_markup=keyboards.get_back_to_main_keyboard())
    except Exception:
        await bot.send_message(user_id, msg, reply_markup=keyboards.get_back_to_main_keyboard())
    await query.answer()

    # Уведомление администраторам
    admin_ids = []
    admins_str = app_conf.get('admin_ids')
    if admins_str:
        try:
            admin_ids = [int(x.strip()) for x in admins_str.split(',') if x.strip().isdigit()]
        except Exception:
            admin_ids = []
    if not admin_ids:
        try:
            fallback_admin = app_conf.get('admin_telegram_id')
            if fallback_admin and str(fallback_admin).isdigit():
                admin_ids = [int(fallback_admin)]
        except Exception:
            pass
    # Доп. фоллбэк: берём admin_telegram_id из backup_settings, если список пуст
    if not admin_ids:
        try:
            async with aiosqlite.connect(DATABASE_NAME, timeout=30) as db:
                try:
                    await db.execute("PRAGMA journal_mode=WAL;")
                    await db.execute("PRAGMA synchronous=NORMAL;")
                    await db.execute("PRAGMA busy_timeout=30000;")
                    await db.execute("PRAGMA foreign_keys=ON;")
                except Exception:
                    pass
                async with db.execute("SELECT admin_telegram_id FROM backup_settings LIMIT 1") as cur:
                    row = await cur.fetchone()
                    if row and row[0]:
                        try:
                            admin_ids = [int(str(row[0]).strip())]
                        except Exception:
                            admin_ids = []
        except Exception as _e:
            logger.warning(f"manual_i_paid: не удалось получить admin из backup_settings: {_e}")

    admin_text = (
        "🔔 Уведомление об оплате переводом\n\n"
        f"Пользователь сообщил, что оплатил переводом.\n"
        f"ID: <code>{user_id}</code>\n"
        f"Username: @{username}\n\n"
        "Пожалуйста, проверьте оплату и при необходимости продлите подписку через веб‑админку по его ID."
    )
    if not admin_ids:
        logger.warning("manual_i_paid: список админов пуст — уведомление никому не отправлено")
    else:
        for aid in admin_ids:
            try:
                await bot.send_message(aid, admin_text, disable_web_page_preview=True)
            except Exception as send_err:
                logger.warning(f"manual_i_paid: не удалось отправить админу {aid}: {send_err}")

# --- Показываем тарифы для выбранного способа ---
@dp.callback_query(F.data.startswith("renew_choose_"))
async def cq_renew_choose_method(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    method = query.data.replace("renew_choose_", "")
    tariffs = await db_helpers.get_active_tariffs()
    method_ok = (method, 'both', 'all', None)
    filtered = [t for t in tariffs if t.get('payment_method') in method_ok]
    if not filtered:
        await query.message.edit_text("Нет доступных тарифов для выбранного способа оплаты.", reply_markup=keyboards.get_back_to_main_keyboard())
        await query.answer()
        return

    # Показываем ТОЛЬКО тарифы с минимальным лимитом устройств; 
    # более высокие лимиты доступны через кнопку "Увеличить лимит устройств" ниже
    try:
        limits_all = [int(t.get('limit_ip', 0) or 0) for t in filtered]
        min_limit = min(limits_all) if limits_all else 0
    except Exception:
        min_limit = 0

    visible = [t for t in filtered if int(t.get('limit_ip', 0) or 0) == min_limit]
    try:
        visible.sort(key=lambda t: (float(t.get('price', 0) or 0), int(t.get('days', 0) or 0)))
    except Exception:
        pass

    rows = []
    for t in visible:
        try:
            price_val = float(t['price'])
            price_str = int(price_val) if price_val.is_integer() else price_val
        except Exception:
            price_str = t.get('price', '-')
        rows.append([
            InlineKeyboardButton(
                text=f"{t['name']} • {price_str} {t['currency']}",
                callback_data=f"renew_tariff_{method}_{t['id']}"
            )
        ])

    # Кнопка для повышения лимита, если есть тарифы с лимитом выше минимального
    try:
        limits = [int(t.get('limit_ip', 0) or 0) for t in filtered]
        higher_limits_exist = any(l > min_limit for l in limits)
    except Exception:
        higher_limits_exist = False
    if higher_limits_exist:
        rows.append([InlineKeyboardButton(text="⬆️ Увеличить лимит устройств", callback_data=f"renew_increase_limit_{method}")])

    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="renew_choose_payment")])

    kbd = InlineKeyboardMarkup(inline_keyboard=rows)
    await query.message.edit_text("Выберите подходящий тариф:", reply_markup=kbd)
    await query.answer()


@dp.callback_query(F.data.startswith("renew_increase_limit_"))
async def cq_renew_increase_limit(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return

    try:
        # Обрабатываем как обычные методы, так и platega с method_id
        parts = query.data.replace("renew_increase_limit_", "").split("_")
        if len(parts) == 2 and parts[0] == "platega":
            # Формат: renew_increase_limit_platega_{method_id}
            method = "platega"
            method_id = int(parts[1])
        else:
            # Обычный формат: renew_increase_limit_{method}
            method = parts[0]
            method_id = None
    except Exception:
        method = "yookassa"
        method_id = None

    tariffs = await db_helpers.get_active_tariffs()
    method_ok = (method, 'both', 'all', None)
    filtered = [t for t in tariffs if t.get('payment_method') in method_ok]
    if not filtered:
        await query.message.edit_text("Нет тарифов для выбранного метода.", reply_markup=keyboards.get_back_to_main_keyboard())
        await query.answer()
        return

    try:
        limits = sorted(set(int(t.get('limit_ip', 0) or 0) for t in filtered))
    except Exception:
        limits = [0]
    if not limits or len(limits) <= 1:
        # Нет смысла в выборе — возвращаемся к списку тарифов
        if method == "platega" and method_id:
            await cq_renew_platega_method(query, method_id)
        else:
            await cq_renew_choose_method.__wrapped__(query)  # type: ignore
        return

    min_limit = limits[0]
    higher_limits = [l for l in limits if l > min_limit]
    if not higher_limits:
        if method == "platega" and method_id:
            await cq_renew_platega_method(query, method_id)
        else:
            await cq_renew_choose_method.__wrapped__(query)  # type: ignore
        return

    rows = []
    for lim in higher_limits:
        if method == "platega" and method_id:
            callback_data = f"renew_limit_platega_{method_id}_{lim}"
        else:
            callback_data = f"renew_limit_{method}_{lim}"
        rows.append([
            InlineKeyboardButton(
                text=f"Лимит устройств {lim} ",
                callback_data=callback_data
            )
        ])

    if method == "platega" and method_id:
        back_callback = f"renew_platega_method_{method_id}"
    else:
        back_callback = f"renew_choose_{method}"
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=back_callback)])
    kbd = InlineKeyboardMarkup(inline_keyboard=rows)
    await query.message.edit_text("Выберите желаемый лимит устройств:", reply_markup=kbd)
    await query.answer()


@dp.callback_query(F.data.startswith("renew_limit_"))
async def cq_renew_choose_by_limit(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return

    try:
        payload = query.data.replace("renew_limit_", "", 1)
        parts = payload.split("_")
        
        # Обрабатываем разные форматы:
        # 1. renew_limit_platega_{method_id}_{limit} - новый формат для Platega
        # 2. renew_limit_{method}_{limit} - старый формат
        if len(parts) == 3 and parts[0] == "platega":
            method = "platega"
            method_id = int(parts[1])
            limit_required = int(parts[2])
        else:
            method, lim_str = payload.rsplit("_", 1)
            limit_required = int(lim_str)
            method_id = None
    except Exception:
        method = "yookassa"
        limit_required = 0
        method_id = None

    tariffs = await db_helpers.get_active_tariffs()
    method_ok = (method, 'both', 'all', None)
    filtered = [t for t in tariffs if t.get('payment_method') in method_ok and int(t.get('limit_ip', 0) or 0) == limit_required]
    if not filtered:
        # Если пусто — показать список доступных лимитов
        await cq_renew_increase_limit.__wrapped__(query)  # type: ignore
        return

    # Сортируем по цене внутри выбранного лимита
    try:
        filtered.sort(key=lambda t: float(t.get('price', 0) or 0))
    except Exception:
        pass

    rows = []
    for t in filtered:
        try:
            price_val = float(t['price'])
            price_str = int(price_val) if price_val.is_integer() else price_val
        except Exception:
            price_str = t.get('price', '-')
        
        if method == "platega" and method_id:
            callback_data = f"renew_tariff_platega_{method_id}_{t['id']}"
        else:
            callback_data = f"renew_tariff_{method}_{t['id']}"
        
        rows.append([
            InlineKeyboardButton(
                text=f"{t['name']} • {price_str} {t['currency']}",
                callback_data=callback_data
            )
        ])
    
    if method == "platega" and method_id:
        back_callback = f"renew_increase_limit_platega_{method_id}"
    else:
        back_callback = f"renew_increase_limit_{method}"
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=back_callback)])
    kbd = InlineKeyboardMarkup(inline_keyboard=rows)
    await query.message.edit_text("Тарифы для выбранного лимита:", reply_markup=kbd)
    await query.answer()

@dp.callback_query(F.data.startswith("rd:"))
async def cq_renew_choose_devices(query: CallbackQuery):
    # Упразднено: больше не группируем по лимиту устройств. Перенаправляем на выбор метода.
    method = 'yookassa'
    try:
        _, method, _ = query.data.split(":", 2)
    except Exception:
        pass
    await cq_renew_choose_method.__wrapped__(query)  # type: ignore

@dp.callback_query(F.data.startswith("renew_tariff_tgstar_"))
async def cq_renew_tariff_tgstar(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    tariff_id = int(query.data.split("_")[-1])
    tariffs = await db_helpers.get_active_tariffs()
    tariff = next((t for t in tariffs if t['id'] == tariff_id), None)

    if not tariff:
        await query.answer("Тариф не найден", show_alert=True)
        return

    provider_token = app_conf.get('tgstar_provider_token')
    prices = [LabeledPrice(label=tariff['name'], amount=int(float(tariff['price'])))]
    description = tariff.get('description') or tariff.get('name') or 'Оплата тарифа'
    
    try:
        await query.message.delete()
    except Exception as e:
        logger.warning(f"Не удалось удалить сообщение перед отправкой инвойса: {e}")


    await bot.send_invoice(
        chat_id=query.from_user.id,
        title=tariff['name'],
        description=description,
        payload=f"tgstar_{tariff_id}_{query.from_user.id}",
        provider_token=provider_token,
        currency='XTR',
        prices=prices,
        start_parameter="tgstar"
    )

    await bot.send_message(
        chat_id=query.from_user.id,
        text="⬆️ Счет для оплаты создан.\n\nЕсли вы передумали, нажмите кнопку ниже, чтобы вернуться к выбору тарифа.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад к выбору тарифа", callback_data="renew_choose_tgstar")]
        ])
    )
    
    await query.answer()
    

@dp.callback_query(F.data.startswith("renew_tariff_yoomoney_"))
async def cq_renew_tariff_yoomoney(query: CallbackQuery):
    """Создает счет в YooMoney и показывает кнопки для оплаты и проверки."""
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    account = app_conf.get('yoomoney_account')
    
    logger.info(f"Используется YooMoney счет: '{account}'" if account else "YooMoney счет НЕ НАЙДЕН")

    if not account:
        logger.error("YooMoney: номер счета не найден в настройках!")
        await query.answer("Оплата через YooMoney временно недоступна.", show_alert=True)
        return

    try:
        tariff_id = int(query.data.split("_")[-1])
        tariff = await db_helpers.get_tariff_by_id(tariff_id)
        if not tariff: raise ValueError("Тариф не найден")
    except (ValueError, IndexError):
        logger.error(f"Неверный формат callback_data для YooMoney: {query.data}")
        await query.answer("Ошибка в параметрах кнопки.", show_alert=True)
        return

    # Создаем уникальный ID для платежа
    payment_id = f"YOOMONEY_{int(time.time())}_{query.from_user.id}_{tariff_id}"
    
    # Формируем данные для платежа
    payment_data = {
        'amount': tariff['price'],
        'currency': tariff['currency'],
        'payment_id': payment_id,
        'description': f"Подписка : {tariff['name']} на {tariff['days']} дней",
        'user_id': query.from_user.id,
        'tariff_id': tariff_id,
        'days': tariff['days'],
        'limit_ip': tariff.get('limit_ip', 0)
    }

    try:
        # Создаем Quickpay используя официальную библиотеку YooMoney
        quickpay = Quickpay(
            receiver=account,
            quickpay_form="shop",
            targets=f"Подписка {tariff['name']}",
            paymentType="SB",
            sum=tariff['price'],
            label=payment_id  # Используем label для идентификации платежа
        )
        
        # Сохраняем информацию о платеже в БД
        await db_helpers.add_payment(
            payment_id=payment_id,
            telegram_id=query.from_user.id,
            amount=tariff['price'],
            currency=tariff['currency'],
            metadata_json=json.dumps(payment_data)
        )
        
        text = (
            f"💰 Счет для оплаты через YooMoney создан.\n\n"
            f"<b>Сумма:</b> {tariff['price']} {tariff['currency']}\n"
            f"<b>Тариф:</b> {tariff['name']}\n"
            f"<b>ID платежа:</b> {payment_id}\n\n"
            f"Для оплаты нажмите кнопку 'Оплатить' ниже.\n"
            f"После оплаты нажмите кнопку 'Проверить платеж'."
        )
        
        kbd = keyboards.get_yoomoney_payment_keyboard(quickpay.redirected_url, payment_id)
        await query.message.edit_text(text, reply_markup=kbd)
        
        # Для YooMoney НЕ запускаем автопроверку - платежи обрабатываются через webhook
        logger.info(f"YooMoney: автопроверка не запускается, платеж будет обработан через webhook")

    except Exception as e:
        logger.error(f"Критическая ошибка создания платежа YooMoney для user {query.from_user.id}: {e}", exc_info=True)
        await query.answer("Не удалось создать счет. Попробуйте позже.", show_alert=True)
    
    await query.answer()

@dp.callback_query(F.data.startswith("check_yoomoney_payment_"))
async def cq_check_yoomoney_payment(query: CallbackQuery):
    """Проверяет статус платежа в YooMoney по запросу пользователя."""
    logger.info(f"YooMoney: Начало проверки платежа для пользователя {query.from_user.id}")
    
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    payment_id = query.data.replace("check_yoomoney_payment_", "")
    logger.info(f"YooMoney: Проверяем платеж {payment_id}")
    await query.answer("🔍 Проверяем статус платежа...", show_alert=False)

    token = app_conf.get('yoomoney_token')
    logger.info(f"YooMoney: Токен получен: {'Да' if token else 'Нет'}")
    if not token:
        logger.error("YooMoney: API-ключ не найден в настройках!")
        await query.answer("Ошибка: сервис оплаты временно недоступен.", show_alert=True)
        return

    try:
        # Получаем информацию о платеже из БД
        logger.info(f"YooMoney: Получаем информацию о платеже {payment_id} из БД")
        db_payment = await db_helpers.get_payment(payment_id)
        if not db_payment:
            logger.error(f"YooMoney: Платеж {payment_id} не найден в БД")
            await query.answer("Платеж не найден.", show_alert=True)
            return

        logger.info(f"YooMoney: Платеж найден в БД, статус: {db_payment[4]}")
        if db_payment[4] == 'succeeded':
            logger.info(f"YooMoney: Платеж {payment_id} уже был зачислен")
            await query.answer("✅ Этот платеж уже был зачислен.", show_alert=True)
            return

        # Поскольку API YooMoney не работает, используем упрощенную проверку
        # Пользователь должен подтвердить, что оплата прошла
        logger.info(f"YooMoney: API недоступен, используем упрощенную проверку для платежа {payment_id}")
        
        # Показываем пользователю инструкции
        text = (
            f"💰 Проверка платежа YooMoney\n\n"
            f"<b>ID платежа:</b> {payment_id}\n"
            f"<b>Сумма:</b> {db_payment[2]} {db_payment[3]}\n\n"
            f"⚠️ <b>Важно:</b> После оплаты подписка активируется автоматически.\n\n"
            f"Если оплата еще не произведена, завершите оплату и нажмите 'Проверить статус'."
        )
        
        # Создаем клавиатуру с кнопкой проверки статуса
        builder = InlineKeyboardBuilder()
        builder.row(InlineKeyboardButton(
            text="🔍 Проверить статус", 
            callback_data=f"confirm_yoomoney_payment_{payment_id}"
        ))
        builder.row(InlineKeyboardButton(text="⬅️ Назад", callback_data="back_to_main"))
        
        await query.message.edit_text(text, reply_markup=builder.as_markup())
        await query.answer()

    except Exception as e:
        logger.error(f"Критическая ошибка проверки платежа YooMoney {payment_id}: {e}")
        await query.answer("Ошибка проверки платежа. Попробуйте позже.", show_alert=True)


@dp.callback_query(F.data.startswith("confirm_yoomoney_payment_"))
async def cq_confirm_yoomoney_payment(query: CallbackQuery):
    """Проверяет статус платежа YooMoney (только для платежей, оплаченных через webhook)"""
    logger.info(f"YooMoney: Проверка статуса платежа для пользователя {query.from_user.id}")
    
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    
    payment_id = query.data.replace("confirm_yoomoney_payment_", "")
    logger.info(f"YooMoney: Проверяем статус платежа {payment_id}")
    
    try:
        # Получаем информацию о платеже из БД
        db_payment = await db_helpers.get_payment(payment_id)
        if not db_payment:
            logger.error(f"YooMoney: Платеж {payment_id} не найден в БД")
            await query.answer("Платеж не найден.", show_alert=True)
            return
        
        if db_payment[4] == 'succeeded':
            logger.info(f"YooMoney: Платеж {payment_id} уже был зачислен")
            await query.answer("✅ Этот платеж уже был зачислен.", show_alert=True)
            return
        
        # Проверяем, был ли платеж действительно оплачен через webhook
        if db_payment[4] == 'pending':
            await query.answer("⚠️ Платеж еще не получен. Пожалуйста, завершите оплату и подождите несколько минут.", show_alert=True)
            return
        
        # Если платеж был обработан через webhook, показываем успех
        await query.message.edit_text(
            f"✅ Оплата через YooMoney прошла успешно! Подписка активирована.",
            reply_markup=keyboards.get_success_with_referral_keyboard()
        )
        logger.info(f"YooMoney: Платеж {payment_id} уже обработан через webhook.")
        
    except Exception as e:
        logger.error(f"Ошибка проверки платежа YooMoney {payment_id}: {e}")
        await query.answer("Ошибка проверки платежа. Попробуйте позже.", show_alert=True)


# Webhook обработчик для YooMoney
async def yoomoney_webhook_handler(request):
    """Обрабатывает webhook уведомления от YooMoney"""
    logger.info(f"=== YOOMONEY WEBHOOK START ===")
    logger.info(f"YooMoney webhook: получен запрос от {request.remote}")
    logger.info(f"YooMoney webhook: метод {request.method}, путь {request.path}")
    logger.info(f"YooMoney webhook: URL {request.url}")
    logger.info(f"YooMoney webhook: заголовки {dict(request.headers)}")
    
    try:
        # Получаем данные из POST запроса
        form_data = await request.post()
        logger.info(f"YooMoney webhook: получены данные: {dict(form_data)}")
        logger.info(f"YooMoney webhook: тип данных form_data: {type(form_data)}")
        
        # Логируем каждое поле отдельно
        for key, value in form_data.items():
            logger.info(f"YooMoney webhook: {key} = {value}")
        
        # Проверяем подпись
        logger.info(f"YooMoney webhook: начинаем проверку подписи")
        signature_valid = verify_yoomoney_signature(form_data)
        logger.info(f"YooMoney webhook: результат проверки подписи: {signature_valid}")
        
        if not signature_valid:
            logger.error("YooMoney webhook: неверная подпись")
            return web.Response(status=403, text="Invalid signature")
        
        # Извлекаем данные платежа
        payment_id = form_data.get('label')
        operation_id = form_data.get('operation_id')
        amount = form_data.get('amount')
        currency = form_data.get('currency')
        notification_type = form_data.get('notification_type')
        
        logger.info(f"YooMoney webhook: извлеченные данные:")
        logger.info(f"  - payment_id: {payment_id}")
        logger.info(f"  - operation_id: {operation_id}")
        logger.info(f"  - amount: {amount}")
        logger.info(f"  - currency: {currency}")
        logger.info(f"  - notification_type: {notification_type}")
        
        logger.info(f"YooMoney webhook: платеж {payment_id}, операция {operation_id}, сумма {amount} {currency}")
        
        # Проверяем на тестовые уведомления
        if operation_id == 'test-notification':
            logger.info(f"YooMoney webhook: получено тестовое уведомление, игнорируем")
            return web.Response(status=200, text="OK")
        
        # Проверяем наличие payment_id
        if not payment_id:
            logger.warning(f"YooMoney webhook: отсутствует payment_id (label), игнорируем")
            return web.Response(status=200, text="OK")
        
        if notification_type in ['p2p-incoming', 'card-incoming']:
            # Платеж получен (через P2P или карту)
            logger.info(f"YooMoney webhook: обрабатываем {notification_type} платеж")
            await process_yoomoney_webhook_payment(payment_id, operation_id, amount, currency)
        else:
            logger.info(f"YooMoney webhook: неизвестный тип уведомления: {notification_type}")
        
        logger.info(f"=== YOOMONEY WEBHOOK END ===")
        return web.Response(status=200, text="OK")
        
    except Exception as e:
        logger.error(f"YooMoney webhook: ошибка обработки: {e}")
        return web.Response(status=500, text="Internal error")


def verify_yoomoney_signature(data):
    """Проверяет подпись от YooMoney"""
    logger.info(f"YooMoney signature: начинаем проверку подписи")
    try:
        # Получаем секретный ключ из настроек
        secret = app_conf.get('yoomoney_notification_secret', '')
        logger.info(f"YooMoney signature: секретный ключ получен: {'Да' if secret else 'Нет'}")
        if not secret:
            logger.warning("YooMoney: секретный ключ не настроен")
            return False
        
        # Формируем строку для проверки подписи
        params = [
            data.get("notification_type", ""),
            data.get("operation_id", ""),
            data.get("amount", ""),
            data.get("currency", ""),
            data.get("datetime", ""),
            data.get("sender", ""),
            data.get("codepro", ""),
            secret,
            data.get("label", ""),
        ]
        
        logger.info(f"YooMoney signature: параметры для подписи:")
        for i, param in enumerate(params):
            logger.info(f"  - param[{i}]: {param}")
        
        sign_str = "&".join(params)
        logger.info(f"YooMoney signature: строка для подписи: {sign_str}")
        
        computed_hash = hashlib.sha1(sign_str.encode("utf-8")).hexdigest()
        received_hash = data.get("sha1_hash", "")
        
        logger.info(f"YooMoney signature: вычисленная подпись: {computed_hash}")
        logger.info(f"YooMoney signature: полученная подпись: {received_hash}")
        
        is_valid = computed_hash == received_hash
        logger.info(f"YooMoney signature: подписи совпадают: {is_valid}")
        
        if not is_valid:
            logger.warning(f"YooMoney: неверная подпись. Ожидалось: {computed_hash}, получено: {received_hash}")
        
        return is_valid
        
    except Exception as e:
        logger.error(f"YooMoney: ошибка проверки подписи: {e}")
        return False


async def process_yoomoney_webhook_payment(payment_id, operation_id, amount, currency):
    """Обрабатывает успешный платеж от YooMoney webhook"""
    logger.info(f"=== YOOMONEY WEBHOOK PAYMENT PROCESSING START ===")
    logger.info(f"YooMoney webhook: обработка платежа {payment_id}")
    logger.info(f"YooMoney webhook: operation_id = {operation_id}")
    logger.info(f"YooMoney webhook: amount = {amount}")
    logger.info(f"YooMoney webhook: currency = {currency}")
    
    try:
        
        # Получаем информацию о платеже из БД
        logger.info(f"YooMoney webhook: ищем платеж {payment_id} в БД")
        db_payment = await db_helpers.get_payment(payment_id)
        logger.info(f"YooMoney webhook: результат поиска в БД: {db_payment is not None}")
        
        if not db_payment:
            logger.error(f"YooMoney webhook: платеж {payment_id} не найден в БД")
            return
        
        logger.info(f"YooMoney webhook: найден платеж в БД:")
        logger.info(f"  - ID: {db_payment[0]}")
        logger.info(f"  - User ID: {db_payment[1]}")
        logger.info(f"  - Amount: {db_payment[2]}")
        logger.info(f"  - Currency: {db_payment[3]}")
        logger.info(f"  - Status: {db_payment[4]}")
        logger.info(f"  - Created: {db_payment[5]}")
        
        if db_payment[4] == 'succeeded':
            logger.info(f"YooMoney webhook: платеж {payment_id} уже обработан")
            return
        
        # Проверяем сумму платежа (учитываем комиссию YooMoney ~3%)
        expected_amount = db_payment[2]
        received_amount = float(amount)
        expected_min = expected_amount * 0.97  # Минимум 97% от ожидаемой суммы (комиссия до 3%)
        
        logger.info(f"YooMoney webhook: проверка суммы:")
        logger.info(f"  - Ожидаемая сумма: {expected_amount} ({type(expected_amount)})")
        logger.info(f"  - Полученная сумма: {amount} ({type(amount)})")
        logger.info(f"  - Минимальная допустимая: {expected_min}")
        
        if received_amount < expected_min:
            logger.error(f"YooMoney webhook: неверная сумма. Ожидалось минимум: {expected_min}, получено: {received_amount}")
            return
        
        logger.info(f"YooMoney webhook: сумма платежа корректна (с учетом комиссии)")
        
        # Обрабатываем платеж
        payment_metadata = json.loads(db_payment[6])
        logger.info(f"YooMoney webhook: метаданные платежа: {payment_metadata}")
        logger.info(f"YooMoney webhook: начинаем обработку платежа через grant_subscription")
        
        await grant_subscription(
            int(payment_metadata['user_id']), 
            int(payment_metadata['days']), 
            is_trial=False, 
            limit_ip=int(payment_metadata['limit_ip'])
        )
        await db_helpers.update_payment_status(payment_id, 'succeeded')
        
        # Партнёрская программа: начисление % пригласившему через par_ код
        try:
            invited_by = await db_helpers.get_invited_by(int(payment_metadata['user_id']))
            if invited_by:
                from config import DATABASE_NAME
                import aiosqlite
                # Читаем процент партнёра из настроек
                settings = await db_helpers.load_all_settings()
                percent = int(settings.get('partner_percent_rub') or '10')
                if (payment_metadata.get('currency') or db_payment[3]) == 'RUB' and percent > 0:
                    amount_rub = float(payment_metadata.get('amount') or db_payment[2] or 0)
                    bonus = round(amount_rub * percent / 100, 2)
                    if bonus > 0:
                        async with aiosqlite.connect(DATABASE_NAME, timeout=30) as db:
                            await db.execute("PRAGMA journal_mode=WAL;")
                            await db.execute("PRAGMA synchronous=NORMAL;")
                            await db.execute("PRAGMA busy_timeout=30000;")
                            await db.execute("PRAGMA foreign_keys=ON;")
                            await db.execute("UPDATE users SET partner_balance_rub = COALESCE(partner_balance_rub,0) + ? WHERE telegram_id = ?", (bonus, invited_by))
                            await db.commit()
                        try:
                            await db_helpers.log_partner_accrual(invited_by, int(payment_metadata.get('user_id') or db_payment[1]), payment_id, amount_rub, 'RUB', percent, bonus)
                        except Exception:
                            pass
                        # Уведомим партнёра
                        try:
                            await bot.send_message(
                                invited_by,
                                f"💰 Партнёрское начисление: +{bonus} ₽ за оплату приглашённого",
                                reply_markup=keyboards.get_back_to_main_keyboard()
                            )
                        except Exception:
                            pass
        except Exception as e:
            logger.error(f"Партнёрское начисление (YooMoney) ошибка: {e}")

        # Реферальная система
        invited_by = await db_helpers.get_invited_by(int(payment_metadata['user_id']))
        invited_by_method = await db_helpers.get_invited_by_method(int(payment_metadata['user_id']))
        if invited_by and invited_by_method != 'partner':
            logger.info(f"[REFERRAL] YooMoney webhook: проверка реферального бонуса для пользователя {payment_metadata['user_id']}, приглашен {invited_by}")
            
            user_payments = await db_helpers.get_user_payments(int(payment_metadata['user_id']))
            if len(user_payments) == 1:  # Это первый платёж
                bonus_days = app_conf.get('ref_bonus_days', 14)
                await grant_subscription(invited_by, bonus_days, is_trial=False)
                logger.info(f"[REFERRAL] YooMoney webhook: начислен бонус {bonus_days} дней пользователю {invited_by} за оплату {payment_metadata['user_id']}")
        
        # Уведомляем пользователя с кнопками «Бесплатные дни» и «Назад»
        try:
            await bot.send_message(
                int(payment_metadata['user_id']),
                f"✅ Оплата через YooMoney прошла успешно! Подписка активирована на {payment_metadata['days']} дней.",
                reply_markup=keyboards.get_success_with_referral_keyboard()
            )
        except Exception as e:
            logger.error(f"YooMoney webhook: не удалось уведомить пользователя {payment_metadata['user_id']}: {e}")
        
        logger.info(f"YooMoney webhook: успешно обработан платеж {payment_id} для пользователя {payment_metadata['user_id']}")
        logger.info(f"=== YOOMONEY WEBHOOK PAYMENT PROCESSING END ===")
        
    except Exception as e:
        logger.error(f"YooMoney webhook: ошибка обработки платежа {payment_id}: {e}")
        logger.error(f"YooMoney webhook: traceback: {e.__traceback__}")
        logger.info(f"=== YOOMONEY WEBHOOK PAYMENT PROCESSING END WITH ERROR ===")


# CORS middleware для API запросов из Mini App
@web.middleware
async def cors_middleware(request: web.Request, handler):
    if request.method == 'OPTIONS':
        response = web.Response()
    else:
        response = await handler(request)
    
    # Добавляем CORS заголовки
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
    response.headers['Access-Control-Max-Age'] = '3600'
    
    return response

# Создаем web приложение для webhook
web_app = web.Application(middlewares=[cors_middleware])
web_app.router.add_post('/yoomoney/', yoomoney_webhook_handler)

# Platega callback
async def platega_callback_handler(request: web.Request):
    try:
        merchant_id = request.headers.get('X-MerchantId')
        api_secret = request.headers.get('X-Secret')
        if not merchant_id or not api_secret:
            return web.Response(status=401, text='Unauthorized')
        if str(merchant_id) != str(app_conf.get('platega_merchant_id')) or str(api_secret) != str(app_conf.get('platega_api_secret')):
            return web.Response(status=401, text='Unauthorized')
        data = await request.json()
        tx_id = data.get('id')
        status = (data.get('status') or '').upper()
        # Наш payment_id имеет вид PLATEGA_<uuid> где uuid == tx_id
        payment_id = f"PLATEGA_{tx_id}" if tx_id else None
        if not payment_id:
            return web.Response(status=400, text='Bad Request')
        db_payment = await db_helpers.get_payment(payment_id)
        if not db_payment:
            return web.Response(status=200, text='OK')
        if db_payment[4] == 'succeeded':
            return web.Response(status=200, text='OK')
        # success
        if status == 'CONFIRMED':
            try:
                meta = json.loads(db_payment[6]) if db_payment[6] else {}
                user_id = int(meta.get('telegram_user_id') or db_payment[1])
                days = int(meta.get('subscription_days') or app_conf.get('subscription_days', 30))
                limit_ip = int(meta.get('limit_ip') or 0)
                subscription_data = await grant_subscription(user_id, days, is_trial=False, limit_ip=limit_ip)
                await db_helpers.update_payment_status(payment_id, 'succeeded')
                # Останавливаем polling, если он запущен
                if payment_id in active_payment_checkers:
                    try:
                        task = active_payment_checkers[payment_id]
                        task.cancel()
                        del active_payment_checkers[payment_id]
                        logger.info(f"Platega webhook: остановлен polling для платежа {payment_id}")
                    except Exception as e:
                        logger.debug(f"Platega webhook: ошибка при остановке polling: {e}")
                # Партнёрская программа: денежное начисление партнёру
                try:
                    invited_by = await db_helpers.get_invited_by(user_id)
                    method = await db_helpers.get_invited_by_method(user_id)
                    if invited_by and method == 'partner':
                        # Читаем сумму/валюту из сохраненного платежа
                        amount_rub = float((db_payment or [None, None, 0])[2] or 0)
                        currency = str((db_payment or [None, None, None, ''])[3] or '').upper()
                        if currency == 'RUB' and amount_rub > 0:
                            settings_all = await db_helpers.load_all_settings()
                            percent = int(settings_all.get('partner_percent_rub') or '10')
                            bonus = round(amount_rub * percent / 100, 2)
                            if bonus > 0:
                                try:
                                    from config import DATABASE_NAME as _DB
                                    import aiosqlite as _aio
                                    async with _aio.connect(_DB, timeout=30) as db:
                                        await db.execute("PRAGMA journal_mode=WAL;")
                                        await db.execute("PRAGMA synchronous=NORMAL;")
                                        await db.execute("PRAGMA busy_timeout=30000;")
                                        await db.execute("PRAGMA foreign_keys=ON;")
                                        await db.execute("UPDATE users SET partner_balance_rub = COALESCE(partner_balance_rub,0) + ? WHERE telegram_id = ?", (bonus, invited_by))
                                        await db.commit()
                                except Exception:
                                    pass
                                try:
                                    await db_helpers.log_partner_accrual(invited_by, user_id, payment_id, amount_rub, 'RUB', percent, bonus)
                                except Exception:
                                    pass
                                try:
                                    await bot.send_message(
                                        invited_by,
                                        f"💰 Партнёрское начисление: +{bonus} ₽ за оплату приглашённого",
                                        reply_markup=keyboards.get_back_to_main_keyboard()
                                    )
                                except Exception:
                                    pass
                except Exception as e:
                    logger.error(f"Партнёрское начисление (Platega, webhook) ошибка: {e}")
                # Реферальный бонус
                try:
                    invited_by = await db_helpers.get_invited_by(user_id)
                    method = await db_helpers.get_invited_by_method(user_id)
                    if invited_by and method != 'partner' and not await db_helpers.is_referral_payment_bonus_given(invited_by, user_id):
                        ref_bonus_days = int(app_conf.get('ref_bonus_on_payment_days', 7))
                        inviter_limit_ip = await _resolve_limit_ip_for_user(invited_by)
                        await grant_subscription(invited_by, ref_bonus_days, is_trial=False, limit_ip=inviter_limit_ip)
                        await db_helpers.mark_referral_payment_bonus_given(invited_by, user_id)
                        try:
                            await bot.send_message(
                                invited_by,
                                app_conf.get('text_ref_bonus_on_payment').format(days=ref_bonus_days),
                                reply_markup=keyboards.get_back_to_main_keyboard()
                            )
                        except Exception:
                            pass
                except Exception as e:
                    logger.error(f"Реферальный бонус (Platega, webhook) ошибка: {e}")
                # Уведомление
                try:
                    if subscription_data and subscription_data.get('expiry_date'):
                        moscow = pytz.timezone('Europe/Moscow')
                        local_expiry_date = subscription_data['expiry_date'].astimezone(moscow)
                        sub_link = subscription_data.get('sub_link', 'N/A')
                        await bot.send_message(
                            user_id,
                            app_conf.get('text_payment_success').format(
                                days=days,
                                expiry_date=local_expiry_date.strftime('%d.%m.%Y %H:%M %Z'),
                                sub_link=hcode(sub_link) if sub_link != 'N/A' else sub_link
                            ),
                            reply_markup=keyboards.get_back_to_main_keyboard()
                        )
                except Exception:
                    pass
            except Exception:
                pass
        elif status in ('CANCELED', 'FAILED', 'EXPIRED'):
            await db_helpers.update_payment_status(payment_id, 'canceled')
            # Останавливаем polling для отменённых платежей
            if payment_id in active_payment_checkers:
                try:
                    task = active_payment_checkers[payment_id]
                    task.cancel()
                    del active_payment_checkers[payment_id]
                    logger.info(f"Platega webhook: остановлен polling для отменённого платежа {payment_id}")
                except Exception as e:
                    logger.debug(f"Platega webhook: ошибка при остановке polling: {e}")
        return web.Response(status=200, text='OK')
    except Exception as e:
        logger.error(f"Platega callback error: {e}")
        return web.Response(status=500, text='Internal error')

async def yookassa_webhook_handler(request: web.Request):
    """
    Обработчик webhook уведомлений от YooKassa.
    YooKassa отправляет уведомления в формате JSON с объектом события.
    """
    try:
        data = await request.json()
        logger.info(f"YooKassa webhook: получено уведомление: {json.dumps(data, ensure_ascii=False)}")
        
        # YooKassa отправляет объект события с типом и объектом платежа
        event_type = data.get('event')
        payment_object = data.get('object', {})
        
        if not event_type or not payment_object:
            logger.warning(f"YooKassa webhook: некорректный формат уведомления")
            return web.Response(status=400, text='Bad Request')
        
        payment_id = payment_object.get('id')
        if not payment_id:
            logger.warning(f"YooKassa webhook: нет payment_id в уведомлении")
            return web.Response(status=400, text='Bad Request')
        
        # Проверяем, существует ли платеж в БД
        db_payment = await db_helpers.get_payment(payment_id)
        if not db_payment:
            logger.warning(f"YooKassa webhook: платеж {payment_id} не найден в БД")
            return web.Response(status=200, text='OK')  # Возвращаем 200, чтобы YooKassa не повторял запрос
        
        # Если платеж уже обработан, просто подтверждаем получение
        if db_payment[4] == 'succeeded':
            logger.info(f"YooKassa webhook: платеж {payment_id} уже обработан")
            return web.Response(status=200, text='OK')
        
        # Обрабатываем события
        if event_type == 'payment.succeeded':
            payment_status = payment_object.get('status', '').lower()
            if payment_status == 'succeeded':
                try:
                    meta = json.loads(db_payment[6]) if db_payment[6] else {}
                    user_id = int(meta.get('telegram_user_id') or db_payment[1])
                    days = int(meta.get('subscription_days') or app_conf.get('subscription_days', 30))
                    limit_ip = int(meta.get('limit_ip') or 0)
                    
                    subscription_data = await grant_subscription(user_id, days, is_trial=False, limit_ip=limit_ip)
                    await db_helpers.update_payment_status(payment_id, 'succeeded')
                    
                    # Останавливаем polling, если он запущен (на случай, если webhook пришел раньше)
                    if payment_id in active_payment_checkers:
                        try:
                            task = active_payment_checkers[payment_id]
                            task.cancel()
                            del active_payment_checkers[payment_id]
                            logger.info(f"YooKassa webhook: остановлен polling для платежа {payment_id}")
                        except Exception as e:
                            logger.debug(f"YooKassa webhook: ошибка при остановке polling: {e}")
                    
                    # Партнёрская программа: денежное начисление партнёру
                    try:
                        invited_by = await db_helpers.get_invited_by(user_id)
                        method = await db_helpers.get_invited_by_method(user_id)
                        if invited_by and method == 'partner':
                            amount_rub = float((db_payment or [None, None, 0])[2] or 0)
                            currency = str((db_payment or [None, None, None, ''])[3] or '').upper()
                            if currency == 'RUB' and amount_rub > 0:
                                settings_all = await db_helpers.load_all_settings()
                                percent = int(settings_all.get('partner_percent_rub') or '10')
                                bonus = round(amount_rub * percent / 100, 2)
                                if bonus > 0:
                                    try:
                                        from config import DATABASE_NAME as _DB
                                        import aiosqlite as _aio
                                        async with _aio.connect(_DB, timeout=30) as db:
                                            await db.execute("PRAGMA journal_mode=WAL;")
                                            await db.execute("PRAGMA synchronous=NORMAL;")
                                            await db.execute("PRAGMA busy_timeout=30000;")
                                            await db.execute("PRAGMA foreign_keys=ON;")
                                            await db.execute("UPDATE users SET partner_balance_rub = COALESCE(partner_balance_rub,0) + ? WHERE telegram_id = ?", (bonus, invited_by))
                                            await db.commit()
                                    except Exception:
                                        pass
                                    try:
                                        await db_helpers.log_partner_accrual(invited_by, user_id, payment_id, amount_rub, 'RUB', percent, bonus)
                                    except Exception:
                                        pass
                                    try:
                                        await bot.send_message(
                                            invited_by,
                                            f"💰 Партнёрское начисление: +{bonus} ₽ за оплату приглашённого",
                                            reply_markup=keyboards.get_back_to_main_keyboard()
                                        )
                                    except Exception:
                                        pass
                    except Exception as e:
                        logger.error(f"Партнёрское начисление (YooKassa, webhook) ошибка: {e}")
                    
                    # Реферальный бонус
                    try:
                        invited_by = await db_helpers.get_invited_by(user_id)
                        method = await db_helpers.get_invited_by_method(user_id)
                        if invited_by and method != 'partner' and not await db_helpers.is_referral_payment_bonus_given(invited_by, user_id):
                            ref_bonus_days = int(app_conf.get('ref_bonus_on_payment_days', 7))
                            inviter_limit_ip = await _resolve_limit_ip_for_user(invited_by)
                            await grant_subscription(invited_by, ref_bonus_days, is_trial=False, limit_ip=inviter_limit_ip)
                            await db_helpers.mark_referral_payment_bonus_given(invited_by, user_id)
                            try:
                                await bot.send_message(
                                    invited_by,
                                    app_conf.get('text_ref_bonus_on_payment').format(days=ref_bonus_days),
                                    reply_markup=keyboards.get_back_to_main_keyboard()
                                )
                            except Exception:
                                pass
                    except Exception as e:
                        logger.error(f"Реферальный бонус (YooKassa, webhook) ошибка: {e}")
                    
                    # Уведомление пользователю
                    try:
                        if subscription_data and subscription_data.get('expiry_date'):
                            moscow = pytz.timezone('Europe/Moscow')
                            local_expiry_date = subscription_data['expiry_date'].astimezone(moscow)
                            sub_link = subscription_data.get('sub_link', 'N/A')
                            await bot.send_message(
                                user_id,
                                app_conf.get('text_payment_success').format(
                                    days=days,
                                    expiry_date=local_expiry_date.strftime('%d.%m.%Y %H:%M %Z'),
                                    sub_link=hcode(sub_link) if sub_link != 'N/A' else sub_link
                                ),
                                reply_markup=keyboards.get_back_to_main_keyboard()
                            )
                    except Exception:
                        pass
                except Exception as e:
                    logger.error(f"YooKassa webhook: ошибка обработки успешного платежа {payment_id}: {e}", exc_info=True)
        
        elif event_type == 'payment.canceled':
            payment_status = payment_object.get('status', '').lower()
            if payment_status in ('canceled', 'failed'):
                await db_helpers.update_payment_status(payment_id, 'canceled')
                # Останавливаем polling для отменённых платежей
                if payment_id in active_payment_checkers:
                    try:
                        task = active_payment_checkers[payment_id]
                        task.cancel()
                        del active_payment_checkers[payment_id]
                        logger.info(f"YooKassa webhook: остановлен polling для отменённого платежа {payment_id}")
                    except Exception as e:
                        logger.debug(f"YooKassa webhook: ошибка при остановке polling: {e}")
        
        return web.Response(status=200, text='OK')
    except Exception as e:
        logger.error(f"YooKassa webhook error: {e}", exc_info=True)
        return web.Response(status=500, text='Internal error')

web_app.router.add_post('/platega/callback', platega_callback_handler)
web_app.router.add_get('/yoomoney/test', lambda r: web.Response(text="YooMoney webhook server is running!"))
web_app.router.add_post('/yookassa/webhook', yookassa_webhook_handler)

# API endpoint для создания платежа Platega из Mini App
async def api_create_platega_payment(request: web.Request):
    """Создание платежа Platega через API для Mini App"""
    try:
        data = await request.json()
        tariff_id = int(data.get('tariff_id'))
        telegram_id = int(data.get('telegram_id'))
        return_url_raw = data.get('return_url')
        
        # Очищаем return_url от параметров Telegram Web App (фрагментов и query параметров)
        # Platega не должен получать tgWebAppData и другие параметры Telegram
        return_url = None
        if return_url_raw:
            try:
                from urllib.parse import urlparse, urlunparse
                parsed = urlparse(return_url_raw)
                # Оставляем только схему, домен и путь, убираем фрагменты и query параметры
                return_url = urlunparse((
                    parsed.scheme,
                    parsed.netloc,
                    parsed.path,
                    '',  # params
                    '',  # query
                    ''   # fragment
                )).rstrip('/')
            except Exception as e:
                logger.warning(f"API Platega: ошибка парсинга return_url: {e}, используем как есть")
                return_url = return_url_raw.split('#')[0].split('?')[0].rstrip('/')
        
        # Логируем входящие данные для диагностики
        logger.info(f"API Platega: получен запрос - tariff_id={tariff_id}, telegram_id={telegram_id}")
        logger.info(f"API Platega: return_url_raw={return_url_raw[:100] if return_url_raw else None}... (обрезан)")
        logger.info(f"API Platega: return_url очищен={return_url}")
        
        # Проверяем блокировку
        if await check_user_blocked(telegram_id):
            logger.warning(f"API Platega: пользователь {telegram_id} заблокирован")
            return web.json_response({'success': False, 'error': 'User is blocked'}, status=403)
        
        # Получаем тариф
        tariff = await db_helpers.get_tariff_by_id(tariff_id)
        if not tariff:
            return web.json_response({'success': False, 'error': 'Tariff not found'}, status=404)
        
        # Проверяем активность тарифа
        if not tariff.get('is_active', 0):
            return web.json_response({'success': False, 'error': 'Tariff is not active'}, status=400)
        
        # Проверяем метод оплаты
        method_ok = ('platega', 'both', 'all', None)
        if tariff.get('payment_method') not in method_ok:
            return web.json_response({'success': False, 'error': 'Tariff is not available for Platega'}, status=400)
        
        # Получаем параметры тарифа
        days = int(tariff['days'])
        try:
            price = float(tariff['price'])
        except Exception:
            price = float(app_conf.get('subscription_price', 0))
        currency = tariff.get('currency') or app_conf.get('subscription_currency', 'RUB')
        limit_ip = int(tariff.get('limit_ip') or app_conf.get('subscription_limit_ip', 0))
        
        # Получаем настройки Platega
        merchant_id = app_conf.get('platega_merchant_id')
        api_secret = app_conf.get('platega_api_secret')
        if not merchant_id or not api_secret:
            return web.json_response({'success': False, 'error': 'Platega credentials not configured'}, status=500)
        
        # Генерируем payment_id
        local_uuid = str(py_uuid.uuid4())
        payment_id = f"PLATEGA_{local_uuid}"
        
        # Формируем return_url - всегда редирект на бота после оплаты
        bot_username = (await bot.get_me()).username if bot else app_conf.get('bot_username', '')
        if bot_username:
            return_url_final = f"https://t.me/{bot_username}"
            failed_url = f"https://t.me/{bot_username}"
        else:
            return_url_final = "https://t.me"
            failed_url = "https://t.me"
        
        logger.info(f"API Platega: return_url_final установлен на бота: {return_url_final}")
        
        # Получаем метод оплаты из запроса или используем по умолчанию СБП (2)
        payment_method = int(data.get('payment_method', 2))
        
        # Формируем payload для Platega
        payload_str = f"{telegram_id}|{tariff_id}|{days}|{limit_ip}"
        payload = {
            "paymentMethod": payment_method,
            "id": local_uuid,
            "paymentDetails": {"amount": price, "currency": currency},
            "description": f"Оплата подписки: {tariff['name']}",
            "return": return_url_final,
            "failedUrl": failed_url,
            "payload": payload_str
        }
        
        logger.info(f"API Platega: используем метод оплаты {payment_method}")
        
        # Логируем payload перед отправкой
        logger.info(f"API Platega: отправляем payload в Platega: {payload_str}")
        logger.info(f"API Platega: payload объект (без секретов): paymentMethod={payload['paymentMethod']}, id={payload['id']}, amount={price}, currency={currency}")
        
        # Создаем платеж в Platega
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                resp = await client.post(
                    "https://app.platega.io/transaction/process",
                    headers={
                        "Content-Type": "application/json",
                        "X-MerchantId": str(merchant_id),
                        "X-Secret": str(api_secret),
                    },
                    json=payload
                )
                resp.raise_for_status()
                data_resp = resp.json()
                logger.info(f"API Platega: ответ от Platega (статус {resp.status_code}): {json.dumps(data_resp, ensure_ascii=False)}")
        except httpx.HTTPStatusError as e:
            error_text = ""
            try:
                error_text = e.response.text
            except:
                pass
            logger.error(f"API Platega: HTTP ошибка создания транзакции: {e.response.status_code}, ответ: {error_text}")
            return web.json_response({'success': False, 'error': f'Failed to create Platega transaction: HTTP {e.response.status_code}'}, status=500)
        except Exception as e:
            logger.error(f"API Platega: ошибка создания транзакции: {e}", exc_info=True)
            return web.json_response({'success': False, 'error': f'Failed to create Platega transaction: {str(e)}'}, status=500)
        
        redirect_url = data_resp.get('redirect') or data_resp.get('paymentLink') or data_resp.get('url')
        if not redirect_url:
            logger.error(f"API Platega: ответ от Platega не содержит redirect URL. Полный ответ: {json.dumps(data_resp, ensure_ascii=False)}")
            return web.json_response({'success': False, 'error': 'Failed to get payment URL from Platega'}, status=500)
        
        # Логируем для диагностики
        logger.info(f"API Platega: получен redirect_url: {redirect_url[:100]}... (обрезан для логов)")
        logger.info(f"API Platega: return_url_final: {return_url_final}")
        logger.info(f"API Platega: payment_id={payment_id}, telegram_id={telegram_id}, tariff_id={tariff_id}")
        
        # Сохраняем платеж в БД
        payment_metadata = {
            "telegram_user_id": telegram_id,
            "subscription_days": days,
            "price": price,
            "limit_ip": limit_ip,
            "tariff_id": tariff_id,
            "cms_name": "platega_sbp"
        }
        
        try:
            await db_helpers.add_payment(
                payment_id, 
                telegram_id, 
                float(price), 
                currency, 
                json.dumps(payment_metadata, ensure_ascii=False)
            )
        except Exception as e:
            logger.error(f"API Platega: не удалось сохранить платеж в БД: {e}")
            # Не прерываем выполнение, платеж уже создан в Platega
        
        logger.info(f"API Platega: создан платеж {payment_id} для пользователя {telegram_id}")
        
        return web.json_response({
            'success': True,
            'redirect_url': redirect_url,
            'payment_id': payment_id
        })
        
    except ValueError as e:
        return web.json_response({'success': False, 'error': f'Invalid request data: {str(e)}'}, status=400)
    except Exception as e:
        logger.error(f"API Platega: ошибка создания платежа: {e}", exc_info=True)
        return web.json_response({'success': False, 'error': str(e)}, status=500)

web_app.router.add_post('/api/create-platega-payment', api_create_platega_payment)

# REST перезагрузки настроек удален по запросу


@dp.callback_query(F.data.startswith("renew_tariff_cryptobot_"))
async def cq_renew_tariff_cryptobot(query: CallbackQuery):
    """Создает счет в CryptoBot и показывает кнопки для оплаты и проверки."""
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    token = app_conf.get('cryptobot_token')
    
    logger.info(f"Используется CryptoBot ключ: '{token[:5]}...{token[-5:]}'" if token else "CryptoBot ключ НЕ НАЙДЕН")

    if not token:
        logger.error("CryptoBot: API-ключ не найден в настройках!")
        await query.answer("Оплата через CryptoBot временно недоступна.", show_alert=True)
        return

    try:
        tariff_id = int(query.data.split("_")[-1])
        tariff = await db_helpers.get_tariff_by_id(tariff_id)
        if not tariff: raise ValueError("Тариф не найден")
    except (ValueError, IndexError):
        logger.error(f"Неверный формат callback_data для CryptoBot: {query.data}")
        await query.answer("Ошибка в параметрах кнопки.", show_alert=True)
        return

    payload = f"{query.from_user.id}|{tariff_id}|{tariff['days']}|{tariff.get('limit_ip', 0)}"
    asset = tariff['currency']

    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                'https://pay.crypt.bot/api/createInvoice',
                headers={'Crypto-Pay-API-Token': token},  
                json={
                    'asset': asset,
                    'amount': str(tariff['price']),
                    'payload': payload,
                    'allow_comments': False
                }
            )
            response.raise_for_status() 
            data = response.json()

        if data.get('ok'):
            invoice = data['result']
            invoice_id = invoice['invoice_id']
            pay_url = invoice['pay_url']
            
            await db_helpers.add_payment(
                payment_id=f"CRYPTO_{invoice_id}",
                telegram_id=query.from_user.id,
                amount=tariff['price'],
                currency=asset,
                metadata_json=json.dumps({'payload': payload})
            )
            
            text = (
                f"💎 Счет для оплаты в криптовалюте создан.\n\n"
                f"<b>Сумма:</b> {tariff['price']} {asset}\n"
                f"<b>Тариф:</b> {tariff['name']}\n\n"
                f"После успешной оплаты нажмите кнопку 'Проверить платеж' ниже."
            )
            
            kbd = keyboards.get_cryptobot_payment_keyboard(pay_url, invoice_id)
            await query.message.edit_text(text, reply_markup=kbd)
            # --- Автопроверка оплаты CryptoBot ---
            crypto_payment_id = f"CRYPTO_{invoice_id}"
            if crypto_payment_id not in active_payment_checkers:
                task = asyncio.create_task(
                    auto_check_payment_status(
                        crypto_payment_id,
                        query.from_user.id,
                        {"payload": payload}
                    )
                )
                active_payment_checkers[crypto_payment_id] = task
        else:
            raise Exception(f"CryptoBot API error: {data.get('error', 'Unknown error')}")

    except Exception as e:
        logger.error(f"Критическая ошибка создания инвойса CryptoBot для user {query.from_user.id}: {e}", exc_info=True)
        await query.answer("Не удалось создать счет. Попробуйте позже.", show_alert=True)
    
    await query.answer()


@dp.callback_query(F.data.startswith("check_crypto_payment_"))
async def cq_check_crypto_payment(query: CallbackQuery):
    """Проверяет статус счета в CryptoBot по запросу пользователя."""
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    invoice_id = int(query.data.split("_")[-1])
    await query.answer("🔍 Проверяем статус платежа...", show_alert=False)

    token = app_conf.get('cryptobot_token')
    if not token:
        logger.error("CryptoBot: API-ключ не найден в настройках!")
        await query.message.edit_text("Ошибка: сервис оплаты временно недоступен.")
        return

    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(
                'https://pay.crypt.bot/api/getInvoices',
                headers={'Crypto-Pay-API-Token': token},  
                params={'invoice_ids': str(invoice_id)}
            )
            response.raise_for_status()
            data = response.json()

        if not data.get('ok'):
            raise Exception(f"CryptoBot API error: {data.get('error')}")

        invoice = data['result']['items'][0]
        
        if invoice['status'] == 'paid':
            payload_str = invoice.get('payload', '')
            user_id, tariff_id, days, limit_ip = payload_str.split('|')
            
            db_payment = await db_helpers.get_payment(f"CRYPTO_{invoice_id}")
            if db_payment and db_payment[4] == 'succeeded':
                 await query.answer("✅ Этот платеж уже был зачислен.", show_alert=True)
                 return

            subscription_data = await grant_subscription(int(user_id), int(days), is_trial=False, limit_ip=int(limit_ip))
            await db_helpers.update_payment_status(f"CRYPTO_{invoice_id}", 'succeeded')
            
            # --- Реферальная система: бонус пригласившему за первый платёж друга ---
            invited_by = await db_helpers.get_invited_by(int(user_id))
            if invited_by:
                logger.info(f"[REFERRAL] CryptoBot: проверка реферального бонуса для пользователя {user_id}, приглашен {invited_by}")
                # Проверяем, что бонус ещё не начислялся за этого пользователя
                already_given = await db_helpers.is_referral_payment_bonus_given(invited_by, int(user_id))
                if not already_given:
                    inviter = await db_helpers.get_user(invited_by)
                    if inviter:
                        ref_bonus_days = int(app_conf.get('ref_bonus_on_payment_days', 7))
                        inviter_active_sub = await db_helpers.get_active_subscription(invited_by)
                        inviter_limit_ip = inviter_active_sub.get('limit_ip', 0) if inviter_active_sub else 0
                        await grant_subscription(invited_by, ref_bonus_days, is_trial=False, limit_ip=inviter_limit_ip)
                        await db_helpers.mark_referral_payment_bonus_given(invited_by, int(user_id))
                        logger.info(f"[REFERRAL] CryptoBot: начислен бонус {ref_bonus_days} дней пользователю {invited_by} за оплату {user_id}")
                        try:
                            await bot.send_message(
                                invited_by,
                                app_conf.get('text_ref_bonus_on_payment').format(days=ref_bonus_days),
                                reply_markup=keyboards.get_back_to_main_keyboard()
                            )
                        except Exception as e:
                            logger.warning(f"Не удалось отправить сообщение пригласившему {invited_by}: {e}")
                else:
                    logger.info(f"[REFERRAL] CryptoBot: бонус уже был начислен пользователю {invited_by} за {user_id}")
            else:
                logger.info(f"[REFERRAL] CryptoBot: пользователь {user_id} не приглашен никем")
            
            try:
                if subscription_data and subscription_data.get('expiry_date'):
                    moscow = pytz.timezone('Europe/Moscow')
                    local_expiry_date = subscription_data['expiry_date'].astimezone(moscow)
                    sub_link = subscription_data.get('sub_link', 'N/A')
                    await query.message.edit_text(
                        app_conf.get('text_payment_success').format(
                            days=days,
                            expiry_date=local_expiry_date.strftime('%d.%m.%Y %H:%M %Z'),
                            sub_link=hcode(sub_link) if sub_link != 'N/A' else sub_link
                        ),
                        reply_markup=keyboards.get_back_to_main_keyboard()
                    )
                else:
                    await query.message.edit_text(
                        f"✅ Оплата через CryptoBot прошла успешно! Подписка активирована на {days} дней.",
                        reply_markup=keyboards.get_back_to_main_keyboard()
                    )
            except Exception as e:
                logger.warning(f"Не удалось отредактировать сообщение об успехе CryptoBot {invoice_id}: {e}")
            logger.info(f"CryptoBot: Успешно обработан платеж {invoice_id} для пользователя {user_id}.")

        elif invoice['status'] == 'active':
            await query.answer("⏳ Платеж еще не получен. Пожалуйста, завершите оплату и попробуйте снова.", show_alert=True)
        else:
            await query.answer(f"Статус счета: '{invoice['status']}'. Если вы считаете, что это ошибка, обратитесь в поддержку.", show_alert=True)

    except Exception as e:
        logger.error(f"Ошибка проверки инвойса CryptoBot {invoice_id} для user {query.from_user.id}: {e}", exc_info=True)
        await query.answer("Не удалось проверить статус счета. Попробуйте позже.", show_alert=True)



# --- Обработка успешной оплаты TG Star ---
@dp.message(F.successful_payment)
async def process_tgstar_payment(message: Message):
    # Проверяем блокировку
    if await check_user_blocked(message.from_user.id):
        await send_blocked_message(message.from_user.id)
        return
        
    payload = message.successful_payment.invoice_payload
    if not payload.startswith("tgstar_"):
        return
        
    _, tariff_id, user_id = payload.split("_")
    tariffs = await db_helpers.get_active_tariffs()
    tariff = next((t for t in tariffs if str(t['id']) == tariff_id), None)
    
    if not tariff:
        await message.answer(
            "Ошибка: тариф не найден",
            reply_markup=keyboards.get_back_to_main_keyboard()
        )
        return
        
    days = int(tariff['days'])
    limit_ip = int(tariff.get('limit_ip', 0))
    
    # Убедимся, что user_id - это целое число для функции grant_subscription
    try:
        telegram_user_id = int(user_id)
    except ValueError:
        logger.error(f"TG Star: Неверный user_id в payload: {user_id}")
        await message.answer(
            "❌ Произошла внутренняя ошибка (неверный ID пользователя). Обратитесь в поддержку.",
            reply_markup=keyboards.get_back_to_main_keyboard()
        )
        return

    # Сохраняем платеж в БД
    payment_id = f"TGSTAR_{message.successful_payment.telegram_payment_charge_id}"
    payment_metadata = {
        "telegram_user_id": telegram_user_id,
        "subscription_days": days,
        "limit_ip": limit_ip,
        "payment_method": "tgstar",
        "tariff_id": tariff_id
    }
    
    try:
        await db_helpers.add_payment(
            payment_id=payment_id,
            telegram_id=telegram_user_id,
            amount=float(tariff['price']),
            currency='XTR',
            metadata_json=json.dumps(payment_metadata)
        )
        # Обновляем статус платежа на успешный
        await db_helpers.update_payment_status(payment_id, "succeeded")
        logger.info(f"TG Star: Платеж {payment_id} сохранен в БД для пользователя {telegram_user_id}")
    except Exception as e:
        logger.error(f"TG Star: Ошибка сохранения платежа в БД: {e}")

    result = await grant_subscription(telegram_user_id, days, is_trial=False, limit_ip=limit_ip)
    
    if result:
        # --- Реферальная система: бонус пригласившему за первый платёж друга ---
        invited_by = await db_helpers.get_invited_by(telegram_user_id)
        if invited_by:
            logger.info(f"[REFERRAL] TG Star: проверка реферального бонуса для пользователя {telegram_user_id}, приглашен {invited_by}")
            # Проверяем, что бонус ещё не начислялся за этого пользователя
            already_given = await db_helpers.is_referral_payment_bonus_given(invited_by, telegram_user_id)
            if not already_given:
                inviter = await db_helpers.get_user(invited_by)
                if inviter:
                    ref_bonus_days = int(app_conf.get('ref_bonus_on_payment_days', 7))
                    inviter_active_sub = await db_helpers.get_active_subscription(invited_by)
                    inviter_limit_ip = inviter_active_sub.get('limit_ip', 0) if inviter_active_sub else 0
                    await grant_subscription(invited_by, ref_bonus_days, is_trial=False, limit_ip=inviter_limit_ip)
                    await db_helpers.mark_referral_payment_bonus_given(invited_by, telegram_user_id)
                    logger.info(f"[REFERRAL] TG Star: начислен бонус {ref_bonus_days} дней пользователю {invited_by} за оплату {telegram_user_id}")
                    try:
                        await bot.send_message(
                            invited_by,
                            app_conf.get('text_ref_bonus_on_payment').format(days=ref_bonus_days),
                            reply_markup=keyboards.get_back_to_main_keyboard()
                        )
                    except Exception as e:
                        logger.warning(f"Не удалось отправить сообщение пригласившему {invited_by}: {e}")
            else:
                logger.info(f"[REFERRAL] TG Star: бонус уже был начислен пользователю {invited_by} за {telegram_user_id}")
        else:
            logger.info(f"[REFERRAL] TG Star: пользователь {telegram_user_id} не приглашен никем")
        
        await message.answer(
            f"✅ Оплата через ⭐️TG Star прошла успешно! Подписка активирована на {days} дней.",
            reply_markup=keyboards.get_success_with_referral_keyboard()
        )
        logger.info(f"TG Star: подписка активирована для user_id={telegram_user_id} на {days} дней.")
    else:
        await message.answer(
            "❌ Ошибка при активации подписки после оплаты через ⭐️TG Star. Обратитесь в поддержку.",
            reply_markup=keyboards.get_back_to_main_keyboard()
        )
        logger.error(f"TG Star: ошибка активации подписки для user_id={telegram_user_id} на {days} дней!")

@dp.pre_checkout_query()
async def process_pre_checkout_query(pre_checkout_query: PreCheckoutQuery):
    await bot.answer_pre_checkout_query(pre_checkout_query.id, ok=True)
    logger.info(f"TG Star: pre_checkout_query подтвержден для user_id={pre_checkout_query.from_user.id}")


# --- Основная фоновая задача: напоминание о скором завершении подписки ---
async def notify_expiring_subscriptions():
    """
    Периодически проверяет пользователей, у которых подписка заканчивается через 1 день,
    и отправляет им напоминание в Telegram с кнопкой продления.
    """
    while True:
        try:
            users = await db_helpers.get_users_with_expiring_subscriptions(days_before=1)
            logger.info(f"Найдено {len(users)} пользователей с подпиской, заканчивающейся завтра")
            
            for user_id in users:
                try:
                    # Создаем простую и универсальную клавиатуру
                    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
                    
                    renew_btn_text = app_conf.get('btn_renew_sub', '🔄 Продлить подписку')
                    
                    reply_markup = InlineKeyboardMarkup(inline_keyboard=[
                        # Кнопка ведет на выбор способа оплаты
                        [InlineKeyboardButton(text=renew_btn_text, callback_data="renew_choose_payment")],
                        [InlineKeyboardButton(text=app_conf.get('btn_referral_free_days', '🎁 Бесплатные дни'), callback_data='referral_program')],
                        [InlineKeyboardButton(text=app_conf.get('btn_back_to_main', '⬅️ Назад'), callback_data='back_to_main')]
                    ])
                    
                    await bot.send_message(
                        user_id,
                        app_conf.get('text_subscription_expiring', "⏰ Ваша подписка заканчивается завтра! Не забудьте продлить, чтобы не потерять доступ."),
                        reply_markup=reply_markup
                    )
                    # Отметить, что напоминание отправлено
                    await db_helpers.mark_notified_expiring(user_id)
                    logger.info(f"Отправлено уведомление о скором окончании подписки пользователю {user_id}")
                except TelegramAPIError as e:
                    error_text = str(e).lower()
                    if 'chat not found' in error_text or 'bot was blocked' in error_text or 'user is deactivated' in error_text:
                        logger.warning(f"Пользователь {user_id} заблокировал бота или удален. Деактивация (в notify_expiring).")
                        await db_helpers.deactivate_user(user_id)
                    else:
                        logger.error(f'Ошибка Telegram API при отправке напоминания {user_id}: {e}')
                except Exception as e:
                    logger.error(f'Неизвестная ошибка при отправке напоминания {user_id}: {e}')
        except Exception as e:
            logger.error(f"Глобальная ошибка в задаче notify_expiring_subscriptions: {e}")
        
        await asyncio.sleep(4 * 60 * 60)  # Проверять каждые 4 часа

# --- Фоновая задача: уведомление об истекшей подписке ---
async def notify_expired_subscriptions():
    """
    Периодически (каждые 5 минут) проверяет пользователей, у которых подписка истекла,
    и отправляет им уведомление, если оно не было отправлено ранее.
    """
    while True:
        try:
            users = await db_helpers.get_users_with_expired_subscriptions()
            for user_id in users:
                try:
                    # Создаем простую и универсальную клавиатуру
                    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
                    
                    renew_btn_text = app_conf.get('btn_renew_sub', '🔄 Продлить подписку')

                    reply_markup = InlineKeyboardMarkup(inline_keyboard=[
                        # Кнопка ведет на выбор способа оплаты
                        [InlineKeyboardButton(text=renew_btn_text, callback_data="renew_choose_payment")],
                        [InlineKeyboardButton(text=app_conf.get('btn_referral_free_days', '🎁 Бесплатные дни'), callback_data='referral_program')],
                        [InlineKeyboardButton(text='⬅️ На главную', callback_data='back_to_main')]
                    ])
                    
                    await bot.send_message(
                        user_id,
                        app_conf.get('text_subscription_expired', "😔 Ваша подписка истекла. Чтобы возобновить доступ, пожалуйста, продлите ее."),
                        reply_markup=reply_markup
                    )
                    # Отметить, что уведомление об истечении отправлено
                    await db_helpers.mark_notified_expired(user_id)
                    logger.info(f"Отправлено уведомление об истечении подписки пользователю {user_id}")
                except TelegramAPIError as e:
                    error_text = str(e).lower()
                    if 'chat not found' in error_text or 'bot was blocked' in error_text or 'user is deactivated' in error_text:
                        logger.warning(f"Пользователь {user_id} заблокировал бота или удален. Деактивация (в notify_expired).")
                        await db_helpers.deactivate_user(user_id)
                    else:
                        logger.error(f'Ошибка Telegram API при отправке уведомления об истечении {user_id}: {e}')
                except Exception as e:
                    logger.error(f'Неизвестная ошибка при отправке уведомления об истечении {user_id}: {e}')
        except Exception as e:
            logger.error(f"Глобальная ошибка в задаче notify_expired_subscriptions: {e}")
        
        await asyncio.sleep(600) # Проверять раз в 10 минут

@dp.callback_query(F.data == "renew_show_tariffs")
async def cq_show_tariffs(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    reply_markup = await keyboards.get_tariffs_keyboard()
    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    # Найти кнопку 'На главную' и временно убрать
    if hasattr(reply_markup, 'inline_keyboard'):
        back_btn = None
        for row in reply_markup.inline_keyboard:
            for btn in row:
                if getattr(btn, 'callback_data', '') == 'back_to_main':
                    back_btn = row
        if back_btn:
            reply_markup.inline_keyboard.remove(back_btn)
        # Добавить 'Оплатить кодом'
        reply_markup.inline_keyboard.append([
            InlineKeyboardButton(
                text=app_conf.get('btn_activate_code', '🎟️ Оплатить кодом'),
                callback_data="activate_promo_code_prompt"
            )
        ])
        # Вернуть 'На главную' в самый низ
        if back_btn:
            reply_markup.inline_keyboard.append(back_btn)
    await query.message.edit_text(
        "Выберите тариф для продления:",
        reply_markup=reply_markup
    )
    await query.answer()

@dp.callback_query(F.data == "referral_program")
async def cq_referral_program(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    user_id = query.from_user.id
    user = await db_helpers.get_user(user_id)
    bot_username = (await bot.get_me()).username
    ref_link = f"https://t.me/{bot_username}?start={user_id}"
    
    # Получаем статистику рефералов
    referrals_today = await db_helpers.get_referrals_count_today(user_id)
    max_per_day = int(app_conf.get('referral_limit_per_day', 3))
    remaining_invites = max(0, max_per_day - referrals_today)
    
    # Получаем текст из настроек
    text_template = app_conf.get('text_referral_program', 
        '<b>🎁 Реферальная программа</b>\n\nПригласите друзей и получайте бонусы!\n\n<b>Ваша реферальная ссылка:</b>\n<code>{ref_link}</code>\n\n<b>Приглашения сегодня:</b> {used_invites}/{max_per_day} (осталось: {remaining_invites})\n\n• +{join_days} дня за регистрацию друга по вашей ссылке\n• +{payment_days} дней за первый платёж друга\n\nБонусы начисляются автоматически. Лимит обновляется каждый день!')
    
    # Заполняем шаблон
    text = text_template.format(
        ref_link=ref_link,
        used_invites=referrals_today,
        remaining_invites=remaining_invites,
        max_per_day=max_per_day,
        join_days=app_conf.get('ref_bonus_on_join_days', 3),
        payment_days=app_conf.get('ref_bonus_on_payment_days', 7)
    )
    # Клавиатура: Поделиться, Мои рефералы, Назад
    from urllib.parse import quote
    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    # Формируем текст приглашения без ссылки, а ссылку передаем отдельно через url — так не будет дубля
    share_text_template = app_conf.get('text_referral_share', 'Присоединяйся!')
    try:
        share_text = share_text_template.format(ref_link=ref_link)
    except Exception:
        share_text = app_conf.get('text_referral_share', 'Присоединяйся!')
    # Убираем ссылку из текста, если она туда попала
    share_text = (share_text or '').replace(ref_link, '').strip()
    if not share_text:
        share_text = 'Присоединяйся!'
    share_url = f"https://t.me/share/url?url={quote(ref_link)}&text={quote(share_text)}"
    # Кнопки: Поделиться, (опционально) Партнёрская MiniApp, Мои рефералы, Назад
    buttons_rows = []
    buttons_rows.append([InlineKeyboardButton(text=app_conf.get('btn_referral_share', '📤 Поделиться'), url=share_url)])
    try:
        # Добавляем кнопку MiniApp партнёрки внутрь реферального раздела
        connect_url = app_conf.get('connect_page_url', '').strip() or ''
        last_sub = await db_helpers.get_last_subscription(user_id)
        sub_uuid = last_sub['xui_client_uuid'] if last_sub and last_sub.get('xui_client_uuid') else None
        if connect_url and sub_uuid and (app_conf.get('show_partner_program_button', '1') in ('1','true','yes', True)):
            partner_url = f"{connect_url.rstrip('/')}/partner/{sub_uuid}"
            partner_btn_text = app_conf.get('btn_partner_program', '🤝 Партнёрская программа')
            buttons_rows.append([InlineKeyboardButton(text=partner_btn_text, web_app=WebAppInfo(url=partner_url))])
    except Exception:
        pass
    buttons_rows.append([InlineKeyboardButton(text='👥 Мои рефералы', callback_data='my_referrals')])
    buttons_rows.append([InlineKeyboardButton(text=app_conf.get('btn_back_to_main', '⬅️ Назад'), callback_data='back_to_main')])
    reply_markup = InlineKeyboardMarkup(inline_keyboard=buttons_rows)
    await query.message.edit_text(text, reply_markup=reply_markup)
    await query.answer()

# --- Событие запуска бота ---
async def on_startup(dispatcher: Dispatcher):
    """
    Выполняется при запуске бота:
    - Инициализация базы данных
    - Загрузка настроек из базы
    - Настройка YooKassa
    - Проверка подключения к X-UI серверам
    - Возобновление проверки ожидающих платежей
    """
    global bot
    await db_helpers.init_db()
    await app_conf.load_settings()
    # Пересоздаём bot, если токен изменился после загрузки настроек
    new_token = os.getenv("BOT_TOKEN", app_conf.get('bot_token', ''))
    if new_token and new_token != bot.token:
        bot_instance = Bot(token=new_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        dispatcher.bot = bot_instance
        bot = bot_instance
    YKConfig.account_id = os.getenv("YOOKASSA_SHOP_ID", app_conf.get('yookassa_shop_id', ''))
    YKConfig.secret_key = os.getenv("YOOKASSA_SECRET_KEY", app_conf.get('yookassa_secret_key', ''))
    bot_info = await bot.get_me()
    logger.success(f"Бот @{bot_info.username} запущен!")

    # Подготовка: прогреть кэш видео-инструкции (получить file_id в settings)
    try:
        video_path = os.path.join(os.path.dirname(__file__), 'ins.mp4')
        file_exists = os.path.isfile(video_path)
        if not file_exists:
            # Файл отсутствует — очищаем сохранённые file_id/hash, чтобы точно не слать видео
            try:
                await set_setting_value('ins_video_file_id', '')
                await set_setting_value('ins_video_hash', '')
            except Exception:
                pass
        else:
            cached_file_id = app_conf.get('ins_video_file_id', '')
            current_hash = _file_sha256(video_path)
            saved_hash = app_conf.get('ins_video_hash', '')
            # Если файл обновился — инвалидируем старый file_id
            if saved_hash and current_hash != saved_hash:
                cached_file_id = ''
            if not cached_file_id:
                admin_id_str = app_conf.get('admin_telegram_id', '')
                if admin_id_str and admin_id_str.isdigit():
                    try:
                        msg = await bot.send_video(int(admin_id_str), video=FSInputFile(video_path), caption='Кешируем инструкцию для ускорения старта новых пользователей. Можно удалить это сообщение.')
                        if msg and getattr(msg, 'video', None) and msg.video.file_id:
                            await set_setting_value('ins_video_file_id', msg.video.file_id)
                            if current_hash:
                                await set_setting_value('ins_video_hash', current_hash)
                    except Exception as e:
                        logger.warning(f"Не удалось прогреть кэш видео через отправку админу: {e}")
    except Exception as e:
        logger.warning(f"Видео-кеш старт: {e}")
    xui_servers = app_conf.get('xui_servers', [])
    # Параллельная авторизация на X-UI с ограничением одновременности
    concurrency = int(os.getenv("XUI_INIT_CONCURRENCY", "3") or 3)
    semaphore = asyncio.Semaphore(max(1, concurrency))

    async def _connect_server(conf: dict):
        async with semaphore:
            try:
                client = await xui_manager_instance.get_client(conf)
                if client:
                    logger.info(f"Успешное подключение к X-UI: {conf.get('name')}")
                else:
                    logger.error(f"Не удалось подключиться к X-UI: {conf.get('name')}")
            except Exception as e:
                logger.error(f"Ошибка подключения к X-UI {conf.get('name')}: {e}")

    if xui_servers:
        await asyncio.gather(*(_connect_server(conf) for conf in xui_servers))
    pending_payments = await db_helpers.get_pending_payments()
    for p in pending_payments:
        pid, uid, _, _, _, created_at_str, meta_str = p
        meta = json.loads(meta_str) if meta_str else {}
        created_at = datetime.fromisoformat(created_at_str).replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - created_at < timedelta(minutes=15):
            logger.info(f"Возобновление автопроверки для платежа {pid}")
            task = asyncio.create_task(auto_check_payment_status(pid, uid, meta))
            active_payment_checkers[pid] = task

# --- Событие остановки бота ---
async def on_shutdown(dispatcher: Dispatcher):
    """
    Выполняется при остановке бота:
    - Отмена всех фоновых задач
    - Завершение работы
    """
    logger.info("Бот останавливается...")
    for task in active_payment_checkers.values():
        task.cancel()
    await asyncio.sleep(1)
    logger.info("Бот остановлен.")

# --- Главная точка входа ---
async def main():
    """
    Главная функция запуска бота:
    - Регистрирует события запуска и остановки
    - Регистрирует админские обработчики
    - Загружает настройки из базы
    - Запускает фоновую задачу напоминаний
    - Запускает webhook сервер для YooMoney
    - Запускает polling aiogram
    """
    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)
    admin.register_admin_handlers(dp)
    try:
        await app_conf.load_settings()  # Загружаем настройки из базы
        asyncio.create_task(notify_expiring_subscriptions())  # Запускаем напоминания о подписке
        asyncio.create_task(notify_expired_subscriptions()) # Запускаем уведомления об истекших подписках
        asyncio.create_task(watchdog())  # Watchdog
        asyncio.create_task(_update_server_loads_periodically())
        
        # Запускаем webhook сервер для YooMoney и Platega
        runner = web.AppRunner(web_app)
        await runner.setup()
        site = web.TCPSite(runner, '127.0.0.1', 8081)  # Слушаем на всех интерфейсах
        await site.start()
        logger.info("Webhook сервер запущен на http://127.0.0.1:8081")
        connect_url = app_conf.get('connect_page_url', '').strip() or ''
        if connect_url:
            connect_url = connect_url.rstrip('/')
            logger.info(f"  - YooMoney: {connect_url}/yoomoney/")
            logger.info(f"  - Platega: {connect_url}/platega/callback")
            logger.info(f"  - YooKassa: {connect_url}/yookassa/webhook")
        else:
            logger.info("  - YooMoney: http://127.0.0.1:8081/yoomoney/")
            logger.info("  - Platega: http://127.0.0.1:8081/platega/callback")
            logger.info("  - YooKassa: http://127.0.0.1:8081/yookassa/webhook")
        
        await dp.start_polling(bot)  # Запускаем polling aiogram
    finally:
        if bot and bot.session:
            await bot.session.close()

# --- Смена сервера пользователем ---
from aiogram import Bot, Dispatcher, F
from aiogram.types import CallbackQuery
from x_ui_manager import xui_manager_instance

async def check_servers_availability(servers: list, progress_callback=None) -> list:
    """
    Проверяет доступность серверов и возвращает только доступные.
    progress_callback: функция для обновления прогресса (опционально)
    """
    available_servers = []
    last_progress_text = ""
    concurrency = int(os.getenv("XUI_TASK_CONCURRENCY", "4") or 4)
    semaphore = asyncio.Semaphore(max(1, concurrency))

    async def _check(server: dict):
        async with semaphore:
            try:
                if progress_callback:
                    progress_text = "🔍 Проверяем доступность серверов..."
                    if progress_text != last_progress_text:
                        try:
                            await progress_callback(progress_text)
                        except Exception:
                            pass
                client = await xui_manager_instance.get_client(server)
                if client:
                    return server
                logger.warning(f"Сервер {server.get('name', 'Unknown')} недоступен")
            except Exception as e:
                logger.warning(f"Ошибка проверки сервера {server.get('name', 'Unknown')}: {e}")
            return None

    results = await asyncio.gather(*(_check(s) for s in servers), return_exceptions=True)
    for res in results:
        if isinstance(res, dict):
            available_servers.append(res)
    return available_servers

@dp.callback_query(F.data == "change_server")
async def cq_change_server(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    user_id = query.from_user.id
    sub = await db_helpers.get_active_subscription(user_id)
    
    # Проверки
    if not sub:
        await query.answer("У вас нет активной подписки.", show_alert=True)
        return
    
    if sub.get('subscription_mode') == 'multi':
        await query.answer("Смена сервера недоступна в Локации, т.к. ваша подписка и так активна везде.", show_alert=True)
        return

    servers = app_conf.get('xui_servers', [])
    if not servers:
        await query.answer("Нет доступных серверов.", show_alert=True)
        return
    
    # Показываем сообщение о поиске серверов
    await query.message.edit_text("🔍 Ищем доступные сервера для вас...", reply_markup=None)
    
    # Функция для обновления прогресса
    async def update_progress(text):
        try:
            await query.message.edit_text(text, reply_markup=None)
        except Exception as e:
            # Игнорируем ошибки обновления сообщения
            pass
    
    # Фильтруем серверы, доступные для смены
    changeable_servers = [s for s in servers if s.get('available_for_change', True)]
    if not changeable_servers:
        await query.message.edit_text(
            "❌ Нет серверов, доступных для смены.", 
            reply_markup=keyboards.get_back_to_main_keyboard()
        )
        return
    
    # Проверяем доступность серверов
    available_servers = await check_servers_availability(changeable_servers, progress_callback=update_progress)
    if not available_servers:
        await query.message.edit_text(
            "❌ Нет доступных серверов для выбора.", 
            reply_markup=keyboards.get_back_to_main_keyboard()
        )
        return
    
    # Показываем список серверов для выбора
    warning_text = """⚠️ **ВАЖНО! После смены сервера обязательно обновите конфигурацию в клиенте!**

🔄 **Как обновить:**
1. Откройте ваш приложения для подключения к VPN
2. Найдите подписку
3. Обновите конфигурацию (Refresh/Update)
4. Переподключитесь к серверу

❌ **Если не обновить** — ваша локация не применится и не будет доступа к VPN

Выберите сервер для переноса подписки:"""
    
    kbd = keyboards.get_servers_keyboard(available_servers, current_server_id=sub['current_server_id'])
    await query.message.edit_text(warning_text, reply_markup=kbd, parse_mode="Markdown")
    await query.answer()


import math 

@dp.callback_query(F.data.startswith("choose_server_"))
async def cq_choose_server(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    user_id = query.from_user.id
    
    # 1. Получаем данные о текущей подписке
    sub = await db_helpers.get_active_subscription(user_id)
    if not sub:
        await query.answer("У вас нет активной подписки.", show_alert=True)
        return

    # Проверяем наличие ключевых данных для переноса
    if not sub.get('xui_client_uuid') or not sub.get('xui_client_email'):
        await query.message.edit_text("❌ Ошибка данных вашей подписки (отсутствует UUID или Email). Перенос невозможен. Обратитесь в поддержку.", reply_markup=keyboards.get_back_to_main_keyboard())
        logger.error(f"Невозможно перенести пользователя {user_id}, отсутствуют xui_client_uuid или xui_client_email.")
        return

    # 2. Получаем ID нового сервера из callback_data
    try:
        new_server_id = int(query.data.split("_")[-1])
    except Exception:
        await query.answer("Ошибка выбора сервера.", show_alert=True)
        return

    old_server_id = sub['current_server_id']
    if old_server_id == new_server_id:
        await query.answer("Вы уже используете этот сервер.", show_alert=True)
        return

    # 3. Получаем конфигурации серверов
    servers = app_conf.get('xui_servers', [])
    new_server = next((s for s in servers if s['id'] == new_server_id), None)
    old_server = next((s for s in servers if s['id'] == old_server_id), None)

    if not new_server:
        await query.answer("Целевой сервер не найден в настройках.", show_alert=True)
        return

    # Уведомляем пользователя о начале процесса
    await query.message.edit_text(f"⏳ Начинаем перенос вашей подписки на сервер «<b>{new_server.get('name')}</b>»...", reply_markup=None)
    
    # Небольшая задержка для лучшего UX
    await asyncio.sleep(1)

    # 4. Готовим данные для переноса
    expiry_dt = sub['subscription_end_date']
    if not expiry_dt:
        await query.message.edit_text("❌ Ошибка: не найдена дата окончания подписки. Обратитесь в поддержку.", reply_markup=keyboards.get_back_to_main_keyboard())
        return

    expiry_timestamp_ms = int(expiry_dt.timestamp() * 1000)
    limit_ip = sub.get('limit_ip', 0)

    # Обновляем сообщение о прогрессе
    await query.message.edit_text(f"⏳ Создаем вашу подписку на сервере «<b>{new_server.get('name')}</b>»...", reply_markup=None)
    
    # 5. Выполняем перенос: сначала создаем на новом, потом удаляем со старого
    recreate_ok = await xui_manager_instance.recreate_xui_user(new_server, {
        'uuid': sub['xui_client_uuid'],
        'email': sub['xui_client_email'],
        'expiry_timestamp_ms': expiry_timestamp_ms,
        'telegram_id': user_id,
        'limit_ip': limit_ip
    })

    # 6. Проверяем результат
    if not recreate_ok:
        await query.message.edit_text("❌ Ошибка переноса: не удалось создать вашу копию на новом сервере. Изменения отменены. Пожалуйста, попробуйте позже или обратитесь в поддержку.", reply_markup=keyboards.get_back_to_main_keyboard())
        await query.answer("Ошибка создания на новом сервере.", show_alert=True)
        return

    # Обновляем сообщение о прогрессе - удаление со старого сервера
    if old_server:
        await query.message.edit_text(f"⏳ Удаляем старую подписку с сервера «<b>{old_server.get('name')}</b>»...", reply_markup=None)
        try:
            await xui_manager_instance.delete_xui_user(old_server, sub['xui_client_uuid'])
            logger.info(f"Пользователь {user_id} перенесен. Старый клиент на сервере '{old_server.get('name')}' удален.")
        except Exception as e:
            # Не страшно, если не удалился, главное - новый создан. Просто логируем.
            logger.warning(f"Не удалось удалить старого клиента {sub['xui_client_uuid']} с сервера {old_server.get('name')} после переноса: {e}")

    # Обновляем сообщение о финальном этапе
    await query.message.edit_text(f"⏳ Обновляем данные в системе...", reply_markup=None)
    
    # 7. Обновляем базу данных, сохраняя UUID и Email
    await db_helpers.update_user_subscription(
        telegram_id=user_id,
        xui_client_uuid=sub['xui_client_uuid'],
        xui_client_email=sub['xui_client_email'], 
        subscription_end_date=expiry_dt,
        server_id=new_server_id, 
        is_trial=sub.get('is_trial_used', False),
        limit_ip=limit_ip
    )
    
    # 8. Сообщаем пользователю об успехе
    await query.message.edit_text(f"✅ Ваш сервер успешно изменён на: <b>{new_server.get('name')}</b>\n\nЧтобы изменения вступили в силу, просто обновите подписку в вашем VPN-клиенте (обычно это делается свайпом вниз или нажатием на кнопку обновления).", reply_markup=keyboards.get_back_to_main_keyboard())
    await query.answer("Сервер успешно изменён!", show_alert=True)

# --- Запуск скрипта ---
if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
    asyncio.run(main())