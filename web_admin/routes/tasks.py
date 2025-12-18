from quart import render_template, url_for, redirect, flash, request, jsonify
import json
from datetime import datetime, timedelta


def attach_tasks_routes(admin_bp_instance, query_db_func, execute_db_func):
    @admin_bp_instance.route('/tasks')
    async def tasks_list():
        """Показывает список всех задач (отправка новостей, миграции, проверка локаций)"""
        news_tasks = await query_db_func(
            """
            SELECT * FROM news_tasks 
            ORDER BY created_at DESC 
            LIMIT 20
            """
        )
        migration_tasks = await query_db_func(
            """
            SELECT * FROM migration_tasks 
            ORDER BY created_at DESC 
            LIMIT 20
            """
        )
        location_check_tasks = await query_db_func(
            """
            SELECT * FROM location_check_tasks 
            ORDER BY created_at DESC 
            LIMIT 20
            """
        )
        return await render_template('tasks.html', news_tasks=news_tasks, migration_tasks=migration_tasks, location_check_tasks=location_check_tasks)

    @admin_bp_instance.route('/tasks/<task_id>')
    async def task_details(task_id):
        """Показывает детали конкретной задачи"""
        if task_id.startswith('news_'):
            task = await query_db_func("SELECT * FROM news_tasks WHERE task_id = ?", (task_id,), one=True)
            task_type = 'news'
        elif task_id.startswith('migration_'):
            task = await query_db_func("SELECT * FROM migration_tasks WHERE task_id = ?", (task_id,), one=True)
            task_type = 'migration'
        elif task_id.startswith('location_check_'):
            task = await query_db_func("SELECT * FROM location_check_tasks WHERE task_id = ?", (task_id,), one=True)
            task_type = 'location_check'
        else:
            await flash('Неизвестный тип задачи', 'danger')
            return redirect(url_for('admin.tasks_list'))

        if not task:
            await flash('Задача не найдена', 'danger')
            return redirect(url_for('admin.tasks_list'))

        error_details = []
        failed_users = []
        if task['error_details']:
            try:
                error_data = json.loads(task['error_details'])
                if isinstance(error_data, dict):
                    error_details = error_data.get('error_details', [])
                    failed_users = error_data.get('failed_users', [])
                    if task_type == 'news':
                        failed_user_ids = error_data.get('failed_user_ids', [])
                        if failed_user_ids:
                            placeholders = ','.join(['?' for _ in failed_user_ids])
                            users_info = await query_db_func(
                                f"SELECT telegram_id, username FROM users WHERE telegram_id IN ({placeholders})",
                                failed_user_ids
                            )
                            failed_users = [
                                {'telegram_id': dict(user)['telegram_id'], 'username': dict(user)['username']}
                                for user in users_info
                            ]
                else:
                    error_details = error_data
            except Exception:
                error_details = [task['error_details']]

        return await render_template('task_details.html', task=task, task_type=task_type, error_details=error_details, failed_users=failed_users)

    @admin_bp_instance.route('/tasks/cleanup', methods=['POST'])
    async def cleanup_old_tasks():
        """Очищает старые задачи (старше 7 дней)"""
        from web_admin.async_db import async_execute_db
        
        try:
            # Вычисляем дату 7 дней назад
            cutoff_date = (datetime.now() - timedelta(days=7)).isoformat()
            
            deleted_counts = {}
            
            # Сначала подсчитываем количество записей для удаления
            from web_admin.async_db import async_query_db
            
            news_count = await async_query_db(
                "SELECT COUNT(*) as cnt FROM news_tasks WHERE status = 'completed' AND completed_at < ?",
                (cutoff_date,),
                one=True
            )
            deleted_counts['news'] = news_count['cnt'] if news_count else 0
            
            migration_count = await async_query_db(
                "SELECT COUNT(*) as cnt FROM migration_tasks WHERE status = 'completed' AND completed_at < ?",
                (cutoff_date,),
                one=True
            )
            deleted_counts['migration'] = migration_count['cnt'] if migration_count else 0
            
            location_count = await async_query_db(
                "SELECT COUNT(*) as cnt FROM location_check_tasks WHERE status = 'completed' AND completed_at < ?",
                (cutoff_date,),
                one=True
            )
            deleted_counts['location_check'] = location_count['cnt'] if location_count else 0
            
            # Очищаем завершенные задачи старше 30 дней
            await async_execute_db(
                "DELETE FROM news_tasks WHERE status = 'completed' AND completed_at < ?",
                (cutoff_date,)
            )
            await async_execute_db(
                "DELETE FROM migration_tasks WHERE status = 'completed' AND completed_at < ?",
                (cutoff_date,)
            )
            await async_execute_db(
                "DELETE FROM location_check_tasks WHERE status = 'completed' AND completed_at < ?",
                (cutoff_date,)
            )
            
            total_deleted = sum(deleted_counts.values())
            
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({
                    'ok': True,
                    'message': f'Удалено задач: новостей - {deleted_counts["news"]}, миграций - {deleted_counts["migration"]}, проверок локаций - {deleted_counts["location_check"]}. Всего: {total_deleted}',
                    'deleted_counts': deleted_counts,
                    'total': total_deleted
                })
            
            await flash(
                f'Удалено задач: новостей - {deleted_counts["news"]}, миграций - {deleted_counts["migration"]}, проверок локаций - {deleted_counts["location_check"]}. Всего: {total_deleted}',
                'success' if total_deleted > 0 else 'info'
            )
            return redirect(url_for('admin.tasks_list'))
            
        except Exception as e:
            error_msg = f'Ошибка при очистке задач: {e}'
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({'ok': False, 'error': error_msg}), 500
            await flash(error_msg, 'danger')
            return redirect(url_for('admin.tasks_list'))


