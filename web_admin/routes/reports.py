from quart import render_template, url_for, redirect, flash, jsonify, request
from datetime import datetime
import logging
import aiosqlite
import json
import os
from pathlib import Path

logger = logging.getLogger(__name__)


def attach_reports_routes(admin_bp_instance, query_db_func, execute_db_func):
    """Прикрепляет роуты для раздела Отчеты"""
    
    @admin_bp_instance.route('/reports')
    async def reports_index():
        """Главная страница раздела Отчеты"""
        return await render_template('reports_index.html')
    
    @admin_bp_instance.route('/reports/client-errors')
    async def reports_client_errors():
        """Страница с таблицей ошибок восстановления клиентов"""
        # Получаем список ошибок с информацией о пользователях
        errors = await query_db_func("""
            SELECT 
                cre.id,
                cre.telegram_id,
                cre.client_uuid,
                cre.server_id,
                cre.server_name,
                cre.error_type,
                cre.error_message,
                cre.created_at,
                cre.recovery_status,
                cre.recovered_at,
                u.username,
                u.xui_client_email,
                u.subscription_end_date,
                u.limit_ip
            FROM client_recreation_errors cre
            LEFT JOIN users u ON cre.telegram_id = u.telegram_id
            ORDER BY cre.created_at DESC
            LIMIT 500
        """)
        
        # Получаем статистику
        stats = await query_db_func("""
            SELECT 
                COUNT(*) as total,
                SUM(CASE WHEN recovery_status = 'success' THEN 1 ELSE 0 END) as recovered,
                SUM(CASE WHEN recovery_status IS NULL OR recovery_status = '' THEN 1 ELSE 0 END) as pending
            FROM client_recreation_errors
        """, (), one=True)
        
        return await render_template(
            'reports_client_errors.html',
            errors=errors,
            stats=stats or {'total': 0, 'recovered': 0, 'pending': 0}
        )
    
    @admin_bp_instance.route('/api/reports/recover-client/<int:error_id>', methods=['POST'])
    async def api_recover_client(error_id):
        """API endpoint для восстановления клиента на сервере"""
        try:
            from x_ui_manager import xui_manager_instance
            from web_admin.async_db import async_query_db
            
            # Получаем информацию об ошибке
            error_info = await query_db_func("""
                SELECT 
                    cre.telegram_id,
                    cre.client_uuid,
                    cre.server_id,
                    cre.server_name,
                    u.xui_client_email,
                    u.subscription_end_date,
                    u.limit_ip
                FROM client_recreation_errors cre
                LEFT JOIN users u ON cre.telegram_id = u.telegram_id
                WHERE cre.id = ?
            """, (error_id,), one=True)
            
            if not error_info:
                return jsonify({'success': False, 'error': 'Ошибка не найдена'}), 404
            
            telegram_id = error_info['telegram_id']
            client_uuid = error_info['client_uuid']
            server_id = error_info['server_id']
            
            # Проверяем, что у пользователя есть email
            if not error_info['xui_client_email']:
                return jsonify({'success': False, 'error': 'У пользователя отсутствует email в БД'}), 400
            
            # Получаем настройки сервера
            servers_list = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
            if not servers_list or not servers_list.get('value'):
                return jsonify({'success': False, 'error': 'Серверы не найдены в настройках'}), 500
            
            import json
            all_servers = json.loads(servers_list['value'])
            server_settings = next((s for s in all_servers if s.get('id') == server_id), None)
            
            if not server_settings:
                return jsonify({'success': False, 'error': f'Сервер с ID {server_id} не найден'}), 404
            
            # Подготавливаем данные для восстановления
            subscription_end_date = error_info['subscription_end_date']
            if not subscription_end_date:
                return jsonify({'success': False, 'error': 'У пользователя отсутствует дата окончания подписки'}), 400
            
            # Преобразуем дату в timestamp миллисекунды
            if isinstance(subscription_end_date, str):
                expiry_dt = datetime.fromisoformat(subscription_end_date.replace('Z', '+00:00'))
            else:
                expiry_dt = subscription_end_date
            
            expiry_timestamp_ms = int(expiry_dt.timestamp() * 1000)
            limit_ip = error_info['limit_ip'] or 0
            
            user_data = {
                'uuid': client_uuid,
                'email': error_info['xui_client_email'],
                'expiry_timestamp_ms': expiry_timestamp_ms,
                'telegram_id': telegram_id,
                'limit_ip': limit_ip
            }
            
            # Пытаемся восстановить клиента
            logger.info(f"[REPORTS] Попытка восстановления клиента {error_info['xui_client_email']} на сервере {server_settings.get('name')} (ID: {server_id})")
            recreate_success = await xui_manager_instance.recreate_xui_user(server_settings, user_data)
            
            if recreate_success:
                # Обновляем статус в таблице ошибок
                await execute_db_func("""
                    UPDATE client_recreation_errors 
                    SET recovery_status = 'success', recovered_at = ?
                    WHERE id = ?
                """, (datetime.now().isoformat(), error_id))
                
                logger.info(f"[REPORTS] ✅ Клиент {error_info['xui_client_email']} успешно восстановлен на сервере {server_settings.get('name')}")
                return jsonify({
                    'success': True,
                    'message': f'Клиент успешно восстановлен на сервере {server_settings.get("name")}'
                })
            else:
                # Обновляем статус как неудачное восстановление
                await execute_db_func("""
                    UPDATE client_recreation_errors 
                    SET recovery_status = 'failed', recovered_at = ?
                    WHERE id = ?
                """, (datetime.now().isoformat(), error_id))
                
                logger.warning(f"[REPORTS] ❌ Не удалось восстановить клиента {error_info['xui_client_email']} на сервере {server_settings.get('name')}")
                return jsonify({
                    'success': False,
                    'error': 'Не удалось восстановить клиента. Проверьте логи для деталей.'
                }), 500
                
        except Exception as e:
            logger.error(f"[REPORTS] Ошибка при восстановлении клиента: {e}", exc_info=True)
            return jsonify({
                'success': False,
                'error': f'Внутренняя ошибка: {str(e)}'
            }), 500
    
    @admin_bp_instance.route('/reports/abuse-violations')
    async def reports_abuse_violations():
        """Страница с таблицей нарушений AbuseGuardX"""
        try:
            # Определяем путь к БД AbuseGuardX
            script_dir = Path(__file__).parent.parent.parent
            abuse_db_path = script_dir / 'abuse_guardx' / 'abgur.db'
            
            logger.info(f"Попытка подключения к БД AbuseGuardX: {abuse_db_path}")
            
            if not abuse_db_path.exists():
                logger.warning(f"БД AbuseGuardX не найдена по пути: {abuse_db_path}")
                await flash('База данных AbuseGuardX не найдена. Убедитесь, что AbuseGuardX установлен и запущен.', 'warning')
                return await render_template('reports_abuse_violations.html', violations=[], stats={})
            
            # Подключаемся к БД AbuseGuardX
            async with aiosqlite.connect(str(abuse_db_path)) as db:
                db.row_factory = aiosqlite.Row
                logger.debug(f"Подключение к БД AbuseGuardX успешно: {abuse_db_path}")
                
                # Получаем список нарушений
                # Проверяем наличие колонки ip_addresses_by_server
                try:
                    async with db.execute("""
                        SELECT 
                            id,
                            telegram_id,
                            username,
                            xui_client_email,
                            xui_client_uuid,
                            limit_ip,
                            detected_ips,
                            violation_type,
                            servers_affected,
                            ip_addresses,
                            ip_addresses_by_server,
                            first_detected_at,
                            last_detected_at,
                            status,
                            resolved_at,
                            resolved_by,
                            notes
                        FROM violations
                        ORDER BY last_detected_at DESC
                        LIMIT 500
                    """) as cursor:
                        rows = await cursor.fetchall()
                        logger.debug(f"Получено строк из БД (с ip_addresses_by_server): {len(rows)}")
                except Exception as e:
                    logger.warning(f"Ошибка при запросе с ip_addresses_by_server: {e}, пробуем без этой колонки")
                    # Если колонка не существует, запрашиваем без неё
                    async with db.execute("""
                        SELECT 
                            id,
                            telegram_id,
                            username,
                            xui_client_email,
                            xui_client_uuid,
                            limit_ip,
                            detected_ips,
                            violation_type,
                            servers_affected,
                            ip_addresses,
                            first_detected_at,
                            last_detected_at,
                            status,
                            resolved_at,
                            resolved_by,
                            notes
                        FROM violations
                        ORDER BY last_detected_at DESC
                        LIMIT 500
                    """) as cursor:
                        rows = await cursor.fetchall()
                        logger.debug(f"Получено строк из БД (без ip_addresses_by_server): {len(rows)}")
                
                logger.info(f"Всего нарушений в БД: {len(rows)}")
                violations = []
                for row in rows:
                    violation = dict(row)
                    # Парсим JSON поля с улучшенной обработкой
                    # servers_affected
                    if violation.get('servers_affected'):
                        try:
                            if isinstance(violation['servers_affected'], str):
                                violation['servers_affected'] = json.loads(violation['servers_affected'])
                            elif not isinstance(violation['servers_affected'], list):
                                violation['servers_affected'] = []
                        except Exception as e:
                            logger.warning(f"Ошибка парсинга servers_affected для нарушения {violation.get('id')}: {e}")
                            violation['servers_affected'] = []
                    else:
                        violation['servers_affected'] = []
                    
                    # ip_addresses
                    if violation.get('ip_addresses'):
                        try:
                            if isinstance(violation['ip_addresses'], str):
                                parsed = json.loads(violation['ip_addresses'])
                                # Убеждаемся, что это список строк
                                if isinstance(parsed, list):
                                    violation['ip_addresses'] = [str(ip).strip() for ip in parsed if ip]
                                else:
                                    violation['ip_addresses'] = []
                            elif isinstance(violation['ip_addresses'], list):
                                # Уже список, но убеждаемся что все элементы - строки
                                violation['ip_addresses'] = [str(ip).strip() for ip in violation['ip_addresses'] if ip]
                            else:
                                violation['ip_addresses'] = []
                        except Exception as e:
                            logger.warning(f"Ошибка парсинга ip_addresses для нарушения {violation.get('id')}: {e}, значение: {violation.get('ip_addresses')}")
                            violation['ip_addresses'] = []
                    else:
                        violation['ip_addresses'] = []
                    
                    # ip_addresses_by_server
                    if violation.get('ip_addresses_by_server'):
                        try:
                            if isinstance(violation['ip_addresses_by_server'], str):
                                parsed = json.loads(violation['ip_addresses_by_server'])
                                # Убеждаемся, что это словарь с правильной структурой
                                if isinstance(parsed, dict):
                                    # Нормализуем значения - должны быть списками строк
                                    normalized = {}
                                    for server_id, ips in parsed.items():
                                        if isinstance(ips, list):
                                            normalized[int(server_id)] = [str(ip).strip() for ip in ips if ip]
                                        elif isinstance(ips, str):
                                            # Если один IP как строка
                                            normalized[int(server_id)] = [ips.strip()]
                                        else:
                                            normalized[int(server_id)] = []
                                    violation['ip_addresses_by_server'] = normalized
                                else:
                                    violation['ip_addresses_by_server'] = {}
                            elif isinstance(violation['ip_addresses_by_server'], dict):
                                # Уже словарь, но нормализуем значения
                                normalized = {}
                                for server_id, ips in violation['ip_addresses_by_server'].items():
                                    if isinstance(ips, list):
                                        normalized[int(server_id)] = [str(ip).strip() for ip in ips if ip]
                                    elif isinstance(ips, str):
                                        normalized[int(server_id)] = [ips.strip()]
                                    else:
                                        normalized[int(server_id)] = []
                                violation['ip_addresses_by_server'] = normalized
                            else:
                                violation['ip_addresses_by_server'] = {}
                        except Exception as e:
                            logger.warning(f"Ошибка парсинга ip_addresses_by_server для нарушения {violation.get('id')}: {e}, значение: {violation.get('ip_addresses_by_server')}")
                            violation['ip_addresses_by_server'] = {}
                    else:
                        violation['ip_addresses_by_server'] = {}
                    
                    violations.append(violation)
                
                logger.info(f"Обработано нарушений: {len(violations)}")
                
                # Получаем статистику
                async with db.execute("""
                    SELECT 
                        COUNT(*) as total,
                        SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) as active,
                        SUM(CASE WHEN status = 'resolved' THEN 1 ELSE 0 END) as resolved,
                        SUM(CASE WHEN status = 'ignored' THEN 1 ELSE 0 END) as ignored,
                        COUNT(DISTINCT telegram_id) as unique_users
                    FROM violations
                """) as cursor:
                    stats_row = await cursor.fetchone()
                    stats = dict(stats_row) if stats_row else {
                        'total': 0, 'active': 0, 'resolved': 0, 'ignored': 0, 'unique_users': 0
                    }
            
            logger.info(f"Рендеринг шаблона с {len(violations)} нарушениями и статистикой: {stats}")
            return await render_template(
                'reports_abuse_violations.html',
                violations=violations,
                stats=stats
            )
            
        except Exception as e:
            logger.error(f"Ошибка при получении нарушений AbuseGuardX: {e}", exc_info=True)
            await flash(f'Ошибка при загрузке нарушений: {str(e)}', 'danger')
            return await render_template('reports_abuse_violations.html', violations=[], stats={})
    
    @admin_bp_instance.route('/api/reports/resolve-violation/<int:violation_id>', methods=['POST'])
    async def api_resolve_violation(violation_id):
        """API endpoint для пометки нарушения как решенного"""
        try:
            script_dir = Path(__file__).parent.parent.parent
            abuse_db_path = script_dir / 'abuse_guardx' / 'abgur.db'
            
            if not abuse_db_path.exists():
                return jsonify({'success': False, 'error': 'База данных AbuseGuardX не найдена'}), 404
            
            async with aiosqlite.connect(str(abuse_db_path)) as db:
                now = datetime.now().isoformat()
                await db.execute("""
                    UPDATE violations 
                    SET status = 'resolved', resolved_at = ?, resolved_by = 'web_admin'
                    WHERE id = ?
                """, (now, violation_id))
                await db.commit()
            
            return jsonify({'success': True, 'message': 'Нарушение помечено как решенное'})
            
        except Exception as e:
            logger.error(f"Ошибка при разрешении нарушения: {e}", exc_info=True)
            return jsonify({'success': False, 'error': str(e)}), 500
    
    @admin_bp_instance.route('/api/reports/ignore-violation/<int:violation_id>', methods=['POST'])
    async def api_ignore_violation(violation_id):
        """API endpoint для игнорирования нарушения"""
        try:
            script_dir = Path(__file__).parent.parent.parent
            abuse_db_path = script_dir / 'abuse_guardx' / 'abgur.db'
            
            if not abuse_db_path.exists():
                return jsonify({'success': False, 'error': 'База данных AbuseGuardX не найдена'}), 404
            
            data = await request.get_json()
            notes = data.get('notes', '') if data else ''
            
            async with aiosqlite.connect(str(abuse_db_path)) as db:
                await db.execute("""
                    UPDATE violations 
                    SET status = 'ignored', notes = ?
                    WHERE id = ?
                """, (notes, violation_id))
                await db.commit()
            
            return jsonify({'success': True, 'message': 'Нарушение помечено как игнорируемое'})
            
        except Exception as e:
            logger.error(f"Ошибка при игнорировании нарушения: {e}", exc_info=True)
            return jsonify({'success': False, 'error': str(e)}), 500

