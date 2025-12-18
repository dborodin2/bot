import json
from quart import Quart, render_template, request, redirect, url_for, flash, g, abort, jsonify, send_file, send_from_directory, Blueprint, session
from functools import wraps
import os
import httpx
import subprocess
import sys
import random
import string
from datetime import datetime, timezone, timedelta
import math
from werkzeug.utils import secure_filename
import zipfile
import tempfile
import pytz
import aiofiles
import asyncio
# Добавлено для корректного импорта модулей из корня проекта
# Убеждаемся, что корень проекта в sys.path (критично для hypercorn multiprocessing workers)
# Это должно быть выполнено ДО любых импортов модулей из web_admin
_project_root = os.path.abspath(os.path.dirname(os.path.dirname(__file__)))
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)
from tg_sender import send_telegram_message
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from keyboards import get_back_to_main_keyboard
from typing import Optional
import re

from x_ui_manager import XUIManager
import db_helpers
from subscription_manager import grant_subscription, get_subscription_link
from app_config import app_conf

xui_manager_instance = XUIManager()

# --- Настройка логирования ---
import logging
from loguru import logger
from werkzeug.exceptions import HTTPException

LOGS_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'logs')
os.makedirs(LOGS_DIR, exist_ok=True)

# Настройка loguru
logger.remove()
# Используем enqueue=True для безопасной записи в файл в Windows (избегает блокировок)
# И delay=True чтобы не блокировать при старте
logger.add(
    os.path.join(LOGS_DIR, "web_admin.log"), 
    rotation="10 MB", 
    retention="10 days", 
    encoding="utf-8", 
    level="INFO",
    enqueue=True,  # Потокобезопасная запись
    backtrace=True,
    diagnose=True
)

# Настройка стандартного logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(os.path.join(LOGS_DIR, "web_admin.log"), encoding="utf-8"),
        logging.StreamHandler()
    ]
)

logger.info("Веб-админка запущена")

for _name in (
    'apscheduler',
    'apscheduler.executors.default',
    'apscheduler.scheduler',
    'apscheduler.jobstores.default',
):
    _lg = logging.getLogger(_name)
    _lg.setLevel(logging.WARNING)
    _lg.propagate = False

# --- Настройки ---
# Путь к БД должен быть относительным от корня проекта, а не от папки web_admin
DATABASE_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'vpn_bot.db')

# SECRET_KEY для сессий - храним в БД для работы с несколькими workers
# Это критично для работы с несколькими workers, чтобы сессии не терялись
import base64
import asyncio
import aiosqlite

async def _get_or_create_secret_key_async():
    """Асинхронно получает SECRET_KEY из БД или создает новый"""
    SECRET_KEY_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), '.web_admin_secret_key')
    
    try:
        async with aiosqlite.connect(DATABASE_PATH, timeout=10) as conn:
            await conn.execute("PRAGMA journal_mode=WAL;")
            
            # Пытаемся получить ключ из БД
            async with conn.execute("SELECT value FROM settings WHERE key = 'web_admin_secret_key'") as cursor:
                row = await cursor.fetchone()
            
            if row and row[0]:
                # Ключ найден в БД - декодируем из base64
                try:
                    secret_key = base64.b64decode(row[0])
                    logger.info("[SECRET_KEY] Загружен из БД")
                    return secret_key
                except Exception as e:
                    logger.warning(f"[SECRET_KEY] Ошибка декодирования ключа из БД: {e}, генерируем новый")
            
            # Ключа нет в БД - проверяем файл для миграции
            secret_key = None
            if os.path.exists(SECRET_KEY_FILE):
                try:
                    with open(SECRET_KEY_FILE, 'rb') as f:
                        secret_key = f.read()
                    logger.info("[SECRET_KEY] Найден ключ в файле, переносим в БД")
                except Exception as e:
                    logger.warning(f"[SECRET_KEY] Ошибка чтения ключа из файла: {e}")
            
            # Если ключа нет ни в БД, ни в файле - генерируем новый
            if not secret_key:
                secret_key = os.urandom(32)
                logger.info("[SECRET_KEY] Сгенерирован новый ключ")
            
            # Сохраняем в БД
            secret_key_b64 = base64.b64encode(secret_key).decode('utf-8')
            try:
                await conn.execute(
                    "INSERT OR REPLACE INTO settings (key, value, description) VALUES (?, ?, ?)",
                    ('web_admin_secret_key', secret_key_b64, 'Секретный ключ для сессий веб-админки (base64)')
                )
                await conn.commit()
                logger.info("[SECRET_KEY] Ключ сохранен в БД")
            except Exception as e:
                logger.error(f"[SECRET_KEY] Ошибка сохранения ключа в БД: {e}")
                # Fallback: сохраняем в файл для обратной совместимости
                try:
                    with open(SECRET_KEY_FILE, 'wb') as f:
                        f.write(secret_key)
                    os.chmod(SECRET_KEY_FILE, 0o600)
                    logger.info("[SECRET_KEY] Сохранен в файл как fallback")
                except Exception:
                    pass
            
            return secret_key
            
    except Exception as e:
        logger.error(f"[SECRET_KEY] Ошибка при работе с БД: {e}, используем fallback на файл")
        # Fallback на файл для обратной совместимости
        if os.path.exists(SECRET_KEY_FILE):
            try:
                with open(SECRET_KEY_FILE, 'rb') as f:
                    secret_key = f.read()
                logger.info("[SECRET_KEY] Загружен из файла (fallback)")
                return secret_key
            except Exception:
                pass
        
        # Если ничего не получилось - генерируем новый
        secret_key = os.urandom(32)
        try:
            with open(SECRET_KEY_FILE, 'wb') as f:
                f.write(secret_key)
            os.chmod(SECRET_KEY_FILE, 0o600)
            logger.warning("[SECRET_KEY] Сгенерирован новый ключ и сохранен в файл (fallback)")
        except Exception:
            logger.error("[SECRET_KEY] Не удалось сохранить ключ ни в БД, ни в файл!")
        return secret_key

# Выполняем async функцию синхронно при импорте модуля
# Это безопасно, так как происходит до создания event loop приложения
try:
    SECRET_KEY = asyncio.run(_get_or_create_secret_key_async())
except RuntimeError:
    # Если уже есть запущенный event loop (редкий случай),
    # используем fallback на синхронный доступ
    import sqlite3
    SECRET_KEY_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), '.web_admin_secret_key')
    try:
        conn = sqlite3.connect(DATABASE_PATH, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL;")
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM settings WHERE key = 'web_admin_secret_key'")
        row = cursor.fetchone()
        if row and row[0]:
            SECRET_KEY = base64.b64decode(row[0])
            logger.info("[SECRET_KEY] Загружен из БД (синхронный fallback)")
        else:
            # Проверяем файл для миграции
            if os.path.exists(SECRET_KEY_FILE):
                with open(SECRET_KEY_FILE, 'rb') as f:
                    SECRET_KEY = f.read()
                logger.info("[SECRET_KEY] Загружен из файла (синхронный fallback)")
            else:
                SECRET_KEY = os.urandom(32)
                logger.info("[SECRET_KEY] Сгенерирован новый ключ (синхронный fallback)")
            
            # Сохраняем в БД
            if SECRET_KEY:
                secret_key_b64 = base64.b64encode(SECRET_KEY).decode('utf-8')
                try:
                    cursor.execute(
                        "INSERT OR REPLACE INTO settings (key, value, description) VALUES (?, ?, ?)",
                        ('web_admin_secret_key', secret_key_b64, 'Секретный ключ для сессий веб-админки (base64)')
                    )
                    conn.commit()
                except Exception:
                    pass
        conn.close()
    except Exception:
        # Последний fallback - генерируем новый
        SECRET_KEY = os.urandom(32)
        logger.warning("[SECRET_KEY] Использован последний fallback - сгенерирован новый ключ")

# --- Инициализация Quart ---
app = Quart(__name__)
app.config['SECRET_KEY'] = SECRET_KEY
app.config['DATABASE_PATH'] = DATABASE_PATH
# Увеличиваем лимит размера тела запроса для массовой отправки новостей (до 50MB)
app.config['MAX_CONTENT_LENGTH'] = 50 * 1024 * 1024  # 50 MB
# Настройка сессий для работы с несколькими workers
# В Quart сессии хранятся в подписанных cookies, поэтому фиксированный SECRET_KEY критичен
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=7)  # Сессии живут 7 дней
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SECURE'] = False  # True если используете HTTPS
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'

# --- Простейшая сессия-авторизация (без сторонних пакетов) ---
def _unauthorized_response():
    try:
        is_api_path = '/api/' in request.path
        wants_json = (request.accept_mimetypes and request.accept_mimetypes.accept_json and \
                      request.accept_mimetypes['application/json'] >= request.accept_mimetypes['text/html'])
        is_xhr = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        if is_api_path or wants_json or is_xhr:
            return jsonify({'error': 'unauthorized', 'login_url': url_for('admin.login', _external=False)}), 401
    except Exception:
        pass
    return redirect(url_for('admin.login', next=request.url))

def login_required(func):
    @wraps(func)
    async def _wrapped(*args, **kwargs):
        if not session.get('admin_user_id'):
            resp = _unauthorized_response()
            return resp
        return await func(*args, **kwargs)
    return _wrapped

class AdminUser:
    def __init__(self, user_id: str):
        self.id = user_id

class _CurrentUser:
    @property
    def is_authenticated(self) -> bool:
        return bool(session.get('admin_user_id'))

current_user = _CurrentUser()

async def login_user(user: AdminUser):
    session['admin_user_id'] = str(user.id)

async def logout_user():
    session.pop('admin_user_id', None)

# --- Фильтры Jinja: безопасное имя для отображения/заголовков ---
def _safe_name(value: str, max_len: int = 50) -> str:
    try:
        import re
        s = value or ""
        # убрать непечатаемые символы
        s = "".join(ch for ch in s if ch.isprintable())
        # нормализовать пробелы
        s = re.sub(r"\s+", " ", s).strip()
        # оставить безопасные ASCII символы
        s = re.sub(r"[^A-Za-z0-9 _\.-]", "_", s)
        # убрать ведущие точки/слеши
        s = s.lstrip(".\\/")
        # схлопнуть подряд идущие _ и .
        s = re.sub(r"[_.]{2,}", "_", s)
        s = s[:max_len] if len(s) > max_len else s
        return s or "user"
    except Exception:
        return "user"

app.jinja_env.filters['safe_name'] = _safe_name

