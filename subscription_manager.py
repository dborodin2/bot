import asyncio
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Callable, Tuple
import os

from loguru import logger

from app_config import app_conf
import db_helpers
from x_ui_manager import xui_manager_instance

# --- Менеджер нагрузки и параллельных задач ---

# Словарь для хранения предполагаемой нагрузки {server_id: client_count}
_server_load_counter: Dict[int, int] = {}
# Блокировка для атомарного обновления счетчика
_server_load_lock = asyncio.Lock()
# Флаг, показывающий, что начальная загрузка данных завершена
_initial_load_done = False

# Семафор для ограничения одновременных запросов к X-UI в multi-режиме
XUI_CONCURRENCY = int(os.getenv("XUI_TASK_CONCURRENCY", "4") or 4)
_multi_server_semaphore = asyncio.Semaphore(XUI_CONCURRENCY)

# --------------------------------------------------

async def _update_server_loads_from_api():
    """Принудительно обновляет счетчик нагрузки, опрашивая все серверы."""
    global _server_load_counter
    logger.info("[SERVER-LOAD] Обновление счетчика нагрузки с X-UI API...")
    xui_servers = app_conf.get('xui_servers', [])
    if not xui_servers: return

    async def get_count_with_timeout(server_settings, timeout=5.0):
        """Получает количество клиентов с таймаутом для одного сервера"""
        try:
            return await asyncio.wait_for(
                xui_manager_instance.get_active_clients_count_for_inbound(server_settings),
                timeout=timeout
            )
        except asyncio.TimeoutError:
            logger.warning(f"[SERVER-LOAD] Таймаут при получении данных для сервера {server_settings.get('id')} ({server_settings.get('name', 'N/A')})")
            return None
        except Exception as e:
            logger.warning(f"[SERVER-LOAD] Ошибка при получении данных для сервера {server_settings.get('id')} ({server_settings.get('name', 'N/A')}): {e}")
            return None

    async with _server_load_lock:
        _server_load_counter = {}
        tasks = [get_count_with_timeout(s) for s in xui_servers]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        
        for i, count in enumerate(results):
            server_id = xui_servers[i]['id']
            server_name = xui_servers[i].get('name', 'N/A')
            if isinstance(count, int):
                _server_load_counter[server_id] = count
                logger.info(f"[SERVER-LOAD] Сервер #{server_id} ({server_name}): {count} клиентов.")
            else:
                # Если не удалось получить данные, используем 0 вместо бесконечности, чтобы сервер не исключался из выбора
                _server_load_counter[server_id] = 0
                logger.warning(f"[SERVER-LOAD] Не удалось получить данные для сервера #{server_id} ({server_name}). Используем значение 0.")

async def _update_server_loads_periodically():
    """Фоновая задача для периодического обновления счетчика нагрузки."""
    global _initial_load_done
    
    # Если режим по умолчанию 'multi', не опрашиваем серверы
    default_mode = app_conf.get('default_subscription_mode', 'one')
    if default_mode == 'multi':
        logger.info("[SERVER-LOAD] Режим по умолчанию 'multi', обновление счетчика нагрузки отключено.")
        return
    
    await asyncio.sleep(15)
    while True:
        try:
            # Проверяем режим перед каждым обновлением (на случай изменения настроек)
            current_mode = app_conf.get('default_subscription_mode', 'one')
            if current_mode == 'multi':
                logger.info("[SERVER-LOAD] Режим изменен на 'multi', остановка обновления счетчика нагрузки.")
                break
            
            await _update_server_loads_from_api()
            if not _initial_load_done:
                _initial_load_done = True
                logger.success("[SERVER-LOAD] Начальная синхронизация счетчика нагрузки завершена.")
        except Exception as e:
            logger.error(f"[SERVER-LOAD] Ошибка в периодическом обновлении счетчика: {e}")
        await asyncio.sleep(300)

