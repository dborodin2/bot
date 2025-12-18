from quart import Blueprint, render_template, request, redirect, url_for, flash


def attach_tariff_routes(admin_bp_instance, query_db_func, execute_db_func):
    @admin_bp_instance.route('/tariffs')
    async def tariffs_list():
        method = (request.args.get('method') or '').strip()
        if not method:
            # Стартовая страница выбора платёжного метода
            # Соберём краткую статистику по методам (необязательно)
            rows = await query_db_func("SELECT payment_method, COUNT(*) AS cnt FROM tariffs GROUP BY payment_method") or []
            counts = { (r['payment_method'] or 'yookassa'): (r['cnt'] if 'cnt' in r.keys() else r[1]) for r in rows }
            return await render_template('tariffs_methods.html', counts=counts)
        tariffs = await query_db_func("SELECT * FROM tariffs WHERE payment_method = ? ORDER BY sort_order, id", (method,))
        return await render_template('tariffs_list.html', tariffs=tariffs, current_method=method)

    @admin_bp_instance.route('/tariffs/add', methods=['GET', 'POST'])
    async def tariff_add():
        default_method = (request.args.get('payment_method') or '').strip()
        if request.method == 'POST':
            form = await request.form
            name = (form.get('name') or '').strip()
            days = int(form.get('days') or 0)
            price = float(form.get('price') or 0)
            currency = (form.get('currency') or 'RUB').strip()
            description = (form.get('description') or '').strip()
            sort_order = int(form.get('sort_order') or 0)
            limit_ip = int(form.get('limit_ip') or 0)
            payment_method = form.get('payment_method') or (default_method or 'yookassa')

            if not name or days <= 0 or price <= 0:
                await flash('Пожалуйста, заполните все обязательные поля корректно.', 'danger')
                return await render_template('tariff_form.html', tariff={}, title="Добавить тариф")

            await execute_db_func('''
                INSERT INTO tariffs (name, days, price, currency, description, sort_order, is_active, limit_ip, payment_method)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
            ''', (name, days, price, currency, description, sort_order, limit_ip, payment_method))

            await flash(f'Тариф "{name}" успешно добавлен!', 'success')
            # Возвращаемся на список текущего метода, если он выбран
            if payment_method:
                return redirect(url_for('admin.tariffs_list', method=payment_method))
            return redirect(url_for('admin.tariffs_list'))
        # Передаём дефолтный метод в форму (для предзаполнения селекта/поля)
        return await render_template('tariff_form.html', tariff={'payment_method': default_method} if default_method else {}, title="Добавить тариф")

    @admin_bp_instance.route('/tariffs/edit/<int:tariff_id>', methods=['GET', 'POST'])
    async def tariff_edit(tariff_id):
        tariff = await query_db_func("SELECT * FROM tariffs WHERE id = ?", (tariff_id,), one=True)
        if not tariff:
            await flash('Тариф не найден.', 'danger')
            return redirect(url_for('admin.tariffs_list'))

        if request.method == 'POST':
            form = await request.form
            name = (form.get('name') or '').strip()
            days = int(form.get('days') or 0)
            price = float(form.get('price') or 0)
            currency = (form.get('currency') or 'RUB').strip()
            description = (form.get('description') or '').strip()
            sort_order = int(form.get('sort_order') or 0)
            is_active = bool(form.get('is_active'))
            limit_ip = int(form.get('limit_ip') or 0)
            payment_method = form.get('payment_method') or 'yookassa'

            if not name or days <= 0 or price <= 0:
                await flash('Пожалуйста, заполните все обязательные поля корректно.', 'danger')
                tariff = dict(tariff)
                return await render_template('tariff_form.html', tariff=tariff, title="Редактировать тариф")

            await execute_db_func('''
                UPDATE tariffs 
                SET name = ?, days = ?, price = ?, currency = ?, description = ?, 
                    sort_order = ?, is_active = ?, limit_ip = ?, payment_method = ?
                WHERE id = ?
            ''', (name, days, price, currency, description, sort_order, int(is_active), limit_ip, payment_method, tariff_id))

            await flash(f'Тариф "{name}" успешно обновлен!', 'success')
            # Если редактировали в контексте метода — вернёмся туда
            return redirect(url_for('admin.tariffs_list', method=payment_method))

        tariff = dict(tariff)
        return await render_template('tariff_form.html', tariff=tariff, title="Редактировать тариф")

    @admin_bp_instance.route('/tariffs/delete/<int:tariff_id>', methods=['POST'])
    async def tariff_delete(tariff_id):
        tariff = await query_db_func("SELECT * FROM tariffs WHERE id = ?", (tariff_id,), one=True)
        if not tariff:
            await flash('Тариф не найден.', 'danger')
            return redirect(url_for('admin.tariffs_list'))

        await execute_db_func("DELETE FROM tariffs WHERE id = ?", (tariff_id,))
        tariff = dict(tariff)
        await flash(f'Тариф "{tariff["name"]}" успешно удален!', 'success')
        return redirect(url_for('admin.tariffs_list', method=tariff.get('payment_method', '')))

    @admin_bp_instance.route('/tariffs/toggle/<int:tariff_id>', methods=['POST'])
    async def tariff_toggle(tariff_id):
        tariff = await query_db_func("SELECT * FROM tariffs WHERE id = ?", (tariff_id,), one=True)
        if not tariff:
            await flash('Тариф не найден.', 'danger')
            return redirect(url_for('admin.tariffs_list'))

        tariff = dict(tariff)
        new_status = not tariff['is_active']
        await execute_db_func("UPDATE tariffs SET is_active = ? WHERE id = ?", (int(new_status), tariff_id))

        status_text = "активирован" if new_status else "деактивирован"
        await flash(f'Тариф "{tariff["name"]}" {status_text}!', 'success')
        return redirect(url_for('admin.tariffs_list', method=tariff.get('payment_method', '')))