# Глобальные обработчики ошибок: для API всегда возвращаем JSON
@app.errorhandler(HTTPException)
def handle_http_exception(e: HTTPException):
    try:
        if '/api/' in request.path:
            payload = {
                'error': e.name,
                'message': e.description,
                'code': e.code
            }
            return jsonify(payload), e.code
    except Exception:
        pass
    return e

@app.errorhandler(Exception)
def handle_unexpected_exception(e: Exception):
    logger.exception(f"Unexpected error: {e}")
    try:
        if '/api/' in request.path:
            return jsonify({'error': 'internal_error', 'message': str(e)}), 500
    except Exception:
        pass
    # Для не-API пусть работает стандартный обработчик/страница ошибки
    raise e

# Создаём Blueprint заранее с временным url_prefix
admin_bp = Blueprint('admin', __name__, url_prefix='/')

# Синхронный слой БД удалён. Используйте async_db.async_query_db / async_execute_db.

@admin_bp.before_request
async def _admin_auth_guard():
    try:
        ep = (request.endpoint or '')
        allowed = {
            'admin.login',
            'admin.secret_static',
            'admin.secret_favicon',
            'admin.admin_static',
        }
        if ep in allowed:
            return None
        if not session.get('admin_user_id'):
            return _unauthorized_response()
    except Exception:
        return _unauthorized_response()


# --- Утилита для вызова Gemini (через REST, асинхронная) ---
async def call_gemini_api_async(api_key: str, model: str, prompt_text: str, system_text: Optional[str] = None,
                                temperature: float = 0.7, max_output_tokens: int = 1024) -> dict:
    """Отправляет запрос в Google Generative Language API и возвращает словарь ответа.
    Асинхронная версия с использованием httpx.
    """
    try:
        endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        payload = {
            "contents": [
                {
                    "parts": [{"text": prompt_text}]
                }
            ],
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": max_output_tokens
            }
        }
        # systemInstruction поддерживается моделями 1.5+
        if system_text:
            payload["systemInstruction"] = {"parts": [{"text": system_text}]}

        # Простейший экспоненциальный бэкофф на перегрузке/лимитах
        timeout = httpx.Timeout(30.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            for attempt in range(3):
                try:
                    resp = await client.post(endpoint, json=payload)
                    resp.raise_for_status()
                    body = resp.json()
                    # Проверяем структурные ошибки внутри JSON
                    if isinstance(body, dict) and 'error' in body:
                        msg = body.get('error', {}).get('message', '')
                        code = body.get('error', {}).get('code')
                        if (code in (429, 500, 503)) or ('overloaded' in msg.lower()) or ('resource_exhausted' in msg.lower()):
                            await asyncio.sleep(1.5 * (2 ** attempt))
                            continue
                    return body
                except httpx.HTTPStatusError as http_err:
                    status = http_err.response.status_code
                    try:
                        err_json = http_err.response.json()
                        msg = err_json.get('error', {}).get('message', str(http_err))
                        code = err_json.get('error', {}).get('code')
                    except Exception:
                        msg = str(http_err)
                        code = status
                    if status in (429, 500, 503) and attempt < 2:
                        await asyncio.sleep(1.5 * (2 ** attempt))
                        continue
                    return {"error": msg, "status": status}
                except Exception as e:
                    # Не HTTP ошибка (например, парсинг) — не ретраем
                    return {"error": str(e)}
        # Если сюда дошли — вернем общий ответ
        return {"error": "Model overloaded. Try again later."}
    except Exception as e:
        return {"error": str(e)}


# --- Санитизация HTML под требования Telegram ---
_ALLOWED_TAGS = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "code", "pre", "a", "tg-spoiler", "blockquote"}

def sanitize_news_html(html: str) -> str:
    if not html:
        return html
    text = html
    # Нормализуем переносы (убираем <br>)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</p>\s*", "\n\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<p[^>]*>", "", text, flags=re.IGNORECASE)
    # Списки -> тире
    text = re.sub(r"</?ul[^>]*>", "", text, flags=re.IGNORECASE)
    def _li_repl(m):
        inner = m.group(1).strip()
        return f"— {inner}\n"
    text = re.sub(r"<li[^>]*>([\s\S]*?)</li>", _li_repl, text, flags=re.IGNORECASE)
    # Заголовки -> жирный + перевод строки
    for h in [1,2,3,4,5,6]:
        text = re.sub(fr"<h{h}[^>]*>([\s\S]*?)</h{h}>", r"<b>\1</b>\n\n", text, flags=re.IGNORECASE)
    # Сохраняем <blockquote> как есть, чтобы Telegram отрисовал цитирование
    # Удаляем все теги, кроме разрешенных; для <a> оставляем только href
    def _tag_replacer(m):
        tag = m.group(1).lower()
        closing = m.group(0).startswith("</")
        if tag not in _ALLOWED_TAGS:
            return ""
        if tag == "a":
            if closing:
                return "</a>"
            # Извлекаем href
            href_match = re.search(r"href\s*=\s*\"([^\"]+)\"|href\s*=\s*'([^']+)'", m.group(0), flags=re.IGNORECASE)
            href = href_match.group(1) if href_match and href_match.group(1) else (href_match.group(2) if href_match else None)
            if not href:
                return ""
            return f"<a href=\"{href}\">"
        # Для остальных разрешенных — чистим атрибуты
        return f"</{tag}>" if closing else f"<{tag}>"

    text = re.sub(r"</?([a-zA-Z0-9\-]+)(?:\s+[^>]*)?>", _tag_replacer, text)
    
    # Балансируем инлайн‑теги внутри блоков <blockquote> и <tg-spoiler>
    def _balance_inline_inside(block_tag: str, s: str) -> str:
        pattern = re.compile(fr"<{block_tag}>([\s\S]*?)</{block_tag}>", re.IGNORECASE)
        def repl(m):
            inner = m.group(1)
            # Считаем дисбаланс для <b> и <i>
            for t in ("b", "i"):
                opens = len(re.findall(fr"<{t}>", inner, flags=re.IGNORECASE))
                closes = len(re.findall(fr"</{t}>", inner, flags=re.IGNORECASE))
                if opens > closes:
                    inner = inner + (f"</{t}>" * (opens - closes))
            return f"<{block_tag}>" + inner + f"</{block_tag}>"
        return pattern.sub(repl, s)

    text = _balance_inline_inside('blockquote', text)
    text = _balance_inline_inside('tg-spoiler', text)
    # Балансируем незакрытые теги (простая корректировка)
    for tag in list(_ALLOWED_TAGS):
        open_cnt = len(re.findall(fr"<{tag}>", text))
        close_cnt = len(re.findall(fr"</{tag}>", text))
        if open_cnt > close_cnt:
            text += "</" + tag + ">" * (open_cnt - close_cnt)
    # Убираем лишние множественные переводы строк (больше двух подряд → два)
    text = re.sub(r"\n{3,}", "\n\n", text)
    # Убираем хвостовые пустые строки
    text = re.sub(r"(\n\s*)+$", "", text)
    return text.strip()


# --- Маршруты (Routes) ---

# --- Маршруты (Routes) ---

@admin_bp.route('/login', methods=['GET', 'POST'])
async def login():
    if current_user.is_authenticated:
        return redirect(url_for('admin.dashboard'))
    if request.method == 'POST':
        form = await request.form
        password_attempt = form.get('password')
        # Асинхронный запрос к БД
        from web_admin.async_db import async_query_db
        admin_password_row = await async_query_db("SELECT value FROM settings WHERE key = 'admin_web_password'", (), one=True)
        if admin_password_row and password_attempt == admin_password_row['value']:
            admin = AdminUser(user_id='1')
            await login_user(admin)
            session.permanent = True  # Делаем сессию постоянной для работы с несколькими workers
            await flash('Вы успешно вошли в систему!', 'success')
            return redirect(url_for('admin.dashboard'))
        else:
            await flash('Неверный пароль.', 'danger')
    return await render_template('login.html')

@admin_bp.route('/logout')
@login_required
async def logout():
    await logout_user()
    await flash('Вы вышли из системы.', 'info')
    return redirect(url_for('admin.login'))

