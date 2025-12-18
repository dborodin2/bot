import asyncio
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.filters import Command, StateFilter
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
 
 

from app_config import app_conf # Главный импорт
import db_helpers
import re
import aiosqlite
from config import DATABASE_NAME as ROOT_DB_PATH
 
from loguru import logger
from subscription_manager import get_subscription_link

class AdminStates(StatesGroup):
    waiting_for_broadcast_message = State()
    waiting_for_renewal_broadcast = State()
    waiting_for_renewal_period = State()
    waiting_for_renewal_price = State()
    waiting_for_web_secret = State()
    waiting_for_web_password = State()

def is_admin(user_id: int) -> bool:
    admin_ids = app_conf.get('admin_ids', [])
    return user_id in admin_ids

def get_admin_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="📊 Статистика", callback_data="admin_stats_overview")
    )
    builder.row(
        InlineKeyboardButton(text="🔁 Перезапуск сервисов", callback_data="admin_services_menu")
    )
    builder.row(
        InlineKeyboardButton(text="⚙️ Настройки Веб‑админки", callback_data="admin_web_settings")
    )
    # Ссылка на веб‑админку (из настроек connect_page_url + admin_secret_path)
    try:
        base = (app_conf.get('connect_page_url', '') or '').strip().rstrip('/')
        secret = (app_conf.get('admin_secret_path', '') or '').strip().strip('/')
        if base and secret:
            admin_url = f"{base}/{secret}"
            builder.row(InlineKeyboardButton(text="🛠 Веб‑админка", url=admin_url))
    except Exception:
        pass
    builder.row(
        InlineKeyboardButton(text="📢 Отправить новость", callback_data="admin_broadcast")
    )
    # Новая кнопка для перезагрузки настроек
    builder.row(
        InlineKeyboardButton(text="🔄 Перезагрузить настройки", callback_data="admin_reload_settings")
    )
    # Кнопка для возврата в пользовательское меню
    builder.row(
        InlineKeyboardButton(text="🏠 На главную", callback_data="back_to_main")
    )
    return builder.as_markup()
    
 

def get_admin_users_menu_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="📋 Список пользователей", callback_data="admin_users_list_page_0"))
    builder.row(InlineKeyboardButton(text="🔙 Назад в админку", callback_data="admin_panel_main"))
    return builder.as_markup()

def get_web_admin_settings_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="🔐 Изменить пароль", callback_data="admin_web_set_password"))
    builder.row(InlineKeyboardButton(text="🛡 Изменить секретный путь", callback_data="admin_web_set_secret"))
    builder.row(InlineKeyboardButton(text="🔙 Назад", callback_data="admin_panel_main"))
    return builder.as_markup()

async def _update_setting(key: str, value: str) -> bool:
    """
    Асинхронное обновление настройки в БД.
    Использует aiosqlite вместо синхронного sqlite3 для предотвращения блокировки event loop.
    """
    try:
        async with aiosqlite.connect(ROOT_DB_PATH, timeout=30) as conn:
            try:
                await conn.execute("PRAGMA journal_mode=WAL;")
                await conn.execute("PRAGMA synchronous=NORMAL;")
                await conn.execute("PRAGMA busy_timeout=30000;")
                await conn.execute("PRAGMA foreign_keys=ON;")
            except Exception:
                pass
            cur = await conn.execute("UPDATE settings SET value = ? WHERE key = ?", (value, key))
            if cur.rowcount == 0:
                await conn.execute("INSERT INTO settings(key, value) VALUES(?, ?)", (key, value))
            await conn.commit()
            return True
    except Exception as e:
        logger.error(f"Ошибка обновления настройки {key}: {e}")
        return False