async def choose_best_server(filter_fn: Optional[Callable[[Dict], bool]] = None) -> Optional[Dict]:
    """Выбирает лучший сервер, используя быстрый внутренний счетчик нагрузки."""
    global _initial_load_done
    xui_servers = app_conf.get('xui_servers', [])
    if not xui_servers:
        logger.error("Список XUI_SERVERS пуст.")
        return None

    async with _server_load_lock:
        if not _initial_load_done:
            # В режиме multi не обновляем счетчик нагрузки, но нужно инициализировать его пустым
            default_mode = app_conf.get('default_subscription_mode', 'one')
            if default_mode != 'multi':
                logger.warning("[SERVER-LOAD] Первый запуск choose_best_server, принудительная синхронизация...")
                try:
                    # Добавляем общий таймаут для всей операции обновления (15 секунд)
                    await asyncio.wait_for(_update_server_loads_from_api(), timeout=15.0)
                    logger.success("[SERVER-LOAD] Синхронизация для первого запуска завершена.")
                except asyncio.TimeoutError:
                    logger.error("[SERVER-LOAD] Таймаут при синхронизации счетчика нагрузки. Продолжаем с текущими значениями.")
                except Exception as e:
                    logger.error(f"[SERVER-LOAD] Ошибка при синхронизации счетчика нагрузки: {e}")
                _initial_load_done = True
            else:
                # В режиме multi просто инициализируем счетчик пустым
                logger.info("[SERVER-LOAD] Режим multi, пропускаем синхронизацию счетчика нагрузки")
                _initial_load_done = True

        candidate_servers = []
        filtered_by_exclude = []
        filtered_by_fn = []
        filtered_by_max = []
        
        for s in xui_servers:
            if s.get('exclude_from_auto'):
                filtered_by_exclude.append(s.get('id'))
                continue
            if filter_fn and not filter_fn(s):
                filtered_by_fn.append(s.get('id'))
                continue
            
            max_clients = s.get('max_clients', 0)
            current_load = _server_load_counter.get(s['id'], 0)
            if max_clients > 0 and current_load >= max_clients:
                filtered_by_max.append((s.get('id'), current_load, max_clients))
                continue
            
            candidate_servers.append(s)
        
        if filtered_by_exclude or filtered_by_fn or filtered_by_max:
            logger.debug(f"[SERVER-LOAD] Фильтрация серверов: исключены из авто={filtered_by_exclude}, отфильтрованы функцией={filtered_by_fn}, превышен лимит={filtered_by_max}")
        
        if not candidate_servers:
            logger.error(f"[SERVER-LOAD] Нет доступных кандидатов для выбора сервера. Всего серверов: {len(xui_servers)}, исключены из авто: {len(filtered_by_exclude)}, отфильтрованы: {len(filtered_by_fn)}, превышен лимит: {len(filtered_by_max)}")
            return None

        candidate_servers.sort(key=lambda s: (s.get('priority', 0), _server_load_counter.get(s.get('id'), 0)))
        best_server_config = candidate_servers[0]
        best_server_id = best_server_config['id']
        _server_load_counter[best_server_id] = _server_load_counter.get(best_server_id, 0) + 1
        
        logger.success(
            f"[SERVER-LOAD] Выбран сервер #{best_server_id} ({best_server_config.get('name', 'N/A')}). "
            f"Счетчик инкрементирован до {_server_load_counter[best_server_id]}"
        )
        return best_server_config