@admin_bp.route('/')
@login_required
async def dashboard():
    from web_admin.async_db import async_query_db
    
    stats = {}
    # Проверяем, существует ли колонка is_blocked
    columns = await async_query_db("PRAGMA table_info(users)", ())
    column_names = [col['name'] for col in columns]
    has_is_blocked = 'is_blocked' in column_names
    
    if has_is_blocked:
        stats['total_users'] = (await async_query_db("SELECT COUNT(*) FROM users WHERE COALESCE(is_blocked, 0) = 0", (), one=True))['COUNT(*)']
        stats['blocked_users'] = (await async_query_db("SELECT COUNT(*) FROM users WHERE COALESCE(is_blocked, 0) = 1", (), one=True))['COUNT(*)']
        stats['active_subs'] = (await async_query_db("SELECT COUNT(*) FROM users WHERE subscription_end_date > datetime('now') AND COALESCE(is_blocked, 0) = 0", (), one=True))['COUNT(*)']
        stats['trial_users'] = (await async_query_db("SELECT COUNT(*) FROM users WHERE is_trial_used = 1 AND COALESCE(is_blocked, 0) = 0", (), one=True))['COUNT(*)']
        try:
            stats['users_today'] = (await async_query_db("SELECT COUNT(*) FROM users WHERE COALESCE(is_blocked,0)=0 AND date(created_at) = date('now')", (), one=True))['COUNT(*)']
            stats['users_week'] = (await async_query_db("SELECT COUNT(*) FROM users WHERE COALESCE(is_blocked,0)=0 AND datetime(created_at) >= datetime('now','-7 days')", (), one=True))['COUNT(*)']
        except Exception:
            stats['users_today'] = 0
            stats['users_week'] = 0
    else:
        stats['total_users'] = (await async_query_db("SELECT COUNT(*) FROM users", (), one=True))['COUNT(*)']
        stats['blocked_users'] = 0
        stats['active_subs'] = (await async_query_db("SELECT COUNT(*) FROM users WHERE subscription_end_date > datetime('now')", (), one=True))['COUNT(*)']
        stats['trial_users'] = (await async_query_db("SELECT COUNT(*) FROM users WHERE is_trial_used = 1", (), one=True))['COUNT(*)']
        try:
            stats['users_today'] = (await async_query_db("SELECT COUNT(*) FROM users WHERE date(created_at) = date('now')", (), one=True))['COUNT(*)']
            stats['users_week'] = (await async_query_db("SELECT COUNT(*) FROM users WHERE datetime(created_at) >= datetime('now','-7 days')", (), one=True))['COUNT(*)']
        except Exception:
            stats['users_today'] = 0
            stats['users_week'] = 0
    
    stats['successful_payments'] = (await async_query_db("SELECT COUNT(*) FROM payments WHERE status = 'succeeded'", (), one=True))['COUNT(*)']
    total_amount_row = await async_query_db("SELECT SUM(amount) FROM payments WHERE status = 'succeeded'", (), one=True)
    # За сегодня (UTC) — количество и сумма
    try:
        today_count_row = await async_query_db("SELECT COUNT(*) FROM payments WHERE status = 'succeeded' AND created_at >= date('now')", (), one=True)
        today_sum_row = await async_query_db("SELECT SUM(amount) FROM payments WHERE status = 'succeeded' AND created_at >= date('now')", (), one=True)
        stats['payments_today_count'] = today_count_row['COUNT(*)'] if today_count_row else 0
        stats['payments_today_sum'] = today_sum_row['SUM(amount)'] if today_sum_row and today_sum_row['SUM(amount)'] else 0
    except Exception:
        stats['payments_today_count'] = 0
        stats['payments_today_sum'] = 0
    stats['total_amount'] = total_amount_row['SUM(amount)'] if total_amount_row and total_amount_row['SUM(amount)'] else 0
    # Разбивка платежей по валютам
    try:
        rows = await async_query_db("SELECT currency, COUNT(*), SUM(amount) FROM payments WHERE status = 'succeeded' GROUP BY currency", ())
        payments_by_currency = []
        for r in rows:
            currency = r['currency']
            count = r['COUNT(*)']
            total = r['SUM(amount)']
            payments_by_currency.append({
                'currency': currency or 'N/A',
                'count': int(count or 0),
                'total': float(total or 0)
            })
        stats['payments_by_currency'] = payments_by_currency
    except Exception:
        stats['payments_by_currency'] = []
    # Промокоды: считаем использованные как те, у которых used_count > 0 (fallback: is_active=0)
    try:
        stats['promo_activated'] = (await async_query_db(
            "SELECT COUNT(*) FROM promo_codes WHERE COALESCE(used_count, 0) > 0", (), one=True
        ))['COUNT(*)']
    except Exception:
        # На старой схеме used_count может отсутствовать
        stats['promo_activated'] = (await async_query_db(
            "SELECT COUNT(*) FROM promo_codes WHERE is_active = 0", (), one=True
        ))['COUNT(*)']
    stats['promo_total'] = (await async_query_db("SELECT COUNT(*) FROM promo_codes", (), one=True))['COUNT(*)']

    # Системная статистика сервера, где запущен бот
    system = get_system_stats()
    return await render_template('dashboard.html', stats=stats, system=system)

def get_system_stats():
    """Возвращает системные метрики сервера: CPU, память, диск.
    CPU: оценка по loadavg(1m) на ядро (в %).
    Память/диск: занято, всего, проценты.
    """
    import os
    import shutil
    result = {
        'cpu_percent': None,
        'load1': None,
        'cores': os.cpu_count() or 1,
        'mem_used_gb': None,
        'mem_total_gb': None,
        'mem_percent': None,
        'disk_used_gb': None,
        'disk_total_gb': None,
        'disk_percent': None,
    }
    # CPU: пробуем psutil (кроссплатформенно), затем loadavg
    try:
        import psutil  # type: ignore
        try:
            # мгновенная оценка без блокировки
            cpu_p = psutil.cpu_percent(interval=None)
            # если psutil вернул None, не трогаем
            if cpu_p is not None:
                result['cpu_percent'] = round(float(cpu_p), 1)
        except Exception:
            pass
        try:
            cores_ps = psutil.cpu_count(logical=True)
            if cores_ps:
                result['cores'] = cores_ps
        except Exception:
            pass
    except Exception:
        # psutil не установлен/не доступен
        pass

    # Fallback: loadavg на ядро (Linux/Unix)
    if result['cpu_percent'] is None:
        try:
            load1, load5, load15 = os.getloadavg()
            result['load1'] = round(load1, 2)
            if result['cores']:
                result['cpu_percent'] = round((load1 / result['cores']) * 100, 1)
        except Exception:
            pass
    # Память: из /proc/meminfo (Linux)
    try:
        meminfo = {}
        with open('/proc/meminfo') as f:
            for line in f:
                if ':' in line:
                    k, v = line.split(':', 1)
                    meminfo[k.strip()] = v.strip()
        if 'MemTotal' in meminfo and 'MemAvailable' in meminfo:
            def kb_to_gb(kb_str):
                # "xxxx kB"
                val_kb = float(kb_str.split()[0])
                return val_kb / (1024**2)
            total_gb = kb_to_gb(meminfo['MemTotal'])
            avail_gb = kb_to_gb(meminfo['MemAvailable'])
            used_gb = max(total_gb - avail_gb, 0)
            percent = round((used_gb / total_gb) * 100, 1) if total_gb > 0 else None
            result.update({
                'mem_used_gb': round(used_gb, 2),
                'mem_total_gb': round(total_gb, 2),
                'mem_percent': percent,
            })
    except Exception:
        pass
    # Диск: корневой раздел
    try:
        du = shutil.disk_usage('/')
        total_gb = du.total / (1024**3)
        used_gb = du.used / (1024**3)
        percent = round((used_gb / total_gb) * 100, 1) if total_gb > 0 else None
        result.update({
            'disk_used_gb': round(used_gb, 2),
            'disk_total_gb': round(total_gb, 2),
            'disk_percent': percent,
        })
    except Exception:
        pass
    return result

@admin_bp.route('/api/system_stats')
@login_required
def api_system_stats():
    try:
        data = get_system_stats()
        return jsonify(data)
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@admin_bp.route('/users__placeholder__moved')
@login_required
def users_list_moved_placeholder():
        return redirect(url_for('admin.users_list'))

@admin_bp.route('/users__placeholder__moved/<int:telegram_id>', methods=['GET', 'POST'])
@login_required
def user_details_moved_placeholder(telegram_id):
        return redirect(url_for('admin.user_details', telegram_id=telegram_id))
    
@admin_bp.route('/users__placeholder__moved/<int:telegram_id>/change_server', methods=['POST'])
@login_required
def change_user_server_moved_placeholder(telegram_id):
    return redirect(url_for('admin.change_user_server', telegram_id=telegram_id))

@admin_bp.route('/settings__placeholder__moved', methods=['GET', 'POST'])
@login_required
def settings_moved_placeholder():
    return redirect(url_for('admin.settings_general'))

@admin_bp.route('/settings/general__placeholder__moved', methods=['GET', 'POST'])
@login_required
def settings_general_moved_placeholder():
        return redirect(url_for('admin.settings_general'))

@admin_bp.route('/settings/texts__placeholder__moved', methods=['GET', 'POST'])
@login_required
def settings_texts_moved_placeholder():
        return redirect(url_for('admin.settings_texts'))

# --- Ajax-обновление одного текста через модальное окно ---
@admin_bp.route('/settings/texts/update__placeholder__moved', methods=['POST'])
@login_required
def settings_texts_update_moved_placeholder():
    return jsonify({'ok': False, 'moved': True}), 404

async def check_server_status_async(server_config):
    """Асинхронно проверяет статус одного сервера."""
    try:
        # Используем get_client, так как он уже содержит логику проверки
        client = await xui_manager_instance.get_client(server_config)
        return client is not None
    except Exception as e:
        app.logger.error(f"Ошибка при проверке статуса сервера {server_config.get('name')}: {e}")
        return False

async def check_single_server_with_timeout(server_config, timeout=1):
    """Проверяет статус одного сервера с таймаутом."""
    try:
        # Создаем задачу с таймаутом
        task = asyncio.create_task(check_server_status_and_stats(server_config))
        result = await asyncio.wait_for(task, timeout=timeout)
        return result
    except asyncio.TimeoutError:
        app.logger.warning(f"Таймаут при проверке сервера {server_config.get('name', 'Unknown')} (ID: {server_config.get('id')})")
        return {'id': server_config.get('id'), 'status': False, 'stats': None, 'timeout': True}
    except Exception as e:
        app.logger.error(f"Ошибка при проверке сервера {server_config.get('name', 'Unknown')}: {e}")
        return {'id': server_config.get('id'), 'status': False, 'stats': None, 'error': str(e)}

async def check_server_status_and_stats(server_config):
    """Проверяет статус и статистику одного сервера."""
    server_id = server_config.get('id')
    server_name = server_config.get('name', 'Unknown')
    
    app.logger.info(f"Проверяем сервер: {server_name} (ID: {server_id})")
    
    try:
        client = await xui_manager_instance.get_client(server_config)
        if not client:
            app.logger.warning(f"Не удалось получить клиент для {server_name}")
            return {'id': server_id, 'status': False, 'stats': None}
        
        app.logger.info(f"Клиент для {server_name} получен успешно")
        
        # Получаем статистику сервера
        stats = None
        try:
            stats = await xui_manager_instance.get_basic_server_stats(server_config)
            app.logger.info(f"Статистика для {server_name}: {stats is not None}")
            
            # Обрабатываем статистику
            if stats:
                # CPU usage
                if 'cpu' in stats:
                    cpu_value = stats['cpu'] if isinstance(stats['cpu'], (int, float)) else stats.get('cpu_usage', 0)
                    stats['cpu_usage'] = round(cpu_value, 1)
                
                # Memory usage
                if 'mem' in stats and isinstance(stats['mem'], dict) and 'total' in stats['mem'] and stats['mem']['total'] > 0:
                    mem_usage = (stats['mem']['current'] / stats['mem']['total']) * 100
                    stats['memory_usage'] = round(mem_usage, 1)
                
                # Disk usage
                if 'disk' in stats and isinstance(stats['disk'], dict) and 'total' in stats['disk'] and stats['disk']['total'] > 0:
                    disk_usage = (stats['disk']['current'] / stats['disk']['total']) * 100
                    stats['disk_usage'] = round(disk_usage, 1)
                
                # Active users
                if 'active_users' not in stats:
                    try:
                        active_users = await xui_manager_instance.get_active_clients_count_for_inbound(server_config)
                        stats['active_users'] = active_users if active_users is not None else 0
                    except:
                        stats['active_users'] = 0

                # Online users
                if 'online_users' not in stats:
                    try:
                        online_users = await xui_manager_instance.get_online_clients_count(server_config)
                        if online_users is not None:
                            stats['online_users'] = online_users
                    except Exception as e:
                        app.logger.debug(f"Не удалось получить online_users: {e}")
            
            app.logger.info(f"Обработанная статистика для {server_name}: CPU={stats.get('cpu_usage', 'N/A')}%, RAM={stats.get('memory_usage', 'N/A')}%, Disk={stats.get('disk_usage', 'N/A')}%, Users={stats.get('active_users', 'N/A')}, Online={stats.get('online_users', 'N/A')}")
        
        except Exception as e:
            app.logger.error(f"Ошибка получения статистики для сервера {server_name}: {e}")
            stats = None
        
        return {'id': server_id, 'status': True, 'stats': stats or {}}
        
    except Exception as e:
        app.logger.error(f"Ошибка подключения к серверу {server_name}: {e}")
        return {'id': server_id, 'status': False, 'stats': None, 'error': str(e)}

