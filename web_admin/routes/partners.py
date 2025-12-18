from quart import Blueprint, render_template, request, redirect, url_for, flash, jsonify, current_app
import json
from datetime import datetime
import pytz
import time

def attach_partners_routes(admin_bp_instance, query_db_func, execute_db_func):
    @admin_bp_instance.route('/partners', methods=['GET'])
    async def partners_list():
        """Список всех партнёров (у кого есть partner_ref_code)."""
        from web_admin.async_db import async_query_db
        t0 = time.perf_counter()
        # Pagination
        page = int(request.args.get('page', 1))
        per_page = 50
        offset = (page - 1) * per_page
        # Filters
        id_raw = (request.args.get('id') or '').strip()
        try:
            filter_id = int(id_raw) if id_raw else None
        except Exception:
            filter_id = None
        # Sorting (SQL-level only по доступным полям; ref/pay сортируем позже в Python)
        sort = (request.args.get('sort') or 'ref').lower()
        if sort == 'bal':
            order_by_sql = 'balance DESC, u.telegram_id DESC'
        else:
            # id/ref/pay — сортируем по id на SQL уровне; ref/pay доупорядочим в Python после агрегатов
            order_by_sql = 'u.telegram_id DESC'
        current_app.logger.info(f"[PARTNERS] list start: page={page} per_page={per_page} sort={sort} filter_id={filter_id}")
        
        # Fetch partners core (без тяжёлых подзапросов)
        where_extra = " AND u.telegram_id = ?" if filter_id else ""
        partners_params = []
        if filter_id:
            partners_params.append(filter_id)
        partners_params.extend([per_page, offset])
        current_app.logger.info("[PARTNERS] list: querying core partners...")
        partners = await async_query_db(
            f"""
            SELECT 
                u.telegram_id, 
                u.username, 
                u.partner_ref_code, 
                COALESCE(u.partner_balance_rub, 0) as balance
            FROM users u
            WHERE u.partner_ref_code IS NOT NULL AND u.partner_ref_code != ''{where_extra}
            ORDER BY {order_by_sql}
            LIMIT ? OFFSET ?
            """,
            tuple(partners_params)
        )
        partners = partners or []
        current_app.logger.info(f"[PARTNERS] list: core fetched rows={len(partners)}")
        # Подгрузим агрегаты по списку ID за 2 отдельных запроса
        partner_ids = [int(p['telegram_id']) for p in partners]
        ref_counts: dict[int, int] = {}
        pay_counts: dict[int, int] = {}
        if partner_ids:
            placeholders = ",".join(["?"] * len(partner_ids))
            current_app.logger.info("[PARTNERS] list: querying referrals_count group...")
            rows_ref = await async_query_db(
                f"""
                SELECT invited_by AS pid, COUNT(*) AS cnt
                FROM users
                WHERE invited_by IN ({placeholders}) AND invited_by_method = 'partner'
                GROUP BY invited_by
                """,
                tuple(partner_ids)
            ) or []
            ref_counts = {int(r['pid']): int(r['cnt']) for r in rows_ref}
            current_app.logger.info(f"[PARTNERS] list: referrals_count filled for {len(ref_counts)} partners")
            current_app.logger.info("[PARTNERS] list: querying payments_count group...")
            rows_pay = await async_query_db(
                f"""
                SELECT u.invited_by AS pid, COUNT(p.payment_id) AS cnt
                FROM users u
                JOIN payments p ON p.telegram_id = u.telegram_id AND p.status = 'succeeded'
                WHERE u.invited_by IN ({placeholders}) AND u.invited_by_method = 'partner'
                GROUP BY u.invited_by
                """,
                tuple(partner_ids)
            ) or []
            pay_counts = {int(r['pid']): int(r['cnt']) for r in rows_pay}
            current_app.logger.info(f"[PARTNERS] list: payments_count filled for {len(pay_counts)} partners")
        # Сольём агрегаты в элементы
        enriched = []
        for p in partners:
            pid = int(p['telegram_id'])
            p = dict(p)
            p['referrals_count'] = ref_counts.get(pid, 0)
            p['payments_count'] = pay_counts.get(pid, 0)
            enriched.append(p)
        partners = enriched
        # Доп. сортировка по выбранным агрегатам на текущей странице
        try:
            if sort == 'ref':
                partners.sort(key=lambda p: (-(p.get('referrals_count') or 0), -(int(p.get('telegram_id') or 0))))
            elif sort == 'pay':
                partners.sort(key=lambda p: (-(p.get('payments_count') or 0), -(int(p.get('telegram_id') or 0))))
        except Exception:
            pass
        
        if filter_id:
            total_row = await async_query_db(
                "SELECT COUNT(*) FROM users WHERE partner_ref_code IS NOT NULL AND partner_ref_code != '' AND telegram_id = ?",
                (filter_id,),
                one=True
            )
        else:
            total_row = await async_query_db(
                "SELECT COUNT(*) FROM users WHERE partner_ref_code IS NOT NULL AND partner_ref_code != ''",
                (),
                one=True
            )
        total = total_row['COUNT(*)'] if total_row else 0
        
        total_pages = (total + per_page - 1) // per_page
        dt = (time.perf_counter() - t0) * 1000
        current_app.logger.info(f"[PARTNERS] list done: total={total} total_pages={total_pages} in {dt:.1f}ms")
        
        return await render_template('partners_list.html', 
                             partners=partners, 
                             page=page, 
                             total_pages=total_pages,
                             total=total,
                             q_id=(filter_id or ''),
                             sort=sort)
    
    @admin_bp_instance.route('/partners/<int:telegram_id>', methods=['GET', 'POST'])
    async def partner_details(telegram_id):
        """Детальная страница партнёра."""
        from web_admin.async_db import async_query_db, async_execute_db
        t0 = time.perf_counter()
        current_app.logger.info(f"[PARTNERS] details start: partner_id={telegram_id} method={request.method}")
        
        if request.method == 'POST':
            form = await request.form
            action = form.get('action')
            if action == 'adjust_balance':
                amount = float(form.get('amount', 0))
                comment = (form.get('comment', '') or '').strip()
                if amount != 0:
                    await async_execute_db(
                        "UPDATE users SET partner_balance_rub = COALESCE(partner_balance_rub, 0) + ? WHERE telegram_id = ?",
                        (amount, telegram_id)
                    )
                    # Log manual adjustment
                    try:
                        await async_execute_db(
                            """
                            INSERT INTO partner_accruals (partner_id, payer_id, payment_id, amount, currency, percent, bonus, comment, created_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (telegram_id, 0, f'MANUAL_ADJUST', 0, 'RUB', 0, amount, comment, datetime.now(pytz.UTC).isoformat())
                        )
                    except Exception:
                        pass
                    else:
                        current_app.logger.info(f"[PARTNERS] details adjust_balance: partner_id={telegram_id} amount={amount:+.2f} comment='{comment}'")
                    await flash(f'Баланс изменён на {amount:+.2f} ₽. Комментарий: {comment or "—"}', 'success')
                return redirect(url_for('admin.partner_details', telegram_id=telegram_id))
        
        # Get partner info
        partner = await async_query_db(
            """
            SELECT telegram_id, username, partner_ref_code, COALESCE(partner_balance_rub, 0) as balance
            FROM users
            WHERE telegram_id = ?
            """,
            (telegram_id,),
            one=True
        )
        
        if not partner:
            current_app.logger.warning(f"[PARTNERS] details: partner_id={telegram_id} not found")
            await flash('Партнёр не найден', 'error')
            return redirect(url_for('admin.partners_list'))
        
        # Stats: referrals with pagination
        referrals_page = int(request.args.get('ref_page', 1))
        referrals_per_page = 15
        referrals_offset = (referrals_page - 1) * referrals_per_page
        try:
            referrals_total_row = await async_query_db(
                "SELECT COUNT(*) FROM users WHERE invited_by = ? AND invited_by_method = 'partner'",
                (telegram_id,),
                one=True
            )
            referrals_total = referrals_total_row['COUNT(*)'] if referrals_total_row else 0
        except Exception:
            referrals_total = 0
        try:
            referrals = await async_query_db(
                """
                SELECT telegram_id, username, created_at
                FROM users
                WHERE invited_by = ? AND invited_by_method = 'partner'
                ORDER BY datetime(created_at) DESC, telegram_id DESC
                LIMIT ? OFFSET ?
                """,
                (telegram_id, referrals_per_page, referrals_offset)
            )
        except Exception:
            referrals = []
        referrals_total_pages = (referrals_total + referrals_per_page - 1) // referrals_per_page
        current_app.logger.info(f"[PARTNERS] details: referrals_total={referrals_total} page={referrals_page}/{referrals_total_pages}")
        
        payments_count_row = await async_query_db(
            "SELECT COUNT(*) FROM payments WHERE status='succeeded' AND telegram_id IN (SELECT telegram_id FROM users WHERE invited_by = ? AND invited_by_method = 'partner')",
            (telegram_id,),
            one=True
        )
        payments_count = payments_count_row['COUNT(*)'] if payments_count_row else 0
        current_app.logger.info(f"[PARTNERS] details: payments_count={payments_count}")
        
        # Accruals history with pagination
        accruals_page = int(request.args.get('accruals_page', 1))
        accruals_per_page = 20
        accruals_offset = (accruals_page - 1) * accruals_per_page
        
        try:
            accruals = await async_query_db(
                """
                SELECT id, created_at, payer_id, amount, currency, percent, bonus, payment_id, comment
                FROM partner_accruals
                WHERE partner_id = ?
                ORDER BY datetime(created_at) DESC
                LIMIT ? OFFSET ?
                """,
                (telegram_id, accruals_per_page, accruals_offset)
            )
            accruals_total_row = await async_query_db(
                "SELECT COUNT(*) FROM partner_accruals WHERE partner_id = ?",
                (telegram_id,),
                one=True
            )
            accruals_total = accruals_total_row['COUNT(*)'] if accruals_total_row else 0
        except Exception:
            accruals = []
            accruals_total = 0
        
        accruals_total_pages = (accruals_total + accruals_per_page - 1) // accruals_per_page
        current_app.logger.info(f"[PARTNERS] details: accruals_total={accruals_total} page={accruals_page}/{accruals_total_pages}")
        
        # Format dates to MSK
        msk = pytz.timezone('Europe/Moscow')
        formatted_referrals = []
        for r in (referrals or []):
            created_raw = r['created_at']
            try:
                dt = datetime.fromisoformat(created_raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=pytz.UTC)
                created_msk = dt.astimezone(msk).strftime('%d.%m.%Y %H:%M')
            except Exception:
                created_msk = created_raw
            formatted_referrals.append({
                'telegram_id': r['telegram_id'],
                'username': r['username'],
                'created_msk': created_msk
            })
        
        formatted_accruals = []
        for a in (accruals or []):
            created_raw = a['created_at']
            try:
                dt = datetime.fromisoformat(created_raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=pytz.UTC)
                created_msk = dt.astimezone(msk).strftime('%d.%m.%Y %H:%M')
            except Exception:
                created_msk = created_raw
            formatted_accruals.append({
                'id': a['id'],
                'created_msk': created_msk,
                'payer_id': a['payer_id'],
                'amount': a['amount'],
                'currency': a['currency'],
                'percent': a['percent'],
                'bonus': a['bonus'],
                'payment_id': a['payment_id'],
                'comment': a.get('comment') if isinstance(a, dict) else (a['comment'] if 'comment' in a.keys() else None)
            })
        
        # Build partner link
        settings = await async_query_db("SELECT key, value FROM settings WHERE key IN ('bot_username', 'partner_percent_rub')")
        settings_dict = {r['key']: r['value'] for r in settings}
        bot_username = settings_dict.get('bot_username', '')
        partner_link = f"https://t.me/{bot_username}?start=par_{partner['partner_ref_code']}" if bot_username and partner['partner_ref_code'] else None
        dt = (time.perf_counter() - t0) * 1000
        current_app.logger.info(f"[PARTNERS] details done: partner_id={telegram_id} in {dt:.1f}ms")
        
        return await render_template('partner_details.html',
                             partner=partner,
                             partner_link=partner_link,
                             referrals=formatted_referrals,
                             referrals_page=referrals_page,
                             referrals_total_pages=referrals_total_pages,
                             referrals_total=referrals_total,
                             payments_count=payments_count,
                             accruals=formatted_accruals,
                             accruals_page=accruals_page,
                             accruals_total_pages=accruals_total_pages,
                             accruals_total=accruals_total)

