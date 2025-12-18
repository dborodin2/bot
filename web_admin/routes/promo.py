from quart import render_template, request, redirect, url_for, flash
import random
import string


def attach_promo_routes(admin_bp_instance, query_db_func, execute_db_func):
    @admin_bp_instance.route('/promo')
    async def promo_list():
        from web_admin.async_db import async_query_db
        
        page = request.args.get('page', 1, type=int)
        per_page = 20
        offset = (page - 1) * per_page
        promo_codes = await async_query_db(
            "SELECT code, is_active, activated_by_telegram_id, activated_at, days, max_uses, used_count FROM promo_codes ORDER BY is_active DESC, code ASC LIMIT ? OFFSET ?",
            (per_page, offset)
        )
        # Вытащим список кодов на странице и подгрузим их использования
        codes_on_page = [row['code'] for row in promo_codes] if promo_codes else []
        redemptions_by_code = {}
        if codes_on_page:
            placeholders = ",".join(["?"] * len(codes_on_page))
            rows = await async_query_db(
                f"""
                SELECT r.code, r.telegram_id, r.used_at, u.username
                FROM promo_redemptions r
                LEFT JOIN users u ON u.telegram_id = r.telegram_id
                WHERE r.code IN ({placeholders})
                ORDER BY r.used_at DESC
                """,
                tuple(codes_on_page)
            )
            for r in rows:
                code = r['code']
                redemptions_by_code.setdefault(code, []).append({
                    'telegram_id': r['telegram_id'],
                    'username': r['username'],
                    'used_at': r['used_at']
                })
        total_codes_row = await async_query_db("SELECT COUNT(*) FROM promo_codes", (), one=True)
        total_codes = total_codes_row['COUNT(*)'] if total_codes_row else 0
        total_pages = (total_codes + per_page - 1) // per_page
        return await render_template('promo_list.html', promo_codes=promo_codes, page=page, total_pages=total_pages, redemptions_by_code=redemptions_by_code)

    @admin_bp_instance.route('/promo/create', methods=['POST'])
    async def promo_create():
        from web_admin.async_db import async_execute_db
        
        form = await request.form
        manual_code = ((form.get('manual_code') or '')).strip().upper()
        # Безопасный парсинг числовых полей
        try:
            days = int(form.get('days') or 30)
        except Exception:
            days = 30
        try:
            max_uses = int(form.get('max_uses') or 1)
            if max_uses < 0:
                max_uses = 0
        except Exception:
            max_uses = 1
        # Режим только ручного создания промокодов
        if manual_code:
            import re
            if not re.fullmatch(r'[A-Z0-9_-]{3,64}', manual_code):
                await flash('Неверный формат кода. Разрешены A-Z, 0-9, "-", "_" (3-64 символа).', 'danger')
                return redirect(url_for('admin.promo_list'))
            try:
                await async_execute_db("INSERT INTO promo_codes (code, is_active, days, max_uses, used_count) VALUES (?, 1, ?, ?, 0)", (manual_code, days, max_uses))
                await flash(f'Промокод {manual_code} создан на {days} дней (лимит {"∞" if max_uses == 0 else max_uses}).', 'success')
            except Exception as e:
                await flash(f'Не удалось создать промокод {manual_code}: возможно, такой код уже существует.', 'danger')
            return redirect(url_for('admin.promo_list'))
        # Если ручной код не указан — запрещаем массовую генерацию
        await flash('Укажите ручной код. Массовая генерация отключена.', 'warning')
        return redirect(url_for('admin.promo_list'))

    @admin_bp_instance.route('/promo/export')
    async def promo_export():
        from web_admin.async_db import async_query_db
        promo_codes = await async_query_db("SELECT code, is_active, days FROM promo_codes")
        lines = []
        for row in promo_codes:
            status = 'Активен' if row['is_active'] else 'Использован'
            days = row['days'] if 'days' in row.keys() else 30
            lines.append(f"{row['code']}\t{status}\t{days} дней")
        codes = '\n'.join(lines)
        return codes, 200, {'Content-Type': 'text/plain; charset=utf-8', 'Content-Disposition': 'attachment; filename=promo_codes.txt'}

    @admin_bp_instance.route('/promo/delete_all', methods=['POST'])
    async def promo_delete_all():
        from web_admin.async_db import async_execute_db
        try:
            await async_execute_db("DELETE FROM promo_codes")
            await flash('Все промокоды удалены.', 'success')
        except Exception as e:
            await flash(f'Ошибка удаления промокодов: {e}', 'danger')
        return redirect(url_for('admin.promo_list'))

    @admin_bp_instance.route('/promo/delete/<code>', methods=['POST'])
    async def promo_delete_code(code):
        from web_admin.async_db import async_execute_db
        try:
            # Сначала удаляем использования (если есть), затем сам промокод
            await async_execute_db("DELETE FROM promo_redemptions WHERE code = ?", (code,))
            await async_execute_db("DELETE FROM promo_codes WHERE code = ?", (code,))
            await flash(f'Промокод {code} удалён.', 'success')
        except Exception as e:
            await flash(f'Не удалось удалить промокод {code}: {e}', 'danger')
        return redirect(url_for('admin.promo_list'))


