from quart import render_template, request, redirect, url_for, flash, jsonify


def attach_payment_routes(admin_bp, query_db, execute_db):
    async def payments_view():
        page = request.args.get('page', 1, type=int)
        per_page = 20
        offset = (page - 1) * per_page
        status_filter = request.args.get('status', 'all')
        from web_admin.async_db import async_query_db, async_execute_db
        if status_filter == 'succeeded':
            payments = await async_query_db("SELECT * FROM payments WHERE status = 'succeeded' ORDER BY created_at DESC LIMIT ? OFFSET ?", (per_page, offset))
            total_row = await async_query_db("SELECT COUNT(*) AS cnt FROM payments WHERE status = 'succeeded'", (), one=True)
            total = (total_row['cnt'] if total_row else 0)
        elif status_filter == 'failed':
            payments = await async_query_db("SELECT * FROM payments WHERE status != 'succeeded' ORDER BY created_at DESC LIMIT ? OFFSET ?", (per_page, offset))
            total_row = await async_query_db("SELECT COUNT(*) AS cnt FROM payments WHERE status != 'succeeded'", (), one=True)
            total = (total_row['cnt'] if total_row else 0)
        else:
            payments = await async_query_db("SELECT * FROM payments ORDER BY created_at DESC LIMIT ? OFFSET ?", (per_page, offset))
            total_row = await async_query_db("SELECT COUNT(*) AS cnt FROM payments", (), one=True)
            total = (total_row['cnt'] if total_row else 0)
        total_pages = (total + per_page - 1) // per_page

        # Получаем username для каждого платежа
        user_ids = [dict(p)['telegram_id'] for p in payments]
        users = {}
        if user_ids:
            q = f"SELECT telegram_id, username FROM users WHERE telegram_id IN ({','.join(['?']*len(user_ids))})"
            for u in (await async_query_db(q, user_ids)):
                u_dict = dict(u)
                users[u_dict['telegram_id']] = u_dict['username']

        # Статистика успешных платежей
        stats = {}
        # Всего
        row = await async_query_db("SELECT COUNT(*) AS cnt, SUM(amount) AS total FROM payments WHERE status = 'succeeded'", (), one=True)
        stats['all_count'] = (row[0] if isinstance(row, tuple) else row['cnt']) or 0
        stats['all_sum'] = (row[1] if isinstance(row, tuple) else row['total']) or 0
        stats['by_currency'] = [
            {
                'currency': r['currency'] or 'N/A',
                'count': r['cnt'] or 0,
                'total': float(r['total'] or 0)
            }
            for r in (await async_query_db(
                "SELECT currency, COUNT(*) AS cnt, SUM(amount) AS total FROM payments WHERE status = 'succeeded' GROUP BY currency",
                ()
            ))
        ]
        # За месяц
        row = await async_query_db("SELECT COUNT(*) AS cnt, SUM(amount) AS total FROM payments WHERE status = 'succeeded' AND created_at >= datetime('now', '-1 month')", (), one=True)
        stats['month_count'] = (row[0] if isinstance(row, tuple) else row['cnt']) or 0
        stats['month_sum'] = (row[1] if isinstance(row, tuple) else row['total']) or 0
        stats['month_by_currency'] = [
            {
                'currency': r['currency'] or 'N/A',
                'count': r['cnt'] or 0,
                'total': float(r['total'] or 0)
            }
            for r in (await async_query_db(
                "SELECT currency, COUNT(*) AS cnt, SUM(amount) AS total FROM payments WHERE status = 'succeeded' AND created_at >= datetime('now', '-1 month') GROUP BY currency",
                ()
            ))
        ]
        # За неделю
        row = await async_query_db("SELECT COUNT(*) AS cnt, SUM(amount) AS total FROM payments WHERE status = 'succeeded' AND created_at >= datetime('now', '-7 days')", (), one=True)
        stats['week_count'] = (row[0] if isinstance(row, tuple) else row['cnt']) or 0
        stats['week_sum'] = (row[1] if isinstance(row, tuple) else row['total']) or 0
        stats['week_by_currency'] = [
            {
                'currency': r['currency'] or 'N/A',
                'count': r['cnt'] or 0,
                'total': float(r['total'] or 0)
            }
            for r in (await async_query_db(
                "SELECT currency, COUNT(*) AS cnt, SUM(amount) AS total FROM payments WHERE status = 'succeeded' AND created_at >= datetime('now', '-7 days') GROUP BY currency",
                ()
            ))
        ]
        # За сегодня
        row = await async_query_db("SELECT COUNT(*) AS cnt, SUM(amount) AS total FROM payments WHERE status = 'succeeded' AND created_at >= date('now')", (), one=True)
        stats['today_count'] = (row[0] if isinstance(row, tuple) else row['cnt']) or 0
        stats['today_sum'] = (row[1] if isinstance(row, tuple) else row['total']) or 0
        stats['today_by_currency'] = [
            {
                'currency': r['currency'] or 'N/A',
                'count': r['cnt'] or 0,
                'total': float(r['total'] or 0)
            }
            for r in (await async_query_db(
                "SELECT currency, COUNT(*) AS cnt, SUM(amount) AS total FROM payments WHERE status = 'succeeded' AND created_at >= date('now') GROUP BY currency",
                ()
            ))
        ]
        return await render_template('payments.html', payments=payments, users=users, page=page, total_pages=total_pages, status_filter=status_filter, stats=stats)

    async def clear_pending_payments_view():
        from web_admin.async_db import async_query_db, async_execute_db
        try:
            row = await async_query_db("SELECT COUNT(*) AS cnt FROM payments WHERE status = 'pending'", (), one=True)
            count = row['cnt'] if row else 0
            await async_execute_db("DELETE FROM payments WHERE status = 'pending'", ())
            await flash(f'Удалено записей в статусе pending: {count}', 'success')
        except Exception as e:
            await flash(f'Ошибка очистки pending: {e}', 'danger')
        status = request.args.get('status') or 'all'
        page = int(request.args.get('page', 1))
        return redirect(url_for('admin.payments', status=status, page=page))

    # Регистрация маршрутов
    admin_bp.add_url_rule('/payments', view_func=payments_view, endpoint='payments')
    admin_bp.add_url_rule('/payments/clear_pending', view_func=clear_pending_payments_view, methods=['POST'], endpoint='clear_pending_payments')


