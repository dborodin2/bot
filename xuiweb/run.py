# Модуль xuiweb FastAPI/uvicorn для получения подписок/страница автоподключения: Дата изменения 09.10.2025
import asyncio
import base64
import io
import json
import logging
import os
import time
from datetime import datetime, timezone
from urllib.parse import (parse_qsl, quote, quote_plus, urlencode, urlparse,
                          urlunparse)

import aiosqlite
import re
import httpx
import pytz
import qrcode
import random
import string
from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

app = FastAPI(
    title="Subscription 3XUIStore",
    description="Асинхронный сервис для выдачи Прокси подписок",
    version="1.0.0", 
    docs_url=None, 
    redoc_url=None
)

script_dir = os.path.dirname(os.path.abspath(__file__))
DATABASE_NAME = os.path.join(script_dir, '..', 'vpn_bot.db')
DEFAULT_SERVER_CONFIGS = [{"url": "https://domain.ru:2096", "name": "Ошибка"}]
_SUB_RESULTS_CACHE: dict[str, dict] = {}
_SUB_RESULTS_TTL_SECONDS = 10



app.mount("/static", StaticFiles(directory=os.path.join(script_dir, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(script_dir, "templates"))

async def _get_db_connection():
    # 0001: Подключение к SQLite (read-only), настройка таймаутов
    # ВАЖНО: На read-only подключении PRAGMA journal_mode=WAL игнорируется SQLite,
    # но мы не устанавливаем его, чтобы не создавать путаницу.
    # WAL режим уже должен быть установлен процессами записи (бот, веб-админка).
    if not os.path.exists(DATABASE_NAME):
        logging.error(f"DATABASE NOT FOUND at path: {DATABASE_NAME}")
        return None
    try:
        conn = await aiosqlite.connect(f'file:{DATABASE_NAME}?mode=ro', uri=True, timeout=30)
        # Для read-only устанавливаем только busy_timeout
        # WAL режим уже установлен другими процессами
        await conn.execute("PRAGMA busy_timeout=30000;")
        return conn
    except aiosqlite.Error as e:
        logging.error(f"Failed to connect to database: {e}")
        return None

async def get_db_setting_async(key: str, default_value: str = None) -> str:
    # 0002: Получение настройки по ключу из таблицы settings
    conn = await _get_db_connection()
    if not conn: return default_value
    try:
        async with conn.cursor() as cur:
            await cur.execute("SELECT value FROM settings WHERE key = ?", (key,))
            result = await cur.fetchone()
            return result[0] if result and result[0] else default_value
    finally:
        if conn: await conn.close()

async def get_multiple_db_settings_async(keys_with_defaults: dict[str, str]) -> dict[str, str]:
    # 0003: Пакетное чтение нескольких настроек с подстановкой значений по умолчанию
    conn = await _get_db_connection()
    final_settings = keys_with_defaults.copy()
    if not conn: return final_settings
    try:
        placeholders = ','.join('?' for _ in keys_with_defaults)
        query = f"SELECT key, value FROM settings WHERE key IN ({placeholders})"
        async with conn.cursor() as cur:
            await cur.execute(query, list(keys_with_defaults.keys()))
            db_results = await cur.fetchall()
            for key, value in db_results:
                if value: final_settings[key] = value
        return final_settings
    except aiosqlite.Error as e:
        logging.error(f"Database access error while getting multiple settings: {e}")
        return keys_with_defaults
    finally:
        if conn: await conn.close()

async def get_server_configs_from_db_async() -> list:
    # 0004: Загрузка и трансформация конфигов серверов из settings.xui_servers
    servers_json_str = await get_db_setting_async('xui_servers')
    if not servers_json_str: return DEFAULT_SERVER_CONFIGS
    try:
        raw_servers_list = json.loads(servers_json_str)
        if not isinstance(raw_servers_list, list): return DEFAULT_SERVER_CONFIGS
        transformed_list = []
        for s in raw_servers_list:
            if not all(s.get(k) for k in ['name','public_host','public_port']):
                continue
            transformed_list.append({
                "url": f"https://{s.get('public_host')}:{s.get('public_port')}",
                "name": s.get('name'),
                "id": s.get('id'),
                "hidden_by_default": bool(s.get('hidden_by_default', False)),
                "enable_on_any_payment": bool(s.get('enable_on_any_payment', False)),
                "multi_sni": s.get('multi_sni', '').strip() if s.get('multi_sni') else ''
            })
        return transformed_list if transformed_list else DEFAULT_SERVER_CONFIGS
    except (json.JSONDecodeError, Exception) as e:
        logging.error(f"Error processing server configs: {e}. Using default list.")
        return DEFAULT_SERVER_CONFIGS

async def get_platega_tariffs_async() -> list:
    """Получает тарифы, доступные для оплаты через Platega"""
    conn = await _get_db_connection()
    if not conn: return []
    try:
        async with conn.cursor() as cur:
            await cur.execute("""
                SELECT * FROM tariffs 
                WHERE is_active = 1 
                AND (payment_method IN ('platega', 'both', 'all') OR payment_method IS NULL)
                ORDER BY sort_order, id
            """)
            rows = await cur.fetchall()
            # Преобразуем в список словарей
            columns = [desc[0] for desc in cur.description]
            return [dict(zip(columns, row)) for row in rows]
    except Exception as e:
        logging.error(f"Error getting Platega tariffs: {e}")
        return []
    finally:
        if conn: await conn.close()

async def get_subscription_details_by_uuid_async(uuid: str) -> dict | None:
    # 0005: Получение данных подписки пользователя по UUID клиента XUI
    conn = await _get_db_connection()
    if not conn: return None
    try:
        async with conn.cursor() as cur:
            await cur.execute("SELECT username, subscription_end_date, limit_ip, telegram_id FROM users WHERE xui_client_uuid = ?", (uuid,))
            result = await cur.fetchone()
            if not result: return None
            username, end_date_iso, limit_ip, telegram_id = result
            details = {"username": username, "telegram_id": telegram_id, "limit_ip_display": str(limit_ip) if limit_ip and limit_ip > 0 else "Без лимита", "end_date_formatted": "Нет данных", "end_date_iso": end_date_iso, "end_date_msk_str": None, "sub_status": None, "time_left_str": None}
            if end_date_iso:
                try:
                    dt_obj = datetime.fromisoformat(end_date_iso)
                    moscow_tz = pytz.timezone('Europe/Moscow')
                    dt_msk = dt_obj.astimezone(moscow_tz) if dt_obj.tzinfo else moscow_tz.localize(dt_obj)
                    now_msk = datetime.now(moscow_tz)
                    details["end_date_formatted"] = dt_msk.strftime('%d.%m.%Y %H:%M')
                    details["end_date_msk_str"] = f"{details['end_date_formatted']} МСК"
                    delta = dt_msk - now_msk
                    if delta.total_seconds() > 0:
                        details["sub_status"] = "Активна"
                        days, rem = divmod(delta.total_seconds(), 86400)
                        hours, rem = divmod(rem, 3600)
                        details["days_left"] = int(days)
                        # Убираем минуты, показываем только дни и часы
                        parts = [f"{int(d)} дн." for d in [days] if d > 0] + [f"{int(h)} ч." for h in [hours] if h > 0]
                        details["time_left_str"] = " ".join(parts) if parts else "меньше часа"
                    else:
                        details["sub_status"] = "Истекла"; details["time_left_str"] = "—"
                        details["days_left"] = 0
                except (ValueError, TypeError):
                    details["end_date_formatted"] = "Ошибка формата даты"
            return details
    finally:
        if conn: await conn.close()

async def get_user_vless_overrides_async(telegram_id: int) -> list[str]:
    # 0006: Дополнительные (индивидуальные) VLESS‑ссылки пользователя, при активной подписки
    conn = await _get_db_connection()
    if not conn: return []
    try:
        async with conn.cursor() as cur:
            now_iso = datetime.now(timezone.utc).isoformat()
            await cur.execute("SELECT vless_link FROM user_vless_overrides WHERE telegram_id = ? AND expires_at_utc > ?", (telegram_id, now_iso))
            rows = await cur.fetchall()
            return [row[0].strip() for row in rows if row and row[0]]
    finally:
        if conn: await conn.close()

async def get_user_uuid_by_telegram_id_async(telegram_id: int) -> str | None:
    try:
        conn = await _get_db_connection()
        if not conn:
            return None
        try:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT xui_client_uuid
                    FROM users
                    WHERE telegram_id = ? AND xui_client_uuid IS NOT NULL AND xui_client_uuid != ''
                    ORDER BY (
                        CASE WHEN subscription_end_date IS NOT NULL AND subscription_end_date > datetime('now') THEN 0 ELSE 1 END
                    ), datetime(subscription_end_date) DESC
                    LIMIT 1
                    """,
                    (int(telegram_id),)
                )
                row = await cur.fetchone()
                return row[0] if row and row[0] else None
        finally:
            await conn.close()
    except Exception as e:
        logging.error(f"get_user_uuid_by_telegram_id_async error: {e}")
        return None

def _cache_get_sub_results(cache_key: str):
    # 0007: Получение результатов подписи из локального кэша по ключу
    entry = _SUB_RESULTS_CACHE.get(cache_key)
    if not entry or time.time() - entry.get('ts', 0) > _SUB_RESULTS_TTL_SECONDS: return None
    return entry.get('data')
def _cache_put_sub_results(cache_key: str, data):
    # 0008: Сохранение результатов подписи в локальный кэш с отметкой времени
    _SUB_RESULTS_CACHE[cache_key] = {'data': data, 'ts': time.time()}
async def _fetch_single_server(session: httpx.AsyncClient, idx: int, config: dict, subid: str, timeout: float):
    url = f"{config['url']}/sub/{subid}"
    try:
        # Используем более агрессивный таймаут для браузеров, более мягкий для приложений
        # connect=2.0 - таймаут на подключение (быстрый отказ при недоступности)
        # timeout - общий таймаут на весь запрос (включая чтение данных)
        timeout_obj = httpx.Timeout(timeout, connect=min(2.0, timeout * 0.4))
        resp = await session.get(url, timeout=timeout_obj)
        if resp.status_code != 200:
            return idx, config['name'], None, None, f"bad status {resp.status_code}"

        # заголовок после успешного статуса
        hdr = resp.headers.get('Subscription-Userinfo')

        base64_payload = resp.text.strip()
        if not base64_payload:
            return idx, config['name'], [], hdr, None

        links_list = base64.b64decode(base64_payload).decode('utf-8').strip().split('\n')
        return idx, config['name'], links_list, hdr, None

    except (httpx.TimeoutException, httpx.ConnectTimeout, httpx.ReadTimeout) as e:
        logging.debug(f"Timeout for server {config['name']}: {e}")
        return idx, config['name'], None, None, "timeout"
    except Exception as e:
        logging.error(f"Failed to process server {config['name']}: {e}")
        return idx, config['name'], None, None, str(e)
async def fetch_all_server_results_async(subid: str, server_configs: list, timeout_sec: float = 3.0):
    # 0010: Параллельный запрос подписок ко всем серверам и агрегация результатов
    cache_key = f"sub_results:{subid}"
    if (cached := _cache_get_sub_results(cache_key)): return cached.get('results_by_index', {}), cached.get('user_info_header')
    results_by_index, user_info_header = {}, None
    if not server_configs: return results_by_index, user_info_header
    async with httpx.AsyncClient(verify=False) as client:
        tasks = [_fetch_single_server(client, idx, cfg, subid, timeout_sec) for idx, cfg in enumerate(server_configs)]
        # Используем return_exceptions=True чтобы не блокироваться на ошибках/таймаутах
        results = await asyncio.gather(*tasks, return_exceptions=True)
    for result in results:
        # Обрабатываем как успешные результаты, так и исключения
        if isinstance(result, Exception):
            logging.debug(f"Exception in server fetch: {result}")
            continue
        idx, name, links, hdr, err = result
        results_by_index[idx] = {'name': name, 'links': links, 'header': hdr, 'error': err}
        if user_info_header is None and hdr:
            user_info_header = hdr
    _cache_put_sub_results(cache_key, {'results_by_index': results_by_index, 'user_info_header': user_info_header})
    return results_by_index, user_info_header
def format_vless_for_router(vless_url: str) -> str:
    # 0011: Упорядочивание параметров VLESS ключа для совместимости с роутерами
    try:
        parsed, params_list = urlparse(vless_url), parse_qsl(urlparse(vless_url).query, keep_blank_values=True)
        params_dict, order = dict(params_list), ['type', 'security', 'pbk', 'fp', 'sni', 'sid', 'spx', 'flow']
        ordered_pairs = [(k, params_dict[k]) for k in order if k in params_dict] + [(k, v) for k, v in params_list if k not in order]
        return urlunparse(parsed._replace(query=urlencode(ordered_pairs, doseq=True), fragment=''))
    except Exception: return vless_url
def modify_vless_sni(vless_url: str, new_sni: str) -> str:
    # 0011a: Замена SNI в VLESS ссылке
    try:
        parsed = urlparse(vless_url)
        params_list = parse_qsl(parsed.query, keep_blank_values=True)
        params_dict = dict(params_list)
        # Заменяем или добавляем параметр sni
        params_dict['sni'] = new_sni
        # Упорядочиваем параметры для совместимости
        order = ['type', 'security', 'pbk', 'fp', 'sni', 'sid', 'spx', 'flow']
        ordered_pairs = [(k, params_dict[k]) for k in order if k in params_dict] + [(k, v) for k, v in params_list if k not in order and k != 'sni']
        return urlunparse(parsed._replace(query=urlencode(ordered_pairs, doseq=True)))
    except Exception: return vless_url
def is_browser(user_agent: str) -> bool: return any(b in user_agent for b in ['Mozilla', 'Chrome', 'Safari', 'Firefox', 'Opera', 'Edge'])  # 0012: Примитивная проверка, что это браузер
def parse_user_info(header_str: str | None) -> dict:
    # 0013: Парсинг заголовка Subscription-Userinfo в словарь с числами
    if not header_str: return {}
    info = {}
    try:
        for part in header_str.split(';'):
            if '=' in part: info[part.strip().split('=', 1)[0]] = int(part.strip().split('=', 1)[1])
    except (ValueError, IndexError): return {}
    return info
def format_bytes(byte_count: int | None) -> str:
    # 0014: Форматирование байтов в (КБ/МБ/ГБ)
    if byte_count is None: return "0 Б"
    power, n, labels = 1024, 0, {0: 'Б', 1: 'КБ', 2: 'МБ', 3: 'ГБ', 4: 'ТБ'}
    while byte_count >= power and n < len(labels) - 1: byte_count /= power; n += 1
    return f"{byte_count:.2f} {labels[n]}"

async def _get_db_rw_connection():
    """
    Подключение к БД для записи.
    Устанавливает WAL режим и настройки для безопасной параллельной работы с ботом и веб-админкой.
    КРИТИЧЕСКИ ВАЖНО: Всегда устанавливаем WAL, чтобы не перезаписывать журналы, созданные другими процессами.
    """
    try:
        conn = await aiosqlite.connect(DATABASE_NAME, timeout=30)
        # КРИТИЧЕСКИ ВАЖНО: Всегда устанавливаем WAL для безопасной параллельной работы
        await conn.execute("PRAGMA journal_mode=WAL;")
        await conn.execute("PRAGMA synchronous=NORMAL;")
        await conn.execute("PRAGMA busy_timeout=30000;")  # Унифицированный таймаут 30 сек
        await conn.execute("PRAGMA foreign_keys=ON;")
        return conn
    except aiosqlite.Error as e:
        logging.error(f"Failed to open RW database: {e}")
        return None

async def ensure_partner_columns_exist():
    conn = await _get_db_rw_connection()
    if not conn:
        return
    try:
        async with conn.cursor() as cur:
            await cur.execute("PRAGMA table_info(users)")
            cols = [row[1] for row in await cur.fetchall()]
            if 'partner_balance_rub' not in cols:
                await cur.execute("ALTER TABLE users ADD COLUMN partner_balance_rub REAL DEFAULT 0")
            if 'partner_ref_code' not in cols:
                await cur.execute("ALTER TABLE users ADD COLUMN partner_ref_code TEXT")
        await conn.commit()
    except Exception as e:
        logging.error(f"ensure_partner_columns_exist failed: {e}")
    finally:
        await conn.close()

def _gen_partner_code(telegram_id: int) -> str:
    postfix = ''.join(random.choice(string.ascii_lowercase) for _ in range(5))
    return f"{telegram_id}{postfix}"

@app.get("/sub/{subid}")
async def merge_subs(subid: str, request: Request):
    # 0015: Основной роут — HTML страница (для браузера) и текстовая подписка (для приложений)
    user_agent = request.headers.get('user-agent', '')
    if is_browser(user_agent):
        server_configs, sub_details, tariffs, platega_methods = await asyncio.gather(
            get_server_configs_from_db_async(), 
            get_subscription_details_by_uuid_async(subid),
            get_platega_tariffs_async(),
            get_db_setting_async('platega_enabled_methods', '[2]')
        )
        # Парсим методы Platega
        try:
            platega_methods_list = json.loads(platega_methods) if isinstance(platega_methods, str) else platega_methods
            if not isinstance(platega_methods_list, list):
                platega_methods_list = [2]  # Fallback на СБП
        except Exception:
            platega_methods_list = [2]  # Fallback на СБП
        sub_details = sub_details or {}
        # Уменьшаем таймаут для браузерных запросов: 2.5 секунды вместо 6.0
        # Это ускорит загрузку страницы, даже если некоторые серверы медленные
        results_by_index, user_info_header = await fetch_all_server_results_async(subid, server_configs, timeout_sec=2.5)
        servers_with_config, raw_vless_link = [], None
        is_expired = sub_details.get('sub_status') == 'Истекла'
        for index in sorted(results_by_index.keys()):
            item = results_by_index[index]
            if item.get('links'):
                server_name = item.get('name', 'Server')
                # Проверяем наличие мульти SNI для этого сервера
                try:
                    cfg = server_configs[index] if index < len(server_configs) else None
                    multi_sni_str = cfg.get('multi_sni', '').strip() if cfg else ''
                    if multi_sni_str:
                        sni_domains = [d.strip() for d in multi_sni_str.split(',') if d.strip()]
                        if sni_domains:
                            server_name = f"{server_name} ({', '.join(sni_domains)})"
                except Exception:
                    pass
                servers_with_config.append(f"{server_name} (Истекла)" if is_expired else server_name)
                if raw_vless_link is None and (vless_link := next((ln for ln in item['links'] if ln and ln.strip().startswith('vless://')), None)):
                    raw_vless_link = format_vless_for_router(vless_link.strip())
        qr_img = qrcode.make(str(request.url)); buf = io.BytesIO(); qr_img.save(buf, format='PNG')
        user_info = parse_user_info(user_info_header)
        traffic_info_str = f"{format_bytes(user_info.get('upload', 0) + user_info.get('download', 0))} из {format_bytes(user_info['total'])}" if 'total' in user_info and user_info['total'] > 0 else None

        db_keys_with_defaults = {
            'project_name': 'VPN',
            'subscription_theme': 'lavender',
            'subscription_template_name': 'subscription.html',
            'app_link_ios': "https://apps.apple.com/ru/app/happ-proxy-utility-plus/id6746188973",
            'app_link_ios_global': "https://apps.apple.com/us/app/happ-proxy-utility/id6504287215",
            'app_link_android': "https://play.google.com/store/apps/details?id=com.happproxy",
            'app_link_android_apk': "https://github.com/Happ-proxy/happ-android/releases/latest/download/Happ.apk",
            'app_link_windows': "https://github.com/Happ-proxy/happ-desktop/releases/latest/download/setup-Happ.x86.exe",
            'app_link_mac': "https://apps.apple.com/ru/app/happ-proxy-utility-plus/id6746188973",
            'app_link_linux': "https://github.com/Happ-proxy/happ-desktop/releases/",
            'app_link_v2raytun_ios': "https://apps.apple.com/app/v2raytun/id6476628951",
            'app_link_v2raytun_android': "https://play.google.com/store/apps/details?id=com.v2raytun.app",
            'app_link_v2raytun_windows': "https://storage.v2raytun.com/v2RayTun_Setup.exe",
            'app_link_v2raytun_mac': "https://apps.apple.com/en/app/v2raytun/id6476628951",
            'support_link': None,
            'partner_percent_rub': '10',
            'bot_username': None,
        }
        db_settings = await get_multiple_db_settings_async(db_keys_with_defaults)
        settings = {
            'project_name': db_settings['project_name'],
            'subscription_theme': db_settings['subscription_theme'],
            'subscription_template_name': db_settings['subscription_template_name'],
            'link_ios': db_settings['app_link_ios'],
            'link_ios_global': db_settings['app_link_ios_global'],
            'link_android': db_settings['app_link_android'],
            'link_android_apk': db_settings['app_link_android_apk'],
            'link_windows': db_settings['app_link_windows'],
            'link_mac': db_settings['app_link_mac'],
            'link_linux': db_settings['app_link_linux'],
            'link_v2raytun_ios': db_settings['app_link_v2raytun_ios'],
            'link_v2raytun_android': db_settings['app_link_v2raytun_android'],
            'link_v2raytun_windows': db_settings['app_link_v2raytun_windows'],
            'link_v2raytun_mac': db_settings['app_link_v2raytun_mac'],
            'support_link': db_settings.get('support_link'),
        }

        context = {
            "request": request, "link": str(request.url), "sub_details": sub_details, "traffic_info": traffic_info_str,
            "qr_code_data": f"data:image/png;base64,{base64.b64encode(buf.getvalue()).decode('utf-8')}",
            "servers_with_config": servers_with_config, "raw_vless_link": raw_vless_link,
            "tariffs": tariffs, "telegram_id": sub_details.get('telegram_id'),
            "platega_methods": platega_methods_list
        }
        context.update(settings)
        # 0018: Формирование Base64 ссылки подписки для отправки sendtv happ
        try:
            context['subscription_base64'] = base64.b64encode(str(request.url).encode('utf-8')).decode('utf-8')
        except Exception:
            context['subscription_base64'] = ''
        
        base_redirect_url = str(request.url_for('redirect_app'))
        encrypted_happ_link = "#" 
        try:
            original_link = str(request.url)
            async with httpx.AsyncClient(timeout=5.0) as client:
                api_url = "https://crypto.happ.su/api.php"
                resp = await client.post(api_url, json={"url": original_link})

                if resp.status_code == 200:
                    response_data = resp.json()
                    happ_url = response_data.get("encrypted_link")

                    if happ_url and happ_url.startswith("happ://crypt3/"):
                        encrypted_happ_link = f"{base_redirect_url}?target={quote_plus(happ_url)}"
                    else:
                         logging.error(f"Crypto API returned invalid data: {response_data}")
                else:
                    logging.error(f"Crypto API failed with status {resp.status_code}: {resp.text}")
        except Exception as e:
            logging.error(f"Failed to call crypto API: {e}")
            
        context['encrypted_happ_link'] = encrypted_happ_link
        context['auto_add_link'] = f"{base_redirect_url}?target={quote_plus('happ://add/' + context['link'])}"
        context['v2raytun_auto_add_link'] = f"{base_redirect_url}?target={quote_plus('v2raytun://import/' + context['link'])}"
        
        theme = settings['subscription_theme'].lower()
        base_template_from_db = settings['subscription_template_name']
        theme_map = {
            'light': 'subscription_light.html',
            'dark': 'subscription_dark.html',
            'darkbase': 'subscription_darkbase.html',
            'lavender': 'subscription.html',
            'custom': 'subscription_custom.html',
            'happcrypt': 'subscription_happcrypt.html',
            'base': 'subscription_base.html',
            'plategapay': 'subscription_plategapay.html',
        }
        chosen_template = theme_map.get(theme, base_template_from_db)
        
        return templates.TemplateResponse(chosen_template, context)
        
    else:
        
        sub_details, server_configs = await asyncio.gather(get_subscription_details_by_uuid_async(subid), get_server_configs_from_db_async())
        # Для приложений используем более длинный таймаут (5.0 сек), чтобы получить максимум серверов
        # Приложениям важно получить все доступные серверы, даже если они отвечают медленно
        results_by_index, user_info_header = await fetch_all_server_results_async(subid, server_configs, 5.0)
        ua_lc = (user_agent or '').lower()
        all_lines, is_happ, is_hiddify = [], ('happ' in ua_lc), ('hiddify' in ua_lc)
        if is_happ or is_hiddify:
            meta_keys = {'profile_update_interval': '6' if is_happ else '1', 'support_link': None, 'web_page_link': None}
            if is_happ: meta_keys.update({'announce_text': '...', 'happ_routing_settings': None})
            meta_settings = await get_multiple_db_settings_async(meta_keys)
            meta_lines = [f"#profile-update-interval: {meta_settings['profile_update_interval']}"]
            if meta_settings.get('support_link'): meta_lines.append(f"#support-url: {meta_settings['support_link']}")
            if meta_settings.get('web_page_link'): meta_lines.append(f"#profile-web-page-url: {meta_settings['web_page_link']}")
            if is_happ:
                meta_lines.append(f"#announce: base64:{base64.b64encode(meta_settings['announce_text'].encode('utf-8')).decode('utf-8')}")
                if (routing := meta_settings.get('happ_routing_settings')) and routing.lower().startswith('happ://routing/onadd/'): meta_lines.append(routing.strip())
                all_lines.extend(meta_lines)
        # Предварительно получаем список скрытых серверов, включённых для пользователя, чтобы не обращаться к БД в цикле
        enabled_for_user: set[int] = set()
        user_has_success_payment = False
        try:
            if sub_details and sub_details.get('telegram_id'):
                conn = await _get_db_connection()
                if conn:
                    try:
                        async with conn.cursor() as cur:
                            await cur.execute("SELECT server_id FROM user_enabled_servers WHERE telegram_id = ?", (int(sub_details.get('telegram_id')),))
                            rows = await cur.fetchall()
                            enabled_for_user = {int(r[0]) for r in (rows or [])}
                            # Быстрая проверка: есть ли успешные платежи
                            try:
                                await cur.execute("SELECT 1 FROM payments WHERE status='succeeded' AND telegram_id = ? LIMIT 1", (int(sub_details.get('telegram_id')),))
                                rowp = await cur.fetchone()
                                user_has_success_payment = bool(rowp)
                            except Exception:
                                user_has_success_payment = False
                    finally:
                        await conn.close()
        except Exception:
            enabled_for_user = set()
            user_has_success_payment = False

        server_links, first_used_applied = [], False
        for index in sorted(results_by_index.keys()):
            item = results_by_index[index]
            if not (links_list := item.get('links') or []): continue
            # Фильтр скрытых по умолчанию серверов: показываем только если включено у пользователя
            try:
                cfg = server_configs[index]
            except Exception:
                cfg = None
            if cfg:
                srv_id = cfg.get('id')
                hidden_flag = bool(cfg.get('hidden_by_default'))
                enable_on_pay = bool(cfg.get('enable_on_any_payment'))
                if srv_id not in enabled_for_user:
                    # Если сервер доступен только после оплаты — скрываем до первой успешной оплаты
                    if enable_on_pay and not user_has_success_payment:
                        continue
                    # Если скрыт по умолчанию — показываем только если включён у пользователя, либо оплата даёт доступ
                    if hidden_flag and not (enable_on_pay and user_has_success_payment):
                        continue
            display_name = item['name']
            if not first_used_applied:
                display_status = "Истекла❌"
                if sub_details and sub_details.get('sub_status') == "Активна":
                    # Показываем дни, если они > 0, иначе — часы
                    if (sub_details.get('days_left') or 0) > 0:
                        display_status = f"⏳ост {sub_details.get('days_left')}д"
                    else:
                        # Извлекаем часы из time_left_str (формат вида "20 ч."), иначе считаем из end_date
                        tl = sub_details.get('time_left_str') or ''
                        m = re.search(r"(\d+)\s*ч\.?", tl)
                        if m:
                            hours = m.group(1)
                        else:
                        # запасной вариант: вычислим вручную разницу часов
                            try:
                                end_iso = sub_details.get('end_date_iso')
                                if end_iso:
                                    dt_obj = datetime.fromisoformat(end_iso)
                                    moscow_tz = pytz.timezone('Europe/Moscow')
                                    dt_msk = dt_obj.astimezone(moscow_tz) if dt_obj.tzinfo else moscow_tz.localize(dt_obj)
                                    now_msk = datetime.now(moscow_tz)
                                    delta_sec = max((dt_msk - now_msk).total_seconds(), 0)
                                    hours = str(int(delta_sec // 3600))
                                else:
                                    hours = '0'
                            except Exception:
                                hours = '0'
                        display_status = f"⏳ост {hours}ч❗"
                display_name = f"{item['name']} {display_status}"; first_used_applied = True
            # Нумеруем ключи, если с одного URL пришло несколько ссылок
            clean_links = [ln.strip() for ln in links_list if ln and ln.strip()]
            multi = len(clean_links) > 1
            
            # Проверяем наличие мульти SNI для этого сервера
            multi_sni_str = cfg.get('multi_sni', '').strip() if cfg else ''
            sni_domains = []
            if multi_sni_str:
                # Разбиваем домены по запятой
                sni_domains = [d.strip() for d in multi_sni_str.split(',') if d.strip()]
            
            # Если есть мульти SNI, создаем несколько ссылок для каждой исходной ссылки
            if sni_domains and clean_links:
                for i, link in enumerate(clean_links, start=1):
                    if link.startswith('vless://'):
                        # Для каждой SNI создаем отдельную ссылку
                        for sni_domain in sni_domains:
                            modified_link = modify_vless_sni(link.split('#')[0], sni_domain)
                            name_with_sni = f"{display_name} ({sni_domain})" if len(clean_links) == 1 else f"{display_name} № {i} ({sni_domain})"
                            server_links.append(f"{modified_link}#{quote(name_with_sni)}")
                    else:
                        # Для не-VLESS ссылок просто добавляем как есть
                        name_with_idx = f"{display_name} № {i}" if multi else display_name
                        server_links.append(f"{link.split('#')[0]}#{quote(name_with_idx)}")
            else:
                # Обычная обработка без мульти SNI
                for i, link in enumerate(clean_links, start=1):
                    name_with_idx = f"{display_name} № {i}" if multi else display_name
                    server_links.append(f"{link.split('#')[0]}#{quote(name_with_idx)}")
        all_lines.extend(server_links)
        if sub_details and (tg_id := sub_details.get('telegram_id')): all_lines.extend(await get_user_vless_overrides_async(int(tg_id)))
        if sub_details and sub_details.get('sub_status') == 'Активна':
            if extra_links_json := await get_db_setting_async('sub_extra_links_active'):
                try: all_lines.extend(json.loads(extra_links_json))
                except Exception: pass
            # Совместимость: одиночная ссылка
            if single_extra := await get_db_setting_async('sub_extra_link_active'):
                if single_extra.strip(): all_lines.append(single_extra.strip())
        if not any(line.strip() and not line.strip().startswith('#') for line in all_lines):
            if sub_details and sub_details.get('sub_status') == "Активна":
                if backup_link := await get_db_setting_async('sub_vless_bac'): all_lines.append(backup_link.strip())
                else: all_lines.append("vless://0000@127.0.0.1:443?security=tls#❌Сообщите в поддержку ошибка❗")
            else: all_lines.append("vless://0000@127.0.0.1:443?security=tls#❌Подписка_неактивна_или_не_найдена")
        final_payload = base64.b64encode("\n".join(all_lines).encode('utf-8'))
        # 0019: Исправления отображения эмодзи в Profile-Title (Happ, V2RayTun)
        proj_name = await get_db_setting_async('project_name', 'VPN') or 'VPN'
        if len(proj_name) > 25:
            proj_name = proj_name[:25]
        profile_title_b64 = base64.b64encode(proj_name.encode('utf-8')).decode('utf-8')
        headers = {'Profile-Title': f"base64:{profile_title_b64}"}
        if user_info_header: headers['Subscription-Userinfo'] = user_info_header
        if is_happ:
            headers['hide-settings'] = '404'
        if not is_happ and not is_hiddify:
            headers['Update-Always'] = 'true'
            if support_link := await get_db_setting_async('support_link'): headers['Announce-Url'] = support_link
            announce_text = await get_db_setting_async('announce_text', '...')
            headers['Announce'] = f"base64:{base64.b64encode(announce_text.encode('utf-8')).decode('utf-8')}"
        return Response(content=final_payload, media_type='text/plain', headers=headers)

@app.get("/sub/bytg/{telegram_id}")
async def sub_by_tg(telegram_id: int, request: Request):
    try:
        uid = await get_user_uuid_by_telegram_id_async(int(telegram_id))
    except Exception:
        uid = None
    if not uid:
        return HTMLResponse("<h3>Подписка не найдена для указанного пользователя</h3>", status_code=404)
    try:
        target = str(request.url_for('merge_subs', subid=uid))
    except Exception:
        target = f"/sub/{uid}"
    return RedirectResponse(url=target, status_code=302)

@app.get("/miniapp", response_class=HTMLResponse)
async def miniapp_entry(request: Request):
    # Простая страница, которая в окружении Telegram Mini App считает Telegram ID и редиректит на подписку.
    # Для внешнего браузера покажет подсказку.
    return templates.TemplateResponse("miniapp_loading.html", {"request": request})

@app.get("/redirect_app", response_class=HTMLResponse)
async def redirect_app(request: Request, target: str = None):
    # 0016: Вспомогательная страница для безопасного редиректа в приложения (happ://, v2raytun://)
    if not target: 
        return HTMLResponse("<h1>Ошибка: не указан URL.</h1>", status_code=400)
    
    # Получаем ссылку на поддержку из базы данных
    support_link = await get_db_setting_async('support_link')
    
    context = {
        "request": request,
        "target": target,
        "support_link": support_link
    }
    
    return templates.TemplateResponse("redirect_app.html", context)

@app.post("/sendtv/{uid}")
async def send_tv(uid: str, request: Request):
    # 0017: Проксирование отправки подписки на TV по UID
    try:
        payload = await request.json()
        base64_data = (payload or {}).get('data')
        if not uid or len(uid) != 5 or not uid.isalnum():
            return {"ok": False, "error": "invalid_uid"}
        if not base64_data or not isinstance(base64_data, str):
            return {"ok": False, "error": "invalid_data"}
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(f"https://check.happ.su/sendtv/{uid}", json={"data": base64_data})
        if 200 <= resp.status_code < 300:
            return {"ok": True}
        return {"ok": False, "status": resp.status_code, "error": (resp.text or "remote_error")[:300]}
    except Exception as e:
        logging.error(f"/sendtv failed: {e}")
        return {"ok": False, "error": "exception"}


@app.get("/partner/{subid}", response_class=HTMLResponse)
async def partner_page(subid: str, request: Request):
    # 0021: Страница партнёра
    await ensure_partner_columns_exist()
    sub_details = await get_subscription_details_by_uuid_async(subid) or {}
    user_id = sub_details.get('telegram_id')
    settings = await get_multiple_db_settings_async({'project_name':'VPN','partner_percent_rub':'10','bot_username':None})
    partner_percent = int(settings.get('partner_percent_rub') or '10')
    partner_balance = 0.0
    payments_cnt = 0
    partner_link = None
    gen_url = "#"
    if user_id:
        conn = await _get_db_connection()
        try:
            async with conn.cursor() as cur:
                await cur.execute("SELECT partner_ref_code, COALESCE(partner_balance_rub,0) FROM users WHERE telegram_id = ?", (user_id,))
                row = await cur.fetchone()
                partner_code = row[0] if row else None
                partner_balance = float(row[1] or 0) if row else 0.0
                await cur.execute("SELECT COUNT(*) FROM users WHERE invited_by = ? AND invited_by_method = 'partner'", (user_id,))
                referrals_count = int((await cur.fetchone() or [0])[0])
                await cur.execute("SELECT COUNT(*) FROM payments WHERE status='succeeded' AND telegram_id IN (SELECT telegram_id FROM users WHERE invited_by = ? AND invited_by_method = 'partner')", (user_id,))
                c = await cur.fetchone()
                payments_cnt = int(c[0]) if c else 0
                # Keep displayed partner_balance strictly from stored value; do not override with computed value
                await cur.execute("SELECT SUM(amount) FROM payments WHERE status='succeeded' AND currency='RUB' AND telegram_id IN (SELECT telegram_id FROM users WHERE invited_by = ? AND invited_by_method = 'partner')", (user_id,))
                _ = await cur.fetchone()  # fetched but not used for display anymore
        finally:
            if conn: await conn.close()
        if not partner_code:
            rw = await _get_db_rw_connection()
            if rw:
                try:
                    async with rw.cursor() as curw:
                        for _ in range(10):
                            candidate = _gen_partner_code(user_id)
                            await curw.execute("SELECT 1 FROM users WHERE partner_ref_code = ?", (candidate,))
                            exists = await curw.fetchone()
                            if not exists:
                                partner_code = candidate
                                break
                        if partner_code:
                            await curw.execute("UPDATE users SET partner_ref_code = ? WHERE telegram_id = ?", (partner_code, user_id))
                            await rw.commit()
                except Exception as e:
                    logging.error(f"Auto-generate partner code failed: {e}")
                finally:
                    await rw.close()
        bot_user = settings.get('bot_username')
        if partner_code and bot_user:
            partner_link = f"https://t.me/{bot_user}?start=par_{partner_code}"
        # Чтение статистики и последних начислений
        conn = await _get_db_connection()
        try:
            async with conn.cursor() as cur:
                await cur.execute("SELECT COUNT(*) FROM users WHERE invited_by = ? AND invited_by_method = 'partner'", (user_id,))
                referrals_count = int((await cur.fetchone() or [0])[0])
                await cur.execute("SELECT COUNT(*) FROM payments WHERE status='succeeded' AND telegram_id IN (SELECT telegram_id FROM users WHERE invited_by = ? AND invited_by_method = 'partner')", (user_id,))
                c = await cur.fetchone()
                payments_cnt = int(c[0]) if c else 0
                try:
                    await cur.execute("SELECT 1 FROM partner_accruals LIMIT 1")
                    have_table = True
                except Exception:
                    have_table = False
                accruals = []
                total_pages = 0
                current_page = 1
                per_page = 5
                if have_table:

                    await cur.execute("SELECT COUNT(*) FROM partner_accruals WHERE partner_id = ?", (user_id,))
                    total_count = int((await cur.fetchone() or [0])[0])
                    total_pages = (total_count + per_page - 1) // per_page
                    await cur.execute(
                        """
                        SELECT created_at, payer_id, amount, currency, percent, bonus
                        FROM partner_accruals
                        WHERE partner_id = ?
                        ORDER BY datetime(created_at) DESC
                        LIMIT ? OFFSET 0
                        """,
                        (user_id, per_page)
                    )
                    rows = await cur.fetchall()
                    from datetime import datetime, timezone
                    msk = pytz.timezone('Europe/Moscow')
                    for r in (rows or []):
                        created_raw = r[0]
                        created_dt = None
                        try:
                            created_dt = datetime.fromisoformat(created_raw)
                        except Exception:
                            try:
                                created_dt = datetime.strptime(created_raw, "%Y-%m-%d %H:%M:%S")
                            except Exception:
                                created_dt = None
                        if created_dt and created_dt.tzinfo is None:
                            created_dt = created_dt.replace(tzinfo=timezone.utc)
                        created_msk = created_dt.astimezone(msk).strftime('%d.%m.%Y %H:%M МСК') if created_dt else created_raw
                        accruals.append({
                            'created_msk': created_msk,
                            'payer_id': r[1],
                            'bonus': r[5],
                        })
        finally:
            if conn: await conn.close()
        gen_url = str(request.url_for('partner_generate', subid=subid))

    ctx = {
        'request': request,
        'project_name': settings.get('project_name', 'VPN'),
        'partner_percent': partner_percent,
        'partner_balance_rub': partner_balance,
        'referrals_count': locals().get('referrals_count', 0),
        'referrals_payments_count': payments_cnt,
        'partner_link': partner_link,
        'generate_link_url': gen_url,
        'accruals': locals().get('accruals', []),
        'total_pages': locals().get('total_pages', 0),
        'current_page': locals().get('current_page', 1),
        'per_page': locals().get('per_page', 5),
        'subid': subid,
    }
    return templates.TemplateResponse('partner.html', ctx)


@app.get("/partner/{subid}/accruals", response_class=JSONResponse)
async def partner_accruals_api(subid: str, request: Request, page: int = 1, limit: int = 5):
    # 0021: API истории начислений партнёра (JSON, пагинация)
    sub_details = await get_subscription_details_by_uuid_async(subid) or {}
    user_id = sub_details.get('telegram_id')
    if not user_id:
        return JSONResponse({'items': [], 'total_pages': 0, 'page': 1})
    page = max(1, int(page or 1))
    limit = max(1, min(50, int(limit or 5)))
    offset = (page - 1) * limit
    conn = await _get_db_connection()
    if not conn:
        return JSONResponse({'items': [], 'total_pages': 0, 'page': page})
    try:
        async with conn.cursor() as cur:
            await cur.execute("SELECT COUNT(*) FROM partner_accruals WHERE partner_id = ?", (user_id,))
            total_count = int((await cur.fetchone() or [0])[0])
            total_pages = (total_count + limit - 1) // limit
            await cur.execute(
                """
                SELECT created_at, payer_id, amount, currency, percent, bonus
                FROM partner_accruals
                WHERE partner_id = ?
                ORDER BY datetime(created_at) DESC
                LIMIT ? OFFSET ?
                """,
                (user_id, limit, offset)
            )
            rows = await cur.fetchall()
            from datetime import datetime, timezone
            msk = pytz.timezone('Europe/Moscow')
            items = []
            for r in (rows or []):
                created_raw = r[0]
                created_dt = None
                try:
                    created_dt = datetime.fromisoformat(created_raw)
                except Exception:
                    try:
                        created_dt = datetime.strptime(created_raw, "%Y-%m-%d %H:%M:%S")
                    except Exception:
                        created_dt = None
                if created_dt and created_dt.tzinfo is None:
                    created_dt = created_dt.replace(tzinfo=timezone.utc)
                created_msk = created_dt.astimezone(msk).strftime('%d.%m.%Y %H:%M МСК') if created_dt else created_raw
                items.append({
                    'created_msk': created_msk,
                    'payer_id': r[1],
                    'bonus': r[5],
                })
    finally:
        await conn.close()
    return JSONResponse({'items': items, 'total_pages': total_pages, 'page': page})


@app.post("/api/create-platega-payment")
async def create_platega_payment_proxy(request: Request):
    """
    Прокси для создания платежа Platega через бота.
    Безопасно проксирует запросы на бота (порт 8081).
    ВАЖНО: Передает initData из заголовка для валидации на стороне бота.
    """
    try:
        data = await request.json()
        
        # Получаем initData из заголовка запроса (если есть)
        init_data = request.headers.get('X-Telegram-Init-Data')
        
        # Получаем URL бота из настроек или используем дефолтный
        bot_api_url = await get_db_setting_async('bot_webhook_url', 'http://127.0.0.1:8081')
        if not bot_api_url.startswith('http'):
            bot_api_url = f'http://{bot_api_url}'
        
        # Формируем заголовки для проксирования
        headers = {
            "Content-Type": "application/json",
        }
        # Передаем initData в заголовке, если он есть
        if init_data:
            headers["X-Telegram-Init-Data"] = init_data
        
        # Проксируем запрос на бота
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                f"{bot_api_url}/api/create-platega-payment",
                headers=headers,
                json=data
            )
            resp.raise_for_status()
            return JSONResponse(resp.json())
    except httpx.HTTPError as e:
        logging.error(f"Error proxying Platega payment request: {e}")
        return JSONResponse({"success": False, "error": f"Failed to connect to bot: {str(e)}"}, status_code=502)
    except Exception as e:
        logging.error(f"Error creating Platega payment: {e}")
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)

@app.get("/partner/{subid}/gen", response_class=HTMLResponse, name='partner_generate')
async def partner_generate(subid: str, request: Request):
    # 0020: Генерация партнёрского кода и возврат на страницу
    await ensure_partner_columns_exist()
    sub_details = await get_subscription_details_by_uuid_async(subid) or {}
    user_id = sub_details.get('telegram_id')
    if not user_id:
        return HTMLResponse("<h3>Пользователь не найден</h3>", status_code=404)
    conn = await _get_db_rw_connection()
    if not conn:
        return HTMLResponse("<h3>DB недоступна</h3>", status_code=500)
    try:
        async with conn.cursor() as cur:
            await cur.execute("SELECT partner_ref_code FROM users WHERE telegram_id = ?", (user_id,))
            row = await cur.fetchone()
            code = row[0] if row else None
            if not code:
                for _ in range(10):
                    candidate = _gen_partner_code(user_id)
                    await cur.execute("SELECT 1 FROM users WHERE partner_ref_code = ?", (candidate,))
                    exists = await cur.fetchone()
                    if not exists:
                        code = candidate
                        break
                if not code:
                    return HTMLResponse("<h3>Не удалось создать код</h3>", status_code=500)
                await cur.execute("UPDATE users SET partner_ref_code = ? WHERE telegram_id = ?", (code, user_id))
        await conn.commit()
    finally:
        await conn.close()
    back = str(request.url_for('partner_page', subid=subid))
    return RedirectResponse(url=back, status_code=302)

if __name__ == '__main__':
    import uvicorn
    logging.info("3XUIStore: модуль обработки подписок запущен.")
    uvicorn.run("run:app", host='127.0.0.1', port=8282)