async def _apply_user_update_to_server(
    server_settings: Dict, 
    user_data: Dict, 
    operation: str,
    days_to_add: int = 0,
    current_expiry_ms: Optional[int] = None
) -> Tuple[bool, str]:
    """
    Отказоустойчивый воркер для создания/обновления пользователя на одном сервере.
    Использует семафор для ограничения параллелизма и делает несколько попыток.
    """
    server_id = server_settings.get('id')
    server_name = server_settings.get('name', f"ID {server_id}")
    max_retries = 3
    
    for attempt in range(max_retries):
        try:
            async with _multi_server_semaphore:
                logger.info(f"[{operation.upper()}] Попытка {attempt + 1}/{max_retries} на сервере '{server_name}' для tg_id {user_data.get('telegram_id')}")
                
                if operation == 'create':
                    # Для создания используется recreate, так как он умеет обрабатывать дубликаты
                    success = await xui_manager_instance.recreate_xui_user(server_settings, user_data)
                elif operation == 'update':
                    # Создаем копию настроек сервера и добавляем telegram_id,
                    # так как он нужен для поиска клиента в update_xui_user_subscription.
                    settings_with_user_id = server_settings.copy()
                    settings_with_user_id['telegram_id'] = user_data.get('telegram_id')
                    
                    result = await xui_manager_instance.update_xui_user_subscription(
                        server_settings=settings_with_user_id, # <--- Передаем исправленные настройки
                        client_uuid=user_data['uuid'], 
                        new_days_valid=days_to_add,
                        current_expiry_ms=current_expiry_ms,
                        limit_ip=user_data.get('limit_ip', 0)
                    )
                    success = bool(result)
                else:
                    return False, "Неизвестная операция"

            if success:
                logger.success(f"[{operation.upper()}] Успех на сервере '{server_name}' для tg_id {user_data.get('telegram_id')}")
                return True, "Success"
            else:
                # Если recreate_xui_user вернул False без исключения
                raise Exception("Операция в X-UI менеджере вернула False")

        except Exception as e:
            logger.warning(
                f"[{operation.upper()}] Ошибка на сервере '{server_name}' (попытка {attempt + 1}/{max_retries}): {e}"
            )
            if attempt < max_retries - 1:
                await asyncio.sleep(1.5 ** attempt)  # Экспоненциальная задержка: 1, 1.5, 2.25 сек
            else:
                logger.error(f"[{operation.upper()}] Все {max_retries} попытки для сервера '{server_name}' не удались.")
                # Логируем ошибку в БД для отчета с информацией о попытках
                try:
                    await db_helpers.log_client_recreation_error(
                        telegram_id=user_data.get('telegram_id', 0),
                        client_uuid=user_data.get('uuid', ''),
                        server_id=server_id,
                        server_name=server_name,
                        error_type=f'{operation}_failed_all_attempts',
                        error_message=f"Все {max_retries} попытки не удались. Последняя ошибка: {str(e)[:400]}"
                    )
                except Exception as log_err:
                    logger.warning(f"Не удалось залогировать ошибку в БД: {log_err}")
                return False, str(e)
    return False, "Достигнут лимит попыток"


def get_subscription_link(server_config: dict, client_uuid: str) -> str:
    protocol = server_config.get('public_protocol', "https")
    public_port = server_config.get('public_port')
    port_str = ""
    if public_port and str(public_port) not in ["80", "443", ""]:
        port_str = f":{public_port}"
    return f"{protocol}://{server_config['public_host']}{port_str}/{server_config['sub_path_prefix'].strip('/')}/{client_uuid}"

async def get_server_config(server_id: int) -> Optional[dict]:
    xui_servers = app_conf.get('xui_servers', [])
    return next((s for s in xui_servers if s.get('id') == server_id), None)