async def check_all_servers_parallel(servers_list, timeout=10, single_server_timeout=None):
    """Параллельно проверяет статус всех серверов с таймаутом.
    
    Args:
        servers_list: Список серверов для проверки
        timeout: Общий timeout для всей операции (не используется напрямую, оставлен для совместимости)
        single_server_timeout: Timeout для проверки одного сервера в секундах. Если None, используется timeout.
    """
    await app_conf.load_settings()
    
    # Используем single_server_timeout если указан, иначе timeout
    server_timeout = single_server_timeout if single_server_timeout is not None else timeout
    
    # Создаем задачи для всех серверов с отдельным timeout для каждого
    tasks = [check_single_server_with_timeout(server, server_timeout) for server in servers_list]
    
    # Запускаем все задачи параллельно
    app.logger.info(f"Запускаем параллельную проверку {len(tasks)} серверов с таймаутом {server_timeout}с на сервер")
    results = await asyncio.gather(*tasks, return_exceptions=True)
    
    # Обрабатываем результаты
    processed_results = []
    for i, result in enumerate(results):
        if isinstance(result, Exception):
            app.logger.error(f"Исключение при проверке сервера {servers_list[i].get('name', 'Unknown')}: {result}")
            processed_results.append({
                'id': servers_list[i].get('id'),
                'status': False,
                'stats': None,
                'error': str(result)
            })
        else:
            processed_results.append(result)
    
    app.logger.info(f"Параллельная проверка завершена: {len(processed_results)} результатов")
    return processed_results

@admin_bp.route('/settings/servers__placeholder__moved', methods=['GET', 'POST'])
@login_required
def settings_servers_moved_placeholder():
    return redirect(url_for('admin.settings_servers'))

@admin_bp.route('/settings/servers/edit__placeholder__moved/<int:server_id>', methods=['GET', 'POST'])
@login_required
def edit_server_moved_placeholder(server_id):
        return redirect(url_for('admin.settings_servers'))


@admin_bp.route('/settings/servers/add__placeholder__moved', methods=['GET', 'POST'])
@login_required
def add_server_moved_placeholder():
        return redirect(url_for('admin.settings_servers'))

@admin_bp.route('/settings/servers/delete__placeholder__moved/<int:server_id>', methods=['POST'])
@login_required
def delete_server_moved_placeholder(server_id):
        return redirect(url_for('admin.settings_servers'))
        
@admin_bp.route('/promo__placeholder__moved')
@login_required
def promo_list_moved_placeholder():
    return redirect(url_for('admin.promo_list'))

@admin_bp.route('/promo/create__placeholder__moved', methods=['POST'])
@login_required
def promo_create_moved_placeholder():
    return redirect(url_for('admin.promo_create'))

@admin_bp.route('/promo/export__placeholder__moved')
@login_required
def promo_export_moved_placeholder():
    return redirect(url_for('admin.promo_export'))

@admin_bp.route('/users/<int:telegram_id>/renew__placeholder__moved', methods=['POST'])
@login_required
def renew_subscription_moved_placeholder(telegram_id):
    return redirect(url_for('admin.renew_subscription', telegram_id=telegram_id))

@admin_bp.route('/send_news__placeholder__moved', methods=['POST'])
@login_required
def send_news_moved_placeholder():
    return redirect(url_for('admin.send_news'))

@admin_bp.route('/settings/backup__placeholder__moved', methods=['GET', 'POST'])
@login_required
def settings_backup_moved_placeholder():
        return redirect(url_for('admin.settings_backup'))

@admin_bp.route('/manual_backup__placeholder__moved', methods=['POST'])
@login_required
def manual_backup_moved_placeholder():
    return redirect(url_for('admin.settings_backup'))

async def do_auto_backup():
    try:
        # Автобэкап: фоновая задача
        from web_admin.async_db import async_execute_db, async_query_db
        
        # Получаем настройки
        row = await async_query_db("SELECT * FROM backup_settings LIMIT 1", (), one=True)
        if not row or not row['enabled']:
            return
        admin_id = row['admin_telegram_id']
        schedule = row['schedule']
        last_backup = row['last_backup']
        if not admin_id or not schedule:
            return
        # Проверяем, пора ли делать бэкап
        from datetime import datetime, time
        moscow_tz = pytz.timezone('Europe/Moscow')
        now = datetime.now(moscow_tz)
        try:
            backup_time = datetime.strptime(schedule, '%H:%M').time()
        except Exception as e:
            return
        # Если уже делали бэкап сегодня — не делаем
        if last_backup:
            try:
                last_dt = datetime.strptime(last_backup[:16], '%Y-%m-%d %H:%M')
                # Приводим last_dt к московскому времени для корректного сравнения
                last_dt = moscow_tz.localize(last_dt)
                if last_dt.date() == now.date() and now.time() < (datetime.combine(now.date(), backup_time) + timedelta(minutes=10)).time():
                    return
            except Exception as e:
                pass
        # Если текущее время >= времени бэкапа и < времени бэкапа + 10 минут
        if backup_time <= now.time() < (datetime.combine(now.date(), backup_time) + timedelta(minutes=10)).time():
            # Делаем бэкап
            db_path = DATABASE_PATH
            backup_path = db_path + '.backup'
            import shutil
            # Запускаем блокирующую операцию копирования в отдельном потоке
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, shutil.copy2, db_path, backup_path)
            # Получаем токен
            bot_token_row = await async_query_db("SELECT value FROM settings WHERE key = 'bot_token'", (), one=True)
            bot_token = bot_token_row['value'] if bot_token_row else None
            if not bot_token:
                return
            # Отправляем файл
            async def send_backup():
                from aiogram import Bot
                from aiogram.types.input_file import FSInputFile
                bot = Bot(token=bot_token)
                await bot.send_document(int(admin_id), FSInputFile(backup_path), caption='Автоматический бэкап базы данных')
                await bot.session.close()
                return True
            try:
                await send_backup()
                # Обновляем last_backup
                await async_execute_db("UPDATE backup_settings SET last_backup=? WHERE id=?", (now.strftime('%Y-%m-%d %H:%M:%S'), row['id']))
            except Exception:
                pass
        else:
            pass
    except Exception as e:
        pass

# --- X-UI DB backup worker: every 10 minutes dumps DB from each configured server into servers/<id_host>/x-ui.db ---
_XUI_BACKUP_THREAD = None

def _safe_folder_name(name: str) -> str:
    allowed = "-_.abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    return ''.join(ch if ch in allowed else '_' for ch in name)[:80]

def _get_project_root() -> str:
    return os.path.dirname(os.path.dirname(__file__))

async def _load_servers_async():
    from web_admin.async_db import async_query_db
    row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
    try:
        return json.loads(row['value']) if row and row['value'] else []
    except Exception:
        return []

async def _backup_one_server(server_conf: dict, base_dir: str) -> bool:
    """
    Бэкап x-ui.db для одного сервера
    
    Returns:
        bool: True если бэкап успешен, False в противном случае
    """
    server_name = server_conf.get('name', f"ID:{server_conf.get('id')}")
    server_id = server_conf.get('id')
    
    try:
        logger.info(f"[XUI_BACKUP] Начало бэкапа сервера {server_name} (ID: {server_id})")
        
        from x_ui_manager import xui_manager_instance
        api_client = await xui_manager_instance.get_client(server_conf)
        if not api_client:
            logger.warning(f"[XUI_BACKUP] Не удалось получить API-клиент для сервера {server_name}")
            return False
        
        logger.info(f"[XUI_BACKUP] API-клиент получен для сервера {server_name}")
        
        host = server_conf.get('url') or server_conf.get('public_host') or f"srv{server_conf.get('id','')}"
        folder = f"{server_conf.get('id','')}_{host}"
        folder = _safe_folder_name(folder)
        target_dir = os.path.join(base_dir, folder)
        
        logger.info(f"[XUI_BACKUP] Создание директории: {target_dir}")
        try:
            os.makedirs(target_dir, exist_ok=True)
            # Проверяем права на запись
            if not os.access(target_dir, os.W_OK):
                logger.error(f"[XUI_BACKUP] Нет прав на запись в директорию: {target_dir}")
                # Пробуем получить информацию о правах
                import stat
                try:
                    dir_stat = os.stat(target_dir)
                    logger.error(f"[XUI_BACKUP] Права директории: {oct(dir_stat.st_mode)}, владелец: {dir_stat.st_uid}:{dir_stat.st_gid}")
                except Exception:
                    pass
                return False
        except Exception as e:
            logger.error(f"[XUI_BACKUP] Ошибка создания директории {target_dir}: {e}", exc_info=True)
            return False
        
        save_path = os.path.join(target_dir, 'x-ui.db')
        logger.info(f"[XUI_BACKUP] Путь для сохранения БД: {save_path}")
        
        # Проверяем размер старого файла (если есть)
        old_size = 0
        if os.path.exists(save_path):
            old_size = os.path.getsize(save_path)
            logger.debug(f"[XUI_BACKUP] Существующий файл найден, размер: {old_size} байт")
        
        try:
            logger.info(f"[XUI_BACKUP] Запрос БД через API для сервера {server_name}")
            await api_client.server.get_db(save_path)
            
            # Проверяем, что файл был создан и не пустой
            if not os.path.exists(save_path):
                logger.error(f"[XUI_BACKUP] Файл не был создан после вызова get_db: {save_path}")
                return False
            
            new_size = os.path.getsize(save_path)
            if new_size == 0:
                logger.error(f"[XUI_BACKUP] Файл создан, но пустой: {save_path}")
                return False
            
            logger.info(f"[XUI_BACKUP] ✅ DB сохранена: {save_path} (размер: {new_size} байт, было: {old_size} байт)")
            return True
            
        except Exception as e:
            logger.error(f"[XUI_BACKUP] ❌ Ошибка при вызове get_db для {server_name}: {e}", exc_info=True)
            # Проверяем, был ли создан файл частично
            if os.path.exists(save_path):
                partial_size = os.path.getsize(save_path)
                logger.warning(f"[XUI_BACKUP] Частично созданный файл обнаружен: {save_path} (размер: {partial_size} байт)")
            return False
            
    except Exception as e:
        logger.error(f"[XUI_BACKUP] ❌ Критическая ошибка при бэкапе сервера {server_name}: {e}", exc_info=True)
        return False

