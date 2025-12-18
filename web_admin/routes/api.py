from quart import Blueprint, jsonify, request, session
import os
import json
import asyncio
import time
import ipaddress
import httpx
import aiofiles

from x_ui_manager import xui_manager_instance
from config import DATABASE_NAME as ROOT_DB_PATH


api_bp = Blueprint('api', __name__)
@api_bp.before_request
def _api_require_login():
    try:
        if not session.get('admin_user_id'):
            return jsonify({'error': 'unauthorized'}), 401
    except Exception:
        return jsonify({'error': 'unauthorized'}), 401



def _get_database_path() -> str:
    # Абсолютный путь к БД из корня проекта
    return ROOT_DB_PATH


async def _load_servers_from_settings_async() -> list:
    from web_admin.async_db import async_query_db
    try:
        row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
        return json.loads(row['value']) if row and row.get('value') else []
    except Exception:
        return []


# --- IP info via 2ip.ru ---
_IPINFO_CACHE: dict[str, dict] = {}
_IPINFO_TTL_SECONDS = 6 * 60 * 60  # 6 часов

# Кэш последних значений трафика по серверам для вычисления скоростей (netIO) по дельте
_NET_TRAFFIC_CACHE: dict[int, dict] = {}

async def _get_setting_value_async(key: str) -> str | None:
    from web_admin.async_db import async_query_db
    row = await async_query_db("SELECT value FROM settings WHERE key = ?", (key,), one=True)
    return row['value'] if row and row.get('value') else None

def _normalize_2ip_response(raw: dict) -> dict:
    # Нормализуем ответ к единому виду
    if not isinstance(raw, dict):
        return {}
    # По докам 2ip.io основные поля: ip, city, country, country_code, latitude, longitude, timezone, asn, organization, etc.
    asn_block = raw.get('asn') if isinstance(raw.get('asn'), dict) else {}
    lat = raw.get('latitude') or raw.get('lat')
    lon = raw.get('longitude') or raw.get('lon') or raw.get('lng')
    country_code = raw.get('country_code') or raw.get('code') or raw.get('country_code2')
    country_name = raw.get('country') or raw.get('country_name')
    tz = raw.get('timezone') or raw.get('time_zone')
    emoji = raw.get('emoji') or ''
    return {
        'ip': raw.get('ip') or raw.get('query') or raw.get('ipAddress'),
        'city': raw.get('city') or '',
        'region': raw.get('region') or raw.get('regionName') or '',
        'lat': str(lat) if lat is not None else '',
        'lon': str(lon) if lon is not None else '',
        'country': country_name or '',
        'code': (country_code or '').upper(),
        'emoji': emoji,
        'timezone': tz or '',
        'asn': {
            'id': str(asn_block.get('id') or asn_block.get('asn') or ''),
            'name': asn_block.get('name') or asn_block.get('org') or '',
            'hosting': bool(asn_block.get('hosting')) if 'hosting' in asn_block else False,
        }
    }