async def grant_subscription(user_id: int, days_to_add: int, is_trial: bool = False, limit_ip: int = 0) -> Optional[Dict]:
    user_db_data = await db_helpers.get_user(user_id)
    # ИСПРАВЛЕНО: Обращение к 'is_blocked' как к элементу словаря
    if user_db_data and user_db_data['is_blocked']:
        logger.warning(f"Попытка выдать подписку заблокированному пользователю {user_id}")
        return None
    
    user_data = await db_helpers.get_last_subscription(user_id)

    # --- Продление существующей подписки ---
    if user_data and user_data.get('xui_client_uuid'):
        logger.info(f"Продление подписки для {user_id} на {days_to_add} дней.")
        subscription_mode = user_data.get('subscription_mode', 'one')
        client_uuid = user_data['xui_client_uuid']
        current_server_id = user_data['current_server_id']
        
        current_expiry = user_data.get('subscription_end_date')
        if current_expiry and current_expiry.tzinfo is None:
            current_expiry = current_expiry.astimezone()
        current_expiry_ms = int(current_expiry.timestamp() * 1000) if current_expiry else None

        servers_to_update_configs = []
        main_server_config = await get_server_config(current_server_id)
        if not main_server_config:
            logger.error(f"Не найдена конфигурация основного сервера {current_server_id} для продления подписки {user_id}.")
            return None
        servers_to_update_configs.append(main_server_config)

        if subscription_mode == 'multi':
            all_servers = app_conf.get('xui_servers', [])
            location_servers = [s for s in all_servers if s.get('is_location')]
            for s_conf in location_servers:
                if s_conf['id'] != current_server_id:
                    servers_to_update_configs.append(s_conf)

        logger.info(f"Будет обновлено {len(servers_to_update_configs)} серверов для пользователя {user_id}.")

        update_payload = {
            'uuid': client_uuid,
            'limit_ip': limit_ip,
            'telegram_id': user_id
        }

        tasks = [
            _apply_user_update_to_server(
                s, update_payload, 'update', days_to_add, current_expiry_ms
            ) for s in servers_to_update_configs
        ]
        results = await asyncio.gather(*tasks)

        main_server_result = results[0] # Результат для основного сервера всегда первый
        if not main_server_result[0]:
            logger.error(f"Критическая ошибка: не удалось продлить подписку на основном сервере '{main_server_config.get('name')}' для {user_id}. Причина: {main_server_result[1]}")
            return None

        # Обновление в БД происходит даже если локации не обновились
        base_time = datetime.fromtimestamp(current_expiry_ms / 1000) if current_expiry_ms and current_expiry_ms > datetime.now().timestamp() * 1000 else datetime.now()
        new_expiry_date = base_time + timedelta(days=days_to_add)
        if new_expiry_date.tzinfo is None: new_expiry_date = new_expiry_date.replace(tzinfo=timezone.utc)

        await db_helpers.update_user_subscription(
            telegram_id=user_id, xui_client_uuid=client_uuid, xui_client_email=user_data["xui_client_email"],
            subscription_end_date=new_expiry_date, server_id=current_server_id, is_trial=is_trial, limit_ip=limit_ip
        )
        sub_link = get_subscription_link(main_server_config, client_uuid)
        return {"expiry_date": new_expiry_date, "sub_link": sub_link, "xui_client_uuid": client_uuid}

    # --- Создание НОВОЙ подписки ---
    else:
        logger.info(f"Создание новой подписки для {user_id} на {days_to_add} дней.")

        # В режиме multi выбираем первый подходящий основной сервер (без балансировки)
        default_mode = app_conf.get('default_subscription_mode', 'one')
        if default_mode == 'multi':
            # Просто выбираем первый сервер с критериями: Авто: ✅, Локация: ❌, Смена: ✅
            all_servers = app_conf.get('xui_servers', [])
            main_server = None
            
            for s in all_servers:
                if (not s.get('is_location', False) and 
                    not s.get('exclude_from_auto', False) and
                    s.get('available_for_change', True)):
                    main_server = s
                    logger.info(f"[GRANT] Выбран основной сервер для multi режима: {s.get('id')} ({s.get('name', 'N/A')})")
                    break
            
            # Если не нашли с полными критериями, пробуем без available_for_change
            if not main_server:
                logger.warning(f"[GRANT] Не найден сервер с полными критериями для multi режима, пробуем без available_for_change")
                for s in all_servers:
                    if (not s.get('is_location', False) and 
                        not s.get('exclude_from_auto', False)):
                        main_server = s
                        logger.info(f"[GRANT] Выбран основной сервер без available_for_change: {s.get('id')} ({s.get('name', 'N/A')})")
                        break
            
            # Если все еще не нашли, пробуем любой не-локацию
            if not main_server:
                logger.warning(f"[GRANT] Не найден сервер без локации, пробуем любой не-локацию")
                for s in all_servers:
                    if not s.get('is_location', False):
                        main_server = s
                        logger.info(f"[GRANT] Выбран любой не-локация сервер: {s.get('id')} ({s.get('name', 'N/A')})")
                        break
        else:
            main_server = await choose_best_server()
        
        if not main_server:
            logger.error(f"Не удалось выбрать сервер для новой подписки {user_id}. Режим: {default_mode}")
            return None

        # Создаем пользователя на основном сервере
        logger.info(f"[GRANT] Создаем пользователя на сервере {main_server.get('id')} ({main_server.get('name', 'N/A')}) для {user_id}")
        xui_user_data = await xui_manager_instance.create_xui_user(
            server_settings=main_server, telegram_id=user_id, days_valid=days_to_add, limit_ip=limit_ip
        )
        if not xui_user_data or not xui_user_data.get("uuid"):
            logger.error(f"[GRANT] Ошибка создания новой подписки в X-UI для {user_id}. Сервер: {main_server.get('id')}, Результат: {xui_user_data}")
            return None
        logger.info(f"[GRANT] Пользователь успешно создан на сервере {main_server.get('id')} для {user_id}, UUID: {xui_user_data.get('uuid')}")

        # Сохраняем в БД
        expiry_date_dt = datetime.fromtimestamp(xui_user_data["expiry_timestamp_ms"] / 1000, tz=timezone.utc)
        await db_helpers.update_user_subscription(
            telegram_id=user_id, xui_client_uuid=xui_user_data["uuid"], xui_client_email=xui_user_data["email"],
            subscription_end_date=expiry_date_dt, server_id=main_server['id'], is_trial=is_trial, limit_ip=limit_ip
        )
        
        # Если режим по умолчанию 'multi', создаем копии на локациях
        if app_conf.get('default_subscription_mode', 'one') == 'multi':
            await db_helpers.update_user_subscription_mode(user_id, 'multi')
            all_servers = app_conf.get('xui_servers', [])
            location_servers = [s for s in all_servers if s.get('is_location') and s['id'] != main_server['id']]
            
            if location_servers:
                recreate_payload = {
                    'uuid': xui_user_data['uuid'],
                    'email': xui_user_data['email'],
                    'expiry_timestamp_ms': xui_user_data['expiry_timestamp_ms'],
                    'telegram_id': user_id,
                    'limit_ip': limit_ip
                }
                tasks = [_apply_user_update_to_server(s, recreate_payload, 'create') for s in location_servers]
                await asyncio.gather(*tasks) # Ошибки здесь просто логируются внутри воркера

            sub_link = get_subscription_link(main_server, xui_user_data["uuid"])
            return {"expiry_date": expiry_date_dt, "sub_link": sub_link, "xui_client_uuid": xui_user_data["uuid"]}
        else:
            # Режим 'one' - возвращаем результат сразу после сохранения в БД
            sub_link = get_subscription_link(main_server, xui_user_data["uuid"])
            return {"expiry_date": expiry_date_dt, "sub_link": sub_link, "xui_client_uuid": xui_user_data["uuid"]}
        
