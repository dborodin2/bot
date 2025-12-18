from quart import Blueprint, render_template, request, redirect, url_for, flash, jsonify, current_app
from pytz import timezone as _tz
import json
import math
from datetime import datetime, timezone, timedelta
import concurrent.futures as _futures
import asyncio
import os
from urllib.parse import quote

# Импорты из проекта
from app_config import app_conf
import db_helpers
from x_ui_manager import xui_manager_instance
from tg_sender import send_telegram_message
from keyboards import get_back_to_main_keyboard
from subscription_manager import grant_subscription

# Кэши в памяти
# Simple in-memory caches (module-level)
_TRAFFIC_CACHE = {}  # telegram_id -> { 'data': dict, 'ts': int }
_TRAFFIC_CACHE_TTL_SECONDS = 60
_IPS_CACHE = {}      # f"{server_id}|{email}" -> { 'ips': list[str], 'ts': int }
_IPS_CACHE_TTL_SECONDS = 300


# Кэш online и индекс email
# Online snapshot cache (across requests)
_ONLINE_SNAPSHOT: dict = { 'ts': 0, 'server_emails': {}, 'emails_flat': [] }
_ONLINE_TTL_SECONDS = 300  # 5 минут вместо 10 секунд для фонового обновления
_EMAIL_INDEX_ENSURED = False

# Индекс по email (lower)
async def _ensure_email_index_async():
    global _EMAIL_INDEX_ENSURED
    if _EMAIL_INDEX_ENSURED:
        return
    try:
        from web_admin.async_db import async_execute_db
        await async_execute_db("CREATE INDEX IF NOT EXISTS idx_users_email_lower ON users(lower(xui_client_email))", ())
    except Exception:
        pass
    _EMAIL_INDEX_ENSURED = True

# Снимок online (TTL)
async def _get_online_snapshot(servers: list[dict]) -> dict:
    """Асинхронно собирает онлайн-емейлы по серверам с кэшем TTL.
    Использует кэш, если он свежий (TTL не истёк).
    """
    import time as _time
    now_ts = int(_time.time())
    cache_age = now_ts - int(_ONLINE_SNAPSHOT.get('ts', 0))
    if _ONLINE_SNAPSHOT.get('ts', 0) and cache_age <= _ONLINE_TTL_SECONDS:
        # Кэш свежий, используем его
        return _ONLINE_SNAPSHOT
    # Если кэш устарел, обновляем его
    from loguru import logger
    logger.debug(f"[ONLINE_SNAPSHOT] Кэш устарел (возраст: {cache_age}с), обновляем...")
    return await _refresh_online_snapshot(servers)

async def _refresh_online_snapshot(servers: list[dict]) -> dict:
    """Принудительно обновляет кэш онлайн пользователей, опрашивая все серверы."""
    import time as _time
    from loguru import logger
    now_ts = int(_time.time())
    if not servers:
        data = { 'ts': now_ts, 'server_emails': {}, 'emails_flat': [] }
        _ONLINE_SNAPSHOT.update(data)
        return _ONLINE_SNAPSHOT
    logger.debug(f"[ONLINE_SNAPSHOT] Обновление кэша для {len(servers)} серверов...")
    from x_ui_manager import xui_manager_instance as _xui
    async def _one(s):
        try:
            emails = await _xui.get_online_clients_emails(s)
            lst = [ (e or '').strip().lower() for e in (emails or []) if (e or '').strip() ]
            return s.get('id'), lst
        except Exception:
            return s.get('id'), []
    results = await asyncio.gather(*(_one(s) for s in servers), return_exceptions=False)
    server_map: dict[int, set[str]] = {}
    flat: set[str] = set()
    for sid, lst in results:
        if sid is None:
            continue
        try:
            sid_int = int(sid)
        except Exception:
            continue
        sset = set(lst or [])
        server_map[sid_int] = sset
        for e in sset:
            flat.add(e)
    _ONLINE_SNAPSHOT.update({ 'ts': now_ts, 'server_emails': server_map, 'emails_flat': list(flat) })
    logger.debug(f"[ONLINE_SNAPSHOT] Кэш обновлён: {len(flat)} уникальных онлайн email")
    return _ONLINE_SNAPSHOT


def _read_traffic_from_sqlite(db_path: str, email: str | None, client_uuid: str | None) -> tuple[int, int] | None:
    """Читает суммарный трафик (up, down) из x-ui.db, пытаясь найти подходящие таблицы/колонки.
    Возвращает (up_total, down_total) в байтах или None, если не найдено.
    """
    try:
        if not db_path or not os.path.exists(db_path) or os.path.getsize(db_path) <= 0:
            return None
        import sqlite3 as _sqlite3
        conn = _sqlite3.connect(db_path, timeout=5)
        try:
            cur = conn.cursor()
            cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = [r[0] for r in cur.fetchall()]
            if not tables:
                return None
            up_total = 0
            down_total = 0
            # Предпочтем таблицы, в имени которых есть traffic/client
            candidate_tables = [t for t in tables if ('traffic' in t.lower() or 'client' in t.lower())]
            if not candidate_tables:
                candidate_tables = tables
            for tname in candidate_tables:
                try:
                    cur.execute(f"PRAGMA table_info({tname})")
                    cols_info = cur.fetchall()
                    cols = [r[1].lower() for r in cols_info]
                    if not cols:
                        continue
                    email_cols = [c for c in cols if c in ('email','client_email','account','user')]
                    id_cols = [c for c in cols if c in ('id','clientid','client_id','uuid','client_uuid')]
                    up_cols = [c for c in cols if c in ('up','uplink','upload','sent')]
                    down_cols = [c for c in cols if c in ('down','downlink','download','recv')]
                    if not up_cols or not down_cols:
                        continue
                    where_clause = None
                    params: list = []
                    if email and email_cols:
                        where_clause = f"{email_cols[0]} = ?"
                        params = [email]
                    elif client_uuid and id_cols:
                        where_clause = f"{id_cols[0]} = ?"
                        params = [client_uuid]
                    else:
                        continue
                    q = (
                        f"SELECT COALESCE(SUM({up_cols[0]}),0), COALESCE(SUM({down_cols[0]}),0) "
                        f"FROM {tname} WHERE {where_clause}"
                    )
                    cur.execute(q, params)
                    row = cur.fetchone()
                    if row and (row[0] or row[1]):
                        try:
                            up_total += int(row[0] or 0)
                            down_total += int(row[1] or 0)
                        except Exception:
                            pass
                except Exception:
                    continue
            if up_total or down_total:
                return (up_total, down_total)
            return None
        finally:
            conn.close()
    except Exception:
        return None

