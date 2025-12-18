from quart import render_template
import os
from datetime import datetime, timezone
import aiofiles
import asyncio


def attach_misc_routes(admin_bp_instance, query_db_func, execute_db_func):
    from quart import current_app, send_from_directory
    from quart import abort as _abort
    @admin_bp_instance.route('/logs')
    async def view_logs():
        project_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        bot_log_path = os.path.join(project_root, 'logs', 'bot.log')
        web_log_path = os.path.join(project_root, 'logs', 'web_admin.log')

        async def tail(filename, n=200):
            try:
                if not os.path.exists(filename):
                    return f'Файл {os.path.basename(filename)} не найден. Возможно, приложение еще не запускалось.'
                async with aiofiles.open(filename, 'r', encoding='utf-8') as f:
                    lines = await f.readlines()
                    if not lines:
                        return f'Файл {os.path.basename(filename)} пуст.'
                    return ''.join(lines[-n:])
            except Exception as e:
                return f'Ошибка чтения файла {os.path.basename(filename)}: {e}'

        bot_log = await tail(bot_log_path)
        web_log = await tail(web_log_path)
        bot_size = os.path.getsize(bot_log_path) if os.path.exists(bot_log_path) else 0
        web_size = os.path.getsize(web_log_path) if os.path.exists(web_log_path) else 0
        return await render_template('logs.html', bot_log=bot_log, web_log=web_log, bot_size=bot_size, web_size=web_size)

    @admin_bp_instance.route('/referrals')
    async def referral_stats():
        from web_admin.async_db import async_query_db
        
        from quart import request as _qreq
        page = int((_qreq.args.get('page', 1)))
        per_page = 15
        offset = (page - 1) * per_page

        users = await async_query_db("SELECT telegram_id, username, invited_by FROM users WHERE COALESCE(is_blocked, 0) = 0 ORDER BY telegram_id DESC")
        user_map = {u['telegram_id']: {'username': u['username'], 'invited_by': u['invited_by'], 'referrals': []} for u in users}
        for u in users:
            if u['invited_by'] and u['invited_by'] in user_map:
                user_map[u['invited_by']]['referrals'].append(u['telegram_id'])

        stats = []
        for tid, info in user_map.items():
            inviter = user_map[info['invited_by']]['username'] if info['invited_by'] in user_map else None
            stats.append({
                'telegram_id': tid,
                'username': info['username'],
                'invited_by': info['invited_by'],
                'inviter_username': inviter,
                'referrals': info['referrals'],
                'referrals_count': len(info['referrals'])
            })

        stats.sort(key=lambda x: (x['referrals_count'] == 0, -x['referrals_count']))

        total_users = len(stats)
        total_pages = (total_users + per_page - 1) // per_page
        page = min(max(1, page), total_pages or 1)
        offset = (page - 1) * per_page
        stats_page = stats[offset:offset + per_page]

        now = datetime.now(timezone.utc)
        return await render_template('referral_stats.html', stats=stats_page, page=page, total_pages=total_pages, total_users=total_users)

    @admin_bp_instance.route('/updates', methods=['GET', 'POST'])
    async def updates():
        from quart import request, redirect, url_for, flash
        from werkzeug.utils import secure_filename
        import tempfile, zipfile
        if request.method == 'POST':
            files = await request.files
            file = files.get('update_zip')
        else:
            file = None
        if file is not None:
            if file.filename == '':
                await flash('Файл не выбран.', 'danger')
                return redirect(request.url)
            if not file.filename.endswith('.zip'):
                await flash('Только zip-архивы поддерживаются.', 'danger')
                return redirect(request.url)
            filename = secure_filename(file.filename)
            tmp_dir = tempfile.gettempdir()
            update_path = os.path.join(tmp_dir, filename)
            
            # Сохранение файла (в Quart file.read() синхронный)
            try:
                # Читаем весь файл синхронно (file.read() возвращает bytes, не корутину)
                file_content = file.read()
                
                # Сохраняем асинхронно через aiofiles
                async with aiofiles.open(update_path, 'wb') as f:
                    await f.write(file_content)
                
                # Проверяем, что файл действительно сохранен
                if not os.path.exists(update_path):
                    await flash('Ошибка: файл не был сохранен.', 'danger')
                    return redirect(url_for('admin.updates'))
                
                project_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
                with zipfile.ZipFile(update_path, 'r') as zip_ref:
                    zip_ref.extractall(project_root)
                await flash('Обновление успешно применено!', 'success')
            except Exception as e:
                await flash(f'Ошибка при распаковке: {e}', 'danger')
            finally:
                # Удаляем временный файл, если он существует
                if os.path.exists(update_path):
                    try:
                        os.remove(update_path)
                    except Exception:
                        pass
            return redirect(url_for('admin.updates'))
        # What's New: читаем из файла рядом с version.txt
        try:
            project_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
            whats_new_path = os.path.join(project_root, 'whats_new.txt')
            whats_new = None
            if os.path.exists(whats_new_path):
                async with aiofiles.open(whats_new_path, 'r', encoding='utf-8') as f:
                    whats_new = (await f.read()).strip()
        except Exception:
            whats_new = None
        return await render_template('updates.html', whats_new=whats_new)

    @admin_bp_instance.route('/instructions')
    async def instructions():
        from web_admin.async_db import async_query_db
        
        row = await async_query_db("SELECT value FROM settings WHERE key = 'admin_secret_path'", (), one=True)
        current_secret_path = row['value'] if row and row['value'] else 'admin123'
        return await render_template('instructions.html', current_secret_path=current_secret_path)

    @admin_bp_instance.route('/admin-static/<path:filename>')
    async def admin_static(filename):
        try:
            from quart import send_from_directory
            static_dir = current_app.static_folder
            return await send_from_directory(static_dir, filename)
        except FileNotFoundError:
            return _abort(404)

    @admin_bp_instance.route('/download/3xuistorelocal.zip')
    async def download_local_zip():
        from quart import send_file, current_app
        try:
            file_path = os.path.join(current_app.static_folder, '3xuistorelocal.zip')
            if not os.path.isfile(file_path):
                current_app.logger.error(f"ZIP not found at: {file_path}")
                try:
                    current_app.logger.error(f"Static dir contents: {os.listdir(current_app.static_folder)}")
                except Exception:
                    pass
                return _abort(404)
            return await send_file(file_path, as_attachment=True, download_name='3xuistorelocal.zip', mimetype='application/zip')
        except Exception as e:
            current_app.logger.error(f"Ошибка выдачи файла 3xuistorelocal.zip: {e}")
            return _abort(404)

    @admin_bp_instance.route('/restart_all', methods=['POST'])
    async def restart_all():
        from quart import redirect, url_for, flash
        try:
            process = await asyncio.create_subprocess_exec(
                'sudo', 'systemctl', 'restart', 'vpn-bot.service'
            )
            # Не ждём завершения для restart
            await flash('Сервис vpn-bot перезапускается...', 'success')
        except Exception as e:
            await flash(f'Ошибка перезапуска: {e}', 'danger')
        return redirect(url_for('admin.settings_servers'))

    @admin_bp_instance.route('/restart_services', methods=['POST'])
    async def restart_services():
        from quart import redirect, url_for, flash
        try:
            # Запускаем все команды параллельно
            await asyncio.gather(
                asyncio.create_subprocess_exec('sudo', 'systemctl', 'restart', 'vpn-bot.service'),
                asyncio.create_subprocess_exec('sudo', 'systemctl', 'restart', 'vpn-webadmin.service'),
                asyncio.create_subprocess_exec('sudo', 'systemctl', 'restart', 'xuiweb.service'),
                return_exceptions=True
            )
            await flash('Все сервисы перезапускаются: vpn-bот, vpn-webadmin, xuiweb...', 'success')
        except Exception as e:
            await flash(f'Ошибка перезапуска сервисов: {e}', 'danger')
        return redirect(url_for('admin.updates'))