async def _xui_backup_tick_async():
    """Задача бэкапа x-ui.db со всех серверов"""
    logger.info("[XUI_BACKUP] ========================================")
    logger.info("[XUI_BACKUP] Начало цикла бэкапа x-ui.db")
    start_time = datetime.now(timezone.utc)
    
    try:
        servers = await _load_servers_async()
        if not servers:
            logger.info("[XUI_BACKUP] Список серверов пуст, пропуск бэкапа")
            return
        
        logger.info(f"[XUI_BACKUP] Найдено {len(servers)} серверов для бэкапа")
        base_dir = os.path.join(os.path.dirname(__file__), 'servers')
        
        # Проверяем права на базовую директорию
        try:
            os.makedirs(base_dir, exist_ok=True)
            if not os.access(base_dir, os.W_OK):
                logger.error(f"[XUI_BACKUP] Нет прав на запись в базовую директорию: {base_dir}")
                logger.info("[XUI_BACKUP] ========================================")
                return
            logger.debug(f"[XUI_BACKUP] Директория для бэкапов: {base_dir} (права на запись: OK)")
        except Exception as e:
            logger.error(f"[XUI_BACKUP] Ошибка создания/проверки базовой директории {base_dir}: {e}", exc_info=True)
            logger.info("[XUI_BACKUP] ========================================")
            return
        
        success_count = 0
        failed_count = 0
        
        for s in servers:
            server_name = s.get('name', f"ID:{s.get('id')}")
            logger.debug(f"[XUI_BACKUP] Обработка сервера: {server_name}")
            try:
                success = await _backup_one_server(s, base_dir)
                if success:
                    success_count += 1
                else:
                    failed_count += 1
            except Exception as e:
                failed_count += 1
                logger.error(f"[XUI_BACKUP] Критическая ошибка при бэкапе сервера {server_name}: {e}", exc_info=True)
        
        elapsed_time = (datetime.now(timezone.utc) - start_time).total_seconds()
        logger.info(f"[XUI_BACKUP] Цикл бэкапа завершен: успешно={success_count}, ошибок={failed_count}, время={elapsed_time:.2f}с")
        logger.info("[XUI_BACKUP] ========================================")
        
    except Exception as e:
        elapsed_time = (datetime.now(timezone.utc) - start_time).total_seconds()
        logger.error(f"[XUI_BACKUP] Критическая ошибка в цикле бэкапа: {e}", exc_info=True)
        logger.error(f"[XUI_BACKUP] Время выполнения до ошибки: {elapsed_time:.2f}с")
        logger.info("[XUI_BACKUP] ========================================")

# --- Агрегатор трафика: собирает суммарный трафик по всем локальным x-ui.db в единый индекс ---
def _traffic_agg_db_path() -> str:
    base_dir = os.path.join(os.path.dirname(__file__), 'servers')
    os.makedirs(base_dir, exist_ok=True)
    return os.path.join(base_dir, 'traffic_agg.db')

