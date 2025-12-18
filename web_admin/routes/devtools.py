from quart import render_template, request, redirect, url_for, flash, current_app
import json


def attach_devtools_routes(admin_bp_instance, query_db_func, execute_db_func):
    @admin_bp_instance.route('/dev_tools', methods=['GET', 'POST'])
    async def dev_tools():
        # Импортируем синхронные обертки
        from web_admin.async_db import async_execute_db, async_query_db
        
        result_message = None
        servers_row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
        servers = json.loads(dict(servers_row)['value']) if servers_row else []
        if request.method == 'POST':
            form = await request.form
            action = form.get('action')
            if action == 'delete_server_dev':
                try:
                    server_id = int(form.get('server_id', 0))
                except Exception:
                    server_id = 0
                server_to_delete = next((s for s in servers if s.get('id') == server_id), None)
                if not server_to_delete:
                    await flash(f"Сервер с ID {server_id} не найден.", 'danger')
                else:
                    confirm_name = form.get('confirm_name', '')
                    expected_name = server_to_delete.get('name', '') if server_to_delete else ''
                    if confirm_name != expected_name:
                        await flash("Подтверждение не прошло: имя сервера введено неверно.", 'danger')
                    else:
                        servers_local = [s for s in servers if s.get('id') != server_id]
                        updated_servers_json = json.dumps(servers_local, indent=4)
                        await async_execute_db("UPDATE settings SET value = ? WHERE key = 'xui_servers'", (updated_servers_json,))
                        await flash(f"Сервер '{server_to_delete.get('name', '')}' удалён.", 'success')
                        result_message = f"Сервер '{server_to_delete.get('name', '')}' удалён."
                        # Обновляем servers для повторного рендера
                        servers.clear()
                        servers.extend(servers_local)
            if action == 'clear_users':
                # Удаляем всех пользователей из XUI и БД
                servers_row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
                servers_local = json.loads(dict(servers_row)['value']) if servers_row else []
                columns = await async_query_db("PRAGMA table_info(users)", ())
                column_names = [col['name'] for col in columns]
                has_is_blocked = 'is_blocked' in column_names
                has_invited_by = 'invited_by' in column_names
                if has_is_blocked:
                    users = await async_query_db("SELECT telegram_id, xui_client_uuid, current_server_id FROM users WHERE COALESCE(is_blocked, 0) = 0", ())
                else:
                    users = await async_query_db("SELECT telegram_id, xui_client_uuid, current_server_id FROM users", ())
                import asyncio
                from x_ui_manager import xui_manager_instance
                deleted_xui = 0
                failed_xui = 0
                xui_errors = []
                for user in users:
                    user_dict = dict(user)
                    uuid = user_dict['xui_client_uuid']
                    server_id = user_dict['current_server_id']
                    if uuid and server_id:
                        server = next((s for s in servers_local if s['id'] == server_id), None)
                        if server:
                            try:
                                await xui_manager_instance.delete_xui_user(server, uuid)
                                deleted_xui += 1
                            except Exception as e:
                                failed_xui += 1
                                xui_errors.append(f"ID {user_dict['telegram_id']}: {e}")
                # Снимаем FK-ссылки перед удалением пользователей
                try:
                    await async_execute_db("UPDATE payments SET telegram_id = NULL WHERE telegram_id IS NOT NULL", ())
                except Exception:
                    pass
                try:
                    await async_execute_db("UPDATE promo_codes SET activated_by_telegram_id = NULL WHERE activated_by_telegram_id IS NOT NULL", ())
                except Exception:
                    pass
                if has_invited_by:
                    try:
                        await async_execute_db("UPDATE users SET invited_by = NULL WHERE invited_by IS NOT NULL", ())
                    except Exception:
                        pass
                await async_execute_db("DELETE FROM users", ())
                result_message = f"Удалено пользователей из БД: {len(users)}<br>Удалено из XUI: {deleted_xui}<br>Ошибок XUI: {failed_xui}"
                if xui_errors:
                    result_message += "<br>Ошибки:<br>" + '<br>'.join(xui_errors)
            elif action == 'clear_payments':
                await async_execute_db("DELETE FROM payments", ())
                result_message = "Все платежи удалены."
            elif action == 'generate_fake_users':
                # Пакетная генерация пользователей с параллельным назначением подписок
                import os
                import asyncio
                from app_config import app_conf
                from web_admin.async_db import async_execute_db, async_execute_many
                try:
                    form = await request.form
                    count = int(form.get('fake_count', 100))
                    if count < 1 or count > 5000:
                        raise ValueError
                except Exception:
                    count = 100
                try:
                    days = int(form.get('fake_days', 10))
                    if days < 1 or days > 365:
                        raise ValueError
                except Exception:
                    days = 10

                # 1) Пакетно добавляем пользователей в таблицу users (INSERT OR IGNORE)
                base_id = 900000
                user_rows = [(base_id + i, f"fakeuser{base_id + i}") for i in range(1, count + 1)]
                await async_execute_many(
                    "INSERT OR IGNORE INTO users (telegram_id, username) VALUES (?, ?)",
                    user_rows
                )

                # 2) Параллельно выдаем подписки пакетами
                async def grant_all(ids: list[int]) -> tuple[int, int]:
                    from subscription_manager import grant_subscription
                    await app_conf.load_settings()
                    sem = asyncio.Semaphore(25)
                    created_local = 0
                    failed_local = 0

                    async def bound_grant(tid: int):
                        nonlocal created_local, failed_local
                        async with sem:
                            try:
                                res = await grant_subscription(tid, days)
                                if res and res.get('expiry_date'):
                                    created_local += 1
                                else:
                                    failed_local += 1
                            except Exception:
                                failed_local += 1

                    tasks = [asyncio.create_task(bound_grant(tid)) for tid, _ in user_rows]
                    await asyncio.gather(*tasks, return_exceptions=True)
                    return created_local, failed_local

                created, failed = await grant_all([tid for tid, _ in user_rows])
                result_message = f"Успешно создано {created} фейковых пользователей с подпиской на {days} дней.<br>Ошибок: {failed}"
            elif action == 'delete_users_empty_uuid':
                deleted_row = await async_query_db("SELECT COUNT(*) FROM users WHERE xui_client_uuid IS NULL OR xui_client_uuid = ''", (), one=True)
                deleted = deleted_row['COUNT(*)'] if deleted_row else 0
                await async_execute_db("DELETE FROM users WHERE xui_client_uuid IS NULL OR xui_client_uuid = ''", ())
                result_message = f"Удалено пользователей без UUID: {deleted}"
            elif action == 'delete_users_not_renewed_month':
                servers_row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
                servers_local = json.loads(dict(servers_row)['value']) if servers_row else []
                rows = await async_query_db(
                    """
                    SELECT telegram_id, xui_client_uuid, current_server_id FROM users 
                    WHERE subscription_end_date IS NOT NULL 
                      AND datetime(subscription_end_date) < datetime('now', '-30 days')
                    """,
                    ()
                )
                import asyncio
                from x_ui_manager import xui_manager_instance
                deleted_xui = 0
                failed_xui = 0
                for r in rows:
                    u = dict(r)
                    if u['xui_client_uuid'] and u['current_server_id']:
                        server = next((s for s in servers_local if s['id'] == u['current_server_id']), None)
                        if server:
                            try:
                                await xui_manager_instance.delete_xui_user(server, u['xui_client_uuid'])
                                deleted_xui += 1
                            except Exception:
                                failed_xui += 1
                await async_execute_db(
                    """
                    DELETE FROM users 
                    WHERE subscription_end_date IS NOT NULL 
                      AND datetime(subscription_end_date) < datetime('now', '-30 days')
                    """,
                    ()
                )
                result_message = f"Удалено просроченных >30 дней: {len(rows)} (из них удалено из XUI: {deleted_xui}, ошибок XUI: {failed_xui})"
        return await render_template('dev_tools.html', result_message=result_message, servers=servers)

    @admin_bp_instance.route('/dev_tools/db', methods=['GET', 'POST'])
    async def db_editor():
        tables_rows = await query_db_func("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")
        tables = [row['name'] for row in (tables_rows or [])]
        args = request.args
        table = args.get('table') or (tables[0] if tables else None)
        try:
            page = int(args.get('page') or 1)
        except Exception:
            page = 1
        per_page = 50
        message = None
        rows = []
        columns = []
        pk_columns = []
        schema = []
        total_rows = 0
        total_pages = 1
        if table:
            schema = await query_db_func(f"PRAGMA table_info({table})")
            columns = [col['name'] for col in (schema or [])]
            pk_columns = [col['name'] for col in (schema or []) if col.get('pk')]
            if request.method == 'POST':
                form = await request.form
                action = form.get('action')
                redirect_url = url_for('admin.db_editor', table=table, page=page)
                if action == 'delete':
                    where = ' AND '.join([f"{pk}= ?" for pk in pk_columns])
                    values = [form.get(f'pk_{pk}') for pk in pk_columns]
                    await execute_db_func(f"DELETE FROM {table} WHERE {where}", values)
                    await flash(f"Запись удалена из {table}.", 'success')
                    return redirect(redirect_url)
                elif action == 'edit':
                    set_expr = ', '.join([f"{col}=?" for col in columns])
                    values = [form.get(col) for col in columns]
                    where = ' AND '.join([f"{pk}= ?" for pk in pk_columns])
                    pk_values = [form.get(f'pk_{pk}') for pk in pk_columns]
                    await execute_db_func(f"UPDATE {table} SET {set_expr} WHERE {where}", values + pk_values)
                    await flash(f"Запись обновлена в {table}.", 'success')
                    return redirect(redirect_url)
                elif action == 'add':
                    cols = ', '.join(columns)
                    vals = ', '.join(['?']*len(columns))
                    values = [form.get(col) for col in columns]
                    await execute_db_func(f"INSERT INTO {table} ({cols}) VALUES ({vals})", values)
                    await flash(f"Добавлена новая запись в {table}.", 'success')
                    return redirect(redirect_url)
            total_row = await query_db_func(f"SELECT COUNT(*) FROM {table}", (), one=True)
            try:
                total_rows = int(total_row['COUNT(*)']) if total_row else 0
            except Exception:
                total_rows = 0
            total_pages = max(1, (total_rows + per_page - 1) // per_page)
            page = max(1, min(page, total_pages))
            offset = (page - 1) * per_page
            rows = await query_db_func(f"SELECT * FROM {table} LIMIT ? OFFSET ?", (per_page, offset))
            rows = [dict(row) for row in (rows or [])]
        return await render_template('db_editor.html', tables=tables, table=table, columns=columns, rows=rows, pk_columns=pk_columns, schema=schema, message=message, page=page, total_pages=total_pages, total_rows=total_rows)