def get_users_list_keyboard(current_page: int, total_pages: int, per_page: int, users_data: List[tuple]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for user_tuple in users_data:
        telegram_id = user_tuple[0]
        builder.row(InlineKeyboardButton(text=f"👤 Инфо о {telegram_id}", callback_data=f"admin_user_info_{telegram_id}"))
    
    nav_buttons = []
    if current_page > 0:
        nav_buttons.append(InlineKeyboardButton(text="◀️ Пред.", callback_data=f"admin_users_list_page_{current_page-1}"))
    
    page_info_text = "Страница"
    if total_pages > 1:
         page_info_text = f"📄 {current_page+1}/{total_pages}"
    nav_buttons.append(InlineKeyboardButton(text=page_info_text, callback_data="admin_ignore"))

    if current_page < total_pages - 1:
        nav_buttons.append(InlineKeyboardButton(text="След. ▶️", callback_data=f"admin_users_list_page_{current_page+1}"))
    
    if nav_buttons:
        builder.row(*nav_buttons)
    
    builder.row(InlineKeyboardButton(text="🔙 В меню пользователей", callback_data="admin_users_menu"))
    return builder.as_markup()

async def get_users_list_text_and_keyboard(page: int = 0, per_page: int = 5) -> tuple[str, InlineKeyboardMarkup]:
    total_users_count = await db_helpers.get_users_count()
    if total_users_count == 0:
        return "👥 Пользователей пока нет.", get_users_list_keyboard(0, 0, per_page, [])

    total_pages = (total_users_count + per_page - 1) // per_page
    page = min(max(0, page), total_pages - 1)
    
    users_data = await db_helpers.get_users_list(limit=per_page, offset=page * per_page)
    
    text = f"👥 <b>Список пользователей (Страница {page+1}/{total_pages}):</b>\n\n"
    
    if not users_data:
        text += "На этой странице нет пользователей."
    else:
        trial_days = app_conf.get('trial_days', 3)
        for user_tuple in users_data:
            telegram_id, username, sub_end_date_str, is_trial_used, server_id = user_tuple
            status_emoji = "❌"
            sub_info = "Нет подписки"
            if sub_end_date_str:
                try:
                    sub_end_date = datetime.fromisoformat(sub_end_date_str)
                    
                    # --- Устойчивость к старым данным ---
                    # Если дата в БД "наивная" (без таймзоны), делаем ее "aware",
                    # чтобы избежать ошибок сравнения.
                    if sub_end_date.tzinfo is None:
                        sub_end_date = sub_end_date.astimezone()
                    # ------------------------------------

                    now_aware = datetime.now(sub_end_date.tzinfo)
                    if sub_end_date > now_aware:
                        status_emoji = "✅"
                        sub_info = f"до {sub_end_date.strftime('%d.%m.%y %H:%M')}"
                        # Проверяем, является ли подписка недавним триалом
                        # Для этого сравниваем aware-даты
                        if is_trial_used and (sub_end_date - now_aware).days < trial_days + 1:
                            status_emoji = "🎁"
                    else:
                        sub_info = f"истекла {sub_end_date.strftime('%d.%m.%y')}"
                except ValueError:
                    sub_info = "Ошибка даты"
            
            username_display = username or "Без имени"
            server_info = f"Srv: {server_id}" if server_id else "Srv: -"
            
            text += f"👤 <code>{telegram_id}</code> - {username_display}\n"
            text += f"   {status_emoji} {sub_info} ({server_info})\n\n"
    
    text += f"\nВсего пользователей: {total_users_count}"
    keyboard = get_users_list_keyboard(page, total_pages, per_page, users_data)
    
    return text, keyboard

async def cmd_admin_panel(message_or_query: Message | CallbackQuery):
    user_id = message_or_query.from_user.id
    if not is_admin(user_id):
        if isinstance(message_or_query, Message):
            await message_or_query.answer("⛔️ У вас нет доступа к админ-панели.")
        elif isinstance(message_or_query, CallbackQuery):
            await message_or_query.answer("⛔️ Нет доступа", show_alert=True)
        return
    
    text = "👨‍💼 <b>Панель администратора</b>\n\nВыберите действие:"
    kbd = get_admin_keyboard()

    if isinstance(message_or_query, Message):
        await message_or_query.answer(text, reply_markup=kbd)
    elif isinstance(message_or_query, CallbackQuery):
        try:
            await message_or_query.message.edit_text(text, reply_markup=kbd)
            await message_or_query.answer()
        except Exception as e:
            logger.debug(f"Ошибка при редактировании сообщения в cmd_admin_panel: {e}")
            await message_or_query.answer()

async def get_overall_stats_text() -> str:
    total_users = await db_helpers.get_total_users_count()
    active_subs = await db_helpers.get_active_subscriptions_count()
    trial_users = await db_helpers.get_trial_users_count()
    total_payments = await db_helpers.get_total_payments_count()
    successful_payments = await db_helpers.get_successful_payments_count()
    total_amount = await db_helpers.get_total_payments_amount()
    activated_promo_codes = await db_helpers.get_activated_promo_codes_count()


    return (
        "📊 <b>Общая статистика бота:</b>\n\n"
        f"<b>Пользователи:</b>\n"
        f"  👥 Всего: {total_users}\n"
        f"  ✅ Активных подписок (в БД): {active_subs}\n"
        f"  🎁 Использовали триал: {trial_users}\n"
        f"  🎟️ Активировано промокодов: {activated_promo_codes}\n\n"
        f"<b>Платежи:</b>\n"
        f"  💳 Всего записей: {total_payments}\n"
        f"  💸 Успешных: {successful_payments}\n"
        f"  💰 Общая сумма (успешных): {total_amount:.2f} {app_conf.get('subscription_currency', 'RUB')}"
    )



def register_admin_handlers(dp: Dispatcher):
    
    # --- Новая команда для перезагрузки настроек ---
    @dp.message(Command("reload_settings"))
    async def cmd_reload_settings_msg(message: Message):
        if not is_admin(message.from_user.id): return
        await app_conf.load_settings()
        await message.answer("✅ Настройки и тексты успешно перезагружены из базы данных!")

    @dp.callback_query(F.data == "admin_reload_settings")
    async def cq_reload_settings(query: CallbackQuery):
        if not is_admin(query.from_user.id): return await query.answer("⛔️ Нет доступа", show_alert=True)
        await app_conf.load_settings()
        await query.answer("✅ Настройки и тексты успешно перезагружены из базы данных!", show_alert=True)
        # Обновим админ-панель на всякий случай
        await cmd_admin_panel(query)
    
    @dp.message(Command("admin"))
    async def cmd_show_admin_panel_msg(message: Message):
        await cmd_admin_panel(message)

    @dp.callback_query(F.data == "admin_panel_main")
    async def cq_show_admin_panel_cb(query: CallbackQuery):
        await cmd_admin_panel(query)

    # --- Перезапуск системных сервисов ---
    async def _exec_cmd(*args: str) -> tuple[int, str, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out_b, err_b = await proc.communicate()
            return proc.returncode or 0, (out_b or b'').decode(errors='ignore'), (err_b or b'').decode(errors='ignore')
        except Exception as e:
            return 127, "", str(e)

    async def _restart_service(service_name: str) -> str:
        rc, out, err = await _exec_cmd("systemctl", "restart", service_name)
        if rc != 0:
            # Пытаемся через sudo
            rc, out, err = await _exec_cmd("sudo", "systemctl", "restart", service_name)
        # Проверяем статус
        rc2, out2, err2 = await _exec_cmd("systemctl", "is-active", service_name)
        status = (out2 or err2).strip() if rc2 == 0 else (err2 or out2).strip()
        if rc == 0:
            return f"✅ {service_name}: restarted (status: {status or 'unknown'})"
        return f"❌ {service_name}: restart failed. {err.strip() or 'no details'} (status: {status or 'n/a'})"

    def _services_kb() -> InlineKeyboardMarkup:
        kb = InlineKeyboardBuilder()
        kb.row(InlineKeyboardButton(text="vpn-bot.service", callback_data="svc_restart_vpnbot"))
        kb.row(InlineKeyboardButton(text="vpn-webadmin.service", callback_data="svc_restart_webadmin"))
        kb.row(InlineKeyboardButton(text="xuiweb.service", callback_data="svc_restart_xuiweb"))
        kb.row(
            InlineKeyboardButton(text="🔄 Перезапустить все", callback_data="svc_restart_all"),
            InlineKeyboardButton(text="🔙 Назад", callback_data="admin_panel_main")
        )
        return kb.as_markup()

    @dp.callback_query(F.data == "admin_services_menu")
    async def cq_services_menu(query: CallbackQuery):
        if not is_admin(query.from_user.id): return await query.answer("⛔️ Нет доступа", show_alert=True)
        text = (
            "🔁 <b>Перезапуск сервисов</b>\n\n"
            "Выберите сервис для перезапуска. Требуются права systemd на сервере."
        )
        await query.message.edit_text(text, reply_markup=_services_kb())
        await query.answer()

    @dp.callback_query(F.data.in_(
        {"svc_restart_vpnbot", "svc_restart_webadmin", "svc_restart_xuiweb", "svc_restart_all"}
    ))
    async def cq_restart_service(query: CallbackQuery):
        if not is_admin(query.from_user.id): return await query.answer("⛔️ Нет доступа", show_alert=True)
        action = query.data
        msgs: list[str] = []
        try:
            await query.answer("⏳ Выполняю…", show_alert=False)
        except Exception:
            pass
        if action == "svc_restart_all":
            msgs.append(await _restart_service("vpn-bot.service"))
            msgs.append(await _restart_service("vpn-webadmin.service"))
            msgs.append(await _restart_service("xuiweb.service"))
        elif action == "svc_restart_vpnbot":
            msgs.append(await _restart_service("vpn-bot.service"))
        elif action == "svc_restart_webadmin":
            msgs.append(await _restart_service("vpn-webadmin.service"))
        elif action == "svc_restart_xuiweb":
            msgs.append(await _restart_service("xuiweb.service"))
        answer = "\n".join(msgs)
        try:
            await query.message.edit_text(
                f"🔁 <b>Перезапуск сервисов</b>\n\n{answer}",
                reply_markup=_services_kb()
            )
        except Exception:
            await query.message.answer(answer, reply_markup=_services_kb())
        await query.answer()

    # --- Настройки веб‑админки ---
    @dp.callback_query(F.data == "admin_web_settings")
    async def cq_web_settings(query: CallbackQuery):
        if not is_admin(query.from_user.id): return await query.answer("⛔️ Нет доступа", show_alert=True)
        try:
            base = (app_conf.get('connect_page_url', '') or '').strip().rstrip('/')
            secret = (app_conf.get('admin_secret_path', '') or '').strip().strip('/')
            link = f"{base}/{secret}" if base and secret else "—"
            text = (
                "⚙️ <b>Настройки веб‑админки</b>\n\n"
                f"Текущий секретный путь: <code>/{secret or '-'}</code>\n"
                f"Ссылка: {link}"
            )
        except Exception:
            text = "⚙️ <b>Настройки веб‑админки</b>"
        await query.message.edit_text(text, reply_markup=get_web_admin_settings_keyboard())
        await query.answer()

    @dp.callback_query(F.data == "admin_web_set_secret")
    async def cq_web_set_secret(query: CallbackQuery, state: FSMContext):
        if not is_admin(query.from_user.id): return await query.answer("⛔️ Нет доступа", show_alert=True)
        note = (
            "\n\nНа сервере обновите файл: <code>/etc/nginx/conf.d/xuiweb.conf</code>\n"
            "Замените <code>admin123</code> на ваш новый путь в примере ниже:\n\n"
            "<code>location /admin123/\n"
            "    proxy_pass http://127.0.0.1:8181/admin123/;\n"
            "    proxy_set_header Host $host;\n"
            "    proxy_set_header X-Real-IP $remote_addr;\n"
            "    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n"
            "    proxy_set_header X-Forwarded-Proto $scheme;\n"
            "}</code>\n\n"
            "После правки выполните: <code>sudo systemctl reload nginx</code>"
        )
        await query.message.edit_text(
            "🛡 Введите новый секретный путь (3–64 символа, латиница/цифры/._-), без слэшей." + note,
            reply_markup=InlineKeyboardBuilder().button(text="🔙 Отмена", callback_data="admin_web_settings").as_markup()
        )
        await state.set_state(AdminStates.waiting_for_web_secret)
        await query.answer()

    @dp.message(AdminStates.waiting_for_web_secret)
    async def set_web_secret(message: Message, state: FSMContext):
        if not is_admin(message.from_user.id): return
        raw = (message.text or '').strip()
        candidate = re.sub(r"[^A-Za-z0-9._-]", "", raw)
        candidate = candidate.strip("/")
        if len(candidate) < 3 or len(candidate) > 64:
            return await message.answer("❌ Неверный формат. Требуется 3–64 символа: латиница/цифры/._-")
        ok = await _update_setting('admin_secret_path', candidate)
        if ok:
            try:
                await app_conf.load_settings()
            except Exception:
                pass
            base = (app_conf.get('connect_page_url', '') or '').strip().rstrip('/')
            link = f"{base}/{candidate}" if base else f"/{candidate}"
            nginx_note = (
                "\n\nНе забудьте обновить Nginx конфиг: <code>/etc/nginx/conf.d/xuiweb.conf</code>\n"
                "Замените блок на:\n\n"
                f"location /{candidate}/\n"
                f"    proxy_pass http://127.0.0.1:8181/{candidate}/;\n"
                "    proxy_set_header Host $host;\n"
                "    proxy_set_header X-Real-IP $remote_addr;\n"
                "    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n"
                "    proxy_set_header X-Forwarded-Proto $scheme;\n\n"
                "После правки: <code>sudo systemctl reload nginx</code>"
            )
            await message.answer(
                f"✅ Секретный путь обновлён: <code>/{candidate}</code>\nСсылка: {link}" + nginx_note,
                reply_markup=get_admin_keyboard()
            )
        else:
            await message.answer("❌ Не удалось сохранить. Проверьте логи.")
        await state.clear()

    @dp.callback_query(F.data == "admin_web_set_password")
    async def cq_web_set_password(query: CallbackQuery, state: FSMContext):
        if not is_admin(query.from_user.id): return await query.answer("⛔️ Нет доступа", show_alert=True)
        await query.message.edit_text(
            "🔐 Введите новый пароль (минимум 6 символов)",
            reply_markup=InlineKeyboardBuilder().button(text="🔙 Отмена", callback_data="admin_web_settings").as_markup()
        )
        await state.set_state(AdminStates.waiting_for_web_password)
        await query.answer()

    @dp.message(AdminStates.waiting_for_web_password)
    async def set_web_password(message: Message, state: FSMContext):
        if not is_admin(message.from_user.id): return
        pwd = (message.text or '').strip()
        if len(pwd) < 6:
            return await message.answer("❌ Пароль слишком короткий. Минимум 6 символов.")
        ok = await _update_setting('admin_web_password', pwd)
        if ok:
            try:
                await app_conf.load_settings()
            except Exception:
                pass
            await message.answer("✅ Пароль веб‑админки обновлён", reply_markup=get_admin_keyboard())
        else:
            await message.answer("❌ Не удалось сохранить. Проверьте логи.")
        await state.clear()

    @dp.callback_query(F.data == "admin_stats_overview")
    async def cq_admin_stats_overview(query: CallbackQuery):
        if not is_admin(query.from_user.id): return await query.answer("⛔️ Нет доступа", show_alert=True)
        stats_text = await get_overall_stats_text()
        try:
            await query.message.edit_text(stats_text, reply_markup=get_admin_keyboard())
        except TelegramBadRequest as e:
            if "message is not modified" in str(e):
                return await query.answer("Статистика актуальна")
            raise
        await query.answer()
    
    # Удалены пункты "Серверы" и "Диагностика" из админ-меню

    @dp.callback_query(F.data == "admin_users_menu")
    async def cq_admin_users_menu(query: CallbackQuery):
        if not is_admin(query.from_user.id): return await query.answer("⛔️ Нет доступа", show_alert=True)
        await query.message.edit_text("Меню управления пользователями:", reply_markup=get_admin_users_menu_keyboard())
        await query.answer()

    @dp.callback_query(F.data.startswith("admin_users_list_page_"))
    async def cq_admin_users_list_page(query: CallbackQuery):
        if not is_admin(query.from_user.id): return await query.answer("⛔️ Нет доступа", show_alert=True)
        try:
            page = int(query.data.split("_")[-1])
        except: page = 0
        text, keyboard = await get_users_list_text_and_keyboard(page=page)
        await query.message.edit_text(text, reply_markup=keyboard)
        await query.answer()

    @dp.callback_query(F.data.startswith("admin_user_info_"))
    async def cq_admin_user_info_from_list(query: CallbackQuery, state: FSMContext):
        if not is_admin(query.from_user.id): return await query.answer("⛔️ Нет доступа", show_alert=True)
        try: user_id = int(query.data.split("_")[-1])
        except (ValueError, IndexError): return await query.answer("❌ Ошибка: неверный ID пользователя", show_alert=True)
        await state.clear()
        info_text = await get_user_info_text(user_id)
        builder = InlineKeyboardBuilder()
        builder.row(InlineKeyboardButton(text="🔙 К списку пользователей", callback_data="admin_users_list_page_0"))
        await query.message.edit_text(info_text, reply_markup=builder.as_markup())
        await query.answer()

    # Блок промокодов удалён (не используется)

    @dp.message(Command("cancel"), StateFilter(AdminStates))
    async def cancel_admin_action(message: Message, state: FSMContext):
        if not is_admin(message.from_user.id): return
        current_state = await state.get_state()
        if current_state is None: return
        logger.info(f"Админ {message.from_user.id} отменил действие в состоянии {current_state}")
        await state.clear()
        await message.answer("Действие отменено. Возврат в админ-панель.", reply_markup=get_admin_keyboard())

    @dp.callback_query(F.data == "admin_ignore")
    async def cq_admin_ignore(query: CallbackQuery):
        await query.answer()

    @dp.callback_query(F.data.startswith("admin_user_info_"))
    async def cq_admin_user_info_from_list(query: CallbackQuery):
        if not is_admin(query.from_user.id): return await query.answer("⛔️ Нет доступа", show_alert=True)
        try: user_id = int(query.data.split("_")[-1])
        except ValueError: return await query.answer("❌ Ошибка: неверный ID пользователя", show_alert=True)
        info_text = await get_user_info_text(user_id)
        builder = InlineKeyboardBuilder()
        builder.row(
            InlineKeyboardButton(text="🔙 К списку пользователей", callback_data="admin_users_list_page_0"),
            InlineKeyboardButton(text="🏠 В админ-панель", callback_data="admin_panel_main")
        )
        await query.message.edit_text(info_text, reply_markup=builder.as_markup())
        await query.answer()

    @dp.callback_query(F.data == "admin_broadcast")
    async def cq_admin_broadcast(query: CallbackQuery, state: FSMContext):
        if not is_admin(query.from_user.id): return await query.answer("⛔️ Нет доступа", show_alert=True)
        await query.message.edit_text(
            "📢 Отправка новости всем пользователям\n\nПришлите текст или фото/видео/GIF с подписью. Поддерживается встроенное форматирование Telegram (жирный/курсив, спойлеры, ссылки).",
            reply_markup=InlineKeyboardBuilder().button(text="🔙 Отмена", callback_data="admin_cancel_broadcast").as_markup()
        )
        await state.set_state(AdminStates.waiting_for_broadcast_message)
        await query.answer()

    @dp.callback_query(F.data == "admin_cancel_broadcast")
    async def cq_admin_cancel_broadcast(query: CallbackQuery, state: FSMContext):
        if not is_admin(query.from_user.id): return await query.answer("⛔️ Нет доступа", show_alert=True)
        await state.clear()
        await query.message.edit_text("❌ Отправка новости отменена", reply_markup=InlineKeyboardBuilder().button(text="🔙 В админ-панель", callback_data="admin_panel_main").as_markup())
        await query.answer()

    @dp.message(AdminStates.waiting_for_broadcast_message)
    async def process_broadcast_message(message: Message, state: FSMContext):
        if not is_admin(message.from_user.id): return
        if message.text == "/cancel":
            await state.clear()
            await message.answer("❌ Отправка новости отменена", reply_markup=InlineKeyboardBuilder().button(text="🔙 В админ-панель", callback_data="admin_panel_main").as_markup())
            return

        users = await db_helpers.get_all_users()
        total_users = len(users)
        if total_users == 0:
            await message.answer("❌ Нет пользователей для отправки новости")
            await state.clear()
            return

        status_message = await message.answer(f"📢 Начинаю отправку новости {total_users} пользователям...")
        success_count, error_count = 0, 0
        # Подготавливаем клавиатуру с кнопкой назад в боте для каждого получателя
        back_kb = InlineKeyboardBuilder()
        back_kb.row(InlineKeyboardButton(text="⬅️ На главную", callback_data="back_to_main"))

        for user in users:
            user_id = user[0]
            username = user[1]
            try:
                # Копируем сообщение как есть (с форматированием, цитированием и медиа)
                await message.bot.copy_message(
                    chat_id=user_id,
                    from_chat_id=message.chat.id,
                    message_id=message.message_id,
                    reply_markup=back_kb.as_markup()
                )
                success_count += 1
            except Exception as e:
                logger.error(f"Ошибка отправки новости пользователю {user_id}: {e}")
                error_count += 1
            await asyncio.sleep(0.05)
        
        await status_message.edit_text(f"📢 Рассылка завершена!\n\n✅ Успешно: {success_count}\n❌ Ошибок: {error_count}", reply_markup=InlineKeyboardBuilder().button(text="🔙 В админ-панель", callback_data="admin_panel_main").as_markup())
        await state.clear()

    @dp.callback_query(F.data == "admin_renewal_broadcast")
    async def cq_admin_renewal_broadcast(query: CallbackQuery, state: FSMContext):
        if not is_admin(query.from_user.id): return await query.answer("⛔️ Нет доступа", show_alert=True)
        await query.message.edit_text("🎁 <b>Новость о скидке</b>\n\nВведите количество дней (напр., 30):", reply_markup=InlineKeyboardBuilder().button(text="🔙 Отмена", callback_data="admin_cancel_renewal_broadcast").as_markup())
        await state.set_state(AdminStates.waiting_for_renewal_period)
        await query.answer()

    @dp.message(AdminStates.waiting_for_renewal_period)
    async def process_renewal_period(message: Message, state: FSMContext):
        if not is_admin(message.from_user.id): return
        if message.text == "/cancel":
            await state.clear()
            await message.answer("❌ Отправка отменена", reply_markup=InlineKeyboardBuilder().button(text="🔙 В админ-панель", callback_data="admin_panel_main").as_markup())
            return
        try:
            days = int(message.text.strip())
            if days <= 0: raise ValueError("Дни должны быть > 0")
            await state.update_data(renewal_days=days)
            await message.answer(f"Введите стоимость на {days} дней (напр., 299):", reply_markup=InlineKeyboardBuilder().button(text="🔙 Отмена", callback_data="admin_cancel_renewal_broadcast").as_markup())
            await state.set_state(AdminStates.waiting_for_renewal_price)
        except ValueError as e:
            await message.answer(f"❌ Неверное количество дней: {e}", reply_markup=InlineKeyboardBuilder().button(text="🔙 Отмена", callback_data="admin_cancel_renewal_broadcast").as_markup())

    @dp.message(AdminStates.waiting_for_renewal_price)
    async def process_renewal_price(message: Message, state: FSMContext):
        if not is_admin(message.from_user.id): return
        if message.text == "/cancel":
            await state.clear()
            await message.answer("❌ Отправка отменена", reply_markup=InlineKeyboardBuilder().button(text="🔙 В админ-панель", callback_data="admin_panel_main").as_markup())
            return
        try:
            price = float(message.text.strip().replace(',', '.'))
            if price <= 0: raise ValueError("Цена должна быть > 0")
            data = await state.get_data()
            days = data['renewal_days']
            await message.answer(f"🎁 <b>Новость о продлении</b>\n\nПериод: {days} дн.\nСтоимость: {price:.2f} руб.\n\nВведите текст новости...", reply_markup=InlineKeyboardBuilder().button(text="🔙 Отмена", callback_data="admin_cancel_renewal_broadcast").as_markup())
            await state.update_data(renewal_price=price)
            await state.set_state(AdminStates.waiting_for_renewal_broadcast)
        except ValueError as e:
            await message.answer(f"❌ Неверная стоимость: {e}", reply_markup=InlineKeyboardBuilder().button(text="🔙 Отмена", callback_data="admin_cancel_renewal_broadcast").as_markup())

    @dp.message(AdminStates.waiting_for_renewal_broadcast)
    async def process_renewal_broadcast_message(message: Message, state: FSMContext):
        if not is_admin(message.from_user.id): return
        if message.text == "/cancel":
            await state.clear()
            await message.answer("❌ Отправка отменена", reply_markup=InlineKeyboardBuilder().button(text="🔙 В админ-панель", callback_data="admin_panel_main").as_markup())
            return

        data = await state.get_data()
        days, price = data['renewal_days'], data['renewal_price']
        # Поддержка медиа с подписью. Подставляем плейсхолдеры в текст/подпись
        base_text = (message.caption or message.text or "")
        broadcast_text = base_text.replace('{days}', str(days)).replace('{price}', f"{price:.2f}")

        users = await db_helpers.get_all_users()
        total_users = len(users)
        if total_users == 0:
            await message.answer("❌ Нет пользователей для отправки")
            await state.clear()
            return

        status_message = await message.answer(f"🎁 Начинаю отправку новости о продлении {total_users} пользователям...")
        renewal_keyboard = InlineKeyboardBuilder()
        renewal_keyboard.row(InlineKeyboardButton(text=f"🔄 Продлить на {days} дней за {price:.2f} руб.", callback_data=f"renew_sub_{days}_{price}"))
        renewal_keyboard.row(InlineKeyboardButton(text="⬅️ На главную", callback_data="back_to_main"))

        success_count, error_count = 0, 0
        is_photo = bool(message.photo)
        is_video = bool(getattr(message, 'video', None))
        is_anim = bool(getattr(message, 'animation', None))
        for user in users:
            user_id = user[0]
            username = user[1]
            try:
                if is_photo:
                    await message.bot.send_photo(chat_id=user_id, photo=message.photo[-1].file_id, caption=broadcast_text, reply_markup=renewal_keyboard.as_markup())
                elif is_video:
                    await message.bot.send_video(chat_id=user_id, video=message.video.file_id, caption=broadcast_text, reply_markup=renewal_keyboard.as_markup())
                elif is_anim:
                    await message.bot.send_animation(chat_id=user_id, animation=message.animation.file_id, caption=broadcast_text, reply_markup=renewal_keyboard.as_markup())
                else:
                    await message.bot.send_message(chat_id=user_id, text=broadcast_text, reply_markup=renewal_keyboard.as_markup())
                success_count += 1
            except Exception as e:
                logger.error(f"Ошибка отправки новости о продлении пользователю {user_id}: {e}")
                error_count += 1
            await asyncio.sleep(0.05)

        await status_message.edit_text(f"🎁 Рассылка завершена!\n\n✅ Успешно: {success_count}\n❌ Ошибок: {error_count}", reply_markup=InlineKeyboardBuilder().button(text="🔙 В админ-панель", callback_data="admin_panel_main").as_markup())
        await state.clear()

    @dp.callback_query(F.data == "admin_cancel_renewal_broadcast")
    async def cq_admin_cancel_renewal_broadcast(query: CallbackQuery, state: FSMContext):
        if not is_admin(query.from_user.id): return await query.answer("⛔️ Нет доступа", show_alert=True)
        await state.clear()
        await query.message.edit_text("❌ Отправка отменена", reply_markup=InlineKeyboardBuilder().button(text="🔙 В админ-панель", callback_data="admin_panel_main").as_markup())
        await query.answer()

    # Команда diagnose_servers удалена