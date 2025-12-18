from quart import Blueprint, render_template, request, redirect, url_for, flash, jsonify, current_app
import json
import asyncio
from datetime import datetime, timedelta
import pytz

from app_config import app_conf
from x_ui_manager import xui_manager_instance
from tg_sender import clear_bot_token_cache


def attach_settings_routes(admin_bp_instance, query_db_func, execute_db_func):
    @admin_bp_instance.route('/settings/general', methods=['GET', 'POST'])
    async def settings_general():
        # Импортируем асинхронные обертки
        from web_admin.async_db import async_execute_db, async_query_db
        
        if request.method == 'POST':
            form = await request.form
            toggle_button_keys = ['show_payment_yookassa', 'show_payment_tgstar', 'show_payment_cryptobot',
                                 'show_payment_yoomoney', 'show_payment_promo_code', 'show_payment_manual',
                                 'show_payment_platega', 'show_partner_program_button',
                                 'bot_protection_enabled', 'yookassa_sbp_only']

            for key, value in form.items():
                if key not in toggle_button_keys:
                    # Очищаем кеш токена бота при его изменении
                    if key == 'bot_token':
                        clear_bot_token_cache()
                    await async_execute_db("UPDATE settings SET value = ? WHERE key = ?", (value, key))

            for key in toggle_button_keys:
                if key in form:
                    await async_execute_db("UPDATE settings SET value = ? WHERE key = ?", ('1', key))
                else:
                    await async_execute_db("UPDATE settings SET value = ? WHERE key = ?", ('0', key))

            await flash('Основные настройки успешно обновлены!', 'success')
            return redirect(url_for('admin.settings_general'))

        settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")

        try:
            exists = await async_query_db("SELECT 1 FROM settings WHERE key = 'trial_limit_ip'", (), one=True)
            if not exists:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    ('trial_limit_ip', '1', 'Лимит устройств при пробном периоде (0 = без лимита)')
                )
                settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        # Автоинициализация ключа режима подписки по умолчанию
        try:
            exists_mode = await async_query_db("SELECT 1 FROM settings WHERE key = 'default_subscription_mode'", (), one=True)
            if not exists_mode:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    ('default_subscription_mode', 'one', "Режим подписки по умолчанию ('one' или 'multi')")
                )
                settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        # Автоинициализация ссылки на канал бота (для динамической кнопки "Наш канал")
        try:
            exists_channel = await async_query_db("SELECT 1 FROM settings WHERE key = 'bot_channel_link'", (), one=True)
            if not exists_channel:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    ('bot_channel_link', '', 'Ссылка на канал бота (показывает кнопку \"Наш канал\" в главном меню)')
                )
                settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        # Автодобавление недостающих ключей для методов оплаты (включая Platega)
        try:
            ensure = [
                ('show_payment_manual', '0', 'Показывать метод оплаты Переводом (0/1)'),
                ('manual_transfer_link_30', '', 'Ссылка для оплаты перевода на 30 дней'),
                ('manual_transfer_link_60', '', 'Ссылка для оплаты перевода на 60 дней'),
                ('manual_transfer_link_90', '', 'Ссылка для оплаты перевода на 90 дней'),
                ('show_payment_platega', '0', 'Показывать метод оплаты Platega (СБП/QR)'),
                ('platega_merchant_id', '', 'Platega: MerchantId'),
                ('platega_api_secret', '', 'Platega: API Secret'),
                ('platega_enabled_methods', '[2]', 'Platega: Методы оплаты (JSON массив: 2=СБП, 10=Карты RUB, 11=Карточный эквайринг, 12=Международный эквайринг, 13=Криптовалюта) Например: [2, 10]'),
                ('btn_partner_program', '🤝 Партнёрская программа', 'Текст кнопки Партнёрская программа'),
                ('show_partner_program_button', '1', 'Показывать кнопку Партнёрская программа (0/1)'),

                ('web_user_agreement_link', '', 'Ссылка на Пользовательское соглашение (кнопка в О сервисе)'),
                ('web_privacy_policy_link', '', 'Ссылка на Политику конфиденциальности (кнопка в О сервисе)'),
            ]
            existing_keys_all = [r['key'] for r in settings_rows]
            for k, v, d in ensure:
                if k not in existing_keys_all:
                    await async_execute_db("INSERT INTO settings (key, value, description) VALUES (?, ?, ?)", (k, v, d))
            # перечитать после возможных вставок
            settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        # Автоинициализация токена 2ip.ru для обогащения IP-адресов
        try:
            exists_2ip = await async_query_db("SELECT 1 FROM settings WHERE key = 'web_2ip_token'", (), one=True)
            if not exists_2ip:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    ('web_2ip_token', '', 'Токен API 2ip.ru для обогащения сведений об IP (опционально)')
                )
                settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        # Автоинициализация настройки YooKassa: только СБП
        try:
            exists_sbp = await async_query_db("SELECT 1 FROM settings WHERE key = 'yookassa_sbp_only'", (), one=True)
            if not exists_sbp:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    ('yookassa_sbp_only', '0', 'YooKassa: принимать только СБП (выкл/вкл)')
                )
                settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        # Автоинициализация настроек партнёрской программы
        try:
            existing_keys_all = [r['key'] for r in settings_rows]
            partner_defaults = [
                ('partner_percent_rub', '10', 'Процент партнёра в RUB от успешных платежей приглашённых (0-100)'),
                ('bot_username', '', 'Имя Telegram-бота без @ для формирования ссылки партнёра'),
            ]
            for k, v, d in partner_defaults:
                if k not in existing_keys_all:
                    await async_execute_db("INSERT INTO settings (key, value, description) VALUES (?, ?, ?)", (k, v, d))
            # перечитать после возможных вставок
            settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        grouped_settings = {
            "🤖 Настройки бота": [],
            "💳 Методы оплаты": [],
            "👥 Реферальная система": [],
            "💠 Партнёрская программа": [],
            "⚙️ Системные настройки": []
        }

        for setting in settings_rows:
            if (setting['key'].startswith('show_payment_') or
                setting['key'].startswith('yookassa_') or
                (setting['key'].startswith('tgstar_') and setting['key'] != 'tgstar_provider_token') or
                setting['key'].startswith('cryptobot_') or
                setting['key'].startswith('yoomoney_') or
                setting['key'].startswith('platega_') or
                setting['key'].startswith('manual_')):
                grouped_settings["💳 Методы оплаты"].append(setting)
            elif (setting['key'].startswith('ref_') or setting['key'].startswith('referral_')):
                grouped_settings["👥 Реферальная система"].append(setting)
            elif setting['key'] in ('partner_percent_rub', 'bot_username', 'show_partner_program_button', 'btn_partner_program'):
                grouped_settings["💠 Партнёрская программа"].append(setting)
            elif (setting['key'].startswith('bot_') or setting['key'] in (
                    'project_name','support_link','connect_page_url','default_subscription_mode','trial_days','trial_limit_ip',
                    'web_user_agreement_link','web_privacy_policy_link') or
                  (setting['key'].startswith('show_') and not setting['key'].startswith('show_payment_'))):
                if setting['key'] not in ('bot_protection_text', 'bot_protection_success_text', 'bot_protection_wrong_text',
                                         'show_change_server_button', 'show_multi_server_button'):
                    grouped_settings["🤖 Настройки бота"].append(setting)
            elif ((setting['key'].startswith('admin_') and setting['key'] not in ['admin_text_promo_code_created','admin_text_promo_codes_menu']) or
                  (setting['key'].startswith('web_') and setting['key'] not in ('web_page_link','web_admin_port')) or
                  setting['key'] == 'email_domain' or setting['key'] == 'trial_days'):
                grouped_settings["⚙️ Системные настройки"].append(setting)

        def sort_payment_settings(settings_list):
            order = {
                'show_payment_yookassa': 1,
                'show_payment_tgstar': 2,
                'show_payment_cryptobot': 3,
                'show_payment_yoomoney': 4,
                'show_payment_promo_code': 5,
                'show_payment_platega': 6,
                'yookassa_shop_id': 6,
                'yookassa_secret_key': 7,
                'cryptobot_token': 9,
                'yoomoney_token': 10,
                'yoomoney_account': 11,
                'yoomoney_notification_secret': 12,
                'platega_merchant_id': 13,
                'platega_api_secret': 14,
                'platega_enabled_methods': 15,
            }
            return sorted(settings_list, key=lambda s: order.get(s['key'], 999))

        grouped_settings["💳 Методы оплаты"] = sort_payment_settings(grouped_settings["💳 Методы оплаты"])

        return await render_template('settings_general.html', grouped_settings=grouped_settings)

    @admin_bp_instance.route('/settings/texts', methods=['GET', 'POST'])
    async def settings_texts():
        from web_admin.async_db import async_execute_db, async_query_db
        if request.method == 'POST':
            form = await request.form
            for key, value in form.items():
                if key == 'btn_menu_my_subscription':
                    value = (value or '')[:12]
                await async_execute_db("UPDATE settings SET value = ? WHERE key = ?", (value, key))
            await flash('Тексты успешно обновлены!', 'success')
            return redirect(url_for('admin.settings_texts'))
        # Автодобавление ключей названий кнопок оплаты и рефералок
        try:
            existing_rows = await async_query_db("SELECT key FROM settings")
            existing = {r['key'] for r in existing_rows}
            ensure_btns = [
                ('btn_payment_manual', '💸 CloudTips(СБП-Картой)', 'Текст кнопки оплаты: Перевод/CloudTips'),
                ('btn_payment_yookassa', '💳 YooKassa', 'Текст кнопки оплаты: YooKassa'),
                ('btn_payment_tgstar', '⭐️ TG Star', 'Текст кнопки оплаты: Telegram Stars'),
                ('btn_payment_cryptobot', '💎 CryptoBot', 'Текст кнопки оплаты: CryptoBot'),
                ('btn_payment_yoomoney', '💰 YooMoney', 'Текст кнопки оплаты: YooMoney'),
                ('btn_payment_platega', '🏦 Platega (СБП)', 'Текст кнопки оплаты: Platega (СБП)'),
                ('btn_referral_share', '📤 Поделиться', 'Текст кнопки: Поделиться (рефералы)'),
                ('btn_activate_code', '🎟️ Оплатить кодом', 'Текст кнопки: Оплатить кодом'),
                ('btn_renew_30', 'Продлить на 30 дней', 'Текст кнопки продления на 30 дней (CloudTips)'),
                ('btn_renew_60', 'Продлить на 60 дней', 'Текст кнопки продления на 60 дней (CloudTips)'),
                ('btn_renew_90', 'Продлить на 90 дней', 'Текст кнопки продления на 90 дней (CloudTips)'),
                ('btn_bot_channel', '📣 Наш канал', 'Текст кнопки: Наш канал (ссылка задаётся в bot_channel_link)'),
                ('btn_menu_my_subscription', 'Моя подписка', 'Текст кнопки меню Mini App (≤12 символов)'),
                # Новые названия кнопок раздела "О сервисе"
                ('btn_user_agreement', '📄 Пользовательское соглашение', 'Текст кнопки: Пользовательское соглашение (кнопка в О сервисе)'),
                ('btn_privacy_policy', '🔒 Политика конфиденциальности', 'Текст кнопки: Политика конфиденциальности (кнопка в О сервисе)')
            ]
            for k, v, d in ensure_btns:
                if k not in existing:
                    await async_execute_db("INSERT INTO settings (key, value, description) VALUES (?, ?, ?)", (k, v, d))
            # Текст для шаринга реферальной программы
            if 'text_referral_share' not in existing:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    ('text_referral_share', 'Присоединяйся!', 'Текст для кнопки Поделиться в реферальной программе (можно использовать {ref_link})')
                )
        except Exception:
            pass
        settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        grouped_settings = {
            "👋 Тексты: Приветствие и меню": [],
            "💳 Тексты: Оплата": [],
            "🎟️ Тексты: Промокоды": [],
            "📘 Тексты: Инструкции и прочее": [],
            "🔘 Тексты: Кнопки": [],
            "🤖 Защита от ботов": []
        }
        for setting in settings_rows:
            if (setting['key'].startswith('text_welcome') or setting['key'].startswith('text_sub') or setting['key'].startswith('text_no_active') or
                setting['key'] in ('text_subscription_expiring','text_subscription_expired','text_subscription_expired_main','text_referral_program','text_ref_bonus_on_join','text_ref_bonus_on_payment','text_referral_share')):
                grouped_settings["👋 Тексты: Приветствие и меню"].append(setting)
            elif setting['key'].startswith('text_payment') and setting['key'] != 'text_payment_prompt':
                grouped_settings["💳 Тексты: Оплата"].append(setting)
            elif setting['key'].startswith('text_promo'):
                grouped_settings["🎟️ Тексты: Промокоды"].append(setting)
            elif (setting['key'].startswith('text_about') or setting['key'].startswith('text_trial_success')):
                grouped_settings["📘 Тексты: Инструкции и прочее"].append(setting)
            elif (setting['key'].startswith('btn_') and setting['key'] not in ['btn_ios_guide','btn_download_ios','btn_download_android','btn_android_guide','btn_about']):
                grouped_settings["🔘 Тексты: Кнопки"].append(setting)
            elif setting['key'] in ('bot_protection_text','bot_protection_success_text','bot_protection_wrong_text'):
                grouped_settings["🤖 Защита от ботов"].append(setting)
        return await render_template('settings_texts.html', grouped_settings=grouped_settings)

    @admin_bp_instance.route('/settings/texts/update', methods=['POST'])
    async def settings_texts_update():
        from web_admin.async_db import async_execute_db
        try:
            if request.is_json:
                payload = await request.get_json(force=True)
                key = (payload.get('key') or '').strip()
                value = payload.get('value') or ''
            else:
                form = await request.form
                key = (form.get('key') or '').strip()
                value = form.get('value') or ''
            if not key:
                return jsonify({'ok': False, 'error': 'empty_key'}), 400
            if key == 'bot_token':
                clear_bot_token_cache()
            if key == 'btn_menu_my_subscription':
                value = (value or '')[:12]
            await async_execute_db("UPDATE settings SET value = ? WHERE key = ?", (value, key))
            return jsonify({'ok': True})
        except Exception as e:
            current_app.logger.error(f"settings_texts_update error: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    async def check_single_server_with_timeout(server_config, timeout=1):
        try:
            task = asyncio.create_task(check_server_status_and_stats(server_config))
            result = await asyncio.wait_for(task, timeout=timeout)
            return result
        except asyncio.TimeoutError:
            current_app.logger.warning(f"Таймаут при проверке сервера {server_config.get('name')}")
            return {'id': server_config.get('id'), 'status': False, 'stats': None, 'timeout': True}
        except Exception as e:
            current_app.logger.error(f"Ошибка при проверке сервера {server_config.get('name')}: {e}")
            return {'id': server_config.get('id'), 'status': False, 'stats': None, 'error': str(e)}

    async def check_server_status_and_stats(server_config):
        server_id = server_config.get('id')
        server_name = server_config.get('name', 'Unknown')
        try:
            client = await xui_manager_instance.get_client(server_config)
            if not client:
                return {'id': server_id, 'status': False, 'stats': None}
            stats = None
            try:
                stats = await xui_manager_instance.get_basic_server_stats(server_config)
                if stats:
                    if 'cpu' in stats:
                        cpu_value = stats['cpu'] if isinstance(stats['cpu'], (int, float)) else stats.get('cpu_usage', 0)
                        stats['cpu_usage'] = round(cpu_value, 1)
                    if 'mem' in stats and isinstance(stats['mem'], dict) and 'total' in stats['mem'] and stats['mem']['total'] > 0:
                        mem_usage = (stats['mem']['current'] / stats['mem']['total']) * 100
                        stats['memory_usage'] = round(mem_usage, 1)
                    if 'disk' in stats and isinstance(stats['disk'], dict) and 'total' in stats['disk'] and stats['disk']['total'] > 0:
                        disk_usage = (stats['disk']['current'] / stats['disk']['total']) * 100
                        stats['disk_usage'] = round(disk_usage, 1)
                    if 'active_users' not in stats:
                        try:
                            active_users = await xui_manager_instance.get_active_clients_count_for_inbound(server_config)
                            stats['active_users'] = active_users if active_users is not None else 0
                        except Exception:
                            stats['active_users'] = 0
                    if 'online_users' not in stats:
                        try:
                            online_users = await xui_manager_instance.get_online_clients_count(server_config)
                            if online_users is not None:
                                stats['online_users'] = online_users
                        except Exception:
                            pass
            except Exception as e:
                current_app.logger.error(f"Ошибка получения статистики для {server_name}: {e}")
                stats = None
            return {'id': server_id, 'status': True, 'stats': stats or {}}
        except Exception as e:
            current_app.logger.error(f"Ошибка подключения к серверу {server_name}: {e}")
            return {'id': server_id, 'status': False, 'stats': None, 'error': str(e)}

    async def check_all_servers_parallel(servers_list, timeout=10):
        await app_conf.load_settings()
        tasks = [check_single_server_with_timeout(server, timeout) for server in servers_list]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        processed = []
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                current_app.logger.error(f"Исключение при проверке сервера {servers_list[i].get('name','Unknown')}: {result}")
                processed.append({'id': servers_list[i].get('id'), 'status': False, 'stats': None, 'error': str(result)})
            else:
                processed.append(result)
        return processed

    @admin_bp_instance.route('/settings/servers', methods=['GET', 'POST'])
    async def settings_servers():
        from web_admin.async_db import async_query_db
        servers_row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
        servers_list = json.loads(dict(servers_row)['value']) if servers_row else []
        # Группируем для отображения: автораспределение, локации, смешанное
        # Автораспределение: участвуют только не-локации (is_location = False), Авто = ✅, Смена = ✅
        auto_servers = [s for s in servers_list
                        if not s.get('exclude_from_auto', False)
                        and s.get('available_for_change', True)
                        and not s.get('is_location', False)]
        # Локации: только чистые локации (Локация = ✅, Авто = ❌, Смена = ❌)
        location_servers = [s for s in servers_list
                            if s.get('is_location', False)
                            and s.get('exclude_from_auto', False)
                            and not s.get('available_for_change', True)]
        # Смешанное: все остальные
        mixed_servers = [s for s in servers_list if s not in auto_servers and s not in location_servers]
        # Флаг: если режим по умолчанию multi, но нет сервера-локации в автораздаче
        try:
            mode_row = await async_query_db("SELECT value FROM settings WHERE key = 'default_subscription_mode'", (), one=True)
            default_mode = (mode_row['value'] if mode_row and 'value' in mode_row.keys() else None) or 'one'
        except Exception:
            default_mode = 'one'
        # Для multi по умолчанию требуется:
        # - хотя бы один сервер-локация (для копий)
        # - хотя бы один кандидат на основной: не-локация, Авто=✅, Смена=✅
        # Минимальные требования для multi по умолчанию: существуют чистые локации и есть кандидат на основной
        has_location = any(s.get('is_location', False) and s.get('exclude_from_auto', False) and not s.get('available_for_change', True) for s in servers_list)
        has_main_candidate = any((not s.get('is_location', False)) and (not s.get('exclude_from_auto', False)) and s.get('available_for_change', True) for s in servers_list)
        needs_location_warning = (default_mode == 'multi') and (not has_location or not has_main_candidate)

        grouped = {
            'auto': auto_servers,
            'locations': location_servers,
            'mixed': mixed_servers,
        }
        # Не проверяем статусы на сервере; фронтенд запрашивает /api/server_statuses
        return await render_template('settings_servers.html', servers=servers_list, grouped=grouped, needs_location_warning=needs_location_warning)

    @admin_bp_instance.route('/settings/servers/<int:server_id>/xray_restart_legacy', methods=['POST'])
    async def settings_server_xray_restart_legacy(server_id: int):
        from web_admin.async_db import async_query_db
        try:
            row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
            servers = json.loads(dict(row)['value']) if row else []
            server_cfg = next((s for s in servers if int(s.get('id')) == int(server_id)), None)
            if not server_cfg:
                await flash('Сервер не найден.', 'danger')
                return redirect(url_for('admin.settings_servers'))
            from x_ui_manager import xui_manager_instance as _xui
            ok = await _xui.restart_xray_legacy(server_cfg)
            await flash('Xray (legacy) перезапущен.' if ok else 'Не удалось перезапустить Xray (legacy).', 'success' if ok else 'danger')
        except Exception as e:
            await flash(f'Ошибка: {e}', 'danger')
        return redirect(url_for('admin.settings_servers'))

    @admin_bp_instance.route('/settings/servers/<int:server_id>/xray_restart_panel', methods=['POST'])
    async def settings_server_xray_restart_panel(server_id: int):
        from web_admin.async_db import async_query_db
        try:
            row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
            servers = json.loads(dict(row)['value']) if row else []
            server_cfg = next((s for s in servers if int(s.get('id')) == int(server_id)), None)
            if not server_cfg:
                await flash('Сервер не найден.', 'danger')
                return redirect(url_for('admin.settings_servers'))
            from x_ui_manager import xui_manager_instance as _xui
            ok = await _xui.restart_xray_panel_api(server_cfg)
            await flash('Xray (panel/api) перезапущен.' if ok else 'Не удалось перезапустить Xray (panel/api).', 'success' if ok else 'danger')
        except Exception as e:
            await flash(f'Ошибка: {e}', 'danger')
        return redirect(url_for('admin.settings_servers'))

    @admin_bp_instance.route('/settings/servers/<int:server_id>/delete_disabled', methods=['POST'])
    async def settings_server_delete_disabled(server_id: int):
        from web_admin.async_db import async_query_db
        try:
            row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
            servers = json.loads(dict(row)['value']) if row else []
            server_cfg = next((s for s in servers if int(s.get('id')) == int(server_id)), None)
            if not server_cfg:
                await flash('Сервер не найден.', 'danger')
                return redirect(url_for('admin.settings_servers'))
            from x_ui_manager import xui_manager_instance as _xui
            ok = await _xui.delete_depleted_clients(server_cfg, all_inbounds=False)
            await flash('Удалены клиенты с исчерпанными лимитами/сроками.' if ok else 'Не удалось удалить исчерпавших клиентов (проверьте доступ к панели).', 'success' if ok else 'danger')
        except Exception as e:
            await flash(f'Ошибка: {e}', 'danger')
        return redirect(url_for('admin.settings_servers'))

    @admin_bp_instance.route('/settings/servers/edit/<int:server_id>', methods=['GET', 'POST'])
    async def edit_server(server_id):
        from web_admin.async_db import async_query_db, async_execute_db
        servers_row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
        servers_list = json.loads(dict(servers_row)['value']) if servers_row else []
        server_to_edit = next((s for s in servers_list if s['id'] == server_id), None)
        if not server_to_edit:
            await flash(f'Сервер с ID {server_id} не найден.', 'danger')
            return redirect(url_for('admin.settings_servers'))

        if request.method == 'POST':
            form = await request.form
            server_to_edit['name'] = form['name']
            server_to_edit['url'] = form['url']
            server_to_edit['port'] = int(form['port'])
            server_to_edit['secret_path'] = form['secret_path']
            server_to_edit['username'] = form['username']
            server_to_edit['password'] = form['password']
            server_to_edit['inbound_id'] = int(form['inbound_id'])
            server_to_edit['client_flow'] = (form.get('client_flow') or '').strip()
            server_to_edit['public_host'] = form['public_host']
            server_to_edit['public_port'] = int(form['public_port'])
            server_to_edit['sub_path_prefix'] = form['sub_path_prefix']
            # Мульти SNI: очищаем пробелы и сохраняем как строку (домены через запятую)
            multi_sni_raw = form.get('multi_sni', '').strip()
            if multi_sni_raw:
                # Разбиваем по запятым и переносам строк, очищаем каждый домен
                domains = [d.strip() for d in multi_sni_raw.replace('\n', ',').split(',') if d.strip()]
                server_to_edit['multi_sni'] = ', '.join(domains) if domains else ''
            else:
                server_to_edit['multi_sni'] = ''
            # Скрыт по умолчанию
            server_to_edit['hidden_by_default'] = bool(int(form.get('hidden_by_default', 0)))
            # Доступен при любой успешной оплате клиента
            server_to_edit['enable_on_any_payment'] = bool(int(form.get('enable_on_any_payment', 0)))
            # exclude_from_auto: если отсутствует в форме (скрыто), не трогаем существующее значение
            if 'exclude_from_auto' in form:
                server_to_edit['exclude_from_auto'] = bool(int(form.get('exclude_from_auto', 0)))
            # max_clients/priority: если скрыты — не меняем
            if 'max_clients' in form:
                server_to_edit['max_clients'] = int(form.get('max_clients', 0))
            if 'priority' in form:
                server_to_edit['priority'] = int(form.get('priority', 0))
            # Надёжно обрабатываем is_location: если поле отсутствует, не меняем текущее значение
            _is_loc_raw = form.get('is_location')
            if _is_loc_raw is not None and _is_loc_raw != '':
                server_to_edit['is_location'] = bool(int(_is_loc_raw))
            # available_for_change: если поле отсутствует в форме (например, для локаций), используем текущее
            if 'available_for_change' in form:
                server_to_edit['available_for_change'] = bool(int(form.get('available_for_change', 1)))

            # Если это локация, принудительно фиксируем нужные флаги (чистая локация: Авто=❌, Смена=❌)
            if server_to_edit.get('is_location'):
                server_to_edit['exclude_from_auto'] = True
                server_to_edit['available_for_change'] = False

            updated_servers_json = json.dumps(servers_list, indent=4)
            await async_execute_db("UPDATE settings SET value = ? WHERE key = 'xui_servers'", (updated_servers_json,))
            await flash(f"Сервер '{server_to_edit['name']}' успешно обновлен! <b>Не забудьте перезагрузить настройки в боте</b>.", 'success')
            return redirect(url_for('admin.settings_servers'))

        return await render_template('server_form.html', server=server_to_edit, title="Редактировать сервер")

    @admin_bp_instance.route('/settings/servers/add', methods=['GET', 'POST'])
    async def add_server():
        from web_admin.async_db import async_query_db, async_execute_db
        if request.method == 'POST':
            form = await request.form
            servers_row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
            servers_list = json.loads(dict(servers_row)['value']) if servers_row else []
            new_id = max([s['id'] for s in servers_list] + [0]) + 1
            server_type = (form.get('server_type') or 'main').strip()

            is_location = server_type == 'location'
            if is_location:
                exclude_from_auto = True
                available_for_change = False
            else:
                exclude_from_auto = bool(int(form.get('exclude_from_auto', 0)))
                available_for_change = bool(int(form.get('available_for_change', 1)))
            new_server = {
                'id': new_id,
                'name': form['name'],
                'url': form['url'],
                'port': int(form['port']),
                'secret_path': form['secret_path'],
                'username': form['username'],
                'password': form['password'],
                'inbound_id': int(form['inbound_id']),
                'client_flow': (form.get('client_flow') or '').strip(),
                'public_host': form['public_host'],
                'public_port': int(form['public_port']),
                'sub_path_prefix': form['sub_path_prefix'],
                'exclude_from_auto': exclude_from_auto,
                'max_clients': int(form.get('max_clients', 0)),
                'priority': int(form.get('priority', 0)),
                'is_location': is_location,
                'available_for_change': available_for_change,
                'hidden_by_default': bool(int(form.get('hidden_by_default', 0))),
                'enable_on_any_payment': bool(int(form.get('enable_on_any_payment', 0)))
            }
            # Мульти SNI: очищаем пробелы и сохраняем как строку (домены через запятую)
            multi_sni_raw = form.get('multi_sni', '').strip()
            if multi_sni_raw:
                # Разбиваем по запятым и переносам строк, очищаем каждый домен
                domains = [d.strip() for d in multi_sni_raw.replace('\n', ',').split(',') if d.strip()]
                new_server['multi_sni'] = ', '.join(domains) if domains else ''
            else:
                new_server['multi_sni'] = ''
            servers_list.append(new_server)
            updated_servers_json = json.dumps(servers_list, indent=4)
            await async_execute_db("UPDATE settings SET value = ? WHERE key = 'xui_servers'", (updated_servers_json,))
            await flash(f"Сервер '{new_server['name']}' успешно добавлен! <b>Не забудьте перезагрузить настройки в боте</b>.", 'success')
            return redirect(url_for('admin.settings_servers'))
        return await render_template('server_form.html', server={}, title="Добавить сервер")

    @admin_bp_instance.route('/settings/servers/delete/<int:server_id>', methods=['POST'])
    async def delete_server(server_id):
        from web_admin.async_db import async_query_db, async_execute_db
        servers_row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
        servers_list = json.loads(dict(servers_row)['value']) if servers_row else []
        server_to_delete = next((s for s in servers_list if s['id'] == server_id), None)
        if not server_to_delete:
            await flash(f'Сервер с ID {server_id} не найден.', 'danger')
            return redirect(url_for('admin.settings_servers'))
        servers_list = [s for s in servers_list if s['id'] != server_id]
        updated_servers_json = json.dumps(servers_list, indent=4)
        await async_execute_db("UPDATE settings SET value = ? WHERE key = 'xui_servers'", (updated_servers_json,))
        await flash(f"Сервер '{server_to_delete['name']}' успешно удален! <b>Не забудьте перезагрузить настройки в боте</b>.", 'success')
        return redirect(url_for('admin.settings_servers'))

    @admin_bp_instance.route('/settings/servers/move_up/<int:server_id>', methods=['POST'])
    async def move_server_up(server_id):
        from web_admin.async_db import async_query_db, async_execute_db
        servers_row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
        servers_list = json.loads(dict(servers_row)['value']) if servers_row else []
        idx = next((i for i, s in enumerate(servers_list) if s.get('id') == server_id), None)
        if idx is None:
            await flash('Сервер не найден.', 'danger')
            return redirect(url_for('admin.settings_servers'))
        if idx == 0:
            await flash('Сервер уже первый в списке.', 'info')
            return redirect(url_for('admin.settings_servers'))
        servers_list[idx-1], servers_list[idx] = servers_list[idx], servers_list[idx-1]
        await async_execute_db("UPDATE settings SET value = ? WHERE key = 'xui_servers'", (json.dumps(servers_list, indent=4),))
        await flash('Порядок серверов обновлён (перемещено вверх).', 'success')
        return redirect(url_for('admin.settings_servers') + f"#server-card-{server_id}")

    @admin_bp_instance.route('/settings/servers/move_down/<int:server_id>', methods=['POST'])
    async def move_server_down(server_id):
        from web_admin.async_db import async_query_db, async_execute_db
        servers_row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
        servers_list = json.loads(dict(servers_row)['value']) if servers_row else []
        idx = next((i for i, s in enumerate(servers_list) if s.get('id') == server_id), None)
        if idx is None:
            await flash('Сервер не найден.', 'danger')
            return redirect(url_for('admin.settings_servers'))
        if idx >= len(servers_list) - 1:
            await flash('Сервер уже последний в списке.', 'info')
            return redirect(url_for('admin.settings_servers'))
        servers_list[idx], servers_list[idx+1] = servers_list[idx+1], servers_list[idx]
        await async_execute_db("UPDATE settings SET value = ? WHERE key = 'xui_servers'", (json.dumps(servers_list, indent=4),))
        await flash('Порядок серверов обновлён (перемещено вниз).', 'success')
        return redirect(url_for('admin.settings_servers') + f"#server-card-{server_id}")

    @admin_bp_instance.route('/settings/servers/check_new_locations', methods=['POST'])
    async def check_new_locations():
        try:
            form = await request.form
            # Поддерживаем оба варианта для обратной совместимости: location_id (радиокнопка) и location_ids (чекбоксы)
            location_id = form.get('location_id')
            if location_id:
                selected_ids = {int(location_id)}
            else:
                selected_ids = set(int(x) for x in (form.getlist('location_ids') or []))
        except Exception:
            selected_ids = set()
        await flash('Проверка новых локаций запущена в фоновом режиме.', 'info')
        async def do_check(selected_ids_inner: set[int]):
            from datetime import datetime
            from web_admin.async_db import async_query_db, async_execute_db
            import logging
            loc_logger = logging.getLogger(__name__)
            
            loc_logger.info(f"[LOCATION_CHECK] Начало проверки локаций. Выбранные ID: {selected_ids_inner if selected_ids_inner else 'все'}")
            
            try:
                await app_conf.load_settings()
            except Exception:
                pass
            # Сначала проверяем количество пользователей
            count_result = await async_query_db(
                """
                        SELECT COUNT(*) as cnt
                        FROM users 
                        WHERE subscription_mode = 'multi' 
                        AND subscription_end_date IS NOT NULL 
                        AND subscription_end_date > datetime('now')
                        AND COALESCE(is_blocked, 0) = 0
                    """,
                (),
                one=True
            )
            total_users_count = count_result['cnt'] if count_result else 0
            loc_logger.info(f"[LOCATION_CHECK] Всего пользователей в БД (multi, активная подписка): {total_users_count}")
            
            # Загружаем пользователей порциями, если их много (чтобы избежать проблем с памятью)
            users = []
            CHUNK_SIZE = 10000  # Загружаем по 10k за раз
            for offset in range(0, total_users_count, CHUNK_SIZE):
                chunk_users = await async_query_db(
                    """
                            SELECT telegram_id, username, xui_client_uuid, xui_client_email, 
                                   subscription_end_date, current_server_id, limit_ip
                            FROM users 
                            WHERE subscription_mode = 'multi' 
                            AND subscription_end_date IS NOT NULL 
                            AND subscription_end_date > datetime('now')
                            AND COALESCE(is_blocked, 0) = 0
                            ORDER BY telegram_id
                            LIMIT ? OFFSET ?
                        """,
                    (CHUNK_SIZE, offset)
                )
                users.extend(chunk_users)
                loc_logger.info(f"[LOCATION_CHECK] Загружено {len(users)}/{total_users_count} пользователей")
            
            if not users:
                loc_logger.warning(f"[LOCATION_CHECK] Нет пользователей для обработки")
                return
            
            loc_logger.info(f"[LOCATION_CHECK] Всего загружено {len(users)} пользователей в режиме multi с активной подпиской")
            
            servers_row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
            servers = json.loads(dict(servers_row)['value']) if servers_row else []
            location_servers = [s for s in servers if s.get('is_location', False)]
            
            loc_logger.info(f"[LOCATION_CHECK] Найдено {len(location_servers)} серверов-локаций")
            
            if selected_ids_inner:
                location_servers = [s for s in location_servers if s.get('id') in selected_ids_inner]
                loc_logger.info(f"[LOCATION_CHECK] После фильтрации по выбранным ID: {len(location_servers)} серверов")
                if not location_servers:
                    loc_logger.warning(f"[LOCATION_CHECK] Нет серверов после фильтрации")
                    return
            task_id = f"location_check_{int(datetime.now().timestamp())}"
            await async_execute_db(
                "INSERT INTO location_check_tasks (task_id, user_count, status, created_at) VALUES (?, ?, ?, ?)",
                (task_id, len(users), 'running', datetime.now().isoformat())
            )
                        # --- ОПТИМИЗИРОВАННАЯ ПРОВЕРКА ---
                        # 1) Предзагрузка наборов существующих UUID клиентов по каждой локации (по inbound)
            existing_by_server: dict[int, set[str]] = {}
            error_details = []
            servers_prepared = 0
            try:
                for server in location_servers:
                    try:
                        client_api = await xui_manager_instance.get_client(server)
                        if not client_api:
                            continue
                        inbound = await xui_manager_instance._find_inbound_by_id(client_api, server['inbound_id'])
                        if not inbound:
                            continue
                        uuids: set[str] = set()
                        if hasattr(inbound, 'settings') and inbound.settings and hasattr(inbound.settings, 'clients') and inbound.settings.clients:
                            for c in inbound.settings.clients:
                                try:
                                    if hasattr(c, 'id') and c.id:
                                        uuids.add(str(c.id))
                                except Exception:
                                    continue
                        existing_by_server[server['id']] = uuids
                        servers_prepared += 1
                    except Exception as e:
                        error_details.append(f"Ошибка предзагрузки локации {server.get('name','?')}: {e}")
                        continue
            except Exception as e:
                error_details.append(f"Критическая ошибка предзагрузки локаций: {e}")

                        # 2) Формируем списки недостающих клиентов по каждой локации
            to_add_by_server: dict[int, list[dict]] = {s['id']: [] for s in location_servers}
            users_processed = 0
            users_skipped_current = 0
            users_already_exists = 0
            
            for _u in users:
                try:
                    u = dict(_u)
                    user_uuid = u['xui_client_uuid']
                    user_email = u['xui_client_email']
                    user_id = u['telegram_id']
                    current_server_id = u.get('current_server_id')
                    exp_ms = int(datetime.fromisoformat(u['subscription_end_date']).timestamp() * 1000)
                    limit_ip = u['limit_ip'] if 'limit_ip' in u.keys() else 0
                    
                    added_to_any_server = False
                    for server in location_servers:
                        # Пропускаем текущий сервер пользователя
                        if server['id'] == current_server_id:
                            users_skipped_current += 1
                            continue
                        
                        existing = existing_by_server.get(server['id']) or set()
                        if user_uuid not in existing:
                            to_add_by_server[server['id']].append({
                                'uuid': user_uuid,
                                'email': user_email,
                                'expiry_timestamp_ms': exp_ms,
                                'telegram_id': user_id,
                                'limit_ip': limit_ip
                            })
                            added_to_any_server = True
                        else:
                            users_already_exists += 1
                    
                    if added_to_any_server:
                        users_processed += 1
                except Exception as e:
                    error_details.append(f"Ошибка подготовки пользователя {dict(_u).get('telegram_id','?')}: {e}")
            
            # Логируем статистику формирования списков
            loc_logger.info(f"[LOCATION_CHECK] Статистика подготовки:")
            loc_logger.info(f"[LOCATION_CHECK] - Всего пользователей в БД: {len(users)}")
            loc_logger.info(f"[LOCATION_CHECK] - Пользователей обработано: {users_processed}")
            loc_logger.info(f"[LOCATION_CHECK] - Пропущено (текущий сервер): {users_skipped_current}")
            loc_logger.info(f"[LOCATION_CHECK] - Уже существуют на всех локациях: {users_already_exists}")
            for server in location_servers:
                server_id = server['id']
                server_name = server.get('name', f"ID{server_id}")
                count = len(to_add_by_server.get(server_id, []))
                loc_logger.info(f"[LOCATION_CHECK] - Сервер {server_name} (ID {server_id}): {count} клиентов для добавления")

                        # 3) Пакетное добавление недостающих клиентов по локациям, с ограничением параллелизма
            new_locations_count = 0
            failed_batches = 0
            semaphore = asyncio.Semaphore(3)
            
            # Логирование прогресса (loc_logger уже определен выше)
            total_to_process = sum(len(users) for users in to_add_by_server.values())
            processed_count = 0
            loc_logger.info(f"[LOCATION_CHECK] Начинаем обработку {total_to_process} клиентов на {len(location_servers)} серверах")

            async def process_server_batch(server_cfg: dict, users_data: list[dict]):
                nonlocal new_locations_count, failed_batches, processed_count
                server_name = server_cfg.get('name', f"ID{server_cfg.get('id')}")
                server_total = len(users_data)
                server_processed = 0
                loc_logger.info(f"[LOCATION_CHECK] Сервер {server_name}: начинаем обработку {server_total} клиентов")
                
                # батчим по 500 записей
                CHUNK = 1000
                chunk_count = (server_total + CHUNK - 1) // CHUNK
                
                for chunk_idx, i in enumerate(range(0, len(users_data), CHUNK), 1):
                    chunk = users_data[i:i+CHUNK]
                    try:
                        async with semaphore:
                            # Добавляем таймаут для каждой операции (5 минут на чанк)
                            try:
                                ok, failed = await asyncio.wait_for(
                                    xui_manager_instance.recreate_xui_users_batch(server_cfg, chunk),
                                    timeout=300.0  # 5 минут на чанк из 500 клиентов
                                )
                            except asyncio.TimeoutError:
                                loc_logger.error(f"[LOCATION_CHECK] Таймаут на сервере {server_name}, чанк {chunk_idx} (500 клиентов)")
                                error_details.append(f"Таймаут на {server_cfg.get('name','?')} (чанк {chunk_idx})")
                                failed_batches += 1
                                server_processed += len(chunk)
                                processed_count += len(chunk)
                                continue
                            
                        new_locations_count += len(ok)
                        failed_batches += (1 if failed else 0)
                        server_processed += len(chunk)
                        processed_count += len(chunk)
                        
                        # Логируем прогресс каждые 10% или каждые 1000 клиентов
                        if chunk_idx % max(1, chunk_count // 10) == 0 or processed_count % 1000 == 0:
                            loc_logger.info(f"[LOCATION_CHECK] Прогресс: обработано {processed_count}/{total_to_process} клиентов. Сервер {server_name}: {server_processed}/{server_total}")
                    except Exception as be:
                        failed_batches += 1
                        error_msg = str(be)[:200]
                        error_details.append(f"Batch add ошибка на {server_cfg.get('name','?')} (чанк {chunk_idx}): {error_msg}")
                        loc_logger.warning(f"[LOCATION_CHECK] Ошибка на сервере {server_name}, чанк {chunk_idx}: {error_msg}")
                        server_processed += len(chunk)
                        processed_count += len(chunk)
                
                loc_logger.info(f"[LOCATION_CHECK] Сервер {server_name}: завершено. Обработано {server_processed}/{server_total} клиентов")

            tasks = []
            for server in location_servers:
                users_data = to_add_by_server.get(server['id']) or []
                if not users_data:
                    continue
                tasks.append(asyncio.create_task(process_server_batch(server, users_data)))

            if tasks:
                loc_logger.info(f"[LOCATION_CHECK] Запущено {len(tasks)} задач для обработки")
                try:
                    results = await asyncio.gather(*tasks, return_exceptions=True)
                    # Проверяем результаты на исключения
                    exceptions = [r for r in results if isinstance(r, Exception)]
                    if exceptions:
                        loc_logger.warning(f"[LOCATION_CHECK] Обнаружено {len(exceptions)} исключений в задачах")
                        for idx, exc in enumerate(exceptions[:5]):  # Логируем первые 5
                            loc_logger.error(f"[LOCATION_CHECK] Исключение в задаче {idx}: {exc}")
                    loc_logger.info(f"[LOCATION_CHECK] Все задачи завершены. Обработано {processed_count}/{total_to_process} клиентов")
                except Exception as gather_err:
                    loc_logger.error(f"[LOCATION_CHECK] КРИТИЧЕСКАЯ ОШИБКА в gather: {gather_err}", exc_info=True)
                    loc_logger.info(f"[LOCATION_CHECK] Текущий прогресс: обработано {processed_count}/{total_to_process} клиентов")

            # success_count — количество обработанных пользователей (а не созданий)
            success_count = len(users)
            failed_count = 0
            result_data = {
                'servers_prepared': servers_prepared,
                'success_count': success_count,
                'failed_count': failed_count,
                'new_locations_count': new_locations_count,
                'failed_batches': failed_batches,
                'error_details': error_details[:20]
            }
            await async_execute_db(
                "UPDATE location_check_tasks SET status = ?, success_count = ?, failed_count = ?, new_locations_count = ?, error_details = ?, completed_at = ? WHERE task_id = ?",
                ('completed', success_count, failed_count, new_locations_count, json.dumps(result_data), datetime.now().isoformat(), task_id)
            )
            
        asyncio.create_task(do_check(selected_ids))
        return redirect(url_for('admin.settings_servers'))

    @admin_bp_instance.route('/settings/backup', methods=['GET', 'POST'])
    async def settings_backup():
        from web_admin.async_db import async_query_db, async_execute_db
        row = await async_query_db("SELECT * FROM backup_settings LIMIT 1", (), one=True)
        if request.method == 'POST':
            form = await request.form
            admin_telegram_id = (form.get('admin_telegram_id', '') or '').strip()
            schedule = (form.get('schedule', '') or '').strip()
            enabled = 1 if form.get('enabled') == 'on' else 0
            await async_execute_db(
                "UPDATE backup_settings SET admin_telegram_id=?, schedule=?, enabled=? WHERE id=?",
                (admin_telegram_id, schedule, enabled, row['id'])
            )
            await flash('Настройки бэкапа успешно обновлены!', 'success')
            return redirect(url_for('admin.settings_backup'))
        return await render_template('settings_backup.html', backup=row)

    @admin_bp_instance.route('/manual_backup', methods=['POST'])
    async def manual_backup():
        from web_admin.async_db import async_query_db, async_execute_db
        import asyncio
        import shutil
        db_path = current_app.config.get('DATABASE_PATH')
        if not db_path:
            await flash('Ошибка: путь к базе данных не настроен', 'danger')
            return redirect(url_for('admin.settings_backup'))
        backup_path = db_path + '.backup'
        
        # Запускаем блокирующую операцию копирования в отдельном потоке
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, shutil.copy2, db_path, backup_path)

        row = await async_query_db("SELECT * FROM backup_settings LIMIT 1", (), one=True)
        if not row or not row['admin_telegram_id']:
            await flash('Не указан Telegram ID администратора для бэкапа!', 'danger')
            return redirect(url_for('admin.settings_backup'))
        admin_id = int(row['admin_telegram_id'])

        from aiogram import Bot
        from aiogram.types.input_file import FSInputFile
        bot_token_row = await async_query_db("SELECT value FROM settings WHERE key = 'bot_token'", (), one=True)
        bot_token = bot_token_row['value'] if bot_token_row else None
        if not bot_token:
            await flash('Токен бота не настроен', 'danger')
            return redirect(url_for('admin.settings_backup'))
        try:
            bot = Bot(token=bot_token)
            await bot.send_document(admin_id, FSInputFile(backup_path), caption='Бэкап базы данных')
            await bot.session.close()
            await flash('Бэкап отправлен администратору в Telegram!', 'success')
            moscow_tz = pytz.timezone('Europe/Moscow')
            now = datetime.now(moscow_tz)
            await async_execute_db("UPDATE backup_settings SET last_backup=? WHERE id=?", (now.strftime('%Y-%m-%d %H:%M:%S'), row['id']))
        except Exception as e:
            await flash(f'Ошибка при отправке бэкапа: {e}', 'danger')
        return redirect(url_for('admin.settings_backup'))


    @admin_bp_instance.route('/settings/subscription', methods=['GET', 'POST'])
    async def settings_subscription():
        from web_admin.async_db import async_query_db, async_execute_db
        if request.method == 'POST':
            try:
                form = await request.form
                links_list = form.getlist('sub_extra_links_active[]')
                if links_list is not None:
                    cleaned = [l.strip() for l in links_list if l and l.strip()]
                    import json as _json
                    await async_execute_db("UPDATE settings SET value = ? WHERE key = ?", (_json.dumps(cleaned, ensure_ascii=False), 'sub_extra_links_active'))
            except Exception:
                pass

            for key, value in form.items():
                if key == 'sub_extra_links_active[]':
                    continue
                await async_execute_db("UPDATE settings SET value = ? WHERE key = ?", (value, key))
            await flash('Настройки приложений успешно обновлены!', 'success')
            return redirect(url_for('admin.settings_subscription'))

        subscription_settings = await async_query_db(
            """
        SELECT key, value, description FROM settings 
        WHERE key IN (
            'app_link_ios', 'app_link_ios_global', 'app_link_android', 'app_link_android_apk',
            'app_link_hiddify_ios', 'app_link_hiddify_android',
            'app_link_v2raytun_ios', 'app_link_v2raytun_android',
            'app_link_v2raytun_windows', 'app_link_v2raytun_mac',
            'app_link_windows', 'app_link_mac', 'app_link_linux',
            'announce_text', 'web_page_link', 'profile_update_interval',
            'subscription_theme', 'happ_routing_settings',
            'sub_vless_bac', 'sub_extra_link_active', 'sub_extra_links_active'
        ) 
        ORDER BY key
            """
        )

        existing_keys = [dict(s)['key'] for s in subscription_settings]

        default_subscription_settings = [
            ('app_link_ios', 'https://apps.apple.com/ru/app/happ-proxy-utility-plus/id6746188973', 'Ссылка на приложение iOS'),
            ('app_link_ios_global', 'https://apps.apple.com/us/app/happ-proxy-utility/id6504287215', 'Ссылка на приложение iOS (глобальная версия)'),
            ('app_link_android', 'https://play.google.com/store/apps/details?id=com.happproxy', 'Ссылка на приложение Android'),
            ('app_link_android_apk', 'https://github.com/Happ-proxy/happ-android/releases/latest/download/Happ.apk', 'Ссылка на APK файл Android'),
            ('app_link_hiddify_ios', 'https://apps.apple.com/us/app/hiddify-proxy-vpn/id6596777532?platform=iphone', 'Ссылка на приложение Hiddify iOS'),
            ('app_link_hiddify_android', 'https://play.google.com/store/apps/details?id=app.hiddify.com&pli=1', 'Ссылка на приложение Hiddify Android'),
            ('app_link_v2raytun_ios', 'https://apps.apple.com/ru/app/v2raytun/id6476628951', 'Ссылка на приложение V2RayTun iOS'),
            ('app_link_v2raytun_android', 'https://play.google.com/store/apps/details?id=com.v2raytun.android&hl=ru', 'Ссылка на приложение V2RayTun Android'),
            ('app_link_v2raytun_windows', 'https://storage.v2raytun.com/v2RayTun_Setup.exe', 'Ссылка на V2RayTun для Windows'),
            ('app_link_v2raytun_mac', 'https://apps.apple.com/en/app/v2raytun/id6476628951', 'Ссылка на V2RayTun для macOS (App Store)'),
            ('app_link_windows', 'https://github.com/hiddify/hiddify-app/releases/latest/download/Hiddify-Windows-Setup-x64.Msix', 'Ссылка на приложение Windows'),
            ('app_link_mac', 'https://github.com/hiddify/hiddify-app/releases/latest/download/Hiddify-MacOS.dmg', 'Ссылка на приложение macOS'),
            ('app_link_linux', 'https://github.com/hiddify/hiddify-app/releases/latest/download/Hiddify-Linux-x64.AppImage', 'Ссылка на приложение Linux'),
            ('announce_text', '🚀 Ультрабыстрый VPN до 1000 Мб/с!', 'Текст объявления для клиентов Happ и V2RayTun (до 200 символов)'),
            ('web_page_link', 'https://t.me/', 'Ссылка на веб-страницу для клиентов Happ и V2RayTun'),
            ('profile_update_interval', '1', 'Интервал обновления профиля для клиентов Happ и V2RayTun (в часах)'),
            ('subscription_theme', 'lavender', "Стиль страницы автоподключения:(После смены стиля нужно перезагрузить всё)"),
            ('happ_routing_settings', '', 'Happ routing ссылка (формат: happ://routing/onadd/<base64>)'),
            ('sub_extra_link_active', '', 'Доп. VLESS ссылка: добавлять активным клиентам в тело подписки'),
            ('sub_extra_links_active', '[]', 'Список доп. VLESS ссылок (JSON) для активных клиентов'),
            ('sub_vless_bac', '', 'Резервная VLESS ссылка для xuiweb (используется при пустой подписке)'),
        ]

        for key, default_value, description in default_subscription_settings:
            if key not in existing_keys:
                await async_execute_db("INSERT INTO settings (key, value, description) VALUES (?, ?, ?)", (key, default_value, description))
                subscription_settings.append({'key': key, 'value': default_value, 'description': description})

        grouped_settings = {
            "🟦 Happ": [],
            "⚡ V2RayTun": [],
            "⚙️Мета-информация Happ и V2RayTun": [],
            "Доп возможности": []
        }

        def sort_settings(settings_list):
            sort_order = {
                'app_link_ios': 1,
                'app_link_ios_global': 2,
                'app_link_android': 3,
                'app_link_android_apk': 4,
                'app_link_windows': 1,
                'app_link_mac': 2,
                'app_link_linux': 3,
                'app_link_hiddify_ios': 1,
                'app_link_hiddify_android': 2,
                'app_link_v2raytun_ios': 1,
                'app_link_v2raytun_android': 2,
                'announce_text': 1,
                'web_page_link': 2,
                'profile_update_interval': 3,
                # extras ordering
                'happ_routing_settings': 1,
                'sub_extra_link_active': 2,
                'sub_extra_links_active': 3,
                'sub_vless_bac': 4,
            }
            return sorted(settings_list, key=lambda x: sort_order.get(x['key'], 999))

        for setting in subscription_settings:
            key = setting['key']
            if key.startswith('app_link_'):
                if key in ['app_link_ios', 'app_link_ios_global', 'app_link_android', 'app_link_android_apk', 'app_link_windows', 'app_link_mac', 'app_link_linux']:
                    grouped_settings["🟦 Happ"].append(setting)
                elif key.startswith('app_link_v2raytun'):
                    grouped_settings["⚡ V2RayTun"].append(setting)
            elif key in ['announce_text', 'web_page_link', 'profile_update_interval', 'subscription_template_name']:
                grouped_settings["⚙️Мета-информация Happ и V2RayTun"].append(setting)
            elif key in ['subscription_theme', 'happ_routing_settings', 'sub_vless_bac', 'sub_extra_link_active', 'sub_extra_links_active']:
                grouped_settings["Доп возможности"].append(setting)

        for category in grouped_settings:
            grouped_settings[category] = sort_settings(grouped_settings[category])

        # Подготовка списка доп. ссылок для шаблона
        extra_links_list = []
        try:
            raw = next((s['value'] for s in subscription_settings if dict(s)['key'] == 'sub_extra_links_active'), '[]')
        except Exception:
            raw = '[]'
        try:
            import json as _json
            extra_links_list = _json.loads(raw) if raw else []
            if not isinstance(extra_links_list, list):
                extra_links_list = []
        except Exception:
            extra_links_list = []

        return await render_template('settings_subscription.html', grouped_settings=grouped_settings, extra_links_list=extra_links_list)

