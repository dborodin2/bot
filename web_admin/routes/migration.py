from quart import Blueprint, render_template, request, redirect, url_for, flash, current_app
import json
import os
import asyncio
from datetime import datetime, timedelta

from app_config import app_conf
from x_ui_manager import xui_manager_instance
from tg_sender import send_telegram_message
import db_helpers


def attach_migration_routes(admin_bp_instance, query_db_func, execute_db_func):
    @admin_bp_instance.route('/migration', methods=['GET', 'POST'])
    async def migration():
        # Импортируем асинхронные обертки
        from web_admin.async_db import async_execute_db, async_query_db
        
        servers_row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
        servers = json.loads(dict(servers_row)['value']) if servers_row else []
        users = []
        selected_from = request.args.get('from_server', type=int)
        manual_from = request.args.get('from_server_manual', type=int)
        if manual_from:
            selected_from = manual_from
        selected_to = request.args.get('to_server', type=int)

        if not selected_to and servers:
            selected_to = servers[0]['id']

        admin_message = ''
        migration_result = None
        page = request.args.get('page', 1, type=int)
        per_page = 20
        offset = (page - 1) * per_page
        total_users = 0
        total_pages = 1

        if selected_from and selected_to and request.method == 'GET':
            total_users_row = await async_query_db("SELECT COUNT(*) FROM users WHERE current_server_id = ? AND COALESCE(is_blocked, 0) = 0", (selected_from,), one=True)
            total_users = total_users_row['COUNT(*)'] if total_users_row else 0
            total_pages = (total_users + per_page - 1) // per_page
            users = await async_query_db(
                "SELECT * FROM users WHERE current_server_id = ? AND COALESCE(is_blocked, 0) = 0 LIMIT ? OFFSET ?",
                (selected_from, per_page, offset)
            )

        if request.method == 'POST':
            # Позволяем вводить ID исходного сервера вручную, если его нет в списке
            form = await request.form
            from_manual_val = (form.get('from_server_manual') or '').strip()
            from_select_val = (form.get('from_server') or '').strip()
            try:
                selected_from = int(from_manual_val or from_select_val or '0')
            except Exception:
                selected_from = 0
            try:
                selected_to = int(form.get('to_server') or '0')
            except Exception:
                selected_to = 0

            if not selected_from or not selected_to:
                await flash('Пожалуйста, выберите оба сервера для миграции.', 'danger')
                return redirect(url_for('admin.migration'))
            if selected_from == selected_to:
                await flash('Нельзя мигрировать на тот же сервер.', 'danger')
                return redirect(url_for('admin.migration'))

            users = await async_query_db(
                "SELECT * FROM users WHERE current_server_id = ? AND COALESCE(is_blocked, 0) = 0",
                (selected_from,)
            )

            await flash(f'Миграция {len(users)} пользователей с сервера {selected_from} на сервер {selected_to} запущена в фоновом режиме. Результат будет доступен через несколько минут. (Переносятся только основные серверы, локации не затрагиваются)', 'info')

            task_id = f"migration_{int(datetime.now().timestamp())}"

            try:
                # Создаем таблицу миграции
                await async_execute_db(
                    "CREATE TABLE IF NOT EXISTS migration_tasks (\n"
                    " task_id TEXT PRIMARY KEY,\n"
                    " from_server_id INTEGER,\n"
                    " to_server_id INTEGER,\n"
                    " user_count INTEGER,\n"
                    " status TEXT,\n"
                    " created_at TEXT,\n"
                    " migrated_count INTEGER DEFAULT 0,\n"
                    " failed_count INTEGER DEFAULT 0,\n"
                    " error_details TEXT,\n"
                    " completed_at TEXT\n"
                    ")"
                )

                # Создаем задачу миграции
                await async_execute_db(
                    "INSERT INTO migration_tasks (task_id, from_server_id, to_server_id, user_count, status, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (task_id, selected_from, selected_to, len(users), 'running', datetime.now().isoformat())
                )
                async def do_migration():
                    from web_admin.async_db import async_query_db, async_execute_db
                    import json
                    current_app.logger.info(f"[MIGRATION] Старт: перенос {len(users)} пользователей с сервера id={selected_from} на id={selected_to}")
                    migrated = []
                    failed = []
                    error_details = []
                    new_server = next((s for s in servers if s['id'] == selected_to), None)

                    # Собираем всех пользователей для отправки одним запросом
                    current_app.logger.info(f"[MIGRATION] Подготовка данных для {len(users)} пользователей...")
                    users_data = []
                    for user in users:
                        try:
                            expiry_dt = datetime.fromisoformat(user['subscription_end_date'])
                        except Exception:
                            expiry_dt = datetime.now() + timedelta(days=1)
                        if 'limit_ip' not in user.keys() or user['limit_ip'] is None:
                            row = await async_query_db("SELECT limit_ip FROM users WHERE telegram_id = ?", (user['telegram_id'],), one=True)
                            limit_ip = row['limit_ip'] if row and row['limit_ip'] is not None else 0
                        else:
                            limit_ip = user['limit_ip']
                        users_data.append({
                            'uuid': user['xui_client_uuid'],
                            'email': user['xui_client_email'],
                            'expiry_timestamp_ms': int(expiry_dt.timestamp() * 1000),
                            'telegram_id': user['telegram_id'],
                            'limit_ip': limit_ip,
                            'expiry_dt': expiry_dt,
                            'is_trial_used': bool(user['is_trial_used']),
                            'orig_user': user,
                        })

                    # Пытаемся отправить всех пользователей одним запросом
                    current_app.logger.info(f"[MIGRATION] Отправка {len(users_data)} пользователей одним запросом к X-UI API...")
                    current_app.logger.info(f"[MIGRATION] Целевой сервер: ID={new_server.get('id')}, name={new_server.get('name')}, inbound_id={new_server.get('inbound_id')}")
                    
                    # Проверяем, что inbound_id есть в настройках сервера
                    if not new_server.get('inbound_id'):
                        current_app.logger.error(f"[MIGRATION] ❌ inbound_id не указан в настройках целевого сервера!")
                        for u in users_data:
                            failed.append({'telegram_id': u['telegram_id'], 'error': 'no_inbound_id_in_server_config'})
                        await async_execute_db(
                            "UPDATE migration_tasks SET status = ?, migrated_count = ?, failed_count = ?, error_details = ?, completed_at = ? WHERE task_id = ?",
                            ('completed', 0, len(failed), json.dumps([f"inbound_id не указан в настройках сервера"]), datetime.now().isoformat(), task_id)
                        )
                        current_app.logger.error(f"[MIGRATION] Завершено с ошибкой: inbound_id не указан")
                        return
                    
                    success_list, failed_list = await xui_manager_instance.recreate_xui_users_batch(new_server, users_data)

                    # Обрабатываем успешные
                    current_app.logger.info(f"[MIGRATION] Успешно создано: {len(success_list)}, ошибок: {len(failed_list)}")
                    
                    # Логируем первые несколько ошибок для диагностики
                    if failed_list:
                        sample_errors = failed_list[:5]
                        for err_entry in sample_errors:
                            err_msg = err_entry.get('error', 'Unknown error')
                            user_id = err_entry.get('user', {}).get('telegram_id', '?')
                            current_app.logger.warning(f"[MIGRATION] Пример ошибки для пользователя {user_id}: {err_msg}")
                        
                        # Если все ошибки одинаковые, логируем это
                        unique_errors = set(e.get('error', 'Unknown') for e in failed_list)
                        if len(unique_errors) == 1:
                            current_app.logger.error(f"[MIGRATION] Все {len(failed_list)} ошибок одинаковые: {list(unique_errors)[0]}")
                    for entry in success_list:
                        u = entry.get('user') or {}
                        try:
                            await db_helpers.update_user_subscription(
                                telegram_id=u['telegram_id'],
                                xui_client_uuid=u['uuid'],
                                xui_client_email=u['email'],
                                subscription_end_date=u.get('expiry_dt', datetime.now()),
                                server_id=selected_to,
                                is_trial=u.get('is_trial_used', False),
                                limit_ip=u.get('limit_ip', 0)
                            )
                            migrated.append({'telegram_id': u['telegram_id']})
                        except Exception as upd_err:
                            failed.append({'telegram_id': u['telegram_id'], 'error': str(upd_err)})
                            error_details.append(f"Ошибка обновления БД для {u['telegram_id']}: {upd_err}")

                    # Обрабатываем ошибки
                    for entry in failed_list:
                        u = entry.get('user') or {}
                        failed.append({'telegram_id': u['telegram_id'], 'error': entry.get('error', 'Unknown error')})
                        error_details.append(f"Ошибка X-UI для {u['telegram_id']}: {entry.get('error', 'Unknown error')}")

                    # Обновляем статус задачи
                    await async_execute_db(
                        "UPDATE migration_tasks SET status = ?, migrated_count = ?, failed_count = ?, error_details = ?, completed_at = ? WHERE task_id = ?",
                        ('completed', len(migrated), len(failed), json.dumps(error_details[:50]), datetime.now().isoformat(), task_id)
                    )

                    current_app.logger.info(f"[MIGRATION] Завершено: успешно {len(migrated)}, ошибок {len(failed)}")

                # Запускаем фоновой таск в текущем event loop
                asyncio.create_task(do_migration())

                return redirect(url_for('admin.migration'))

            except Exception as e:
                await flash(f'Ошибка при создании задачи миграции: {e}', 'danger')
                return redirect(url_for('admin.migration'))

        return await render_template('migration.html', servers=servers, users=users, selected_from=selected_from, selected_to=selected_to, admin_message=admin_message, migration_result=migration_result, page=page, total_pages=total_pages)