async def _ensure_traffic_agg_schema_async():
    """
    Создает схему для агрегатора трафика.
    Использует WAL режим для безопасной параллельной работы.
    """
    import aiosqlite as _aiosqlite
    path = _traffic_agg_db_path()
    async with _aiosqlite.connect(path, timeout=30) as conn:
        # Устанавливаем WAL режим для безопасной параллельной работы
        await conn.execute("PRAGMA journal_mode=WAL;")
        await conn.execute("PRAGMA synchronous=NORMAL;")
        await conn.execute("PRAGMA busy_timeout=30000;")
        await conn.execute("PRAGMA foreign_keys=ON;")
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS traffic_totals (
                telegram_id INTEGER PRIMARY KEY,
                total_mb REAL NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        await conn.commit()

def _read_traffic_from_sqlite_local(db_path: str, email: str | None, client_uuid: str | None) -> tuple[int, int] | None:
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
            candidate_tables = [t for t in tables if ('traffic' in t.lower() or 'client' in t.lower())] or tables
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
                    params = []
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
                        up_total += int(row[0] or 0)
                        down_total += int(row[1] or 0)
                except Exception:
                    continue
            if up_total or down_total:
                return (up_total, down_total)
            return None
        finally:
            conn.close()
    except Exception:
        return None

async def _traffic_aggregate_tick():
    """Задача агрегации трафика из бэкапов x-ui.db в traffic_agg.db"""
    logger.info("[TRAFFIC_AGG] ========================================")
    logger.info("[TRAFFIC_AGG] Начало цикла агрегации трафика")
    start_time = datetime.now(timezone.utc)
    
    try:
        from web_admin.async_db import async_query_db
        await _ensure_traffic_agg_schema_async()
        logger.debug("[TRAFFIC_AGG] Схема traffic_agg.db проверена/создана")
        
        # Загружаем актуальный список пользователей (только не заблокированных)
        columns = await async_query_db("PRAGMA table_info(users)", ())
        col_names = [c['name'] for c in (columns or [])]
        has_is_blocked = 'is_blocked' in col_names
        if has_is_blocked:
            users = await async_query_db(
                "SELECT telegram_id, xui_client_email, xui_client_uuid FROM users WHERE COALESCE(is_blocked,0)=0",
                ()
            )
        else:
            users = await async_query_db(
                "SELECT telegram_id, xui_client_email, xui_client_uuid FROM users",
                ()
            )
        users = [dict(u) for u in (users or [])]
        logger.info(f"[TRAFFIC_AGG] Загружено {len(users)} пользователей для обработки")
        
        # Собираем список локальных бэкапов x-ui.db
        base_dir = os.path.join(os.path.dirname(__file__), 'servers')
        db_paths: list[str] = []
        if os.path.isdir(base_dir):
            for entry in os.listdir(base_dir):
                server_path = os.path.join(base_dir, entry)
                if not os.path.isdir(server_path):
                    continue
                dbp = os.path.join(server_path, 'x-ui.db')
                if os.path.isfile(dbp):
                    db_paths.append(dbp)
        
        if not db_paths:
            logger.warning(f"[TRAFFIC_AGG] Не найдено бэкапов x-ui.db в директории {base_dir}")
            logger.info("[TRAFFIC_AGG] ========================================")
            return
        
        logger.info(f"[TRAFFIC_AGG] Найдено {len(db_paths)} бэкапов x-ui.db для обработки")
        
        # Параллелим по БД, копим локальные суммы и сливаем
        import concurrent.futures as _f
        traffic_totals_mb: dict[int, float] = {}
        processed_users_count = 0
        servers_with_traffic = 0

        def _work_server(path: str):
            local: dict[int, float] = {}
            local_processed = 0
            try:
                for u in users:
                    tid = int(u.get('telegram_id'))
                    email = (u.get('xui_client_email') or '').strip() or None
                    uuid = (u.get('xui_client_uuid') or '').strip() or None
                    res = _read_traffic_from_sqlite_local(path, email, uuid)
                    if res:
                        up_b, down_b = res
                        total_mb = (float(up_b or 0) + float(down_b or 0)) / (1024 * 1024)
                        local[tid] = local.get(tid, 0.0) + total_mb
                        local_processed += 1
            except Exception as e:
                logger.debug(f"[TRAFFIC_AGG] Ошибка при обработке БД {path}: {e}")
            return local, local_processed

        logger.debug(f"[TRAFFIC_AGG] Запуск параллельной обработки {len(db_paths)} БД")
        with _f.ThreadPoolExecutor(max_workers=min(8, len(db_paths))) as ex:
            results = ex.map(_work_server, db_paths)
            for result in results:
                if result:
                    local_map, local_count = result
                    if local_map:
                        servers_with_traffic += 1
                        processed_users_count += local_count
                        for tid, inc in local_map.items():
                            traffic_totals_mb[tid] = traffic_totals_mb.get(tid, 0.0) + inc
        
        logger.info(f"[TRAFFIC_AGG] Обработано пользователей с трафиком: {processed_users_count}, серверов с данными: {servers_with_traffic}")
        logger.info(f"[TRAFFIC_AGG] Уникальных пользователей с трафиком: {len(traffic_totals_mb)}")
        
        # Сохраняем в traffic_agg.db (async)
        import aiosqlite as _aiosqlite
        path = _traffic_agg_db_path()
        now_iso = datetime.now(timezone.utc).isoformat()
        rows = [(int(tid), round(float(mb), 1), now_iso) for tid, mb in traffic_totals_mb.items()]
        
        if rows:
            logger.debug(f"[TRAFFIC_AGG] Сохранение {len(rows)} записей в traffic_agg.db")
            async with _aiosqlite.connect(path, timeout=30) as conn:
                # Устанавливаем WAL режим для безопасной параллельной работы
                await conn.execute("PRAGMA journal_mode=WAL;")
                await conn.execute("PRAGMA synchronous=NORMAL;")
                await conn.execute("PRAGMA busy_timeout=30000;")
                await conn.execute("PRAGMA foreign_keys=ON;")
                await conn.executemany(
                    "INSERT INTO traffic_totals (telegram_id, total_mb, updated_at) VALUES (?,?,?) "
                    "ON CONFLICT(telegram_id) DO UPDATE SET total_mb=excluded.total_mb, updated_at=excluded.updated_at",
                    rows
                )
                await conn.commit()
            
            # Подсчитываем общий трафик для лога
            total_traffic_gb = sum(mb for _, mb, _ in rows) / 1024.0
            logger.success(f"[TRAFFIC_AGG] Успешно сохранено {len(rows)} записей, общий трафик: {total_traffic_gb:.2f} GB")
        else:
            logger.info("[TRAFFIC_AGG] Нет данных для сохранения (все пользователи без трафика)")
        
        elapsed_time = (datetime.now(timezone.utc) - start_time).total_seconds()
        logger.info(f"[TRAFFIC_AGG] Цикл агрегации завершен, время выполнения: {elapsed_time:.2f}с")
        logger.info("[TRAFFIC_AGG] ========================================")
        
    except Exception as e:
        elapsed_time = (datetime.now(timezone.utc) - start_time).total_seconds()
        logger.error(f"[TRAFFIC_AGG] Критическая ошибка в цикле агрегации: {e}", exc_info=True)
        logger.error(f"[TRAFFIC_AGG] Время выполнения до ошибки: {elapsed_time:.2f}с")
        logger.info("[TRAFFIC_AGG] ========================================")

# --- Планировщик очистки просроченных индивидуальных VLESS ссылок (каждые 10 минут) ---
async def _purge_expired_vless_overrides():
    try:
        from web_admin.async_db import async_execute_db
        now_iso = datetime.now(timezone.utc).isoformat()
        deleted = await async_execute_db("DELETE FROM user_vless_overrides WHERE expires_at_utc <= ?", (now_iso,))
        if deleted:
            logger.info(f"[VLESS_OVERRIDES] Удалено просроченных записей: {deleted}")
    except Exception as e:
        logger.debug(f"[VLESS_OVERRIDES] purge error: {e}")

# Удалены устаревшие синхронные миграционные помощники

@admin_bp.route('/news_templates__placeholder__moved')
@login_required
def news_templates_moved_placeholder():
    return redirect(url_for('admin.news_templates_list'))

@admin_bp.route('/news_templates/add__placeholder__moved', methods=['GET', 'POST'])
@login_required
def news_template_add_moved_placeholder():
            return redirect(url_for('admin.news_template_add'))

@admin_bp.route('/news_templates/edit__placeholder__moved/<int:template_id>', methods=['GET', 'POST'])
@login_required
def news_template_edit_moved_placeholder(template_id):
            return redirect(url_for('admin.news_template_edit', template_id=template_id))

@admin_bp.route('/news_templates/delete__placeholder__moved/<int:template_id>', methods=['POST'])
@login_required
def news_template_delete_moved_placeholder(template_id):
    return redirect(url_for('admin.news_template_delete', template_id=template_id))

@admin_bp.route('/gemini__placeholder__moved', methods=['GET'])
@login_required
def gemini_moved_placeholder():
    return redirect(url_for('admin.gemini'))

@admin_bp.route('/gemini/save_settings__placeholder__moved', methods=['POST'])
@login_required
def gemini_save_settings_moved_placeholder():
    return redirect(url_for('admin.gemini_save_settings'))

@admin_bp.route('/gemini/generate__placeholder__moved', methods=['POST'])
@login_required
def gemini_generate_moved_placeholder():
    return redirect(url_for('admin.gemini_generate'))

@admin_bp.route('/gemini/save__placeholder__moved', methods=['POST'])
@login_required
def gemini_save_moved_placeholder():
    return redirect(url_for('admin.gemini_save'))

from web_admin.routes.api import api_bp
from web_admin.async_db import async_query_db, async_execute_db
from web_admin.routes.payments import attach_payment_routes
attach_payment_routes(admin_bp, async_query_db, async_execute_db)
from web_admin.routes.users import attach_user_routes
attach_user_routes(admin_bp, async_query_db, async_execute_db)
from web_admin.routes.tariffs import attach_tariff_routes
attach_tariff_routes(admin_bp, async_query_db, async_execute_db)
from web_admin.routes.settings import attach_settings_routes
attach_settings_routes(admin_bp, async_query_db, async_execute_db)
from web_admin.routes.news import attach_news_routes
attach_news_routes(admin_bp, async_query_db, async_execute_db)
from web_admin.routes.migration import attach_migration_routes
attach_migration_routes(admin_bp, async_query_db, async_execute_db)
from web_admin.routes.tasks import attach_tasks_routes
attach_tasks_routes(admin_bp, async_query_db, async_execute_db)
from web_admin.routes.devtools import attach_devtools_routes
attach_devtools_routes(admin_bp, async_query_db, async_execute_db)
from web_admin.routes.misc import attach_misc_routes
attach_misc_routes(admin_bp, async_query_db, async_execute_db)
from web_admin.routes.promo import attach_promo_routes
attach_promo_routes(admin_bp, async_query_db, async_execute_db)
from web_admin.routes.partners import attach_partners_routes
attach_partners_routes(admin_bp, async_query_db, async_execute_db)
from web_admin.routes.reports import attach_reports_routes
attach_reports_routes(admin_bp, async_query_db, async_execute_db)

# Удалён API списка онлайн-клиентов по запросу пользователя

@admin_bp.route('/migration__placeholder__moved', methods=['GET', 'POST'])
@login_required
def migration_moved_placeholder():
            return redirect(url_for('admin.migration'))
        
@admin_bp.route('/users__placeholder__moved/<int:telegram_id>/delete', methods=['POST'])
@login_required
def delete_user_moved_placeholder(telegram_id):
    return redirect(url_for('admin.delete_user', telegram_id=telegram_id))

@admin_bp.route('/users__placeholder__moved/<int:telegram_id>/block', methods=['POST'])
@login_required
def block_user_moved_placeholder(telegram_id):
    return redirect(url_for('admin.block_user', telegram_id=telegram_id))

@admin_bp.route('/users__placeholder__moved/<int:telegram_id>/unblock', methods=['POST'])
@login_required
def unblock_user_moved_placeholder(telegram_id):
    return redirect(url_for('admin.unblock_user', telegram_id=telegram_id))

@admin_bp.route('/payments__placeholder__moved')
@login_required
def payments_moved_placeholder():
    return redirect(url_for('admin.payments'))

@admin_bp.route('/payments/clear_pending__placeholder__moved', methods=['POST'])
@login_required
def clear_pending_payments_moved_placeholder():
    return redirect(url_for('admin.clear_pending_payments'))

@admin_bp.route('/api/all_user_ids__placeholder__moved')
@login_required
def api_all_user_ids_moved_placeholder():
    return redirect(url_for('admin.api_all_user_ids'))

@admin_bp.route('/api/paid_user_ids__placeholder__moved')
@login_required
def api_paid_user_ids_moved_placeholder():
    return redirect(url_for('admin.api_paid_user_ids'))

@admin_bp.route('/dev_tools__placeholder__moved')
@login_required
def dev_tools_moved_placeholder():
    return redirect(url_for('admin.dev_tools'))

@admin_bp.route('/db_editor__placeholder__moved')
@login_required
def db_editor_moved_placeholder():
    return redirect(url_for('admin.db_editor'))

@admin_bp.route('/tariffs__placeholder__moved')
@login_required
def tariffs_list_moved_placeholder():
    return redirect(url_for('admin.tariffs_list'))

@admin_bp.route('/tariffs/add__placeholder__moved', methods=['GET', 'POST'])
@login_required
def tariff_add_moved_placeholder():
    return redirect(url_for('admin.tariff_add'))

@admin_bp.route('/tariffs/edit__placeholder__moved/<int:tariff_id>', methods=['GET', 'POST'])
@login_required
def tariff_edit_moved_placeholder(tariff_id):
    return redirect(url_for('admin.tariff_edit', tariff_id=tariff_id))

@admin_bp.route('/tariffs/delete__placeholder__moved/<int:tariff_id>', methods=['POST'])
@login_required
def tariff_delete_moved_placeholder(tariff_id):
    return redirect(url_for('admin.tariff_delete', tariff_id=tariff_id))

@admin_bp.route('/tariffs/toggle__placeholder__moved/<int:tariff_id>', methods=['POST'])
@login_required
def tariff_toggle_moved_placeholder(tariff_id):
    return redirect(url_for('admin.tariff_toggle', tariff_id=tariff_id))

@admin_bp.route('/updates__placeholder__moved')
@login_required
def updates_moved_placeholder():
        return redirect(url_for('admin.updates'))

@admin_bp.route('/instructions__placeholder__moved')
@login_required
def instructions_moved_placeholder():
    return redirect(url_for('admin.instructions'))

@admin_bp.route('/download_local_zip__placeholder__moved')
@login_required
def download_local_zip_moved_placeholder():
    return redirect(url_for('admin.download_local_zip'))

@admin_bp.route('/restart_all__placeholder__moved', methods=['POST'])
@login_required
def restart_all_moved_placeholder():
    return redirect(url_for('admin.restart_all'))

@admin_bp.route('/restart_services__placeholder__moved', methods=['POST'])
@login_required
def restart_services_moved_placeholder():
    return redirect(url_for('admin.restart_services'))

@admin_bp.route('/referrals__placeholder__moved')
@login_required
def referrals_moved_placeholder():
    return redirect(url_for('admin.referrals'))

@admin_bp.route('/users__placeholder__moved/<int:telegram_id>/edit_limit_ip', methods=['POST'])
@login_required
def edit_user_limit_ip_moved_placeholder(telegram_id):
    return redirect(url_for('admin.edit_user_limit_ip', telegram_id=telegram_id))

@admin_bp.route('/logs__placeholder__moved')
@login_required
def view_logs_moved_placeholder():
    return redirect(url_for('admin.view_logs'))

@admin_bp.route('/blocked_users__placeholder__moved')
@login_required
def blocked_users_list_moved_placeholder():
    return redirect(url_for('admin.blocked_users_list'))

@admin_bp.route('/tasks__placeholder__moved')
@login_required
def tasks_list_moved_placeholder():
    return redirect(url_for('admin.tasks_list'))

@admin_bp.route('/tasks/<task_id>__placeholder__moved')
@login_required
def task_details_moved_placeholder(task_id):
    return redirect(url_for('admin.task_details', task_id=task_id))

@admin_bp.route('/settings/subscription__placeholder__moved', methods=['GET', 'POST'])
@login_required
def settings_subscription_moved_placeholder():
        return redirect(url_for('admin.settings_subscription'))
    
@admin_bp.route('/settings/servers/check_new_locations__placeholder__moved', methods=['POST'])
@login_required
def check_new_locations_moved_placeholder():
    return redirect(url_for('admin.settings_servers'))

def get_version():
    """Возвращает версию приложения из файла version.txt"""
    try:
        project_root = os.path.dirname(os.path.dirname(__file__))
        # Используем синхронное чтение только для небольшого файла версии
        # Это не блокирует event loop критично, но можно было бы сделать async
        with open(os.path.join(project_root, 'version.txt'), encoding='utf-8') as f:
            return f.read().strip()
    except Exception:
        return 'unknown'

@app.context_processor
def inject_version():
    """Добавляет версию приложения во все шаблоны"""
    return dict(app_version=get_version())

@app.context_processor
def inject_now():
    """Добавляет текущую дату во все шаблоны"""
    return dict(now=datetime.now())

@app.context_processor
def inject_admin_secret_path():
    """Добавляет секретный префикс во все шаблоны"""
    return dict(admin_secret_path=app.config.get('ADMIN_SECRET_PATH', ''))

@app.context_processor
def inject_project_name():
    """Добавляет project_name во все шаблоны (для шапки/логотипа и др.)."""
    name = app.config.get('PROJECT_NAME', 'Панель')
    return dict(project_name=name)

@app.context_processor
def inject_current_user():
    """Делает current_user доступным в шаблонах (замена flask-login)."""
    return dict(current_user=current_user)

# --- Jinja фильтры ---
@app.template_filter('msk_datetime')
def msk_datetime_filter(value):
    """Форматирует дату/время в МСК: YYYY.MM.DD HH:MM по MSK."""
    try:
        dt_obj = None
        if value is None:
            return ''
        if isinstance(value, str):
            try:
                dt_obj = datetime.fromisoformat(value)
            except Exception:
                try:
                    dt_obj = datetime.strptime(value[:19], '%Y-%m-%d %H:%M:%S')
                except Exception:
                    return value
        elif isinstance(value, datetime):
            dt_obj = value
        else:
            return str(value)

        # Если наивное время — считаем его UTC
        if dt_obj.tzinfo is None:
            dt_obj = dt_obj.replace(tzinfo=timezone.utc)
        msk = pytz.timezone('Europe/Moscow')
        dt_msk = dt_obj.astimezone(msk)
        return dt_msk.strftime('%Y.%m.%d %H:%M') + ' по MSK'
    except Exception:
        return str(value)

# --- Статика под секретным префиксом ---
@app.route('/<path:secret>/static/<path:filename>')
async def secret_static(secret, filename):
    # Поддержка доступа к статике через секретный префикс
    return await send_from_directory(os.path.join(os.path.dirname(__file__), 'static'), filename)

@app.route('/<path:secret>/favicon.ico')
async def secret_favicon(secret):
    # favicon по секретному префиксу
    static_dir = os.path.join(os.path.dirname(__file__), 'static')
    for fname, mtype in (('favicon.ico', 'image/vnd.microsoft.icon'), ('favicon.png', 'image/png'), ('favicon.svg', 'image/svg+xml')):
        fpath = os.path.join(static_dir, fname)
        if os.path.exists(fpath):
            return await send_from_directory(static_dir, fname, mimetype=mtype)
    abort(404)

# Глобальная переменная для планировщика (будет инициализирована в before_serving)
_scheduler: Optional[AsyncIOScheduler] = None

# --- Инициализация приложения (выполняется при запуске через hypercorn) ---
@app.before_serving
async def _initialize_app():
    """Инициализация приложения при запуске через hypercorn."""
    global _scheduler
    
    try:
        from web_admin.async_db import async_execute_db, async_query_db
        
        # Получаем секретный путь из БД
        row = await async_query_db("SELECT value FROM settings WHERE key = 'admin_secret_path'", (), one=True)
        admin_secret_path = row['value'] if row and row['value'] else 'admin123'
        
        # Устанавливаем url_prefix для blueprints
        admin_bp.url_prefix = f'/{admin_secret_path}'
        api_bp.url_prefix = f'/{admin_secret_path}/api'
        
        # Делаем доступным в шаблонах
        app.config['ADMIN_SECRET_PATH'] = admin_secret_path
        
        # Регистрируем blueprints (если еще не зарегистрированы)
        if 'api' not in app.blueprints:
            app.register_blueprint(api_bp)
        if 'admin' not in app.blueprints:
            app.register_blueprint(admin_bp)
        
        # Прочитаем project_name и сохраним в config
        try:
            row = await async_query_db("SELECT value FROM settings WHERE key = 'project_name'", (), one=True)
            app.config['PROJECT_NAME'] = row['value'].strip() if row and row.get('value') else 'Панель'
        except Exception:
            app.config['PROJECT_NAME'] = 'Панель'
        
        logger.info(f"[INIT] Веб-админка инициализирована. Секретный путь: /{admin_secret_path}")
        
        # Инициализация планировщика задач (выполняется здесь для всех способов запуска)
        print("[SCHEDULER] Инициализация планировщика задач...")
        logger.info("[SCHEDULER] Инициализация планировщика задач...")
        
        _scheduler = AsyncIOScheduler()
        
        _scheduler.add_job(do_auto_backup, 'interval', minutes=1)
        _scheduler.add_job(_purge_expired_vless_overrides, 'interval', minutes=10)
        
        # Задача бэкапа x-ui.db каждые 15 минут
        _scheduler.add_job(_xui_backup_tick_async, CronTrigger(minute='*/15'), id='xui_backup_regular')
        print("[SCHEDULER] ✅ Задача бэкапа x-ui.db запланирована: каждые 15 минут")
        logger.info("[SCHEDULER] ✅ Задача бэкапа x-ui.db запланирована: каждые 15 минут")
        
        # Агрегатор трафика: каждые 10 минут + прогрев при старте
        _scheduler.add_job(_traffic_aggregate_tick, 'interval', minutes=10)
        print("[SCHEDULER] ✅ Задача агрегации трафика запланирована: каждые 10 минут")
        logger.info("[SCHEDULER] ✅ Задача агрегации трафика запланирована: каждые 10 минут")
        
        # Прогрев соединений к X-UI серверам при старте
        async def warmup_xui_connections():
            """Прогревает соединения ко всем X-UI серверам при старте веб-админки."""
            try:
                from web_admin.async_db import async_query_db
                row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
                servers_list = json.loads(row['value']) if row and row.get('value') else []
                if not servers_list:
                    logger.info("[WARMUP] Список серверов пуст, пропуск прогрева")
                    return
                
                logger.info(f"[WARMUP] Прогрев соединений к {len(servers_list)} X-UI серверам...")
                
                async def _connect_server(server_conf: dict):
                    try:
                        # Используем глобальный xui_manager_instance
                        api_client = await xui_manager_instance.get_client(server_conf)
                        if api_client:
                            logger.info(f"[WARMUP] ✅ Успешное подключение к X-UI: {server_conf.get('name')} (ID: {server_conf.get('id')})")
                        else:
                            logger.warning(f"[WARMUP] ❌ Не удалось подключиться к X-UI: {server_conf.get('name')} (ID: {server_conf.get('id')})")
                    except Exception as e:
                        logger.warning(f"[WARMUP] ❌ Ошибка подключения к {server_conf.get('name')}: {e}")
                
                # Подключаемся параллельно ко всем серверам
                await asyncio.gather(*[_connect_server(s) for s in servers_list], return_exceptions=True)
                logger.info("[WARMUP] Прогрев соединений завершён")
            except Exception as e:
                logger.error(f"[WARMUP] Ошибка прогрева соединений: {e}", exc_info=True)
        
        # Прогрев кэша онлайн пользователей
        async def refresh_online_users_cache():
            """Обновляет кэш онлайн пользователей."""
            try:
                from web_admin.async_db import async_query_db
                row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
                servers_list = json.loads(row['value']) if row and row.get('value') else []
                if not servers_list:
                    logger.debug("[CACHE] Список серверов пуст, пропуск обновления кэша")
                    return
                
                # Получаем список всех пользователей
                users = await async_query_db("SELECT telegram_id, xui_client_email FROM users WHERE xui_client_email IS NOT NULL AND xui_client_email != ''", ())
                
                if not users:
                    logger.debug("[CACHE] Нет пользователей для обновления кэша")
                    return
                
                # Проверяем онлайн статус для каждого пользователя на каждом сервере
                # Используем таймауты для каждого подключения, чтобы не блокировать выполнение
                online_cache = {}
                processed_users = 0
                
                for user in users:
                    telegram_id = user['telegram_id']
                    email = user['xui_client_email']
                    online_cache[telegram_id] = {}
                    
                    for server in servers_list:
                        try:
                            # Используем таймаут для каждого подключения к серверу
                            api_client = await asyncio.wait_for(
                                xui_manager_instance.get_client(server),
                                timeout=5.0
                            )
                            if api_client:
                                online_clients = await asyncio.wait_for(
                                    api_client.inbound.get_onlines(),
                                    timeout=5.0
                                )
                                is_online = any(client.email == email for client in online_clients)
                                online_cache[telegram_id][server['id']] = is_online
                            else:
                                online_cache[telegram_id][server['id']] = False
                        except asyncio.TimeoutError:
                            logger.debug(f"[CACHE] Таймаут при подключении к серверу {server.get('name', server.get('id'))} для пользователя {telegram_id}")
                            online_cache[telegram_id][server['id']] = False
                        except asyncio.CancelledError:
                            # CancelledError может возникнуть при таймауте - просто пропускаем этот сервер
                            logger.debug(f"[CACHE] Задача отменена при подключении к серверу {server.get('name', server.get('id'))} для пользователя {telegram_id}")
                            online_cache[telegram_id][server['id']] = False
                            # НЕ пробрасываем CancelledError дальше, чтобы не ломать планировщик
                            continue
                        except Exception as e:
                            logger.debug(f"[CACHE] Ошибка при проверке пользователя {telegram_id} на сервере {server.get('name', server.get('id'))}: {type(e).__name__}: {e}")
                            online_cache[telegram_id][server['id']] = False
                    
                    processed_users += 1
                
                # Сохраняем в глобальный кэш (если есть такая переменная)
                # Или можно сохранить в БД/Redis
                logger.debug(f"[CACHE] Кэш онлайн пользователей обновлен для {processed_users} пользователей на {len(servers_list)} серверах")
            except asyncio.CancelledError:
                # Обрабатываем CancelledError на верхнем уровне, чтобы не ломать планировщик
                logger.warning("[CACHE] Задача обновления кэша была отменена")
            except Exception as e:
                logger.error(f"[CACHE] Критическая ошибка обновления кэша онлайн пользователей: {e}", exc_info=True)
        
        # Проверка доступности серверов
        async def do_servers_health_check():
            """Проверяет доступность всех X-UI серверов и отправляет уведомление при проблемах."""
            try:
                from web_admin.async_db import async_query_db
                row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
                servers_list = json.loads(row['value']) if row and row.get('value') else []
                if not servers_list:
                    return
                
                async def check_server(server_conf: dict):
                    try:
                        api_client = await xui_manager_instance.get_client(server_conf)
                        return {'id': server_conf.get('id'), 'status': api_client is not None, 'timeout': False}
                    except asyncio.TimeoutError:
                        return {'id': server_conf.get('id'), 'status': False, 'timeout': True}
                    except Exception as e:
                        return {'id': server_conf.get('id'), 'status': False, 'error': str(e)}
                
                results = await asyncio.gather(*[check_server(s) for s in servers_list], return_exceptions=True)
                unreachable = []
                for server in servers_list:
                    res = next((r for r in results if isinstance(r, dict) and r.get('id') == server.get('id')), None)
                    if not res or not res.get('status', False):
                        reason = 'timeout' if (res and res.get('timeout')) else (res.get('error') if res and res.get('error') else 'unreachable')
                        unreachable.append(f"• {server.get('name','ID '+str(server.get('id')))} (ID: {server.get('id')}) — {reason}")
                
                if unreachable:
                    admin_row = await async_query_db("SELECT value FROM settings WHERE key = 'admin_telegram_id'", (), one=True)
                    admin_id = (admin_row['value'].strip() if admin_row and admin_row.get('value') else '')
                    if admin_id:
                        message = "⚠️ Недоступные X-UI серверы:\n\n" + "\n".join(unreachable)
                        try:
                            await send_telegram_message(admin_id, message)
                        except Exception:
                            pass
            except Exception:
                pass
        
        # Периодическое обновление кэша каждые 5 минут
        _scheduler.add_job(refresh_online_users_cache, 'interval', minutes=5)
        # Прогрев кэша через планировщик с задержкой 2 минуты после старта (чтобы не блокировать старт)
        _scheduler.add_job(refresh_online_users_cache, run_date=datetime.now(timezone.utc) + timedelta(minutes=2), id='warmup_cache', replace_existing=True)
        _scheduler.add_job(warmup_xui_connections, 'interval', hours=6)
        _scheduler.add_job(do_servers_health_check, 'interval', hours=1)
        
        print("[SCHEDULER] Запуск планировщика задач...")
        logger.info("[SCHEDULER] Запуск планировщика задач...")
        _scheduler.start()
        print("[SCHEDULER] ✅ Планировщик задач запущен")
        logger.info("[SCHEDULER] ✅ Планировщик задач запущен")
        
        # Прогрев соединений при старте (неблокирующий, с таймаутом)
        print("[STARTUP] Начинаем прогрев соединений к 3X-UI серверам...")
        logger.info("[STARTUP] Начинаем прогрев соединений к 3X-UI серверам...")
        try:
            # Используем таймаут, чтобы не блокировать старт приложения
            await asyncio.wait_for(warmup_xui_connections(), timeout=60.0)
            print("[STARTUP] Прогрев соединений завершён")
        except asyncio.TimeoutError:
            print("[STARTUP] Таймаут при прогреве соединений (будет выполнен позже через планировщик)")
            logger.warning("[STARTUP] Таймаут при прогреве соединений (будет выполнен позже через планировщик)")
        except Exception as e:
            print(f"[STARTUP] Ошибка прогрева соединений: {e}")
            logger.error(f"[STARTUP] Ошибка прогрева соединений: {e}", exc_info=True)
        
        # Прогрев кэша онлайн пользователей отложен на 2 минуты через планировщик
        # Это позволяет не блокировать старт приложения
        print("[STARTUP] Кэш онлайн пользователей будет заполнен через планировщик через 2 минуты")
        logger.info("[STARTUP] Кэш онлайн пользователей будет заполнен через планировщик через 2 минуты")
        
        # Прогрев задач при старте (не блокируя сильно)
        try:
            print("[STARTUP] Запуск прогрева задач бэкапа и агрегации трафика")
            logger.info("[STARTUP] Запуск прогрева задач бэкапа и агрегации трафика")
            
            # Используем текущее время + небольшая задержка для избежания "missed" ошибок
            now_utc = datetime.now(timezone.utc)
            warmup_backup_time = now_utc + timedelta(seconds=5)  # 5 секунд задержки
            warmup_agg_time = now_utc + timedelta(seconds=35)  # 35 секунд задержки (30с после бэкапов)
            
            # Прогрев бэкапов x-ui.db при старте
            _scheduler.add_job(_xui_backup_tick_async, run_date=warmup_backup_time, id='warmup_xui_backup', replace_existing=True)
            warmup_msg = f"[STARTUP] ✅ Задача прогрева бэкапов x-ui.db запланирована на {warmup_backup_time.strftime('%H:%M:%S')}"
            print(warmup_msg)
            logger.info(warmup_msg)
            
            # Прогрев агрегатора трафика при старте (с небольшой задержкой после бэкапов)
            _scheduler.add_job(_traffic_aggregate_tick, run_date=warmup_agg_time, id='warmup_traffic_agg', replace_existing=True)
            agg_msg = f"[STARTUP] ✅ Задача прогрева агрегации трафика запланирована на {warmup_agg_time.strftime('%H:%M:%S')} (задержка 30с после бэкапов)"
            print(agg_msg)
            logger.info(agg_msg)
        except Exception as e:
            error_msg = f"[STARTUP] ❌ Ошибка при планировании прогрева задач: {e}"
            print(error_msg)
            logger.warning(error_msg, exc_info=True)
        
    except Exception as e:
        logger.error(f"[INIT] Ошибка инициализации приложения: {e}", exc_info=True)

# --- Запуск приложения ---
if __name__ == '__main__':
    import asyncio as __asyncio
    from hypercorn.asyncio import serve as __serve
    from hypercorn.config import Config as __HC

    async def __main_async():
        print("="*50)
        print("Запуск веб-админки...")

        # Инициализация по умолчанию перенесена и выполняется миграциями/синим экраном настроек. Убрана из run.py
        
        # Получаем порт из БД или используем значение по умолчанию
        # Используем асинхронные обёртки
        from web_admin.async_db import async_execute_db, async_query_db
        
        port_row = await async_query_db("SELECT value FROM settings WHERE key = 'web_admin_port'", (), one=True)
        port = int(port_row['value']) if port_row and port_row['value'].isdigit() else 8181

        # Получаем секретный путь из БД
        row = await async_query_db("SELECT value FROM settings WHERE key = 'admin_secret_path'", (), one=True)
        admin_secret_path = row['value'] if row and row['value'] else 'admin123'
        admin_bp.url_prefix = f'/{admin_secret_path}'
        # Регистрируем API под тем же секретным префиксом
        api_bp.url_prefix = f'/{admin_secret_path}/api'
        # Делаем доступным в шаблонах
        app.config['ADMIN_SECRET_PATH'] = admin_secret_path
        app.register_blueprint(api_bp)
        app.register_blueprint(admin_bp)

        # Прочитаем project_name и сохраним в config, чтобы не дергать БД из шаблонов
        try:
            row = await async_query_db("SELECT value FROM settings WHERE key = 'project_name'", (), one=True)
            app.config['PROJECT_NAME'] = row['value'].strip() if row and row.get('value') else 'Панель'
        except Exception:
            app.config['PROJECT_NAME'] = 'Панель'

        # Миграции, завязанные на БД
        try:
            # Добавим колонку comment в partner_accruals, если её нет
            cols = await async_query_db("PRAGMA table_info(partner_accruals)", ())
            col_names = [c['name'] for c in cols] if cols else []
            if 'comment' not in col_names:
                try:
                    await async_execute_db("ALTER TABLE partner_accruals ADD COLUMN comment TEXT", ())
                except Exception:
                    pass
            # Индексы для ускорения партнёрки
            try:
                await async_execute_db("CREATE INDEX IF NOT EXISTS idx_users_partner_ref_code ON users(partner_ref_code)", ())
            except Exception:
                pass
            try:
                await async_execute_db("CREATE INDEX IF NOT EXISTS idx_users_invited_by ON users(invited_by)", ())
            except Exception:
                pass
            try:
                await async_execute_db("CREATE INDEX IF NOT EXISTS idx_users_invited_by_method ON users(invited_by_method)", ())
            except Exception:
                pass
            try:
                await async_execute_db("CREATE INDEX IF NOT EXISTS idx_payments_status ON payments(status)", ())
            except Exception:
                pass
            try:
                await async_execute_db("CREATE INDEX IF NOT EXISTS idx_payments_telegram_id ON payments(telegram_id)", ())
            except Exception:
                pass
            # Обеспечим наличие таблицы user_vless_overrides и индексов (async)
            try:
                await async_execute_db(
                    """
                    CREATE TABLE IF NOT EXISTS user_vless_overrides (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        telegram_id INTEGER NOT NULL,
                        vless_link TEXT NOT NULL,
                        expires_at_utc TEXT NOT NULL,
                        created_at_utc TEXT NOT NULL,
                        updated_at_utc TEXT NOT NULL
                    )
                    """,
                    ()
                )
                try:
                    await async_execute_db("CREATE INDEX IF NOT EXISTS idx_uvo_telegram ON user_vless_overrides (telegram_id)", ())
                except Exception:
                    pass
                try:
                    await async_execute_db("CREATE INDEX IF NOT EXISTS idx_uvo_expires ON user_vless_overrides (expires_at_utc)", ())
                except Exception:
                    pass
            except Exception as _e:
                logger.warning(f"[MIGRATION] user_vless_overrides ensure failed: {_e}")
            # Ensure table for per-user enabled servers
            try:
                await async_execute_db(
                    """
                    CREATE TABLE IF NOT EXISTS user_enabled_servers (
                        telegram_id INTEGER NOT NULL,
                        server_id INTEGER NOT NULL,
                        PRIMARY KEY (telegram_id, server_id)
                    )
                    """
                , ())
                try:
                    await async_execute_db("CREATE INDEX IF NOT EXISTS idx_ues_user ON user_enabled_servers(telegram_id)", ())
                except Exception:
                    pass
            except Exception as e:
                logger.warning(f"[BOOT] ensure user_enabled_servers failed: {e}")
        except Exception as e:
            logger.warning(f"[BOOT] migrate_user_vless_overrides failed: {e}")

        print(f"URL: http://127.0.0.1:{port}")
        print("Для остановки нажмите Ctrl+C")
        print("="*50)
        print("[INFO] Планировщик задач будет инициализирован в @app.before_serving")
        logger.info("[INFO] Планировщик задач будет инициализирован в @app.before_serving")

        # Запуск ASGI сервера (Hypercorn) для Quart
        __cfg = __HC()
        __cfg.bind = [f"127.0.0.1:{port}"]
        __cfg.keep_alive_timeout = 30  # Таймаут keep-alive соединений
        await __serve(app, __cfg)

    asyncio.run(__main_async())