async def _fetch_2ip(ip: str, token: str | None) -> dict | None:
    # Согласно документации: https://api.2ip.io/{IP}?token=...&lang=ru
    # Пример: https://api.2ip.io/178.248.86.435?token=XXXX&lang=ru
    base = 'https://api.2ip.io/'
    # Без токена API возвращает сильно ограниченные данные или может не работать — попробуем всё равно
    params = {'lang': 'ru'}
    if token:
        params['token'] = token
    timeout = httpx.Timeout(6.0, connect=5.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        url = base + ip
        try:
            resp = await client.get(url, params=params)
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    return _normalize_2ip_response(data)
            # При превышении лимита 429 — не валим, но кэшируем пустое, чтобы не спамить
            if resp.status_code == 429:
                return None
        except Exception:
            return None
    return None

@api_bp.route('/ip_lookup')
async def api_ip_lookup():
    ip = (request.args.get('ip') or '').strip()
    if not ip:
        return jsonify({'ok': False, 'error': 'missing_ip'}), 400
    try:
        ipaddress.ip_address(ip)
    except Exception:
        return jsonify({'ok': False, 'error': 'invalid_ip'}), 400
    now_ts = int(time.time())
    cached = _IPINFO_CACHE.get(ip)
    if cached and (now_ts - cached.get('ts', 0) <= _IPINFO_TTL_SECONDS):
        return jsonify({'ok': True, 'ip': ip, 'info': cached.get('data')})
    token = await _get_setting_value_async('web_2ip_token')
    if not token:
        # Нет токена — возвращаем только IP, без ошибки, чтобы фронт просто показывал IP
        _IPINFO_CACHE[ip] = {'data': None, 'ts': now_ts}
        return jsonify({'ok': True, 'ip': ip, 'info': None, 'no_token': True})
    try:
        data = await _fetch_2ip(ip, token)
        _IPINFO_CACHE[ip] = {'data': data, 'ts': now_ts}
        return jsonify({'ok': True, 'ip': ip, 'info': data})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


async def _fetch_server_statuses(servers: list, timeout: int = 10) -> list:
    async def fetch_one(server_conf: dict) -> dict:
        try:
            # Получаем базовые метрики и приводим к единому виду, как на странице настроек
            stats = await xui_manager_instance.get_basic_server_stats(server_conf)
            ok = bool(stats)
            if stats:
                try:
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
                            active_users = await xui_manager_instance.get_active_clients_count_for_inbound(server_conf)
                            stats['active_users'] = active_users if active_users is not None else 0
                        except Exception:
                            stats['active_users'] = 0
                    if 'online_users' not in stats:
                        try:
                            online_users = await xui_manager_instance.get_online_clients_count(server_conf)
                            if online_users is not None:
                                stats['online_users'] = online_users
                        except Exception:
                            pass
                except Exception:
                    # Не валим весь ответ, если не удалось посчитать производные метрики
                    pass
            result = {
                'id': server_conf.get('id'),
                'name': server_conf.get('name'),
                'status': ok,
                'timeout': False,
                'error': None if ok else 'no stats',
                'stats': stats or {}
            }
            # Фолбэк: считаем netIO по дельте netTraffic, если отсутствует netIO
            try:
                sid = server_conf.get('id')
                st = result.get('stats') or {}
                has_netio = isinstance(st.get('netIO'), dict) and (
                    isinstance(st['netIO'].get('up'), (int, float)) or isinstance(st['netIO'].get('down'), (int, float))
                )
                nt = st.get('netTraffic') if isinstance(st, dict) else None
                if (not has_netio) and isinstance(nt, dict):
                    sent = nt.get('sent'); recv = nt.get('recv')
                    if isinstance(sent, (int, float)) and isinstance(recv, (int, float)) and isinstance(sid, int):
                        now_ms = int(time.time() * 1000)
                        prev = _NET_TRAFFIC_CACHE.get(sid)
                        if prev and isinstance(prev.get('ts'), int):
                            dt_sec = max((now_ms - prev['ts']) / 1000.0, 0.001)
                            up_bps = max(sent - prev.get('sent', 0), 0) / dt_sec
                            down_bps = max(recv - prev.get('recv', 0), 0) / dt_sec
                            st['netIO'] = {'up': up_bps, 'down': down_bps}
                        _NET_TRAFFIC_CACHE[sid] = {'sent': sent, 'recv': recv, 'ts': now_ms}
            except Exception:
                pass
            return result
        except asyncio.TimeoutError:
            return {
                'id': server_conf.get('id'),
                'name': server_conf.get('name'),
                'status': False,
                'timeout': True,
                'error': 'timeout',
                'stats': {}
            }
        except Exception as e:
            return {
                'id': server_conf.get('id'),
                'name': server_conf.get('name'),
                'status': False,
                'timeout': False,
                'error': str(e),
                'stats': {}
            }

    tasks = [asyncio.wait_for(fetch_one(s), timeout=timeout) for s in servers]
    return await asyncio.gather(*tasks, return_exceptions=False)


@api_bp.route('/server_statuses')
async def api_server_statuses():
    servers_list = await _load_servers_from_settings_async()
    try:
        statuses = await _fetch_server_statuses(servers_list, timeout=10)
        return jsonify({'servers': statuses})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# --- Новый endpoint: статус одного сервера (для быстрого инкрементального обновления карточек) ---
async def _fetch_one_server_status(server_conf: dict, timeout: int = 10) -> dict:
    async def _inner():
        try:
            stats = await xui_manager_instance.get_basic_server_stats(server_conf)
            ok = bool(stats)
            if stats:
                try:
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
                            active_users = await xui_manager_instance.get_active_clients_count_for_inbound(server_conf)
                            stats['active_users'] = active_users if active_users is not None else 0
                        except Exception:
                            stats['active_users'] = 0
                    if 'online_users' not in stats:
                        try:
                            online_users = await xui_manager_instance.get_online_clients_count(server_conf)
                            if online_users is not None:
                                stats['online_users'] = online_users
                        except Exception:
                            pass
                except Exception:
                    pass
            result = {
                'id': server_conf.get('id'),
                'name': server_conf.get('name'),
                'status': ok,
                'timeout': False,
                'error': None if ok else 'no stats',
                'stats': stats or {}
            }
            # Фолбэк: считаем netIO по дельте netTraffic, если отсутствует netIO
            try:
                sid = server_conf.get('id')
                st = result.get('stats') or {}
                has_netio = isinstance(st.get('netIO'), dict) and (
                    isinstance(st['netIO'].get('up'), (int, float)) or isinstance(st['netIO'].get('down'), (int, float))
                )
                nt = st.get('netTraffic') if isinstance(st, dict) else None
                if (not has_netio) and isinstance(nt, dict):
                    sent = nt.get('sent'); recv = nt.get('recv')
                    if isinstance(sent, (int, float)) and isinstance(recv, (int, float)) and isinstance(sid, int):
                        now_ms = int(time.time() * 1000)
                        prev = _NET_TRAFFIC_CACHE.get(sid)
                        if prev and isinstance(prev.get('ts'), int):
                            dt_sec = max((now_ms - prev['ts']) / 1000.0, 0.001)
                            up_bps = max(sent - prev.get('sent', 0), 0) / dt_sec
                            down_bps = max(recv - prev.get('recv', 0), 0) / dt_sec
                            st['netIO'] = {'up': up_bps, 'down': down_bps}
                        _NET_TRAFFIC_CACHE[sid] = {'sent': sent, 'recv': recv, 'ts': now_ms}
            except Exception:
                pass
            return result
        except asyncio.TimeoutError:
            return {
                'id': server_conf.get('id'),
                'name': server_conf.get('name'),
                'status': False,
                'timeout': True,
                'error': 'timeout',
                'stats': {}
            }
        except Exception as e:
            return {
                'id': server_conf.get('id'),
                'name': server_conf.get('name'),
                'status': False,
                'timeout': False,
                'error': str(e),
                'stats': {}
            }

    return await asyncio.wait_for(_inner(), timeout=timeout)


@api_bp.route('/server_status/<int:server_id>')
async def api_server_status(server_id: int):
    import math
    try:
        timeout = int((request.args.get('timeout') or 10))
    except Exception:
        timeout = 10
    servers = await _load_servers_from_settings_async()
    server = next((s for s in servers if s.get('id') == server_id), None)
    if not server:
        return jsonify({'error': 'server_not_found'}), 404
    try:
        # Специальная обработка виртуального сервера-балансировщика
        if server.get('type') == 'balancer':
            try:
                member_ids = [int(x) for x in (server.get('members') or []) if isinstance(x, (int, str))]
            except Exception:
                member_ids = []
            # Также учитываем якорный сервер
            try:
                parent_id = int(server.get('parent_id') or 0)
            except Exception:
                parent_id = 0
            ids = list({*[m for m in member_ids if isinstance(m, int) and m > 0], *( [parent_id] if parent_id else [] )})
            members = [s for s in servers if s.get('id') in ids]
            # Параллельно собираем статусы участников (короткий таймаут)
            async def _gather_members(arr: list[dict]):
                tasks = [_fetch_one_server_status(cfg, timeout=min(timeout, 8)) for cfg in arr]
                return await asyncio.gather(*tasks, return_exceptions=False)
            try:
                results = await _gather_members(members) if members else []
            except Exception:
                results = []
            any_ok = any(r.get('status') for r in results)
            # Агрегированные метрики
            total_online = sum(int(r.get('stats', {}).get('online_users') or 0) for r in results)
            total_clients = sum(int(r.get('stats', {}).get('active_users') or 0) for r in results)
            # Формируем ответ
            agg = {
                'id': server_id,
                'name': server.get('name'),
                'status': any_ok,
                'timeout': False,
                'error': None if any_ok else 'no members up',
                'stats': {
                    'online_users': total_online,
                    'active_users': total_clients,
                    'members': [{ 'id': r.get('id'), 'name': r.get('name'), 'status': r.get('status') } for r in results]
                }
            }
            return jsonify(agg)
        # Обычный сервер
        result = await _fetch_one_server_status(server, timeout=timeout)
        return jsonify(result)
    except Exception as e:
        return jsonify({'id': server_id, 'status': False, 'timeout': False, 'error': str(e), 'stats': {}}), 200


@api_bp.route('/all_user_ids')
async def api_all_user_ids():
    from web_admin.async_db import async_query_db
    # Проверяем наличие колонки is_blocked
    cols = await async_query_db("PRAGMA table_info(users)")
    column_names = [c['name'] for c in cols]
    has_is_blocked = 'is_blocked' in column_names
    if has_is_blocked:
        rows = await async_query_db("SELECT telegram_id FROM users WHERE COALESCE(is_blocked, 0) = 0")
    else:
        rows = await async_query_db("SELECT telegram_id FROM users")
    return jsonify({"user_ids": [r['telegram_id'] for r in rows]})


# --- Nginx access log tail (/var/log/nginx/access.log) ---
async def _tail_lines_async(filepath: str, max_lines: int = 200, max_bytes: int = 400_000) -> list[str]:
    try:
        import os
        import aiofiles
        size = os.path.getsize(filepath)  # os.path.getsize быстрый, можно оставить
        async with aiofiles.open(filepath, 'rb') as f:
            if size > max_bytes:
                await f.seek(-max_bytes, os.SEEK_END)
            data = await f.read()
        try:
            text = data.decode('utf-8', errors='ignore')
        except Exception:
            text = data.decode('latin-1', errors='ignore')
        lines = text.strip().splitlines()
        return lines[-max_lines:]
    except Exception:
        return []


@api_bp.route('/nginx_recent')
async def api_nginx_recent():
    import re
    import time as _time
    import os
    from web_admin.async_db import async_query_db
    cfg_path_row = await async_query_db("SELECT value FROM settings WHERE key = 'nginx_access_log_path'", (), one=True)
    cfg_path = cfg_path_row['value'] if cfg_path_row and cfg_path_row.get('value') else None
    env_path = os.getenv('NGINX_ACCESS_LOG')
    project_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    candidates = []
    if cfg_path:
        candidates.append(cfg_path)
    if env_path:
        candidates.append(env_path)
    # Общие пути Linux/Windows и локальные варианты
    candidates.extend([
        '/var/log/nginx/access.log',
        r'C:\\nginx\\logs\\access.log',
        r'C:\\Program Files\\nginx\\logs\\access.log',
        os.path.join(project_root, 'logs', 'nginx', 'access.log'),
        os.path.join(project_root, 'access.log'),
    ])
    tried_paths = []
    used_path = None
    lines = []
    for p in candidates:
        if not p or p in tried_paths:
            continue
        tried_paths.append(p)
        try:
            if os.path.exists(p) and os.path.isfile(p):
                used_path = p
                lines = await _tail_lines_async(p, max_lines=300)
                break
        except Exception:
            continue
    # Regex для стандартного формата combined
    # 1.2.3.4 - - [26/Oct/2025:09:00:42 +0200] "GET /sub/UUID HTTP/1.1" 200 2108 "-" "User-Agent"
    rx = re.compile(r'^(?P<ip>\d+\.\d+\.\d+\.\d+) .*? \[(?P<ts>[^\]]+)\] "(?P<method>\S+) (?P<path>\S+) [^"]*" (?P<status>\d{3}) (?P<size>\d+) "[^"]*" "(?P<ua>[^\"]*)"')
    entries_raw = []
    for ln in lines:
        m = rx.search(ln)
        if not m:
            continue
        d = m.groupdict()
        path = d.get('path') or ''
        uuid = None
        try:
            # Ищем UUID в пути /sub/<uuid>
            m2 = re.search(r'/sub/([0-9a-fA-F\-]{36})', path)
            if m2:
                uuid = m2.group(1)
        except Exception:
            pass
        entries_raw.append({
            'ip': d.get('ip'),
            'ts': d.get('ts'),
            'method': d.get('method'),
            'path': path,
            'status': int(d.get('status') or 0),
            'size': int(d.get('size') or 0),
            'ua': d.get('ua') or '',
            'uuid': uuid,
        })

    # Сопоставим UUID -> пользователь
    uid_to_user: dict[str, dict] = {}
    try:
        from web_admin.async_db import async_query_db
        uuids = list({e['uuid'] for e in entries_raw if e.get('uuid')})
        if uuids:
            placeholders = ','.join(['?'] * len(uuids))
            try:
                rows = await async_query_db(f"SELECT telegram_id, username, xui_client_uuid FROM users WHERE xui_client_uuid IN ({placeholders})", tuple(uuids))
                for row in rows:
                    uid_to_user[str(row['xui_client_uuid'])] = {'telegram_id': int(row['telegram_id']), 'username': row['username']}
            except Exception:
                pass
    except Exception:
        pass

    # Обогащаем по 2ip (параллельно, с кэшем и ограничением конкарренси)
    token = await _get_setting_value_async('web_2ip_token')
    unique_ips = list({e['ip'] for e in entries_raw if e.get('ip')})
    ip_info_map: dict[str, dict] = {}
    if unique_ips:
        try:
            now_ts = int(time.time())
            ips = unique_ips[:50]
            ips_to_fetch = []
            for ip in ips:
                cached = _IPINFO_CACHE.get(ip)
                if cached and (now_ts - cached.get('ts', 0) <= _IPINFO_TTL_SECONDS):
                    if cached.get('data'):
                        ip_info_map[ip] = cached['data']
                else:
                    ips_to_fetch.append(ip)

            async def _fetch_many(target_ips: list[str]):
                sem = asyncio.Semaphore(8)
                async def _one(ip: str):
                    async with sem:
                        try:
                            return ip, await _fetch_2ip(ip, token)
                        except Exception:
                            return ip, None
                tasks = [_one(ip) for ip in target_ips]
                return await asyncio.gather(*tasks, return_exceptions=False)

            if ips_to_fetch:
                try:
                    results = await _fetch_many(ips_to_fetch)
                except Exception:
                    results = []
                for ip, info in results:
                    _IPINFO_CACHE[ip] = {'data': info, 'ts': now_ts}
                    if info:
                        ip_info_map[ip] = info
        except Exception:
            ip_info_map = {}

    def _device_from_ua(ua: str) -> str:
        u = (ua or '').lower()
        if not u:
            return 'Unknown'
        # Определяем клиент
        client = None
        if 'happ/' in u:
            client = 'Happ'
        elif 'v2raytun' in u:
            client = 'V2RayTun'
        elif 'v2rayng' in u:
            client = 'V2RayNG'
        elif 'v2rayn' in u:
            client = 'V2RayN'
        elif 'hiddify' in u or 'hiddifynext' in u:
            client = 'Hiddify'
        elif 'flclash' in u or 'clash verge' in u or 'clashmeta' in u or 'clash/' in u or u.startswith('clash'):
            client = 'Clash'
        elif 'sing-box' in u or 'singbox' in u:
            client = 'Sing-Box'
        elif 'shadowrocket' in u:
            client = 'Shadowrocket'
        elif 'stash/' in u:
            client = 'Stash'
        elif 'quantumult' in u:
            client = 'Quantumult X'
        elif 'surge/' in u:
            client = 'Surge'
        elif 'loon/' in u:
            client = 'Loon'
        elif 'nekoray' in u or 'nekobox' in u:
            client = 'Nekoray'
        elif 'napsternetv' in u:
            client = 'NapsternetV'
        elif 'qv2ray' in u:
            client = 'Qv2ray'
        elif 'v2box' in u:
            client = 'V2Box'
        elif 'pandora-box' in u or 'prizrak' in u:
            client = 'Prizrak-Box'
        elif 'koala clash' in u:
            client = 'Koala Clash'
        # Определяем ОС
        os_name = None
        if 'android' in u:
            os_name = 'Android'
        elif 'iphone' in u or 'ipad' in u or 'ios' in u:
            os_name = 'iOS'
        elif 'windows nt' in u or 'windows' in u:
            os_name = 'Windows'
        elif 'mac os x' in u or 'macintosh' in u:
            os_name = 'macOS'
        elif 'linux' in u:
            os_name = 'Linux'
        # Формируем итоговую строку
        if client and os_name:
            return f"{client} / {os_name}"
        if client:
            return client
        if os_name:
            return os_name
        return ua

    result = []
    for e in entries_raw:
        ip = e.get('ip')
        info = ip_info_map.get(ip)
        user = uid_to_user.get(e.get('uuid') or '')
        result.append({
            'ip': ip,
            'time': e.get('ts'),
            'method': e.get('method'),
            'path': e.get('path'),
            'status': e.get('status'),
            'size': e.get('size'),
            'ua': e.get('ua'),
            'device': _device_from_ua(e.get('ua') or ''),
            'uuid': e.get('uuid'),
            'user': user or {},
            'ip_info': info or None,
        })
    payload = {'items': result, 'count': len(result), 'log_path': used_path, 'tried_paths': tried_paths}
    if not used_path:
        payload['error'] = 'file_not_found'
    return jsonify(payload)


@api_bp.route('/paid_user_ids')
async def api_paid_user_ids():
    from web_admin.async_db import async_query_db
    cols = await async_query_db("PRAGMA table_info(users)")
    column_names = [c['name'] for c in cols]
    has_is_blocked = 'is_blocked' in column_names
    if has_is_blocked:
        q = "SELECT DISTINCT p.telegram_id FROM payments p JOIN users u ON p.telegram_id = u.telegram_id WHERE p.status = 'succeeded' AND COALESCE(u.is_blocked, 0) = 0"
    else:
        q = "SELECT DISTINCT p.telegram_id FROM payments p JOIN users u ON p.telegram_id = u.telegram_id WHERE p.status = 'succeeded'"
    rows = await async_query_db(q)
    return jsonify({"user_ids": [r['telegram_id'] for r in rows]})


## Removed temporary API for SBP-only toggle; now handled via settings form

@api_bp.route('/expired_user_ids')
async def api_expired_user_ids():
    from web_admin.async_db import async_query_db
    cols = await async_query_db("PRAGMA table_info(users)")
    column_names = [c['name'] for c in cols]
    has_is_blocked = 'is_blocked' in column_names
    # Истекшие: есть дата окончания и она <= сейчас
    if has_is_blocked:
        q = (
            "SELECT telegram_id FROM users "
            "WHERE subscription_end_date IS NOT NULL "
            "AND subscription_end_date <= datetime('now') "
            "AND COALESCE(is_blocked, 0) = 0"
        )
    else:
        q = (
            "SELECT telegram_id FROM users "
            "WHERE subscription_end_date IS NOT NULL "
            "AND subscription_end_date <= datetime('now')"
        )
    rows = await async_query_db(q)
    return jsonify({"user_ids": [r['telegram_id'] for r in rows]})