async def activate_multi_server_mode(user_id: int) -> bool:
    logger.info(f"Активация режима Multi-Server для пользователя {user_id}.")
    sub = await db_helpers.get_active_subscription(user_id)
    if not sub or not all(k in sub for k in ['xui_client_uuid', 'xui_client_email', 'subscription_end_date', 'current_server_id']):
        logger.error(f"Недостаточно данных для активации Multi-Server для {user_id}.")
        return False

    current_server_id = sub['current_server_id']
    all_servers = app_conf.get('xui_servers', [])
    location_servers = [s for s in all_servers if s.get('is_location') and s.get('id') != current_server_id]
    
    if not location_servers:
        logger.error("Нет доступных серверов-локаций для активации режима.")
        return False
        
    user_data_to_recreate = {
        'uuid': sub['xui_client_uuid'],
        'email': sub['xui_client_email'],
        'expiry_timestamp_ms': int(sub['subscription_end_date'].timestamp() * 1000),
        'telegram_id': user_id,
        'limit_ip': sub.get('limit_ip', 0)
    }

    tasks = [_apply_user_update_to_server(s_conf, user_data_to_recreate, 'create') for s_conf in location_servers]
    results = await asyncio.gather(*tasks)
    
    success_count = sum(1 for r in results if r[0])
    logger.info(f"Создано {success_count}/{len(location_servers)} копий на серверах-локациях для {user_id}.")
    
    # Режим включается, даже если не все серверы были доступны
    await db_helpers.update_user_subscription_mode(user_id, 'multi')
    logger.success(f"Режим Multi-Server активирован для пользователя {user_id}.")
    return True

