from quart import render_template, request, redirect, url_for, flash, current_app, jsonify
from datetime import datetime
from typing import Optional
import httpx
import asyncio
import aiofiles


def attach_news_routes(admin_bp_instance, query_db_func, execute_db_func):
    # --- Утилита для вызова Gemini (через REST, асинхронная) ---
    async def call_gemini_api_async(api_key: str, model: str, prompt_text: str, system_text: Optional[str] = None,
                                    temperature: float = 0.7, max_output_tokens: int = 1024) -> dict:
        try:
            endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
            payload = {
                "contents": [{"parts": [{"text": prompt_text}]}],
                "generationConfig": {"temperature": temperature, "maxOutputTokens": max_output_tokens}
            }
            if system_text:
                payload["systemInstruction"] = {"parts": [{"text": system_text}]}
            
            timeout = httpx.Timeout(30.0)
            async with httpx.AsyncClient(timeout=timeout) as client:
                for attempt in range(3):
                    try:
                        resp = await client.post(endpoint, json=payload)
                        resp.raise_for_status()
                        body = resp.json()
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
                        return {"error": str(e)}
            return {"error": "Model overloaded. Try again later."}
        except Exception as e:
            return {"error": str(e)}

    @admin_bp_instance.route('/news_templates')
    async def news_templates_list():
        # Импортируем асинхронные обертки
        from web_admin.async_db import async_execute_db, async_query_db
        # Миграция: добавим недостающие поля для кастомной кнопки
        try:
            cols = await async_query_db("PRAGMA table_info(news_templates)")
            col_names = [c['name'] for c in cols] if cols else []
            if 'custom_btn_text' not in col_names:
                try:
                    await async_execute_db("ALTER TABLE news_templates ADD COLUMN custom_btn_text TEXT", ())
                except Exception:
                    pass
            if 'custom_btn_url' not in col_names:
                try:
                    await async_execute_db("ALTER TABLE news_templates ADD COLUMN custom_btn_url TEXT", ())
                except Exception:
                    pass
        except Exception:
            pass

        templates = await async_query_db("SELECT id, title, body, COALESCE(custom_btn_text,'') as custom_btn_text, COALESCE(custom_btn_url,'') as custom_btn_url, created_at FROM news_templates ORDER BY id DESC")
        return await render_template('news_templates_list.html', templates=templates)

    @admin_bp_instance.route('/news_templates/add', methods=['GET', 'POST'])
    async def news_template_add():
        # Импортируем асинхронные обертки
        from web_admin.async_db import async_execute_db, async_query_db
        
        if request.method == 'POST':
            form = await request.form
            title = (form.get('title') or '').strip()
            body = (form.get('body') or '').strip()
            custom_btn_text = (form.get('custom_btn_text') or '').strip()
            custom_btn_url = (form.get('custom_btn_url') or '').strip()
            if not title or not body:
                await flash('Заполните все поля!', 'danger')
                return redirect(url_for('admin.news_template_add'))
            # Валидация URL, если задан
            if custom_btn_url and not (custom_btn_url.startswith('http://') or custom_btn_url.startswith('https://')):
                await flash('Ссылка для кнопки должна начинаться с http:// или https://', 'danger')
                return redirect(url_for('admin.news_template_add'))
            await async_execute_db(
                "INSERT INTO news_templates (title, body, custom_btn_text, custom_btn_url, created_at) VALUES (?, ?, ?, ?, ?)",
                (title, body, custom_btn_text, custom_btn_url, datetime.now().isoformat())
            )
            await flash('Шаблон успешно добавлен!', 'success')
            return redirect(url_for('admin.news_templates_list'))
        return await render_template('news_template_form.html', template=None, action='add')

    @admin_bp_instance.route('/news_templates/edit/<int:template_id>', methods=['GET', 'POST'])
    async def news_template_edit(template_id):
        # Импортируем асинхронные обертки
        from web_admin.async_db import async_execute_db, async_query_db
        
        template = await async_query_db("SELECT * FROM news_templates WHERE id = ?", (template_id,), one=True)
        if not template:
            abort(404)
        if request.method == 'POST':
            form = await request.form
            title = (form.get('title') or '').strip()
            body = (form.get('body') or '').strip()
            custom_btn_text = (form.get('custom_btn_text') or '').strip()
            custom_btn_url = (form.get('custom_btn_url') or '').strip()
            if not title or not body:
                await flash('Заполните все поля!', 'danger')
                return redirect(url_for('admin.news_template_edit', template_id=template_id))
            if custom_btn_url and not (custom_btn_url.startswith('http://') or custom_btn_url.startswith('https://')):
                await flash('Ссылка для кнопки должна начинаться с http:// или https://', 'danger')
                return redirect(url_for('admin.news_template_edit', template_id=template_id))
            await async_execute_db(
                "UPDATE news_templates SET title = ?, body = ?, custom_btn_text = ?, custom_btn_url = ? WHERE id = ?",
                (title, body, custom_btn_text, custom_btn_url, template_id)
            )
            await flash('Шаблон успешно обновлен!', 'success')
            return redirect(url_for('admin.news_templates_list'))
        template = dict(template)
        return await render_template('news_template_form.html', template=template, action='edit')

    @admin_bp_instance.route('/news_templates/delete/<int:template_id>', methods=['POST'])
    async def news_template_delete(template_id):
        # Импортируем асинхронные обертки
        from web_admin.async_db import async_execute_db, async_query_db
        
        template = await async_query_db("SELECT * FROM news_templates WHERE id = ?", (template_id,), one=True)
        if not template:
            abort(404)
        await async_execute_db("DELETE FROM news_templates WHERE id = ?", (template_id,))
        await flash('Шаблон удалён.', 'success')
        return redirect(url_for('admin.news_templates_list'))

    # --- Gemini ---
    @admin_bp_instance.route('/gemini', methods=['GET'])
    async def gemini():
        # Импортируем синхронные обертки
        from web_admin.async_db import async_query_db
        
        api_key_row = await async_query_db("SELECT value FROM settings WHERE key = 'gemini_api_key'", (), one=True)
        model_row = await async_query_db("SELECT value FROM settings WHERE key = 'gemini_model'", (), one=True)
        system_row = await async_query_db("SELECT value FROM settings WHERE key = 'gemini_system_prompt'", (), one=True)
        temperature_row = await async_query_db("SELECT value FROM settings WHERE key = 'gemini_temperature'", (), one=True)
        settings = {
            'gemini_api_key': api_key_row['value'] if api_key_row else '',
            'gemini_model': model_row['value'] if model_row and model_row['value'] else 'gemini-1.5-flash',
            'gemini_system_prompt': system_row['value'] if system_row else '',
            'gemini_temperature': float(temperature_row['value']) if temperature_row and temperature_row['value'] else 0.7
        }
        return await render_template('gemini.html', settings=settings, generated_text=None, form={})

    @admin_bp_instance.route('/gemini/save_settings', methods=['POST'])
    async def gemini_save_settings():
        # Импортируем синхронные обертки
        from web_admin.async_db import async_execute_db, async_query_db
        
        form = await request.form
        api_key = form.get('gemini_api_key', '').strip()
        model = form.get('gemini_model', 'gemini-1.5-flash').strip()
        system_prompt = form.get('gemini_system_prompt', '').strip()
        temperature = form.get('gemini_temperature', '0.7').strip()
        for key, value, desc in [
            ('gemini_api_key', api_key, 'API ключ для Google Gemini'),
            ('gemini_model', model, 'Модель Gemini (например, gemini-1.5-flash, gemini-1.5-pro)'),
            ('gemini_system_prompt', system_prompt, 'Системная инструкция для стилевого управления'),
            ('gemini_temperature', temperature, 'Температура генерации Gemini')
        ]:
            existing = await async_query_db("SELECT key FROM settings WHERE key = ?", (key,), one=True)
            if existing:
                await async_execute_db("UPDATE settings SET value = ? WHERE key = ?", (value, key))
            else:
                await async_execute_db("INSERT INTO settings (key, value, description) VALUES (?, ?, ?)", (key, value, desc))
        await flash('Настройки Gemini сохранены.', 'success')
        return redirect(url_for('admin.gemini'))

    @admin_bp_instance.route('/gemini/generate', methods=['POST'])
    async def gemini_generate():
        # Импортируем синхронные обертки
        from web_admin.async_db import async_query_db
        
        api_key_row = await async_query_db("SELECT value FROM settings WHERE key = 'gemini_api_key'", (), one=True)
        model_row = await async_query_db("SELECT value FROM settings WHERE key = 'gemini_model'", (), one=True)
        system_row = await async_query_db("SELECT value FROM settings WHERE key = 'gemini_system_prompt'", (), one=True)
        temperature_row = await async_query_db("SELECT value FROM settings WHERE key = 'gemini_temperature'", (), one=True)
        api_key = api_key_row['value'] if api_key_row else ''
        model = model_row['value'] if model_row and model_row['value'] else 'gemini-1.5-flash'
        system_prompt_default = system_row['value'] if system_row else ''
        try:
            temperature_default = float(temperature_row['value']) if temperature_row and temperature_row['value'] else 0.7
        except Exception:
            temperature_default = 0.7
        if not api_key:
            await flash('Сначала укажите API ключ Gemini и сохраните настройки.', 'warning')
            return redirect(url_for('admin.gemini'))
        if ':' in api_key or len(api_key) < 30 or not api_key.startswith('AIza'):
            await flash('Похоже, указан некорректный API ключ. Убедитесь, что это ключ Gemini.', 'warning')
        prompt = request.form.get('prompt', '').strip()
        tone = request.form.get('tone', '').strip()
        lang = 'ru'
        length = request.form.get('length', 'short').strip()
        format_style = 'telegram_html'
        try:
            temperature = float(request.form.get('temperature', temperature_default))
        except Exception:
            temperature = temperature_default
        system_prompt = request.form.get('system_prompt', system_prompt_default).strip()
        if not prompt:
            flash('Введите подсказку (prompt) для генерации.', 'danger')
            return redirect(url_for('admin.gemini'))
        length_hint = {'short': 'Коротко (до 400 символов)', 'medium': 'Средней длины (примерно 400-800 символов)'}
        tone_text = tone if tone else 'нейтральный'
        lang_text = 'на русском языке' if lang == 'ru' else 'in English'
        formatting_req = (
            "Пиши строго в Telegram HTML. Правила:\n"
            "- Используй только теги: b, i, tg-spoiler, blockquote.\n"
            "- Между блоками — пустая строка.\n"
            "- Не добавляй лишних тегов/элементов, не используй Markdown.\n"
            "- Не используй тег <br>, переносы делай пустыми строками.\n"
            "- Следи за закрытием тегов. Не экранируй HTML."
        )
        composed_prompt = (
            f"Сгенерируй текст новости {lang_text} в {tone_text} тоне. "
            f"Стиль: понятный, структурированный, без лишней воды. {length_hint.get(length, 'Коротко')}.\n"
            f"{formatting_req}\n\n"
            f"Тема/контекст:\n{prompt}\n\n"
            f"Добавь призыв к действию и дружелюбный тон поддержки, если уместно."
        )
        result = await call_gemini_api_async(api_key=api_key, model=model, prompt_text=composed_prompt,
                                  system_text=system_prompt or None, temperature=temperature, max_output_tokens=1024)
        generated_text = None
        error_msg = None
        if 'error' in result:
            error_msg = result['error']
        else:
            try:
                candidates = result.get('candidates') or []
                if candidates:
                    parts = candidates[0].get('content', {}).get('parts') or []
                    if parts and 'text' in parts[0]:
                        generated_text = parts[0]['text']
            except Exception as e:
                error_msg = f"Ошибка разбора ответа: {e}"
        if not generated_text and not error_msg:
            error_msg = 'Не удалось получить текст от модели.'
        if error_msg:
            flash(f'Ошибка генерации: {error_msg}', 'danger')
        settings = {
            'gemini_api_key': api_key,
            'gemini_model': model,
            'gemini_system_prompt': system_prompt or system_prompt_default,
            'gemini_temperature': temperature
        }
        form_snapshot = {'prompt': prompt, 'tone': tone, 'lang': lang, 'length': length, 'format_style': format_style}
        return await render_template('gemini.html', settings=settings, generated_text=generated_text, form=form_snapshot)

    @admin_bp_instance.route('/gemini/save', methods=['POST'])
    async def gemini_save():
        # Импортируем синхронные обертки
        from web_admin.async_db import async_execute_db
        
        form = await request.form
        title = (form.get('title') or '').strip() or 'Gemini: Новая новость'
        body = (form.get('body') or '').strip()
        if not body:
            await flash('Нет текста для сохранения.', 'danger')
            return redirect(url_for('admin.gemini'))
        await async_execute_db(
            "INSERT INTO news_templates (title, body, created_at) VALUES (?, ?, ?)",
            (title, body, datetime.now().isoformat())
        )
        await flash('Сохранено как шаблон новостей.', 'success')
        return redirect(url_for('admin.news_templates_list'))

    @admin_bp_instance.route('/gemini/analyze_logs', methods=['POST'])
    async def gemini_analyze_logs():
        # Импортируем синхронные обертки
        from web_admin.async_db import async_query_db
        import os, re, json
        from datetime import datetime, timedelta

        # Вспомогательная: чтение логов и фильтрация за 24 часа (асинхронная)
        async def read_recent_logs_async():
            project_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
            bot_log_path = os.path.join(project_root, 'logs', 'bot.log')
            web_log_path = os.path.join(project_root, 'logs', 'web_admin.log')
            logs = []
            cutoff = datetime.utcnow() - timedelta(days=1)
            ts_re = re.compile(r'^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})')

            async def add_file(path, label):
                try:
                    if not os.path.exists(path):
                        return
                    async with aiofiles.open(path, 'r', encoding='utf-8', errors='ignore') as f:
                        lines = await f.readlines()
                        for line in lines[-20000:]:  # ограничим объём
                            m = ts_re.match(line)
                            if m:
                                try:
                                    ts = datetime.strptime(m.group(1) + ' ' + m.group(2), '%Y-%m-%d %H:%M:%S')
                                except Exception:
                                    ts = None
                                if ts and ts < cutoff:
                                    continue
                            logs.append((label, line.strip()))
                except Exception:
                    pass

            await add_file(bot_log_path, 'bot')
            await add_file(web_log_path, 'web')
            return logs

        # Евристические метрики
        recent = await read_recent_logs_async()
        metrics = {
            'new_users': 0,
            'renewals': 0,
            'payments_succeeded': 0,
            'bot_restarts': 0,
            'server_switches': 0,
            'multi_activations': 0,
            'errors': 0,
        }
        highlights = []

        for label, line in recent:
            l = line.lower()
            if 'создание новой подписки' in l or ('handle_start' in l and 'триал' in l):
                metrics['new_users'] += 1
            if 'продление подписки' in l or 'renew_subscription' in l:
                metrics['renewals'] += 1
            if ('платеж' in l and ('успешн' in l or 'succeeded' in l)) or ('tg star: платеж' in l and 'сохранен' in l):
                metrics['payments_succeeded'] += 1
            if ('бот @' in l and 'запущен' in l) or ('start polling' in l):
                metrics['bot_restarts'] += 1
            if 'перенесен с сервера' in l or 'смена сервера' in l:
                metrics['server_switches'] += 1
            if 'активация режима multi' in l or 'режим multi' in l and 'активирован' in l:
                metrics['multi_activations'] += 1
            if ' error ' in l or 'ошибка' in l:
                metrics['errors'] += 1

        # Подготовим контекст для Gemini
        metrics_text = json.dumps(metrics, ensure_ascii=False, indent=2)
        # Выберем показательные строки
        sample_lines = []
        for label, line in recent[-800:]:
            if any(k in line.lower() for k in ['ошибка', 'error', 'запущен', 'создание новой подписки', 'продление подписки', 'платеж', 'смена сервера', 'multi']):
                sample_lines.append(f"[{label}] {line}")
        sample_text = '\n'.join(sample_lines[-200:])

        prompt = (
            "Проанализируй события сервиса за последние 24 часа по метрикам и фрагментам лога и составь краткий отчёт на русском: "
            "ключевые цифры (короткий список), важные события/аномалии, риски и рекомендации. Не придумывай данные, опирайся только на вход.")
        composed = f"Метрики (JSON):\n{metrics_text}\n\nФрагменты лога:\n{sample_text}"

        # Настройки Gemini
        api_key_row = await async_query_db("SELECT value FROM settings WHERE key = 'gemini_api_key'", (), one=True)
        model_row = await async_query_db("SELECT value FROM settings WHERE key = 'gemini_model'", (), one=True)
        temperature_row = await async_query_db("SELECT value FROM settings WHERE key = 'gemini_temperature'", (), one=True)
        api_key = api_key_row['value'] if api_key_row else ''
        model = model_row['value'] if model_row and model_row['value'] else 'gemini-1.5-flash'
        try:
            temperature = float(temperature_row['value']) if temperature_row and temperature_row['value'] else 0.4
        except Exception:
            temperature = 0.4

        if not api_key:
            return jsonify({"ok": False, "error": "no_api_key"}), 400

        result = await call_gemini_api_async(api_key=api_key, model=model, prompt_text=f"{prompt}\n\n{composed}", temperature=temperature, max_output_tokens=800)
        if 'error' in result:
            return jsonify({"ok": False, "error": result['error'] or 'gemini_error'}), 500
        # Извлекаем текст
        analysis = None
        try:
            candidates = result.get('candidates') or []
            if candidates:
                parts = candidates[0].get('content', {}).get('parts') or []
                if parts and 'text' in parts[0]:
                    analysis = parts[0]['text']
        except Exception:
            analysis = None
        if not analysis:
            analysis = f"Итоговые метрики за 24ч:\n{metrics_text}\n\nПодробности в логах."
        return jsonify({"ok": True, "analysis": analysis, "metrics": metrics})

    @admin_bp_instance.route('/send_news', methods=['POST'])
    async def send_news():
        # Поддержка как JSON (для AJAX), так и form-data (для обратной совместимости)
        try:
            if request.content_type and 'application/json' in request.content_type:
                data = await request.get_json()
                user_ids = list(set(data.get('user_ids', [])))
                news_text = (data.get('news_text', '') or '').strip()
                add_renew_btn = data.get('add_renew_btn', False)
                add_referral_btn = data.get('add_referral_btn', False)
                send_ins_video = data.get('send_ins_video', False)
                custom_btn_text = (data.get('custom_btn_text', '') or '').strip()
                custom_btn_url = (data.get('custom_btn_url', '') or '').strip()
            else:
                form = await request.form
                user_ids = list(set(form.getlist('user_ids')))
                news_text = (form.get('news_text', '') or '').strip()
                # Чекбоксы приходят только если отмечены
                add_renew_btn = 'add_renew_btn' in form
                add_referral_btn = 'add_referral_btn' in form
                send_ins_video = 'send_ins_video' in form
                custom_btn_text = (form.get('custom_btn_text', '') or '').strip()
                custom_btn_url = (form.get('custom_btn_url', '') or '').strip()
        except Exception:
            # Fallback на form-data
            form = await request.form
            user_ids = list(set(form.getlist('user_ids')))
            news_text = (form.get('news_text', '') or '').strip()
            add_renew_btn = 'add_renew_btn' in form
            add_referral_btn = 'add_referral_btn' in form
            send_ins_video = 'send_ins_video' in form
            custom_btn_text = (form.get('custom_btn_text', '') or '').strip()
            custom_btn_url = (form.get('custom_btn_url', '') or '').strip()
        # Отключено: прикрепление изображения по URL

        if not user_ids or not news_text:
            # Если это AJAX запрос, возвращаем JSON
            if request.content_type and 'application/json' in request.content_type:
                from quart import jsonify
                return jsonify({'error': 'Выберите хотя бы одного пользователя и введите текст новости.'}), 400
            await flash('Выберите хотя бы одного пользователя и введите текст новости.', 'danger')
            return redirect(url_for('admin.users_list'))
        
        task_id = f"news_{int(__import__('time').time())}"
        
        try:
            # Создаем задачу в БД
            from web_admin.async_db import async_execute_db
            await async_execute_db(
                "INSERT INTO news_tasks (task_id, user_count, status, created_at) VALUES (?, ?, ?, ?)",
                (task_id, len(user_ids), 'running', __import__('datetime').datetime.now().isoformat())
            )
            
            from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
            from tg_sender import async_get_bot_token
            from aiogram import Bot
            from aiogram.types import FSInputFile
            from web_admin.async_db import async_query_db, async_execute_db
            import asyncio

            async def send_messages():
                        import logging
                        logger = logging.getLogger(__name__)
                        logger.info(f"[NEWS] Начало отправки новостей. Task ID: {task_id}, Пользователей: {len(user_ids)}")
                        
                        try:
                            # Кнопки
                            # Читаем тексты кнопок из настроек БД асинхронно
                            renew_btn_text = '🔁 Продлить'
                            referral_btn_text = '👥 Реферальная программа'
                            back_btn_text = '⬅️ На главную'
                            
                            try:
                                row = await async_query_db("SELECT value FROM settings WHERE key = 'btn_renew_sub'", (), one=True)
                                if row and row['value']:
                                    renew_btn_text = row['value']
                            except Exception:
                                pass
                            try:
                                row = await async_query_db("SELECT value FROM settings WHERE key = 'btn_referral'", (), one=True)
                                if row and row['value']:
                                    referral_btn_text = row['value']
                            except Exception:
                                pass
                            try:
                                row = await async_query_db("SELECT value FROM settings WHERE key = 'back_to_main'", (), one=True)
                                if row and row['value']:
                                    back_btn_text = row['value']
                            except Exception:
                                pass

                            buttons = []
                            if add_renew_btn:
                                buttons.append([InlineKeyboardButton(text=renew_btn_text, callback_data='renew_choose_payment')])
                            if add_referral_btn:
                                buttons.append([InlineKeyboardButton(text=referral_btn_text, callback_data='referral_program')])
                            # Кастомная кнопка, если корректно заполнены поля
                            if custom_btn_text and custom_btn_url and (custom_btn_url.startswith('http://') or custom_btn_url.startswith('https://')):
                                buttons.append([InlineKeyboardButton(text=custom_btn_text, url=custom_btn_url)])
                            buttons.append([InlineKeyboardButton(text=back_btn_text, callback_data='back_to_main')])
                            reply_markup = InlineKeyboardMarkup(inline_keyboard=buttons)
                            
                            # --- ОПТИМИЗИРОВАННАЯ ОТПРАВКА ---
                            # 1) Создаем ОДИН экземпляр Bot для всей рассылки
                            logger.info(f"[NEWS] Получаем bot token...")
                            bot_token = await async_get_bot_token()
                            if not bot_token:
                                logger.error(f"[NEWS] Bot token не найден!")
                                await async_execute_db(
                                    "UPDATE news_tasks SET status = ?, error_details = ?, completed_at = ? WHERE task_id = ?",
                                    ('failed', __import__('json').dumps({'error': 'Bot token not found'}), __import__('datetime').datetime.now().isoformat(), task_id)
                                )
                                return
                            
                            logger.info(f"[NEWS] Создаем Bot экземпляр...")
                            bot = Bot(token=bot_token)
                            sent = 0
                            failed = 0
                            errors = []
                            
                            # 2) Подготовка данных для видео (если нужно)
                            video_file_id = None
                            video_path = None
                            if send_ins_video:
                                try:
                                    row_fid = await async_query_db("SELECT value FROM settings WHERE key = 'ins_video_file_id'", (), one=True)
                                    video_file_id = row_fid['value'] if row_fid and row_fid['value'] else None
                                    import os
                                    project_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
                                    video_path = os.path.join(project_root, 'ins.mp4')
                                    if not os.path.isfile(video_path):
                                        video_path = None
                                except Exception:
                                    pass
                            
                            # 3) Параллельная отправка с ограничением и задержками
                            # Уменьшаем параллелизм и увеличиваем задержки для соблюдения rate limits Telegram
                            # Telegram ограничивает: ~30 сообщений/сек глобально, ~1 сообщение/сек на один чат
                            semaphore = asyncio.Semaphore(3)  # Максимум 3 одновременных отправки (было 10)
                            delay_between_messages = 0.1  # 100ms между сообщениями (было 50ms)
                            
                            async def send_to_user(uid: int):
                                nonlocal sent, failed
                                async with semaphore:
                                    try:
                                        # Задержка для соблюдения rate limits (перед отправкой)
                                        await asyncio.sleep(delay_between_messages)
                                        
                                        # Отправка видео (если нужно)
                                        if send_ins_video:
                                            try:
                                                caption = "📹 Пожалуйста, внимательно посмотрите короткую видео‑инструкцию перед началом!"
                                                if video_file_id:
                                                    await bot.send_video(int(uid), video_file_id, caption=caption)
                                                    await asyncio.sleep(0.1)  # Задержка после видео
                                                elif video_path:
                                                    await bot.send_video(int(uid), FSInputFile(video_path), caption=caption)
                                                    await asyncio.sleep(0.1)  # Задержка после видео
                                            except Exception as ve:
                                                # Ошибка видео не критична, продолжаем отправку текста
                                                logger.warning(f"[NEWS] Ошибка отправки видео пользователю {uid}: {ve}")
                                        
                                        # Отправка текста новости с обработкой Flood control
                                        max_retries = 3
                                        retry_delay = 1.0
                                        for attempt in range(max_retries):
                                            try:
                                                await bot.send_message(int(uid), news_text, reply_markup=reply_markup, parse_mode="HTML")
                                                sent += 1
                                                # Логируем успешные отправки каждые 100 сообщений
                                                if sent % 100 == 0:
                                                    logger.info(f"[NEWS] ✅ Отправлено {sent} сообщений из {len(user_ids)}")
                                                break  # Успешно отправлено
                                            except Exception as e:
                                                error_str = str(e)
                                                # Проверяем на Flood control
                                                if "Flood control" in error_str or "Too Many Requests" in error_str or "retry after" in error_str:
                                                    # Извлекаем время ожидания из ошибки
                                                    import re
                                                    retry_match = re.search(r'retry after (\d+)', error_str, re.IGNORECASE)
                                                    if retry_match:
                                                        retry_seconds = int(retry_match.group(1)) + 1  # +1 для запаса
                                                        logger.warning(f"[NEWS] Flood control для {uid}, ждем {retry_seconds} сек (попытка {attempt + 1}/{max_retries})")
                                                        await asyncio.sleep(retry_seconds)
                                                    else:
                                                        # Если не удалось извлечь время, используем экспоненциальную задержку
                                                        wait_time = retry_delay * (2 ** attempt)
                                                        logger.warning(f"[NEWS] Flood control для {uid}, ждем {wait_time} сек (попытка {attempt + 1}/{max_retries})")
                                                        await asyncio.sleep(wait_time)
                                                    
                                                    if attempt == max_retries - 1:
                                                        # Последняя попытка не удалась
                                                        raise
                                                else:
                                                    # Другая ошибка - пробрасываем дальше
                                                    raise
                                        
                                        # Задержка после успешной отправки для соблюдения rate limits
                                        await asyncio.sleep(0.05)
                                        
                                    except Exception as e:
                                        failed += 1
                                        error_str = str(e)
                                        errors.append({'telegram_id': uid, 'error': error_str})
                                        # Логируем ошибки, но не останавливаем процесс
                                        if failed <= 50:  # Логируем первые 50 ошибок
                                            logger.warning(f"[NEWS] Ошибка отправки пользователю {uid}: {error_str[:200]}")
                                        elif failed == 51:
                                            logger.info(f"[NEWS] Слишком много ошибок, прекращаем детальное логирование. Всего ошибок будет записано в БД.")
                            
                            # 4) Запускаем параллельную отправку с защитой от зависания
                            logger.info(f"[NEWS] Запускаем отправку для {len(user_ids)} пользователей...")
                            tasks = [send_to_user(uid) for uid in user_ids]
                            
                            # Добавляем задачу для логирования прогресса
                            last_sent = 0
                            last_failed = 0
                            async def log_progress():
                                nonlocal last_sent, last_failed
                                while True:
                                    await asyncio.sleep(30)  # Каждые 30 секунд
                                    current_sent = sent
                                    current_failed = failed
                                    sent_diff = current_sent - last_sent
                                    failed_diff = current_failed - last_failed
                                    logger.info(f"[NEWS] Прогресс: отправлено {current_sent} (+{sent_diff}), ошибок {current_failed} (+{failed_diff}) из {len(user_ids)}. Осталось: {len(user_ids) - current_sent - current_failed}")
                                    last_sent = current_sent
                                    last_failed = current_failed
                            
                            progress_task = asyncio.create_task(log_progress())
                            
                            try:
                                # Используем gather с return_exceptions=True, чтобы ошибки не останавливали весь процесс
                                results = await asyncio.gather(*tasks, return_exceptions=True)
                                
                                # Отменяем задачу логирования прогресса
                                progress_task.cancel()
                                try:
                                    await progress_task
                                except asyncio.CancelledError:
                                    pass
                                
                                # Подсчитываем реальные результаты из результатов gather
                                # Но счетчики sent/failed уже обновляются внутри send_to_user через nonlocal
                                # Проверяем только на случай расхождений
                                completed_count = len([r for r in results if not isinstance(r, Exception) or r is None])
                                exception_count = len([r for r in results if isinstance(r, Exception)])
                                
                                # Логируем финальную статистику
                                logger.info(f"[NEWS] Gather завершен: {completed_count} задач завершено, {exception_count} с исключениями")
                                logger.info(f"[NEWS] Счетчики: sent={sent}, failed={failed}, total={sent + failed}, expected={len(user_ids)}")
                                
                                logger.info(f"[NEWS] Отправка завершена. Успешно: {sent}, Ошибок: {failed} из {len(user_ids)}")
                            except Exception as gather_err:
                                progress_task.cancel()
                                logger.error(f"[NEWS] Ошибка в gather: {gather_err}", exc_info=True)
                                logger.info(f"[NEWS] Текущий прогресс: отправлено {sent}, ошибок {failed} из {len(user_ids)}")
                            
                            # 5) Закрываем сессию бота
                            try:
                                await bot.session.close()
                                logger.info(f"[NEWS] Сессия бота закрыта")
                            except Exception as close_err:
                                logger.warning(f"[NEWS] Ошибка при закрытии сессии: {close_err}")
                            
                            # Обновляем статус задачи асинхронно
                            # Ограничиваем размер данных об ошибках (первые 100 ошибок)
                            error_data = {
                                'error_details': [e['error'][:200] for e in errors[:100]],  # Ограничиваем длину и количество
                                'failed_users': errors[:100], 
                                'failed_user_ids': [e['telegram_id'] for e in errors[:100]],
                                'total_errors': len(errors)  # Общее количество ошибок
                            }
                            
                            try:
                                await async_execute_db(
                                    "UPDATE news_tasks SET status = ?, success_count = ?, failed_count = ?, error_details = ?, completed_at = ? WHERE task_id = ?",
                                    ('completed', sent, failed, __import__('json').dumps(error_data), __import__('datetime').datetime.now().isoformat(), task_id)
                                )
                                logger.info(f"[NEWS] Задача {task_id} завершена. Статус обновлен в БД. Успешно: {sent}, Ошибок: {failed}")
                            except Exception as db_err:
                                logger.error(f"[NEWS] Ошибка обновления статуса задачи в БД: {db_err}")
                        except Exception as e:
                            logger.error(f"[NEWS] КРИТИЧЕСКАЯ ОШИБКА в send_messages: {e}", exc_info=True)
                            try:
                                await async_execute_db(
                                    "UPDATE news_tasks SET status = ?, error_details = ?, completed_at = ? WHERE task_id = ?",
                                    ('failed', __import__('json').dumps({'error': str(e)}), __import__('datetime').datetime.now().isoformat(), task_id)
                                )
                            except Exception:
                                pass
            
            # Запускаем фоновую задачу в текущем event loop ПЕРЕД возвратом ответа
            import logging
            task_logger = logging.getLogger(__name__)
            task_logger.info(f"[NEWS] Создаем фоновую задачу для отправки новостей. Task ID: {task_id}, Пользователей: {len(user_ids)}")
            try:
                task = asyncio.create_task(send_messages())
                task_logger.info(f"[NEWS] Фоновая задача создана: {task}")
            except Exception as task_err:
                task_logger.error(f"[NEWS] ОШИБКА создания фоновой задачи: {task_err}", exc_info=True)
                # Пытаемся обновить статус задачи
                try:
                    await async_execute_db(
                        "UPDATE news_tasks SET status = ?, error_details = ?, completed_at = ? WHERE task_id = ?",
                        ('failed', __import__('json').dumps({'error': f'Failed to create task: {task_err}'}), __import__('datetime').datetime.now().isoformat(), task_id)
                    )
                except Exception:
                    pass
            
            # Если это AJAX запрос, возвращаем JSON
            if request.content_type and 'application/json' in request.content_type:
                from quart import jsonify
                return jsonify({'success': True, 'task_id': task_id, 'user_count': len(user_ids)}), 200
            
            await flash(f'Отправка новости {len(user_ids)} пользователям запущена. ID задачи: {task_id}', 'info')
            return redirect(url_for('admin.users_list'))
            
        except Exception as e:
            # Если это AJAX запрос, возвращаем JSON с ошибкой
            if request.content_type and 'application/json' in request.content_type:
                from quart import jsonify
                return jsonify({'error': f'Ошибка при создании задачи отправки новости: {e}'}), 500
            await flash(f'Ошибка при создании задачи отправки новости: {e}', 'danger')
            return redirect(url_for('admin.users_list'))