def attach_user_routes(admin_bp_instance, query_db_func, execute_db_func):
    @admin_bp_instance.route('/users', methods=['GET', 'POST'])
    async def users_list():
        # Импортируем асинхронные обертки
        from web_admin.async_db import async_execute_db, async_query_db
        # Список пользователей: фильтры/онлайн/пагинация
        # Ensure email index once per process for fast online filtering
        try:
            await _ensure_email_index_async()
        except Exception:
            pass
        
        search_id = request.args.get('search_id', type=int)
        page = request.args.get('page', 1, type=int)
        per_page = 15
        offset = (page - 1) * per_page
        users_list_local = []
        total_users = 0
        # Фильтр по серверу
        filter_server_id = request.args.get('server_id', type=int)
        # Доп. фильтры
        expiring_3d = request.args.get('expiring_3d') in ('1', 'true', 'yes')
        inactive_only = request.args.get('inactive_only') in ('1', 'true', 'yes')
        empty_uuid_only = request.args.get('empty_uuid_only') in ('1', 'true', 'yes')
        min_referrals = request.args.get('min_referrals', type=int)
        paid_only = request.args.get('paid_only') in ('1', 'true', 'yes')
        new_24h_only = request.args.get('new_24h_only') in ('1', 'true', 'yes')
        top_traffic = request.args.get('top_traffic') in ('1', 'true', 'yes')
        servers_row_for_filter = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
        servers_for_filter = json.loads(dict(servers_row_for_filter)['value']) if servers_row_for_filter else []

        # Создание пользователя (админ)
        if request.method == 'POST':
            form = await request.form
            if form.get('action') == 'create_user_manual':
                try:
                    new_id = int(form.get('telegram_id') or 0)
                except Exception:
                    new_id = 0
                username_in = (form.get('username') or '').strip() or None
                sub_mode = (form.get('subscription_mode') or 'one').strip()
                try:
                    limit_ip_val = int(form.get('limit_ip') or 0)
                except Exception:
                    limit_ip_val = 0
                if not new_id or new_id <= 0:
                    await flash('Укажите корректный Telegram ID (целое число).', 'danger')
                    return redirect(url_for('admin.users_list'))
                try:
                    # Создаём/обновляем пользователя
                    await async_execute_db("INSERT OR IGNORE INTO users (telegram_id, username, created_at) VALUES (?, ?, datetime('now'))", (new_id, username_in))
                    if not username_in:
                        username_in = f"user{new_id}"
                    await async_execute_db("UPDATE users SET username = ? WHERE telegram_id = ?", (username_in, new_id))
                    await async_execute_db("UPDATE users SET subscription_mode = ?, limit_ip = ? WHERE telegram_id = ?", (sub_mode if sub_mode in ('one','multi') else 'one', limit_ip_val, new_id))
                    
                    try:
                        from subscription_manager import choose_best_server
                        # Дни подписки
                        try:
                            days_to_add = int(form.get('days_to_add') or 0)
                        except Exception:
                            days_to_add = 0
                        if days_to_add <= 0:
                            days_to_add = 30

                        async def _create_one():
                            from x_ui_manager import xui_manager_instance as _xui
                            server = await choose_best_server()
                            if not server:
                                return False, 'server_not_found'
                            server['limit_ip'] = limit_ip_val
                            res = await _xui.create_xui_user(
                                server_settings=server, telegram_id=new_id, days_valid=days_to_add, total_gb=0, limit_ip=limit_ip_val
                            )
                            if res and res.get('uuid'):
                                expiry_dt = datetime.fromtimestamp(res['expiry_timestamp_ms'] / 1000, tz=timezone.utc)
                                await db_helpers.update_user_subscription(
                                    telegram_id=new_id, xui_client_uuid=res['uuid'], xui_client_email=res['email'],
                                    subscription_end_date=expiry_dt, server_id=server['id'], is_trial=False, limit_ip=limit_ip_val
                                )
                                await db_helpers.update_user_subscription_mode(new_id, 'one')
                                return True, None
                            return False, 'xui_create_failed'

                        async def _create_multi():
                            from x_ui_manager import xui_manager_instance as _xui
                            from app_config import app_conf as _conf
                            try:
                                await _conf.load_settings()
                            except Exception:
                                pass
                            all_servers = _conf.get('xui_servers', []) or []
                            # Фолбэк: если конфиг пустой, читаем напрямую из БД
                            if not all_servers:
                                try:
                                    from web_admin.async_db import async_query_db
                                    row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
                                    import json as _json
                                    all_servers = _json.loads(row['value']) if row and row.get('value') else []
                                except Exception:
                                    all_servers = []
                            def _main_filter(s: dict) -> bool:
                                return (not s.get('is_location', False)) and (not s.get('exclude_from_auto', False)) and s.get('available_for_change', True)
                            main = await choose_best_server(filter_fn=_main_filter)
                            if not main:
                                # Фолбэк: берём первый сервер без is_location или просто первый
                                main = next((s for s in all_servers if not s.get('is_location', False)), None) or (all_servers[0] if all_servers else None)
                            if not main:
                                return False, 'main_server_not_found'
                            main['limit_ip'] = limit_ip_val
                            res = await _xui.create_xui_user(
                                server_settings=main, telegram_id=new_id, days_valid=days_to_add, total_gb=0, limit_ip=limit_ip_val
                            )
                            if not res or not res.get('uuid'):
                                return False, 'xui_create_failed'
                            expiry_dt = datetime.fromtimestamp(res['expiry_timestamp_ms'] / 1000, tz=timezone.utc)
                            await db_helpers.update_user_subscription(
                                telegram_id=new_id, xui_client_uuid=res['uuid'], xui_client_email=res['email'],
                                subscription_end_date=expiry_dt, server_id=main['id'], is_trial=False, limit_ip=limit_ip_val
                            )
                            await db_helpers.update_user_subscription_mode(new_id, 'multi')
                            # Копии на локациях
                            locs = [s for s in all_servers if s.get('is_location', False)]
                            tasks = []
                            for s in locs:
                                if s.get('id') == main.get('id'):
                                    continue
                                s['limit_ip'] = limit_ip_val
                                tasks.append(
                                    _xui.recreate_xui_user(s, {
                                        'uuid': res['uuid'], 'email': res['email'], 'expiry_timestamp_ms': res['expiry_timestamp_ms'],
                                        'telegram_id': new_id, 'limit_ip': limit_ip_val
                                    })
                                )
                            if tasks:
                                try:
                                    await asyncio.gather(*tasks, return_exceptions=True)
                                except Exception:
                                    pass
                            return True, None

                        async def _runner():
                            try:
                                from app_config import app_conf as _conf
                                await _conf.load_settings()
                            except Exception:
                                pass
                            return await (_create_multi() if sub_mode == 'multi' else _create_one())

                        ok, err = await _runner()
                        if ok:
                            await flash('Подписка создана в X-UI.', 'success')
                        else:
                            await flash(f'Пользователь создан, но подписка в X-UI не создана: {err}', 'warning')
                    except Exception as e:
                        await flash(f'Ошибка создания подписки в X-UI: {e}', 'warning')

                    await flash(f'Пользователь {new_id} создан/обновлён.', 'success')
                    return redirect(url_for('admin.user_details', telegram_id=new_id))
                except Exception as e:
                    await flash(f'Не удалось создать пользователя: {e}', 'danger')
                    return redirect(url_for('admin.users_list'))

        # Поиск по Telegram ID
        if search_id:
            columns = await async_query_db("PRAGMA table_info(users)", ())
            column_names = [col['name'] for col in columns]
            has_is_blocked = 'is_blocked' in column_names
            has_is_active = 'is_active' in column_names
            has_created_at = 'created_at' in column_names

            if has_is_blocked and has_is_active:
                user = await async_query_db("SELECT telegram_id, username, subscription_end_date, is_trial_used, current_server_id, xui_client_email, xui_client_uuid, COALESCE(limit_ip,0) as limit_ip, COALESCE(is_blocked, 0) as is_blocked, COALESCE(is_active, 0) as is_active FROM users WHERE telegram_id = ? AND COALESCE(is_blocked, 0) = 0", (search_id,), one=True)
            elif has_is_blocked and not has_is_active:
                user = await async_query_db("SELECT telegram_id, username, subscription_end_date, is_trial_used, current_server_id, xui_client_email, xui_client_uuid, COALESCE(limit_ip,0) as limit_ip, COALESCE(is_blocked, 0) as is_blocked, CASE WHEN subscription_end_date IS NOT NULL AND subscription_end_date > datetime('now') AND COALESCE(is_blocked,0)=0 THEN 1 ELSE 0 END as is_active FROM users WHERE telegram_id = ? AND COALESCE(is_blocked, 0) = 0", (search_id,), one=True)
            else:
                user = await async_query_db("SELECT telegram_id, username, subscription_end_date, is_trial_used, current_server_id, xui_client_email, xui_client_uuid, COALESCE(limit_ip,0) as limit_ip, 0 as is_blocked, CASE WHEN subscription_end_date IS NOT NULL AND subscription_end_date > datetime('now') THEN 1 ELSE 0 END as is_active FROM users WHERE telegram_id = ?", (search_id,), one=True)

            if user:
                user = dict(user)
                if user['subscription_end_date']:
                    try:
                        dt = datetime.fromisoformat(user['subscription_end_date'])
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        else:
                            dt = dt.astimezone(timezone.utc)
                        user['subscription_end_date'] = dt
                    except Exception:
                        user['subscription_end_date'] = None
                users_list_local = [user]
                total_users = 1

                # --- Собираем трафик для найденного пользователя (по всем бэкапам) ---
                traffic_totals_mb: dict[int, float] = {}
                try:
                    # Путь к web_admin/servers/ (на уровень выше от routes/)
                    base_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'servers')
                    db_paths: list[str] = []
                    if os.path.isdir(base_dir):
                        for entry in os.listdir(base_dir):
                            server_path = os.path.join(base_dir, entry)
                            if not os.path.isdir(server_path):
                                continue
                            db_path = os.path.join(server_path, 'x-ui.db')
                            if os.path.isfile(db_path):
                                db_paths.append(db_path)

                    email = (user.get('xui_client_email') or '').strip() or None
                    uuid = (user.get('xui_client_uuid') or '').strip() or None

                    def _work_one(path: str):
                        try:
                            res = _read_traffic_from_sqlite(path, email, uuid)
                            if not res:
                                return 0.0
                            up_b, down_b = res
                            return (float(up_b or 0) + float(down_b or 0)) / (1024 * 1024)
                        except Exception:
                            return 0.0

                    if db_paths:
                        with _futures.ThreadPoolExecutor(max_workers=min(8, len(db_paths))) as ex:
                            for inc in ex.map(_work_one, db_paths):
                                if inc:
                                    traffic_totals_mb[user['telegram_id']] = traffic_totals_mb.get(user['telegram_id'], 0.0) + inc
                    for k in list(traffic_totals_mb.keys()):
                        try:
                            traffic_totals_mb[k] = round(float(traffic_totals_mb[k]), 1)
                        except Exception:
                            traffic_totals_mb[k] = 0.0
                except Exception:
                    traffic_totals_mb = {}
            else:
                users_list_local = []
                total_users = 0
                traffic_totals_mb = {}
            total_pages = 1
        else:
            # Общий список с фильтрами
            columns = await async_query_db("PRAGMA table_info(users)", ())
            column_names = [col['name'] for col in columns]
            has_is_blocked = 'is_blocked' in column_names
            has_is_active = 'is_active' in column_names
            has_created_at = 'created_at' in column_names

            # Фильтр: только онлайн
            online_only = request.args.get('online_only') in ('1', 'true', 'yes')
            online_emails_list: list[str] = []
            online_snapshot: dict | None = None
            if online_only:
                try:
                    # Берём снапшот онлайн (с кэшем по TTL)
                    online_snapshot = await _get_online_snapshot(servers_for_filter or [])
                    online_emails_list = list(online_snapshot.get('emails_flat') or [])
                except Exception:
                    online_emails_list = []
                # Если никого онлайн, и фильтр включён — быстро отдадим пустой результат
                if not online_emails_list:
                    users_list_local = []
                    total_users = 0
                    return await render_template(
                        'users.html', users=users_list_local, page=page, total_pages=1, now=datetime.now(timezone.utc),
                        news_templates=await async_query_db("SELECT id, title, body, COALESCE(custom_btn_text,'') as custom_btn_text, COALESCE(custom_btn_url,'') as custom_btn_url FROM news_templates ORDER BY id DESC"),
                        servers=servers_for_filter, filter_server_id=filter_server_id,
                        expiring_3d=expiring_3d, inactive_only=inactive_only, empty_uuid_only=empty_uuid_only,
                        min_referrals=min_referrals, paid_only=paid_only, new_24h_only=new_24h_only, top_traffic=top_traffic,
                        traffic_totals_mb={}, online_map={}, online_only=online_only
                    )

            # Формируем ORDER BY: сначала новые за 24ч (если есть created_at), затем по сроку
            if has_created_at:
                order_by_sql = (
                    "CASE WHEN u.created_at IS NOT NULL AND datetime(u.created_at) >= datetime('now','-1 day') THEN 0 ELSE 1 END, "
                    "CASE WHEN u.subscription_end_date IS NULL THEN 1 ELSE 0 END, "
                    "u.subscription_end_date DESC, "
                    "u.telegram_id DESC"
                )
                order_by_sql = "".join(order_by_sql)
            else:
                order_by_sql = (
                    "CASE WHEN u.subscription_end_date IS NULL THEN 1 ELSE 0 END, "
                    "u.subscription_end_date DESC, "
                    "u.telegram_id DESC"
                )
                order_by_sql = "".join(order_by_sql)

            # Режим: топ по трафику (без LIMIT, потом сортируем и пагинация)
            if top_traffic:
                if has_is_blocked and has_is_active:
                    base_sql_all = (
                        """
                        SELECT u.telegram_id, u.username, u.subscription_end_date, u.is_trial_used, u.current_server_id,
                               u.xui_client_email, u.xui_client_uuid, COALESCE(u.limit_ip,0) as limit_ip,
                               COALESCE(u.is_blocked, 0) as is_blocked, COALESCE(u.is_active, 0) as is_active, COUNT(r.telegram_id) as referrals_count
                        FROM users u
                        LEFT JOIN users r ON u.telegram_id = r.invited_by
                        WHERE COALESCE(u.is_blocked, 0) = 0 {server_filter}
                        GROUP BY u.telegram_id, u.username, u.subscription_end_date, u.is_trial_used, u.current_server_id, u.xui_client_email, u.xui_client_uuid, u.limit_ip, u.is_blocked, u.is_active
                        {having_clause}
                        """
                    )
                elif has_is_blocked and not has_is_active:
                    base_sql_all = (
                        """
                        SELECT u.telegram_id, u.username, u.subscription_end_date, u.is_trial_used, u.current_server_id,
                               u.xui_client_email, u.xui_client_uuid,
                               COALESCE(u.is_blocked, 0) as is_blocked,
                               CASE WHEN u.subscription_end_date IS NOT NULL AND u.subscription_end_date > datetime('now') AND COALESCE(u.is_blocked,0)=0 THEN 1 ELSE 0 END as is_active,
                               COUNT(r.telegram_id) as referrals_count,
                               COALESCE(u.limit_ip,0) as limit_ip
                        FROM users u
                        LEFT JOIN users r ON u.telegram_id = r.invited_by
                        WHERE COALESCE(u.is_blocked, 0) = 0 {server_filter}
                        GROUP BY u.telegram_id, u.username, u.subscription_end_date, u.is_trial_used, u.current_server_id, u.xui_client_email, u.xui_client_uuid, u.limit_ip, u.is_blocked
                        {having_clause}
                        """
                    )
                else:
                    base_sql_all = (
                        """
                        SELECT u.telegram_id, u.username, u.subscription_end_date, u.is_trial_used, u.current_server_id,
                               u.xui_client_email, u.xui_client_uuid,
                               0 as is_blocked,
                               CASE WHEN u.subscription_end_date IS NOT NULL AND u.subscription_end_date > datetime('now') THEN 1 ELSE 0 END as is_active,
                               COUNT(r.telegram_id) as referrals_count,
                               COALESCE(u.limit_ip,0) as limit_ip
                        FROM users u
                        LEFT JOIN users r ON u.telegram_id = r.invited_by
                        {where_clause}
                        GROUP BY u.telegram_id, u.username, u.subscription_end_date, u.is_trial_used, u.current_server_id, u.xui_client_email, u.xui_client_uuid, u.limit_ip
                        {having_clause}
                        """
                    )

                where_parts = []
                params_all: list = []
                if filter_server_id:
                    where_parts.append("AND u.current_server_id = ?" if 'WHERE' not in base_sql_all else "AND u.current_server_id = ?")
                    params_all.append(filter_server_id)
                if expiring_3d:
                    where_parts.append("AND u.subscription_end_date IS NOT NULL AND u.subscription_end_date <= datetime('now','+3 days') AND u.subscription_end_date > datetime('now')")
                if empty_uuid_only:
                    where_parts.append("AND (u.xui_client_uuid IS NULL OR u.xui_client_uuid = '')")
                if inactive_only:
                    if has_is_active:
                        where_parts.append("AND COALESCE(u.is_active, 0) = 0")
                    else:
                        where_parts.append("AND (u.subscription_end_date IS NULL OR u.subscription_end_date <= datetime('now'))")
                if paid_only:
                    where_parts.append("AND EXISTS (SELECT 1 FROM payments p WHERE p.telegram_id = u.telegram_id AND p.status = 'succeeded')")
                if new_24h_only:
                    where_parts.append("AND u.created_at IS NOT NULL AND datetime(u.created_at) >= datetime('now','-1 day')")
                having_sql = " HAVING COUNT(r.telegram_id) >= ?" if (min_referrals is not None and min_referrals > 0) else ""
                if min_referrals is not None and min_referrals > 0:
                    params_all.append(min_referrals)

                if 'WHERE' in base_sql_all:
                    users_all = await async_query_db(base_sql_all.format(where_clause=("WHERE "+" ".join(where_parts)) if where_parts else "", having_clause=having_sql, server_filter=""), tuple(params_all))
                else:
                    users_all = await async_query_db(base_sql_all.format(server_filter=" ".join(where_parts), having_clause=having_sql), tuple(params_all))

                users_all_local = []
                for user in users_all:
                    u = dict(user)
                    if u.get('subscription_end_date'):
                        try:
                            dt = datetime.fromisoformat(u['subscription_end_date'])
                            if dt.tzinfo is None:
                                dt = dt.replace(tzinfo=timezone.utc)
                            else:
                                dt = dt.astimezone(timezone.utc)
                            u['subscription_end_date'] = dt
                        except Exception:
                            u['subscription_end_date'] = None
                    users_all_local.append(u)

                # Фильтрация по онлайн (после выборки)
                if online_only and online_emails_list:
                    users_all_local = [u for u in users_all_local if (u.get('xui_client_email') or '').strip().lower() in online_emails_list]

                # Суммарный трафик: агрегатор
                traffic_totals_mb: dict[int, float] = {}
                try:
                    import sqlite3
                    # Путь к web_admin/servers/traffic_agg.db (на уровень выше от routes/)
                    agg_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'servers', 'traffic_agg.db')
                    if os.path.isfile(agg_path):
                        conn = sqlite3.connect(agg_path, timeout=5)
                        try:
                            cur = conn.cursor()
                            tids = [int(u.get('telegram_id')) for u in users_all_local if u.get('telegram_id')]
                            for i in range(0, len(tids), 500):
                                chunk = tids[i:i+500]
                                placeholders = ','.join(['?'] * len(chunk))
                                rows = cur.execute(f"SELECT telegram_id, total_mb FROM traffic_totals WHERE telegram_id IN ({placeholders})", tuple(chunk)).fetchall()
                                for tid, mb in rows or []:
                                    traffic_totals_mb[int(tid)] = round(float(mb or 0.0), 1)
                        finally:
                            conn.close()
                except Exception:
                    traffic_totals_mb = {}

                # Сортировка по трафику (desc), затем по дате окончания (desc), затем telegram_id desc
                def _sort_key(u: dict):
                    total = traffic_totals_mb.get(int(u.get('telegram_id')), 0.0)
                    dt = u.get('subscription_end_date')
                    try:
                        ts = int(dt.timestamp()) if dt else 0
                    except Exception:
                        ts = 0
                    try:
                        tid = int(u.get('telegram_id') or 0)
                    except Exception:
                        tid = 0
                    return (-total, -ts, -tid)

                users_all_local.sort(key=_sort_key)
                total_users = len(users_all_local)
                total_pages = (total_users + per_page - 1) // per_page
                start = offset
                end = offset + per_page
                users_list_local = users_all_local[start:end]

                # Присваиваем traffic_totals_mb вычисленный глобально (шаблон читает по users_list_local)
                pass

            elif has_is_blocked and has_is_active:
                base_sql = (
                    """
                    SELECT u.telegram_id, u.username, u.subscription_end_date, u.is_trial_used, u.current_server_id,
                           u.xui_client_email as xui_client_email, COALESCE(u.limit_ip,0) as limit_ip,
                           COALESCE(u.is_blocked, 0) as is_blocked, COALESCE(u.is_active, 0) as is_active, COUNT(r.telegram_id) as referrals_count
                    FROM users u
                    LEFT JOIN users r ON u.telegram_id = r.invited_by
                    WHERE COALESCE(u.is_blocked, 0) = 0 {server_filter}
                    GROUP BY u.telegram_id, u.username, u.subscription_end_date, u.is_trial_used, u.current_server_id, u.xui_client_email, u.limit_ip, u.is_blocked, u.is_active
                    {having_clause}
                    ORDER BY {order_by_sql}
                    LIMIT ? OFFSET ?
                    """
                )
                where_parts = []
                params: list = []
                if filter_server_id:
                    where_parts.append("AND u.current_server_id = ?")
                    params.append(filter_server_id)
                if expiring_3d:
                    where_parts.append("AND u.subscription_end_date IS NOT NULL AND u.subscription_end_date <= datetime('now','+3 days') AND u.subscription_end_date > datetime('now')")
                if empty_uuid_only:
                    where_parts.append("AND (u.xui_client_uuid IS NULL OR u.xui_client_uuid = '')")
                if inactive_only:
                    where_parts.append("AND COALESCE(u.is_active, 0) = 0")
                if paid_only:
                    where_parts.append("AND EXISTS (SELECT 1 FROM payments p WHERE p.telegram_id = u.telegram_id AND p.status = 'succeeded')")
                if new_24h_only:
                    where_parts.append("AND u.created_at IS NOT NULL AND datetime(u.created_at) >= datetime('now','-1 day')")
                if online_only and online_emails_list:
                    placeholders = ','.join(['?'] * len(online_emails_list))
                    where_parts.append(f"AND lower(u.xui_client_email) IN ({placeholders})")
                    params.extend(online_emails_list)
                having_sql = " HAVING COUNT(r.telegram_id) >= ?" if (min_referrals is not None and min_referrals > 0) else ""
                if min_referrals is not None and min_referrals > 0:
                    params.append(min_referrals)
                users = await async_query_db(base_sql.format(server_filter=" ".join(where_parts), having_clause=having_sql, order_by_sql=order_by_sql), tuple(params + [per_page, offset]))
            elif has_is_blocked and not has_is_active:
                base_sql = (
                    """
                    SELECT u.telegram_id, u.username, u.subscription_end_date, u.is_trial_used, u.current_server_id,
                           u.xui_client_email as xui_client_email,
                           COALESCE(u.is_blocked, 0) as is_blocked,
                           CASE WHEN u.subscription_end_date IS NOT NULL AND u.subscription_end_date > datetime('now') AND COALESCE(u.is_blocked,0)=0 THEN 1 ELSE 0 END as is_active,
                           COUNT(r.telegram_id) as referrals_count,
                           COALESCE(u.limit_ip,0) as limit_ip
                    FROM users u
                    LEFT JOIN users r ON u.telegram_id = r.invited_by
                    WHERE COALESCE(u.is_blocked, 0) = 0 {server_filter}
                    GROUP BY u.telegram_id, u.username, u.subscription_end_date, u.is_trial_used, u.current_server_id, u.xui_client_email, u.limit_ip, u.is_blocked
                    {having_clause}
                    ORDER BY {order_by_sql}
                    LIMIT ? OFFSET ?
                    """
                )
                where_parts = []
                params = []
                if filter_server_id:
                    where_parts.append("AND u.current_server_id = ?")
                    params.append(filter_server_id)
                if expiring_3d:
                    where_parts.append("AND u.subscription_end_date IS NOT NULL AND u.subscription_end_date <= datetime('now','+3 days') AND u.subscription_end_date > datetime('now')")
                if empty_uuid_only:
                    where_parts.append("AND (u.xui_client_uuid IS NULL OR u.xui_client_uuid = '')")
                if inactive_only:
                    # активность вычисляется по дате окончания
                    where_parts.append("AND (u.subscription_end_date IS NULL OR u.subscription_end_date <= datetime('now'))")
                if paid_only:
                    where_parts.append("AND EXISTS (SELECT 1 FROM payments p WHERE p.telegram_id = u.telegram_id AND p.status = 'succeeded')")
                if new_24h_only:
                    where_parts.append("AND u.created_at IS NOT NULL AND datetime(u.created_at) >= datetime('now','-1 day')")
                if online_only and online_emails_list:
                    placeholders = ','.join(['?'] * len(online_emails_list))
                    where_parts.append(f"AND lower(u.xui_client_email) IN ({placeholders})")
                    params.extend(online_emails_list)
                having_sql = " HAVING COUNT(r.telegram_id) >= ?" if (min_referrals is not None and min_referrals > 0) else ""
                if min_referrals is not None and min_referrals > 0:
                    params.append(min_referrals)
                users = await async_query_db(base_sql.format(server_filter=" ".join(where_parts), having_clause=having_sql, order_by_sql=order_by_sql), tuple(params + [per_page, offset]))
            else:
                base_sql = (
                    """
                    SELECT u.telegram_id, u.username, u.subscription_end_date, u.is_trial_used, u.current_server_id,
                           u.xui_client_email as xui_client_email,
                           0 as is_blocked,
                           CASE WHEN u.subscription_end_date IS NOT NULL AND u.subscription_end_date > datetime('now') THEN 1 ELSE 0 END as is_active,
                           COUNT(r.telegram_id) as referrals_count,
                           COALESCE(u.limit_ip,0) as limit_ip
                    FROM users u
                    LEFT JOIN users r ON u.telegram_id = r.invited_by
                    {where_clause}
                    GROUP BY u.telegram_id, u.username, u.subscription_end_date, u.is_trial_used, u.current_server_id, u.xui_client_email, u.limit_ip
                    {having_clause}
                    ORDER BY {order_by_sql}
                    LIMIT ? OFFSET ?
                    """
                )
                where_parts = []
                params = []
                if filter_server_id:
                    where_parts.append("u.current_server_id = ?")
                    params.append(filter_server_id)
                if expiring_3d:
                    where_parts.append("u.subscription_end_date IS NOT NULL AND u.subscription_end_date <= datetime('now','+3 days') AND u.subscription_end_date > datetime('now')")
                if empty_uuid_only:
                    where_parts.append("(u.xui_client_uuid IS NULL OR u.xui_client_uuid = '')")
                if inactive_only:
                    where_parts.append("(u.subscription_end_date IS NULL OR u.subscription_end_date <= datetime('now'))")
                if paid_only:
                    where_parts.append("EXISTS (SELECT 1 FROM payments p WHERE p.telegram_id = u.telegram_id AND p.status = 'succeeded')")
                if new_24h_only:
                    where_parts.append("u.created_at IS NOT NULL AND datetime(u.created_at) >= datetime('now','-1 day')")
                if online_only and online_emails_list:
                    placeholders = ','.join(['?'] * len(online_emails_list))
                    where_parts.append(f"lower(u.xui_client_email) IN ({placeholders})")
                    params.extend(online_emails_list)
                where_sql = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""
                having_sql = " HAVING COUNT(r.telegram_id) >= ?" if (min_referrals is not None and min_referrals > 0) else ""
                if min_referrals is not None and min_referrals > 0:
                    params.append(min_referrals)
                users = await async_query_db(base_sql.format(where_clause=where_sql, having_clause=having_sql, order_by_sql=order_by_sql), tuple(params + [per_page, offset]))

            # Если включён режим top_traffic, список users_list_local уже сформирован выше,
            # поэтому предотвращаем дальнейшую обработку пустого 'users' (UnboundLocalError)
            if top_traffic:
                users = []

            for user in users:
                user = dict(user)
                if user['subscription_end_date']:
                    try:
                        dt = datetime.fromisoformat(user['subscription_end_date'])
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        else:
                            dt = dt.astimezone(timezone.utc)
                        user['subscription_end_date'] = dt
                    except Exception:
                        user['subscription_end_date'] = None
                users_list_local.append(user)

            # Подсчёт total с теми же условиями через подзапрос
            async def count_with(sql_no_limit: str, params_no_limit: tuple) -> int:
                row = await async_query_db(f"SELECT COUNT(*) as c FROM ({sql_no_limit}) t", params_no_limit, one=True)
                return row['c'] if row and 'c' in row.keys() else 0

            if has_is_blocked and has_is_active:
                count_sql = (
                    """
                    SELECT u.telegram_id
                    FROM users u
                    LEFT JOIN users r ON u.telegram_id = r.invited_by
                    WHERE COALESCE(u.is_blocked, 0) = 0 {server_filter}
                    GROUP BY u.telegram_id, u.username, u.subscription_end_date, u.is_trial_used, u.current_server_id, u.is_blocked, u.is_active
                    {having_clause}
                    """
                )
                where_parts = []
                params = []
                if filter_server_id:
                    where_parts.append("AND u.current_server_id = ?")
                    params.append(filter_server_id)
                if expiring_3d:
                    where_parts.append("AND u.subscription_end_date IS NOT NULL AND u.subscription_end_date <= datetime('now','+3 days') AND u.subscription_end_date > datetime('now')")
                if empty_uuid_only:
                    where_parts.append("AND (u.xui_client_uuid IS NULL OR u.xui_client_uuid = '')")
                if inactive_only:
                    where_parts.append("AND COALESCE(u.is_active, 0) = 0")
                if paid_only:
                    where_parts.append("AND EXISTS (SELECT 1 FROM payments p WHERE p.telegram_id = u.telegram_id AND p.status = 'succeeded')")
                if new_24h_only:
                    where_parts.append("AND u.created_at IS NOT NULL AND datetime(u.created_at) >= datetime('now','-1 day')")
                if online_only and online_emails_list:
                    placeholders = ','.join(['?'] * len(online_emails_list))
                    where_parts.append(f"AND lower(u.xui_client_email) IN ({placeholders})")
                    params.extend(online_emails_list)
                having_sql = " HAVING COUNT(r.telegram_id) >= ?" if (min_referrals is not None and min_referrals > 0) else ""
                if min_referrals is not None and min_referrals > 0:
                    params.append(min_referrals)
                total_users = await count_with(count_sql.format(server_filter=" ".join(where_parts), having_clause=having_sql), tuple(params))
            elif has_is_blocked and not has_is_active:
                count_sql = (
                    """
                    SELECT u.telegram_id
                    FROM users u
                    LEFT JOIN users r ON u.telegram_id = r.invited_by
                    WHERE COALESCE(u.is_blocked, 0) = 0 {server_filter}
                    GROUP BY u.telegram_id, u.username, u.subscription_end_date, u.is_trial_used, u.current_server_id, u.is_blocked
                    {having_clause}
                    """
                )
                where_parts = []
                params = []
                if filter_server_id:
                    where_parts.append("AND u.current_server_id = ?")
                    params.append(filter_server_id)
                if expiring_3d:
                    where_parts.append("AND u.subscription_end_date IS NOT NULL AND u.subscription_end_date <= datetime('now','+3 days') AND u.subscription_end_date > datetime('now')")
                if empty_uuid_only:
                    where_parts.append("AND (u.xui_client_uuid IS NULL OR u.xui_client_uuid = '')")
                if inactive_only:
                    where_parts.append("AND (u.subscription_end_date IS NULL OR u.subscription_end_date <= datetime('now'))")
                if paid_only:
                    where_parts.append("AND EXISTS (SELECT 1 FROM payments p WHERE p.telegram_id = u.telegram_id AND p.status = 'succeeded')")
                if new_24h_only:
                    where_parts.append("AND u.created_at IS NOT NULL AND datetime(u.created_at) >= datetime('now','-1 day')")
                if online_only and online_emails_list:
                    placeholders = ','.join(['?'] * len(online_emails_list))
                    where_parts.append(f"AND lower(u.xui_client_email) IN ({placeholders})")
                    params.extend(online_emails_list)
                having_sql = " HAVING COUNT(r.telegram_id) >= ?" if (min_referrals is not None and min_referrals > 0) else ""
                if min_referrals is not None and min_referrals > 0:
                    params.append(min_referrals)
                total_users = await count_with(count_sql.format(server_filter=" ".join(where_parts), having_clause=having_sql), tuple(params))
            else:
                count_sql = (
                    """
                    SELECT u.telegram_id
                    FROM users u
                    LEFT JOIN users r ON u.telegram_id = r.invited_by
                    {where_clause}
                    GROUP BY u.telegram_id, u.username, u.subscription_end_date, u.is_trial_used, u.current_server_id
                    {having_clause}
                    """
                )
                where_parts = []
                params = []
                if filter_server_id:
                    where_parts.append("u.current_server_id = ?")
                    params.append(filter_server_id)
                if expiring_3d:
                    where_parts.append("u.subscription_end_date IS NOT NULL AND u.subscription_end_date <= datetime('now','+3 days') AND u.subscription_end_date > datetime('now')")
                if empty_uuid_only:
                    where_parts.append("(u.xui_client_uuid IS NULL OR u.xui_client_uuid = '')")
                if inactive_only:
                    where_parts.append("(u.subscription_end_date IS NULL OR u.subscription_end_date <= datetime('now'))")
                if paid_only:
                    where_parts.append("EXISTS (SELECT 1 FROM payments p WHERE p.telegram_id = u.telegram_id AND p.status = 'succeeded')")
                if new_24h_only:
                    where_parts.append("u.created_at IS NOT NULL AND datetime(u.created_at) >= datetime('now','-1 day')")
                if online_only and online_emails_list:
                    placeholders = ','.join(['?'] * len(online_emails_list))
                    where_parts.append(f"lower(u.xui_client_email) IN ({placeholders})")
                    params.extend(online_emails_list)
                where_sql = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""
                having_sql = " HAVING COUNT(r.telegram_id) >= ?" if (min_referrals is not None and min_referrals > 0) else ""
                if min_referrals is not None and min_referrals > 0:
                    params.append(min_referrals)
                total_users = await count_with(count_sql.format(where_clause=where_sql, having_clause=having_sql), tuple(params))
                total_users = await count_with(count_sql.format(where_clause=where_sql, having_clause=having_sql), tuple(params))
            total_pages = (total_users + per_page - 1) // per_page

        now = datetime.now(timezone.utc)
        # Шаблоны новостей вместе с полями кастомной кнопки
        try:
            news_templates = await async_query_db("SELECT id, title, body, COALESCE(custom_btn_text,'') as custom_btn_text, COALESCE(custom_btn_url,'') as custom_btn_url FROM news_templates ORDER BY id DESC")
        except Exception:
            news_templates = await async_query_db("SELECT id, title, body FROM news_templates ORDER BY id DESC")
        # --- Читаем суммарный трафик из агрегатора (если доступен) ---
        traffic_totals_mb: dict[int, float] = {}
        try:
            import sqlite3
            # Путь к web_admin/servers/traffic_agg.db (на уровень выше от routes/)
            agg_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'servers', 'traffic_agg.db')
            if os.path.isfile(agg_path):
                conn = sqlite3.connect(agg_path, timeout=5)
                try:
                    cur = conn.cursor()
                    tids = [int(u.get('telegram_id')) for u in users_list_local if u.get('telegram_id')]
                    # chunked IN
                    for i in range(0, len(tids), 500):
                        chunk = tids[i:i+500]
                        placeholders = ','.join(['?'] * len(chunk))
                        rows = cur.execute(f"SELECT telegram_id, total_mb FROM traffic_totals WHERE telegram_id IN ({placeholders})", tuple(chunk)).fetchall()
                        for tid, mb in rows or []:
                            traffic_totals_mb[int(tid)] = round(float(mb or 0.0), 1)
                finally:
                    conn.close()
        except Exception:
            traffic_totals_mb = {}

        # Онлайн‑карта: email → ID серверов
        online_map: dict[int, list[int]] = {}
        try:
            # Берём снапшот с TTL, чтобы не дёргать X-UI на каждой странице
            # Если кэш свежий (заполнен при старте), запросов к серверам не будет
            online_snapshot_data = await _get_online_snapshot(servers_for_filter or [])
            server_emails = online_snapshot_data.get('server_emails') or {}
            if server_emails and users_list_local:
                for u in users_list_local:
                    try:
                        email = (u.get('xui_client_email') or '').strip().lower()
                        if not email:
                            continue
                        sids = [sid for sid, ems in server_emails.items() if email in (ems or set())]
                        if sids:
                            online_map[int(u['telegram_id'])] = sids
                    except Exception:
                        continue
        except Exception:
            online_map = {}
        
        # Проверка превышения лимита IP для онлайн пользователей
        # Добавляем флаг exceeds_limit_ip для каждого пользователя
        for u in users_list_local:
            u['exceeds_limit_ip'] = False
            try:
                telegram_id = int(u.get('telegram_id', 0))
                limit_ip = int(u.get('limit_ip', 0) or 0)
                online_server_ids = online_map.get(telegram_id, [])
                
                # Если пользователь онлайн и количество серверов превышает лимит
                if online_server_ids and limit_ip > 0 and len(online_server_ids) > limit_ip:
                    u['exceeds_limit_ip'] = True
            except Exception:
                pass

        # Рендер страницы
        return await render_template(
            'users.html',
            users=users_list_local,
            page=page,
            total_pages=total_pages,
            now=now,
            news_templates=news_templates,
            servers=servers_for_filter,
            filter_server_id=filter_server_id,
            expiring_3d=expiring_3d,
            inactive_only=inactive_only,
            empty_uuid_only=empty_uuid_only,
            min_referrals=min_referrals,
            paid_only=paid_only,
            new_24h_only=new_24h_only,
            top_traffic=top_traffic,
            traffic_totals_mb=traffic_totals_mb,
            online_map=online_map,
        )

    # Профиль пользователя
    @admin_bp_instance.route('/users/<int:telegram_id>', methods=['GET', 'POST'])
    async def user_details(telegram_id):
        from web_admin.async_db import async_execute_db, async_query_db
        
        if request.method == 'POST':
            form = await request.form
            notified_expiring = 1 if 'notified_expiring' in form else 0
            notified_expired = 1 if 'notified_expired' in form else 0
            await async_execute_db(
                "UPDATE users SET notified_expiring = ?, notified_expired = ? WHERE telegram_id = ?",
                (notified_expiring, notified_expired, telegram_id)
            )
            await flash('Статусы уведомлений обновлены.', 'success')
            return redirect(url_for('admin.user_details', telegram_id=telegram_id))

        columns = await async_query_db("PRAGMA table_info(users)", ())
        column_names = [col['name'] for col in columns]
        has_is_blocked = 'is_blocked' in column_names

        if has_is_blocked:
            user = await async_query_db("SELECT *, COALESCE(subscription_mode, 'one') as subscription_mode, COALESCE(is_blocked, 0) as is_blocked FROM users WHERE telegram_id = ?", (telegram_id,), one=True)
        else:
            user = await async_query_db("SELECT *, COALESCE(subscription_mode, 'one') as subscription_mode, 0 as is_blocked FROM users WHERE telegram_id = ?", (telegram_id,), one=True)
        if not user:
            await flash(f'Пользователь с ID {telegram_id} не найден.', 'danger')
            return redirect(url_for('admin.users_list'))

        payments = await async_query_db("SELECT * FROM payments WHERE telegram_id = ? ORDER BY created_at DESC", (telegram_id,))
        # Показываем активированные промокоды из новой таблицы redemptions (совместимо со старой схемой)
        promo = await async_query_db("SELECT code, used_at FROM promo_redemptions WHERE telegram_id = ? ORDER BY used_at DESC", (telegram_id,))
        servers_row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
        servers = json.loads(dict(servers_row)['value']) if servers_row else []
        # Загружаем включённые скрытые сервера для пользователя
        try:
            enabled_rows = await async_query_db("SELECT server_id FROM user_enabled_servers WHERE telegram_id = ?", (telegram_id,))
            user_enabled_server_ids = {int(r['server_id']) for r in (enabled_rows or [])}
        except Exception:
            user_enabled_server_ids = set()
        hidden_servers = [s for s in servers if s.get('hidden_by_default')]

        user = dict(user)
        # Build connect page link: connect_page_url/sub/<uuid>
        connect_page_link = None
        happ_redirect_link = None
        v2raytun_redirect_link = None
        try:
            row = await async_query_db("SELECT value FROM settings WHERE key = 'connect_page_url'", (), one=True)
            base = (row['value'].strip() if row and row['value'] else '')
            uuid = (user.get('xui_client_uuid') or '').strip()
            if base and uuid:
                base = base.rstrip('/')
                connect_page_link = f"{base}/sub/{uuid}"
                # Формируем redirect ссылки для приложений
                try:
                    sub_url = connect_page_link
                    happ_redirect_link = f"{base}/redirect_app?target={quote(f'happ://add/{sub_url}', safe='')}"
                    v2raytun_redirect_link = f"{base}/redirect_app?target={quote(f'v2raytun://import/{sub_url}', safe='')}"
                except Exception:
                    happ_redirect_link = None
                    v2raytun_redirect_link = None
        except Exception:
            connect_page_link = None
            happ_redirect_link = None
            v2raytun_redirect_link = None
        
        # Конвертируем дату окончания подписки в объект datetime
        if user.get('subscription_end_date'):
            try:
                current_app.logger.info(f"DEBUG: Конвертируем дату {user['subscription_end_date']} для пользователя {telegram_id}")
                dt = datetime.fromisoformat(user['subscription_end_date'])
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                else:
                    dt = dt.astimezone(timezone.utc)
                user['subscription_end_date'] = dt
                current_app.logger.info(f"DEBUG: Дата успешно сконвертирована: {dt}")
            except Exception as e:
                current_app.logger.error(f"DEBUG: Ошибка конвертации даты для пользователя {telegram_id}: {e}")
                user['subscription_end_date'] = None
        else:
            current_app.logger.info(f"DEBUG: У пользователя {telegram_id} нет даты окончания подписки")
        
        invited_by = user['invited_by'] if 'invited_by' in user.keys() else None
        inviter = None
        if invited_by:
            inviter = await async_query_db("SELECT telegram_id, username FROM users WHERE telegram_id = ?", (invited_by,), one=True)
        referrals = await async_query_db("SELECT telegram_id, username FROM users WHERE invited_by = ?", (telegram_id,))

        # Получаем информацию о бонусах для каждого приглашенного
        referral_bonuses = {}
        if referrals:
            referrals_ids = [r['telegram_id'] for r in referrals if r and r.get('telegram_id')]
            if referrals_ids:
                placeholders = ",".join(["?"] * len(referrals_ids))
                bonus_rows = await async_query_db(
                    f"SELECT invited_user_id, bonus_type FROM referral_payment_bonus WHERE ref_user_id = ? AND invited_user_id IN ({placeholders})",
                    (telegram_id,) + tuple(referrals_ids)
                )
                for bonus_row in (bonus_rows or []):
                    invited_id = bonus_row['invited_user_id']
                    bonus_type = bonus_row['bonus_type']
                    if invited_id not in referral_bonuses:
                        referral_bonuses[invited_id] = {'join': False, 'payment': False}
                    referral_bonuses[invited_id][bonus_type] = True

        # Referral analytics
        referrals_list = [row['telegram_id'] for row in (referrals or []) if row and row.get('telegram_id')]
        ref_stats = { 'count': len(referrals_list), 'by_currency': [] }
        if referrals_list:
            placeholders = ",".join(["?"] * len(referrals_list))
            rows = await async_query_db(
                f"SELECT currency, COUNT(*) as cnt, SUM(amount) as total FROM payments WHERE status = 'succeeded' AND telegram_id IN ({placeholders}) GROUP BY currency",
                tuple(referrals_list)
            )
            for r in rows or []:
                ref_stats['by_currency'].append({
                    'currency': r['currency'] or 'N/A',
                    'count': int(r['cnt'] or 0),
                    'total': float(r['total'] or 0)
                })

        # Трафик грузим лениво на клиенте через отдельный эндпоинт
        traffic_stats = None
        multi_traffic_stats = None

        # Текущее время для отладочной информации
        now = datetime.now(timezone.utc)

        # Индивидуальные VLESS ссылки для пользователя
        try:
            overrides = await async_query_db(
                "SELECT id, vless_link, expires_at_utc, created_at_utc, updated_at_utc FROM user_vless_overrides WHERE telegram_id = ? ORDER BY expires_at_utc ASC",
                (telegram_id,)
            )
        except Exception:
            overrides = []

        return await render_template(
            'user_details.html',
            user=user,
            payments=payments,
            promo=promo,
            servers=servers,
            hidden_servers=hidden_servers,
            user_enabled_server_ids=user_enabled_server_ids,
            inviter=inviter,
            referrals=referrals,
            referral_bonuses=referral_bonuses,
            ref_stats=ref_stats,
            traffic_stats=traffic_stats,
            multi_traffic_stats=multi_traffic_stats,
            now=now,
            vless_overrides=overrides,
            connect_page_link=connect_page_link,
            happ_redirect_link=happ_redirect_link,
            v2raytun_redirect_link=v2raytun_redirect_link
        )

    @admin_bp_instance.route('/users/<int:telegram_id>/hidden_servers', methods=['POST'])
    
    async def save_user_hidden_servers(telegram_id):
        from web_admin.async_db import async_execute_db
        try:
            form = await request.form
            selected = form.getlist('hidden_server_ids[]')
            selected_ids = set()
            for x in (selected or []):
                try:
                    selected_ids.add(int(x))
                except Exception:
                    continue
            # перезаписываем выбор: удаляем старые и вставляем новые
            try:
                await async_execute_db("DELETE FROM user_enabled_servers WHERE telegram_id = ?", (telegram_id,))
            except Exception:
                pass
            for sid in selected_ids:
                try:
                    await async_execute_db("INSERT OR IGNORE INTO user_enabled_servers (telegram_id, server_id) VALUES (?,?)", (telegram_id, sid))
                except Exception:
                    continue
            await flash('Скрытые сервера обновлены для пользователя.', 'success')
        except Exception as e:
            await flash(f'Ошибка сохранения скрытых серверов: {e}', 'danger')
        return redirect(url_for('admin.user_details', telegram_id=telegram_id))

    # JSON: трафик/онлайн
    @admin_bp_instance.route('/users/<int:telegram_id>/traffic', methods=['GET'])
    
    async def user_traffic(telegram_id):
        from web_admin.async_db import async_query_db
        try:
            # Traffic response cache
            force_refresh = request.args.get('refresh') in ('1', 'true', 'yes')
            now_ts = int(datetime.now(timezone.utc).timestamp())
            if not force_refresh:
                cached_resp = _TRAFFIC_CACHE.get(telegram_id)
                if cached_resp and (now_ts - cached_resp.get('ts', 0) <= _TRAFFIC_CACHE_TTL_SECONDS):
                    return jsonify(cached_resp['data'])
            user_row = await async_query_db("SELECT *, COALESCE(subscription_mode, 'one') as subscription_mode FROM users WHERE telegram_id = ?", (telegram_id,), one=True)
            if not user_row:
                return jsonify({"ok": False, "error": "user_not_found"}), 404
            user = dict(user_row)
            servers_row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
            servers = json.loads(dict(servers_row)['value']) if servers_row else []

            if not user.get('xui_client_uuid'):
                return jsonify({"ok": False, "error": "no_uuid"}), 400

            import asyncio as _asyncio

            async def _fetch_ips_any_server(email: str, client_uuid: str | None):
                if not email or not servers:
                    # Попробуем через uuid, если нет email
                    if not client_uuid or not servers:
                        return [], None, None
                # Порядок перебора: текущий сервер (если есть), затем остальные
                ordered = []
                if user.get('current_server_id'):
                    cur = next((s for s in servers if s.get('id') == user.get('current_server_id')), None)
                    if cur:
                        ordered.append(cur)
                ordered.extend([s for s in servers if not user.get('current_server_id') or s.get('id') != user.get('current_server_id')])
                last_error = None

                def _normalize_ips(val):
                    # Приводим ответ X-UI к списку строк, т.к. obj иногда приходит строкой JSON
                    try:
                        if isinstance(val, list):
                            return [str(v) for v in val]
                        if isinstance(val, str):
                            s = val.strip()
                            if s.lower() in ('', 'no ip record'):  # разные варианты
                                return []
                            if s.startswith('[') or s.startswith('{'):
                                import json as _json
                                parsed = _json.loads(s)
                                if isinstance(parsed, list):
                                    return [str(v) for v in parsed]
                                return []
                            # строка без JSON-массива
                            return [s]
                    except Exception:
                        return []
                    return []
                for srv in ordered:
                    try:
                        api_client = await xui_manager_instance.get_client(srv)
                        if api_client:
                            # --- RAW DEBUG: прямой запрос к X-UI ---
                            try:
                                import httpx as _httpx
                                endpoint = f"panel/api/inbounds/clientIps/{str(email) if email else ''}"
                                # Берем _url и cookies из внутреннего клиента
                                _url_builder = getattr(api_client.client, "_url", None)
                                _cookies = getattr(api_client.client, "cookies", {})
                                if callable(_url_builder) and email:
                                    raw_url = _url_builder(endpoint)
                                    async with _httpx.AsyncClient(cookies=_cookies, verify=False, follow_redirects=True) as _c:
                                        raw_resp = await _c.post(raw_url, headers={"Accept": "application/json"})
                                        raw_json = raw_resp.json()
                                        current_app.logger.info(f"[USER_TRAFFIC][raw] server_id={srv.get('id')} email={email} raw={raw_json}")
                            except Exception as _e:
                                current_app.logger.debug(f"[USER_TRAFFIC][raw] error: {_e}")
                            # --- END RAW DEBUG ---
                            # 1) Пытаемся по переданному email
                            if email:
                                ips = await api_client.client.get_ips(str(email))
                                ips_norm = _normalize_ips(ips)
                                if ips_norm:
                                    return ips_norm, srv.get('id'), email
                            # 2) Если не нашли, пробуем выяснить email по UUID и снова запросить IP
                            if client_uuid:
                                try:
                                    clients = await api_client.client.get_traffic_by_id(client_uuid)
                                    derived_email = None
                                    if isinstance(clients, list) and clients:
                                        # Берем email первого совпадения
                                        derived_email = getattr(clients[0], 'email', None)
                                    if derived_email:
                                        ips2 = await api_client.client.get_ips(str(derived_email))
                                        ips2_norm = _normalize_ips(ips2)
                                        if ips2_norm:
                                            return ips2_norm, srv.get('id'), derived_email
                                except Exception as _:
                                    pass
                    except Exception as e:
                        last_error = str(e)
                        continue
                return [], None, None

            async def _fetch_ips_all_locations(email: str, client_uuid: str | None):
                # Собираем IP со всех серверов-локаций; если основной сервер не локация — тоже добавим
                location_servers = [s for s in servers if s.get('is_location', False)]
                if user.get('current_server_id'):
                    main_srv = next((s for s in servers if s.get('id') == user.get('current_server_id')), None)
                    if main_srv and main_srv not in location_servers:
                        location_servers.append(main_srv)
                if not location_servers:
                    return [], {}

                async def _fetch_from_server(srv):
                    """Получить IP только с одного конкретного сервера."""
                    try:
                        api_client = await xui_manager_instance.get_client(srv)
                        if not api_client:
                            return srv.get('id'), [], None
                        # 1) по переданному email
                        used_email = email
                        ips = []
                        if used_email:
                            try:
                                ips = await api_client.client.get_ips(str(used_email))
                            except Exception:
                                ips = []
                        # 2) если пусто, пробуем найти email по uuid на этом сервере
                        if (not ips) and client_uuid:
                            try:
                                clients = await api_client.client.get_traffic_by_id(client_uuid)
                                if isinstance(clients, list) and clients:
                                    derived_email = getattr(clients[0], 'email', None)
                                    if derived_email:
                                        used_email = derived_email
                                        ips = await api_client.client.get_ips(str(derived_email))
                            except Exception:
                                pass
                        # нормализация
                        def _norm(val):
                            try:
                                if isinstance(val, list):
                                    return [str(v) for v in val]
                                if isinstance(val, str):
                                    s = val.strip()
                                    if s.lower() in ('', 'no ip record'):
                                        return []
                                    if s.startswith('[') or s.startswith('{'):
                                        import json as _json
                                        parsed = _json.loads(s)
                                        if isinstance(parsed, list):
                                            return [str(v) for v in parsed]
                                        return []
                                    return [s]
                            except Exception:
                                return []
                            return []
                        ips = _norm(ips)
                        return srv.get('id'), ips, used_email
                    except Exception:
                        return srv.get('id'), [], None

    

                # Лимитируем параллелизм
                import asyncio as _aio
                sem = _aio.Semaphore(4)
                async def _task(srv):
                    async with sem:
                        return await _fetch_from_server(srv)
                tasks = [_task(s) for s in location_servers]
                results = await _aio.gather(*tasks, return_exceptions=False)
                per_server: dict[int, list[str]] = {}
                used_emails = set()
                for sid, ips, used_email in results:
                    if sid is None:
                        continue
                    per_server[int(sid)] = ips or []
                    if used_email:
                        used_emails.add(str(used_email))
                # агрегируем и дедуплируем
                agg = []
                seen = set()
                for lst in per_server.values():
                    for ip in lst:
                        if ip not in seen:
                            seen.add(ip)
                            agg.append(ip)
                return agg, per_server

            if user.get('subscription_mode') == 'multi':
                async def _load_multi():
                    try:
                        await app_conf.load_settings()
                        # Формируем целевые сервера: все локации + основной (если он не локация)
                        target_servers = [s for s in servers if s.get('is_location', False)]
                        if user.get('current_server_id'):
                            main_srv = next((s for s in servers if s.get('id') == user.get('current_server_id')), None)
                            if main_srv and main_srv not in target_servers:
                                target_servers.insert(0, main_srv)
                        traffic = await xui_manager_instance.get_user_traffic_stats_multi(user['xui_client_uuid'], target_servers)
                        ips_agg, ips_map = await _fetch_ips_all_locations(user.get('xui_client_email'), user.get('xui_client_uuid'))
                        return {"traffic": traffic, "ips": ips_agg, "ips_map": ips_map}
                    except Exception as e:
                        current_app.logger.error(f"traffic_json multi error: {e}")
                        return None
                import asyncio as _aio
                data = await _load_multi()
                items = []
                ips = data.get('ips') if isinstance(data, dict) else []
                ips_map = data.get('ips_map') if isinstance(data, dict) else {}
                traffic_map = data.get('traffic') if isinstance(data, dict) else data
                try:
                    current_app.logger.info(f"[USER_TRAFFIC][multi] telegram_id={telegram_id} ips_total={len(ips)} per_server={ {k: len(v or []) for k, v in (ips_map or {}).items()} }")
                except Exception:
                    pass
                if traffic_map:
                    for server_id, server_data in traffic_map.items():
                        items.append({
                            "server_id": server_id,
                            "server_name": getattr(server_data, 'server_name', None) or server_data.get('server_name') if isinstance(server_data, dict) else None,
                            "stats": getattr(server_data, 'stats', None) or (server_data.get('stats') if isinstance(server_data, dict) else None),
                            "error": getattr(server_data, 'error', None) or (server_data.get('error') if isinstance(server_data, dict) else None)
                        })
                debug = {
                    "mode": "multi",
                    "email": user.get('xui_client_email'),
                    "current_server_id": user.get('current_server_id'),
                    "servers_count": len(servers),
                    "ips_len": len(ips),
                    "ips_map_keys": list((ips_map or {}).keys()),
                }
                resp = {"ok": True, "mode": "multi", "items": items, "ips": ips, "ips_map": ips_map, "debug": debug}
                try:
                    _TRAFFIC_CACHE[telegram_id] = { 'data': resp, 'ts': now_ts }
                except Exception:
                    pass
                return jsonify(resp)
            else:
                server_cfg = None
                if user.get('current_server_id'):
                    server_cfg = next((s for s in servers if s['id'] == user['current_server_id']), None)
                if not server_cfg:
                    return jsonify({"ok": False, "error": "server_not_found"}), 400
                async def _load_one():
                    try:
                        await app_conf.load_settings()
                        stats = await xui_manager_instance.get_user_traffic_stats(server_cfg, user['xui_client_uuid'])
                        ips, ips_srv, used_email = await _fetch_ips_any_server(user.get('xui_client_email'), user.get('xui_client_uuid'))
                        return {"stats": stats, "ips": ips, "ips_server_id": ips_srv, "ips_email": used_email}
                    except Exception as e:
                        current_app.logger.error(f"traffic_json one error: {e}")
                        return None
                import asyncio as _aio
                data = await _load_one()
                debug = {
                    "mode": "one",
                    "email": user.get('xui_client_email'),
                    "used_email_for_ips": (data.get('ips_email') if data else None),
                    "current_server_id": user.get('current_server_id'),
                    "servers_count": len(servers)
                }
                try:
                    current_app.logger.info(
                        f"[USER_TRAFFIC][one] telegram_id={telegram_id} email={debug.get('used_email_for_ips') or debug.get('email')} ips_server_id={(data.get('ips_server_id') if data else None)} ips={(data.get('ips') if data else [])}"
                    )
                except Exception:
                    pass
                resp = {"ok": True, "mode": "one", "server": {"id": server_cfg['id'], "name": server_cfg.get('name')}, "stats": data.get('stats') if data else None, "ips": data.get('ips') if data else [], "debug": debug}
                # cache response
                try:
                    _TRAFFIC_CACHE[telegram_id] = { 'data': resp, 'ts': now_ts }
                except Exception:
                    pass
                return jsonify(resp)
        except Exception as e:
            current_app.logger.error(f"traffic_json fatal error for user {telegram_id}: {e}")
            return jsonify({"ok": False, "error": "internal_error"}), 500

    # --- Индивидуальные VLESS ссылки: добавление ---
    # Индивидуальная VLESS: добавить
    @admin_bp_instance.route('/users/<int:telegram_id>/vless_override/add', methods=['POST'])
    
    async def add_vless_override(telegram_id):
        from web_admin.async_db import async_execute_db
        form = await request.form
        vless_link = (form.get('vless_link') or '').strip()
        expires_msk = (form.get('expires_msk') or '').strip()
        if not vless_link or not vless_link.lower().startswith('vless://'):
            await flash('Укажите корректную VLESS ссылку.', 'danger')
            return redirect(url_for('admin.user_details', telegram_id=telegram_id))
        if not expires_msk:
            await flash('Укажите дату окончания (МСК).', 'danger')
            return redirect(url_for('admin.user_details', telegram_id=telegram_id))
        try:
            # ожидаем формат из input type=datetime-local: YYYY-MM-DDTHH:MM
            dt_naive = datetime.strptime(expires_msk, '%Y-%m-%dT%H:%M')
            msk = _tz('Europe/Moscow')
            dt_msk = msk.localize(dt_naive)
            dt_utc = dt_msk.astimezone(timezone.utc)
            now_utc = datetime.now(timezone.utc)
            if dt_utc <= now_utc:
                await flash('Дата окончания должна быть в будущем.', 'danger')
                return redirect(url_for('admin.user_details', telegram_id=telegram_id))
            expires_at_utc = dt_utc.isoformat()
            now_iso = now_utc.isoformat()
            await async_execute_db(
                "INSERT INTO user_vless_overrides (telegram_id, vless_link, expires_at_utc, created_at_utc, updated_at_utc) VALUES (?, ?, ?, ?, ?)",
                (telegram_id, vless_link, expires_at_utc, now_iso, now_iso)
            )
            await flash('Индивидуальная VLESS ссылка добавлена.', 'success')
        except Exception as e:
            current_app.logger.error(f"add_vless_override error: {e}")
            await flash('Не удалось добавить ссылку.', 'danger')
        return redirect(url_for('admin.user_details', telegram_id=telegram_id))

    @admin_bp_instance.route('/users/<int:telegram_id>/payments/<payment_id>/status', methods=['POST'])
    
    async def update_payment_status(telegram_id, payment_id):
        from web_admin.async_db import async_execute_db
        try:
            form = await request.form
            new_status = (form.get('status') or '').strip().lower()
            allowed = {'succeeded', 'pending', 'failed', 'canceled'}
            if new_status not in allowed:
                await flash('Недопустимый статус платежа', 'danger')
                return redirect(url_for('admin.user_details', telegram_id=telegram_id))
            try:
                await async_execute_db("UPDATE payments SET status = ? WHERE payment_id = ? AND telegram_id = ?", (new_status, payment_id, telegram_id))
                await flash('Статус платежа обновлён', 'success')
            except Exception as e:
                await flash(f'Ошибка обновления статуса: {e}', 'danger')
        except Exception as e:
            await flash(f'Ошибка: {e}', 'danger')
        return redirect(url_for('admin.user_details', telegram_id=telegram_id))

    @admin_bp_instance.route('/users/<int:telegram_id>/server/<int:server_id>/enable', methods=['POST'])
    
    async def set_user_server_enable(telegram_id: int, server_id: int):
        # Переключение enable=true/false на конкретном сервере X-UI
        from web_admin.async_db import async_query_db
        try:
            form = await request.form
            enabled_val = (form.get('enabled') or '1').strip()
            enabled = True if enabled_val in ('1', 'true', 'on', 'yes') else False
            user_row = await async_query_db("SELECT xui_client_uuid, xui_client_email FROM users WHERE telegram_id = ?", (telegram_id,), one=True)
            if not user_row:
                await flash('Пользователь не найден.', 'danger')
                return redirect(url_for('admin.user_details', telegram_id=telegram_id))
            user_row = dict(user_row)
            identifier = (user_row.get('xui_client_uuid') or '').strip() or (user_row.get('xui_client_email') or '').strip()
            if not identifier:
                await flash('У пользователя нет UUID/Email для X-UI.', 'warning')
                return redirect(url_for('admin.user_details', telegram_id=telegram_id))
            servers_row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
            servers = json.loads(dict(servers_row)['value']) if servers_row else []
            server_cfg = next((s for s in servers if int(s.get('id')) == int(server_id)), None)
            if not server_cfg:
                await flash('Сервер не найден в настройках.', 'danger')
                return redirect(url_for('admin.user_details', telegram_id=telegram_id))
            # Передаем telegram_id для логов/контекста
            server_cfg['telegram_id'] = telegram_id
            import asyncio as _aio
            from x_ui_manager import xui_manager_instance as _xui
            ok = await _xui.set_xui_user_enabled(server_cfg, identifier, enabled)
            if ok:
                await flash(('Включен' if enabled else 'Выключен') + f' на сервере ID {server_id}', 'success')
            else:
                await flash('Не удалось применить изменение на сервере.', 'danger')
        except Exception as e:
            await flash(f'Ошибка: {e}', 'danger')
        return redirect(url_for('admin.user_details', telegram_id=telegram_id))

    # --- Индивидуальные VLESS ссылки: удаление ---
    # Индивидуальная VLESS: удалить
    @admin_bp_instance.route('/users/<int:telegram_id>/vless_override/delete/<int:override_id>', methods=['POST'])
    
    async def delete_vless_override(telegram_id, override_id):
        from web_admin.async_db import async_execute_db
        try:
            await async_execute_db("DELETE FROM user_vless_overrides WHERE id = ? AND telegram_id = ?", (override_id, telegram_id))
            await flash('Ссылка удалена.', 'success')
        except Exception as e:
            current_app.logger.error(f"delete_vless_override error: {e}")
            await flash('Не удалось удалить ссылку.', 'danger')
        return redirect(url_for('admin.user_details', telegram_id=telegram_id))

    # Смена сервера
    @admin_bp_instance.route('/users/<int:telegram_id>/change_server', methods=['POST'])
    
    async def change_user_server(telegram_id):
        from web_admin.async_db import async_query_db
        
        form = await request.form
        new_server_id = int(form.get('new_server_id'))

        user = await async_query_db("SELECT * FROM users WHERE telegram_id = ?", (telegram_id,), one=True)
        if not user:
            await flash('Пользователь не найден.', 'danger')
            return redirect(url_for('admin.users_list'))

        if not user['subscription_end_date'] or not user['xui_client_uuid'] or not user['current_server_id']:
            await flash('У пользователя нет активной подписки для переноса.', 'danger')
            return redirect(url_for('admin.user_details', telegram_id=telegram_id))

        if user['current_server_id'] == new_server_id:
            await flash('Выбран тот же сервер.', 'warning')
            return redirect(url_for('admin.user_details', telegram_id=telegram_id))

        servers_row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
        servers = json.loads(dict(servers_row)['value']) if servers_row else []
        old_server = next((s for s in servers if s['id'] == user['current_server_id']), None)
        new_server = next((s for s in servers if s['id'] == new_server_id), None)

        if not new_server:
            await flash('Новый сервер не найден.', 'danger')
            return redirect(url_for('admin.user_details', telegram_id=telegram_id))

        if not new_server.get('available_for_change', True):
            await flash('Выбранный сервер недоступен для смены.', 'danger')
            return redirect(url_for('admin.user_details', telegram_id=telegram_id))

        await flash(f'Перенос пользователя {telegram_id} на сервер {new_server["name"]} запущен в фоновом режиме.', 'info')

        # Получаем limit_ip до асинхронной функции
        if 'limit_ip' not in user.keys() or user['limit_ip'] is None:
            user_row = await async_query_db("SELECT limit_ip FROM users WHERE telegram_id = ?", (telegram_id,), one=True)
            limit_ip_local = user_row['limit_ip'] if user_row and user_row['limit_ip'] is not None else 0
        else:
            limit_ip_local = user['limit_ip']

        app_obj = current_app._get_current_object()

        async def do_change():
                try:
                    expiry_dt = datetime.fromisoformat(user['subscription_end_date'])
                    now_dt = datetime.now(expiry_dt.tzinfo)
                    days_left = math.ceil((expiry_dt - now_dt).total_seconds() / 86400)
                    if days_left < 1:
                        days_left = 1

                    # Используем limit_ip_local из внешнего контекста
                    expiry_timestamp_ms = int(expiry_dt.timestamp() * 1000)
                    recreate_ok = await xui_manager_instance.recreate_xui_user(new_server, {
                        'uuid': user['xui_client_uuid'],
                        'email': user['xui_client_email'],
                        'expiry_timestamp_ms': expiry_timestamp_ms,
                        'telegram_id': telegram_id,
                        'limit_ip': limit_ip_local
                    })

                    if not recreate_ok:
                        current_app.logger.error(f'Ошибка создания клиента на новом сервере для пользователя {telegram_id}')
                        return

                    if old_server:
                        try:
                            await xui_manager_instance.delete_xui_user(old_server, user['xui_client_uuid'])
                            old_server_name = old_server['name']
                        except Exception as e:
                            current_app.logger.warning(f'Ошибка удаления со старого сервера: {e}')
                            old_server_name = f"ID {user['current_server_id']} (ошибка удаления)"
                    else:
                        old_server_name = f"ID {user['current_server_id']} (не найден)"

                    await db_helpers.update_user_subscription(
                        telegram_id=telegram_id,
                        xui_client_uuid=user['xui_client_uuid'],
                        xui_client_email=user['xui_client_email'],
                        subscription_end_date=expiry_dt,
                        server_id=new_server_id,
                        is_trial=bool(user['is_trial_used']),
                        limit_ip=limit_ip_local
                    )

                    try:
                        text = (
                            'Вам был назначен новый сервер. Нажмите 🔄 в вашем клиенте на устройстве, и он появится!\n\n'
                            'В случае возникновения ошибок или вопросов напишите в поддержку.'
                        )
                        reply_markup = get_back_to_main_keyboard()
                        await send_telegram_message(telegram_id, text, reply_markup=reply_markup)
                    except Exception as e:
                        current_app.logger.warning(f'Ошибка отправки сообщения пользователю {telegram_id}: {e}')

                    current_app.logger.info(f"[ADMIN] Пользователь {telegram_id} перенесен с сервера {old_server_name} на {new_server['name']} до {expiry_dt}")

                except Exception as e:
                    current_app.logger.error(f'Критическая ошибка при смене сервера для пользователя {telegram_id}: {e}')

        asyncio.create_task(do_change())

        return redirect(url_for('admin.user_details', telegram_id=telegram_id))

    # Удаление пользователя
    @admin_bp_instance.route('/users/<int:telegram_id>/delete', methods=['POST'])
    
    async def delete_user(telegram_id):
        from web_admin.async_db import async_execute_db, async_query_db
        
        user = await async_query_db("SELECT *, COALESCE(subscription_mode, 'one') as subscription_mode FROM users WHERE telegram_id = ?", (telegram_id,), one=True)
        if not user:
            # Для AJAX возвращаем JSON
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({'ok': False, 'error': 'not_found'}), 404
            await flash('Пользователь не найден.', 'danger')
            return redirect(url_for('admin.users_list'))

        servers_row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
        servers = json.loads(dict(servers_row)['value']) if servers_row else []

        # Получаем servers до асинхронной функции
        async def delete_user_from_xui():
            try:
                await app_conf.load_settings()
                # Используем servers из внешнего контекста, так как sync_query_db нельзя использовать в async функции

                subscription_mode = user['subscription_mode'] if 'subscription_mode' in user.keys() else 'one'
                deleted_servers_local = []
                failed_servers_local = []

                if subscription_mode == 'one':
                    if user['current_server_id'] and user['xui_client_uuid']:
                        current_server = next((s for s in servers if s['id'] == user['current_server_id']), None)
                        if current_server:
                            try:
                                await xui_manager_instance.delete_xui_user(current_server, user['xui_client_uuid'])
                                deleted_servers_local.append(current_server['name'])
                            except Exception as e:
                                failed_servers_local.append(f"{current_server['name']}: {e}")

                elif subscription_mode == 'multi':
                    if user['xui_client_uuid']:
                        location_servers = [s for s in servers if s.get('is_location', False)]
                        if user['current_server_id']:
                            main_server = next((s for s in servers if s['id'] == user['current_server_id']), None)
                            if main_server and not main_server.get('is_location', False):
                                location_servers.append(main_server)
                        for server in location_servers:
                            try:
                                await xui_manager_instance.delete_xui_user(server, user['xui_client_uuid'])
                                deleted_servers_local.append(server['name'])
                            except Exception as e:
                                failed_servers_local.append(f"{server['name']}: {e}")

                return deleted_servers_local, failed_servers_local

            except Exception as e:
                return [], [f"Общая ошибка: {e}"]

        deleted_servers = []
        failed_servers = []

        if user['xui_client_uuid']:
            try:
                deleted_servers, failed_servers = await delete_user_from_xui()
            except Exception as e:
                failed_servers.append(f"Ошибка выполнения: {e}")

        # Удаляем/обнуляем связанные записи из всех таблиц с внешними ключами
        try:
            await async_execute_db("UPDATE payments SET telegram_id = NULL WHERE telegram_id = ?", (telegram_id,))
        except Exception as e:
            current_app.logger.warning(f"Не удалось отвязать платежи пользователя {telegram_id}: {e}")
        try:
            await async_execute_db("UPDATE promo_codes SET activated_by_telegram_id = NULL WHERE activated_by_telegram_id = ?", (telegram_id,))
        except Exception as e:
            current_app.logger.warning(f"Не удалось отвязать промокоды пользователя {telegram_id}: {e}")
        try:
            await async_execute_db("DELETE FROM client_recreation_errors WHERE telegram_id = ?", (telegram_id,))
        except Exception as e:
            current_app.logger.warning(f"Не удалось удалить ошибки восстановления пользователя {telegram_id}: {e}")
        try:
            await async_execute_db("DELETE FROM promo_redemptions WHERE telegram_id = ?", (telegram_id,))
        except Exception as e:
            current_app.logger.warning(f"Не удалось удалить активации промокодов пользователя {telegram_id}: {e}")
        try:
            await async_execute_db("DELETE FROM user_enabled_servers WHERE telegram_id = ?", (telegram_id,))
        except Exception as e:
            current_app.logger.warning(f"Не удалось удалить настройки серверов пользователя {telegram_id}: {e}")
        try:
            await async_execute_db("DELETE FROM user_vless_overrides WHERE telegram_id = ?", (telegram_id,))
        except Exception as e:
            current_app.logger.warning(f"Не удалось удалить VLESS overrides пользователя {telegram_id}: {e}")
        # Обнуляем invited_by в других пользователях, которые были приглашены этим пользователем
        try:
            await async_execute_db("UPDATE users SET invited_by = NULL WHERE invited_by = ?", (telegram_id,))
        except Exception as e:
            current_app.logger.warning(f"Не удалось обнулить приглашения пользователя {telegram_id}: {e}")
        # Удаляем пользователя
        await async_execute_db("DELETE FROM users WHERE telegram_id = ?", (telegram_id,))

        message = f'Пользователь {telegram_id} удалён из базы данных.'
        if deleted_servers:
            message += f" Удалён с серверов: {', '.join(deleted_servers)}."
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'ok': True, 'message': message, 'failed_servers': failed_servers})
        if failed_servers:
            message += f" Ошибки удаления: {'; '.join(failed_servers)}."
            await flash(message, 'warning')
        else:
            await flash(message, 'success')
        return redirect(url_for('admin.users_list'))

    # Блокировка пользователя
    @admin_bp_instance.route('/users/<int:telegram_id>/block', methods=['POST'])
    
    async def block_user(telegram_id):
        from web_admin.async_db import async_execute_db, async_query_db
        
        user = await async_query_db("SELECT *, COALESCE(subscription_mode, 'one') as subscription_mode FROM users WHERE telegram_id = ?", (telegram_id,), one=True)
        if not user:
            await flash('Пользователь не найден.', 'danger')
            return redirect(url_for('admin.users_list'))

        user = dict(user) if user else None

        columns = await async_query_db("PRAGMA table_info(users)", ())
        column_names = [col['name'] for col in columns]
        has_is_blocked = 'is_blocked' in column_names

        if has_is_blocked and user.get('is_blocked', 0):
            await flash('Пользователь уже заблокирован.', 'warning')
            return redirect(url_for('admin.user_details', telegram_id=telegram_id))

        servers_row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
        servers = json.loads(dict(servers_row)['value']) if servers_row else []

        async def block_user_on_servers():
            try:
                await app_conf.load_settings()
                # Используем servers из внешнего контекста, так как sync_query_db нельзя использовать в async функции
                subscription_mode = user['subscription_mode'] if 'subscription_mode' in user.keys() else 'one'
                blocked_servers_local = []
                failed_servers_local = []

                if subscription_mode == 'one':
                    if user['current_server_id'] and user['xui_client_uuid']:
                        current_server = next((s for s in servers if s['id'] == user['current_server_id']), None)
                        if current_server:
                            try:
                                await xui_manager_instance.delete_xui_user(current_server, user['xui_client_uuid'])
                                blocked_servers_local.append(current_server['name'])
                            except Exception as e:
                                failed_servers_local.append(f"{current_server['name']}: {e}")
                elif subscription_mode == 'multi':
                    if user['xui_client_uuid']:
                        location_servers = [s for s in servers if s.get('is_location', False)]
                        if user['current_server_id']:
                            main_server = next((s for s in servers if s['id'] == user['current_server_id']), None)
                            if main_server and not main_server.get('is_location', False):
                                location_servers.append(main_server)
                        for server in location_servers:
                            try:
                                await xui_manager_instance.delete_xui_user(server, user['xui_client_uuid'])
                                blocked_servers_local.append(server['name'])
                            except Exception as e:
                                failed_servers_local.append(f"{server['name']}: {e}")
                return blocked_servers_local, failed_servers_local
            except Exception as e:
                return [], [f"Общая ошибка: {e}"]

        blocked_servers = []
        failed_servers = []
        if user['xui_client_uuid']:
            try:
                blocked_servers, failed_servers = await block_user_on_servers()
            except Exception as e:
                failed_servers.append(f"Ошибка выполнения: {e}")

        if has_is_blocked:
            await async_execute_db("UPDATE users SET is_blocked = 1 WHERE telegram_id = ?", (telegram_id,))
        else:
            await async_execute_db("ALTER TABLE users ADD COLUMN is_blocked INTEGER DEFAULT 0", ())
            await async_execute_db("UPDATE users SET is_blocked = 1 WHERE telegram_id = ?", (telegram_id,))

        # Дополнительно: делаем подписку неактивной сразу — смещаем дату окончания на предыдущий день (UTC)
        try:
            from datetime import datetime, timezone, timedelta
            yesterday_str = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
            # Сбрасываем также флаги уведомлений об окончании, чтобы избежать рассинхронизации
            await async_execute_db(
                "UPDATE users SET subscription_end_date = ?, notified_expiring = 0, notified_expired = 0 WHERE telegram_id = ?",
                (yesterday_str, telegram_id)
            )
            # Если есть колонка is_active — принудительно обнулим
            if 'is_active' in column_names:
                await async_execute_db("UPDATE users SET is_active = 0 WHERE telegram_id = ?", (telegram_id,))
        except Exception:
            # Не критично для блокировки; детали в логах Flask
            pass

        message = f'Пользователь {telegram_id} заблокирован.'
        if blocked_servers:
            message += f" Удалён с серверов: {', '.join(blocked_servers)}."
        if failed_servers:
            message += f" Ошибки удаления: {'; '.join(failed_servers)}."
            await flash(message, 'warning')
        else:
            await flash(message, 'success')
        return redirect(url_for('admin.user_details', telegram_id=telegram_id))

    # Разблокировка пользователя
    @admin_bp_instance.route('/users/<int:telegram_id>/unblock', methods=['POST'])
    
    async def unblock_user(telegram_id):
        from web_admin.async_db import async_execute_db, async_query_db
        
        user = await async_query_db("SELECT * FROM users WHERE telegram_id = ?", (telegram_id,), one=True)
        if not user:
            await flash('Пользователь не найден.', 'danger')
            return redirect(url_for('admin.users_list'))

        user = dict(user) if user else None

        columns = await async_query_db("PRAGMA table_info(users)", ())
        column_names = [col['name'] for col in columns]
        has_is_blocked = 'is_blocked' in column_names

        if not has_is_blocked or not user.get('is_blocked', 0):
            await flash('Пользователь не заблокирован.', 'warning')
            return redirect(url_for('admin.user_details', telegram_id=telegram_id))

        if has_is_blocked:
            await async_execute_db("UPDATE users SET is_blocked = 0 WHERE telegram_id = ?", (telegram_id,))
        else:
            await async_execute_db("ALTER TABLE users ADD COLUMN is_blocked INTEGER DEFAULT 0", ())
            await async_execute_db("UPDATE users SET is_blocked = 0 WHERE telegram_id = ?", (telegram_id,))

        await flash(f'Пользователь {telegram_id} разблокирован. Для восстановления доступа ему нужно будет продлить подписку.', 'success')
        return redirect(url_for('admin.user_details', telegram_id=telegram_id))

    # Продление подписки
    @admin_bp_instance.route('/users/<int:telegram_id>/renew', methods=['POST'])
    
    async def renew_subscription(telegram_id):
        from web_admin.async_db import async_execute_db, async_query_db
        
        try:
            form = await request.form
            days_to_add = int(form.get('days', 0))
            admin_message = (form.get('admin_message', '') or '').strip()
            notify_user = form.get('notify_user') is not None
            if days_to_add <= 0:
                await flash('Количество дней должно быть положительным числом.', 'danger')
                return redirect(url_for('admin.user_details', telegram_id=telegram_id))
        except (ValueError, TypeError):
            await flash('Неверное количество дней.', 'danger')
            return redirect(url_for('admin.user_details', telegram_id=telegram_id))

        # Получаем limit_ip до асинхронной функции
        user_row = await async_query_db("SELECT limit_ip FROM users WHERE telegram_id = ?", (telegram_id,), one=True)
        limit_ip_local = user_row['limit_ip'] if user_row and user_row['limit_ip'] is not None else 0

        async def do_renew():
            await app_conf.load_settings()
            user = await db_helpers.get_last_subscription(telegram_id)
            # Используем limit_ip_local из внешнего контекста
            result = await grant_subscription(telegram_id, days_to_add, limit_ip=limit_ip_local)
            if result and result.get('expiry_date'):
                return True, result['expiry_date']
            return False, None

        try:
            success, new_expiry_date = await do_renew()
            if success:
                # После успешного продления помечаем пользователя активным (если колонка есть)
                try:
                    columns = await async_query_db("PRAGMA table_info(users)", ())
                    column_names = [col['name'] for col in columns]
                    if 'is_active' in column_names:
                        await async_execute_db("UPDATE users SET is_active = 1 WHERE telegram_id = ?", (telegram_id,))
                except Exception:
                    pass
                await flash(f'Подписка для пользователя {telegram_id} успешно продлена до {new_expiry_date.strftime("%d.%m.%Y %H:%M")}.', 'success')
                if notify_user:
                    text = f"Ваша подписка продлена до: <b>{new_expiry_date.strftime('%d.%m.%Y')}</b>"
                    if admin_message:
                        text += f"\n\nСообщение от администратора:\n{admin_message}"
                    reply_markup = get_back_to_main_keyboard()
                    try:
                        from tg_sender import send_telegram_message
                        await send_telegram_message(int(telegram_id), text, reply_markup=reply_markup)
                    except Exception:
                        pass
            else:
                await flash(f'Произошла ошибка при продлении подписки для пользователя {telegram_id}. См. логи.', 'danger')
        except Exception as e:
            await flash(f'Критическая ошибка при запуске задачи продления: {e}', 'danger')
        return redirect(url_for('admin.user_details', telegram_id=telegram_id))

    # Уменьшение срока
    @admin_bp_instance.route('/users/<int:telegram_id>/reduce', methods=['POST'])
    
    async def reduce_subscription(telegram_id):
        from web_admin.async_db import async_query_db
        
        try:
            form = await request.form
            days_to_reduce = int(form.get('days', 0))
            if days_to_reduce <= 0:
                await flash('Количество дней должно быть положительным числом.', 'danger')
                return redirect(url_for('admin.user_details', telegram_id=telegram_id))
        except (ValueError, TypeError):
            await flash('Неверное количество дней.', 'danger')
            return redirect(url_for('admin.user_details', telegram_id=telegram_id))

        # Получаем limit_ip до асинхронной функции
        user_row = await async_query_db("SELECT limit_ip FROM users WHERE telegram_id = ?", (telegram_id,), one=True)
        limit_ip_local = user_row['limit_ip'] if user_row and user_row['limit_ip'] is not None else 0

        async def do_reduce():
            await app_conf.load_settings()
            user = await db_helpers.get_last_subscription(telegram_id)
            # Используем отрицательные дни для уменьшения срока
            result = await grant_subscription(telegram_id, -days_to_reduce, limit_ip=limit_ip_local)
            if result and result.get('expiry_date'):
                return True, result['expiry_date']
            return False, None

        try:
            success, new_expiry_date = await do_reduce()
            if success:
                await flash(f'Срок подписки пользователя {telegram_id} уменьшен. Новая дата: {new_expiry_date.strftime("%d.%m.%Y %H:%M")}.', 'success')
            else:
                await flash(f'Не удалось уменьшить срок подписки пользователя {telegram_id}. См. логи.', 'danger')
        except Exception as e:
            await flash(f'Критическая ошибка при запуске задачи уменьшения срока: {e}', 'danger')
        return redirect(url_for('admin.user_details', telegram_id=telegram_id))

    # Список заблокированных
    @admin_bp_instance.route('/users/blocked')
    
    async def blocked_users_list():
        from web_admin.async_db import async_query_db
        
        from datetime import datetime, timezone
        args = request.args
        try:
            search_id = int(args.get('search_id')) if args.get('search_id') is not None else None
        except Exception:
            search_id = None
        try:
            page = int(args.get('page') or 1)
        except Exception:
            page = 1
        per_page = 15
        offset = (page - 1) * per_page
        users_list_local = []
        total_users = 0
        columns = await async_query_db("PRAGMA table_info(users)", ())
        column_names = [col['name'] for col in columns]
        has_is_blocked = 'is_blocked' in column_names
        if search_id:
            if has_is_blocked:
                user = await async_query_db("SELECT telegram_id, username, subscription_end_date, is_trial_used, current_server_id, COALESCE(limit_ip,0) as limit_ip, COALESCE(is_blocked, 0) as is_blocked FROM users WHERE telegram_id = ? AND COALESCE(is_blocked, 0) = 1", (search_id,), one=True)
            else:
                user = None
            if user:
                user = dict(user)
                if user['subscription_end_date']:
                    try:
                        dt = datetime.fromisoformat(user['subscription_end_date'])
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        else:
                            dt = dt.astimezone(timezone.utc)
                        user['subscription_end_date'] = dt
                    except Exception:
                        user['subscription_end_date'] = None
                users_list_local = [user]
                total_users = 1
            else:
                users_list_local = []
                total_users = 0
            total_pages = 1
        else:
            if has_is_blocked:
                users = await async_query_db(
                    """
                    SELECT u.telegram_id, u.username, u.subscription_end_date, u.is_trial_used, u.current_server_id,
                           COALESCE(u.is_blocked, 0) as is_blocked, COUNT(r.telegram_id) as referrals_count
                    FROM users u
                    LEFT JOIN users r ON u.telegram_id = r.invited_by
                    WHERE COALESCE(u.is_blocked, 0) = 1
                    GROUP BY u.telegram_id, u.username, u.subscription_end_date, u.is_trial_used, u.current_server_id, u.is_blocked
                    ORDER BY u.telegram_id DESC
                    LIMIT ? OFFSET ?
                    """,
                    (per_page, offset)
                )
            else:
                users = []
            for user in users:
                user = dict(user)
                if user['subscription_end_date']:
                    try:
                        dt = datetime.fromisoformat(user['subscription_end_date'])
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        else:
                            dt = dt.astimezone(timezone.utc)
                        user['subscription_end_date'] = dt
                    except Exception:
                        user['subscription_end_date'] = None
                users_list_local.append(user)
            if has_is_blocked:
                total_users_row = await async_query_db("SELECT COUNT(*) as cnt FROM users WHERE COALESCE(is_blocked, 0) = 1", (), one=True)
                total_users = total_users_row['cnt'] if total_users_row else 0
            else:
                total_users = 0
            total_pages = (total_users + per_page - 1) // per_page
        now = datetime.now(timezone.utc)
        return await render_template('blocked_users.html', users=users_list_local, page=page, total_pages=total_pages, total_users=total_users, now=now)

    # Изменение лимита устройств
    @admin_bp_instance.route('/users/<int:telegram_id>/edit_limit_ip', methods=['POST'])
    
    async def edit_user_limit_ip(telegram_id):
        from web_admin.async_db import async_execute_db, async_query_db
        
        try:
            form = await request.form
            limit_ip = int(form.get('limit_ip', 0))
            if limit_ip < 0:
                await flash('Лимит устройств не может быть отрицательным.', 'danger')
                return redirect(url_for('admin.user_details', telegram_id=telegram_id))
        except (ValueError, TypeError):
            await flash('Неверное значение лимита устройств.', 'danger')
            return redirect(url_for('admin.user_details', telegram_id=telegram_id))

        user = await async_query_db("SELECT *, COALESCE(subscription_mode, 'one') as subscription_mode FROM users WHERE telegram_id = ?", (telegram_id,), one=True)
        if not user:
            await flash('Пользователь не найден.', 'danger')
            return redirect(url_for('admin.users_list'))

        user = dict(user)
        if user['xui_client_uuid'] and user['current_server_id']:
            # Получаем servers_row до асинхронной функции
            servers_row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
            
            # Обновляем limit_ip в БД
            await async_execute_db("UPDATE users SET limit_ip = ? WHERE telegram_id = ?", (limit_ip, telegram_id))
            
            async def update_xui_limit():
                try:
                    await app_conf.load_settings()
                    # Используем servers_row из внешнего контекста, так как sync_query_db нельзя использовать в async функции
                    servers = json.loads(dict(servers_row)['value']) if servers_row else []
                    subscription_mode = user['subscription_mode'] if 'subscription_mode' in user.keys() else 'one'
                    if subscription_mode == 'one':
                        server_config = next((s for s in servers if s['id'] == user['current_server_id']), None)
                        if server_config:
                            server_config['telegram_id'] = telegram_id
                            success = await xui_manager_instance.update_xui_user_limit_ip(server_config, user['xui_client_uuid'], limit_ip)
                            if success:
                                return True, None
                            else:
                                return False, "Ошибка обновления на основном сервере"
                        else:
                            return False, "Основной сервер не найден"
                    elif subscription_mode == 'multi':
                        # Обновляем лимит как на текущем основном сервере пользователя, так и на всех серверах‑локациях
                        location_servers = [s for s in servers if s.get('is_location', False)]
                        main_server = next((s for s in servers if s.get('id') == user.get('current_server_id')), None)
                        # Формируем объединённый список без дубликатов по id
                        servers_to_update: list[dict] = []
                        if main_server:
                            servers_to_update.append(main_server)
                        main_id = main_server.get('id') if isinstance(main_server, dict) else None
                        for s in location_servers:
                            if s.get('id') != main_id:
                                servers_to_update.append(s)
                        if not servers_to_update:
                            return False, "Нет подходящих серверов для обновления (ни основного, ни локаций)"
                        success_count = 0
                        error_messages = []
                        for server in servers_to_update:
                            try:
                                server['telegram_id'] = telegram_id
                                success = await xui_manager_instance.update_xui_user_limit_ip(server, user['xui_client_uuid'], limit_ip)
                                if success:
                                    success_count += 1
                                else:
                                    error_messages.append(f"Ошибка на сервере {server.get('name', 'Unknown')}")
                            except Exception as e:
                                error_messages.append(f"Ошибка на сервере {server.get('name', 'Unknown')}: {e}")
                        if success_count > 0:
                            if error_messages:
                                return True, f"Обновлено на {success_count} серверах. Ошибки: {'; '.join(error_messages)}"
                            else:
                                return True, None
                        else:
                            return False, f"Не удалось обновить ни на одном сервере. Ошибки: {'; '.join(error_messages)}"
                    else:
                        return False, f"Неизвестный режим подписки: {subscription_mode}"
                except Exception as e:
                    return False, str(e)
            try:
                success, error = await update_xui_limit()
                if success:
                    if error:
                        await flash(f'Лимит устройств успешно изменен на {limit_ip if limit_ip > 0 else "без лимита"}! Предупреждение: {error}', 'warning')
                    else:
                        await flash(f'Лимит устройств успешно изменен на {limit_ip if limit_ip > 0 else "без лимита"}!', 'success')
                else:
                    await flash(f'Лимит изменен в БД, но ошибка обновления в X-UI: {error}', 'warning')
            except Exception as e:
                await flash(f'Лимит изменен в БД, но ошибка обновления в X-UI: {e}', 'warning')
        else:
            await flash(f'Лимит устройств изменен на {limit_ip if limit_ip > 0 else "без лимита"}!', 'success')
        return redirect(url_for('admin.user_details', telegram_id=telegram_id))


    # Режим подписки (one/multi)
    @admin_bp_instance.route('/users/<int:telegram_id>/set_mode', methods=['POST'])
    
    async def set_subscription_mode(telegram_id):
        from web_admin.async_db import async_execute_db, async_query_db
        form = await request.form
        mode = (form.get('mode') or '').strip()
        if mode not in ('one', 'multi'):
            await flash('Неверный режим подписки.', 'danger')
            return redirect(url_for('admin.user_details', telegram_id=telegram_id))

        # Гарантируем наличие колонки subscription_mode
        try:
            columns = await async_query_db("PRAGMA table_info(users)", ())
            column_names = [col['name'] for col in columns]
            if 'subscription_mode' not in column_names:
                try:
                    await async_execute_db("ALTER TABLE users ADD COLUMN subscription_mode TEXT DEFAULT 'one'", ())
                except Exception:
                    pass
        except Exception:
            pass

        # Проверим, что пользователь существует
        user = await async_query_db("SELECT telegram_id FROM users WHERE telegram_id = ?", (telegram_id,), one=True)
        if not user:
            await flash('Пользователь не найден.', 'danger')
            return redirect(url_for('admin.users_list'))

        # Обновляем режим
        try:
            await async_execute_db("UPDATE users SET subscription_mode = ? WHERE telegram_id = ?", (mode, telegram_id))
            if mode == 'multi':
                await flash('Режим подписки переключён на Локации (multi).', 'success')
            else:
                await flash('Режим подписки переключён на Один сервер (one).', 'success')
        except Exception as e:
            await flash(f'Не удалось сохранить режим: {e}', 'danger')

        return redirect(url_for('admin.user_details', telegram_id=telegram_id))


    # --- Отправка пошаговой инструкции пользователю в Telegram ---
    # Отправить инструкцию в TG
    @admin_bp_instance.route('/users/<int:telegram_id>/send_help_instructions', methods=['POST'])
    async def send_help_instructions(telegram_id):
        try:
            from web_admin.async_db import async_query_db
            from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

            # Достаём пользователя и UUID
            user_row = await async_query_db("SELECT xui_client_uuid FROM users WHERE telegram_id = ?", (telegram_id,), one=True)
            uuid = (user_row['xui_client_uuid'] if user_row and 'xui_client_uuid' in user_row.keys() else None) or ''

            # Ссылки из настроек
            ios_link = app_conf.get('app_link_ios', '') or ''
            android_link = app_conf.get('app_link_android', '') or ''
            base = (app_conf.get('connect_page_url', '') or '').strip().rstrip('/')


            add_link = None
            try:
                if base and uuid:
                    from urllib.parse import quote as _q
                    sub_url = f"{base}/sub/{uuid}"
                    add_link = f"{base}/redirect_app?target={_q(f'happ://add/{sub_url}', safe='')}"
            except Exception:
                add_link = None

            text = (
                "🤔 <b>Проблемы с подключением?</b>\n\n"
                "Не беда, сейчас всё настроим! Вам нужно сделать всего 2 простых шага: 👇\n\n"
                "1️⃣ <b>📲 Скачайте приложение</b> в зависимости от вашего устройства.\n\n"
                "2️⃣ <b>✅ Добавьте подписку</b> после установки.")


            rows = []
            if ios_link:
                rows.append([InlineKeyboardButton(text='📲 iPhone Happ', url=ios_link)])
            if android_link:
                rows.append([InlineKeyboardButton(text='📲 Android Happ', url=android_link)])
            if add_link:
                rows.append([InlineKeyboardButton(text='✅ Добавить подписку', url=add_link)])
            rows.append([InlineKeyboardButton(text='⬅️ На главное меню', callback_data='back_to_main')])
            reply_markup = InlineKeyboardMarkup(inline_keyboard=rows)

            # Отправляем через бота
            try:
                await send_telegram_message(int(telegram_id), text, reply_markup=reply_markup, parse_mode="HTML")
            except Exception as e:
                current_app.logger.warning(f'[ADMIN] send_help_instructions delivery error for {telegram_id}: {e}')
                await flash('Не удалось отправить сообщение пользователю. Проверьте токен бота и настройки.', 'warning')
                return redirect(url_for('admin.user_details', telegram_id=telegram_id))

            await flash('Инструкция отправлена пользователю в Telegram.', 'success')
        except Exception as e:
            current_app.logger.error(f'[ADMIN] send_help_instructions error for {telegram_id}: {e}')
            await flash('Не удалось подготовить сообщение. См. логи.', 'danger')
        return redirect(url_for('admin.user_details', telegram_id=telegram_id))