async def diagnose_server_distribution() -> Dict:
    # ... (эта функция остается без изменений) ...
    xui_servers = app_conf.get('xui_servers', [])
    if not xui_servers:
        return {"error": "Список серверов пуст"}
    
    diagnosis = {
        "total_servers": len(xui_servers),
        "available_servers": 0,
        "excluded_servers": 0,
        "unreachable_servers": 0,
        "full_servers": 0,
        "server_details": []
    }
    
    concurrency = int(os.getenv("XUI_TASK_CONCURRENCY", "4") or 4)
    semaphore = asyncio.Semaphore(max(1, concurrency))

    async def _inspect(server_conf: Dict):
        server_info = {
            "id": server_conf['id'],
            "name": server_conf.get('name', f'Сервер {server_conf["id"]}'),
            "exclude_from_auto": server_conf.get('exclude_from_auto', False),
            "max_clients": server_conf.get('max_clients', 0),
            "priority": server_conf.get('priority', 0),
            "status": "unknown",
            "active_clients": None,
            "issues": []
        }
        if server_info["exclude_from_auto"]:
            server_info["status"] = "excluded"
            server_info["issues"].append("Исключен из автораспределения")
            return ("excluded", server_info)
        async with semaphore:
            try:
                api_client = await xui_manager_instance.get_client(server_conf)
                if not api_client:
                    server_info["status"] = "unreachable"
                    server_info["issues"].append("Сервер недоступен")
                    return ("unreachable", server_info)
            except Exception as e:
                server_info["status"] = "unreachable"
                server_info["issues"].append(f"Ошибка подключения: {str(e)}")
                return ("unreachable", server_info)
            try:
                active_clients_count = await xui_manager_instance.get_active_clients_count_for_inbound(server_conf)
                server_info["active_clients"] = active_clients_count
                if server_info["max_clients"] and active_clients_count is not None and active_clients_count >= server_info["max_clients"]:
                    server_info["status"] = "full"
                    server_info["issues"].append(f"Достигнут лимит клиентов ({active_clients_count}/{server_info['max_clients']})")
                    return ("full", server_info)
                else:
                    server_info["status"] = "available"
                    return ("available", server_info)
            except Exception as e:
                server_info["status"] = "error"
                server_info["issues"].append(f"Ошибка получения статистики: {str(e)}")
                return ("unreachable", server_info)

    results = await asyncio.gather(*(_inspect(conf) for conf in xui_servers), return_exceptions=True)
    for r in results:
        if isinstance(r, tuple) and len(r) == 2:
            status, info = r
            if status == "available":
                diagnosis["available_servers"] += 1
            elif status == "excluded":
                diagnosis["excluded_servers"] += 1
            elif status in ("unreachable", "error"):
                diagnosis["unreachable_servers"] += 1
            elif status == "full":
                diagnosis["full_servers"] += 1
            diagnosis["server_details"].append(info)
    
    return diagnosis