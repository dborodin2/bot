import asyncio
import json
import math
import os
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional, Any, Tuple, NamedTuple

# Отключаем SSL-предупреждения
import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Импортируем асинхронный API
from py3xui.async_api.async_api import AsyncApi
from py3xui.client import Client as XUIClientObj, Client
from py3xui.inbound import Inbound
from loguru import logger
import uuid
import random
import asyncio
import db_helpers
from app_config import app_conf
import time

class ClientSearchResult(NamedTuple):
    """Результат поиска клиента"""
    client: Optional[XUIClientObj]
    is_api_error: bool  # True если была ошибка API (не "not found"), False если "not found" или найден

class XUIManager:
    def __init__(self):
        self.clients: Dict[int, AsyncApi] = {}  # Изменено на AsyncApi
        self.traffic_cache: Dict[str, Dict[str, Any]] = {}
        self.cache_timeout = 360  # секунды
        # (reverted) убраны локи и TTL статуса

    async def get_client(self, server_settings: Dict) -> Optional[AsyncApi]:  # Изменено на AsyncApi
        server_id = server_settings['id']
        # Используем уже созданный клиент без лишних проверок статуса.
        # При ошибке авторизации операции выполнит relogin и повтор.
        if server_id in self.clients:
            logger.debug(f"Использование существующего клиента для сервера {server_id}")
            return self.clients[server_id]

        try:
            logger.info(f"Создание X-UI клиента для сервера {server_id} ({server_settings['name']})")

            url = server_settings['url']
            if not url.startswith('http'):
                url = f"https://{url}"

            api_url = f"{url}:{server_settings['port']}"
            if server_settings.get('secret_path'):
                 api_url += f"/{server_settings['secret_path'].strip('/')}"

            logger.debug(f"API URL для {server_settings['name']}: {api_url}")

            # Используем асинхронный API
            client = AsyncApi(
                api_url, 
                server_settings['username'], 
                server_settings['password'], 
                use_tls_verify=False
            )
            
            logger.debug(f"AsyncApi клиент создан для {server_settings['name']}")
            logger.debug(f"URL: {api_url}")
            logger.debug(f"Username: {server_settings['username']}")
            logger.debug(f"Use TLS verify: {False}")

            # Нативные асинхронные вызовы с дополнительным таймаутом
            try:
                start_time = time.time()
                logger.debug(f"Начинаем логин для {server_settings['name']}")
                
                await asyncio.wait_for(client.login(), timeout=3.0) 
                login_time = time.time() - start_time
                logger.debug(f"Логин для {server_settings['name']} завершен за {login_time:.2f} сек")
                
                start_time = time.time()
                logger.debug(f"Получаем список inbounds для {server_settings['name']}")
                
                inbounds = await asyncio.wait_for(client.inbound.get_list(), timeout=3.0) 
                inbound_time = time.time() - start_time
                logger.debug(f"Список inbounds для {server_settings['name']} получен за {inbound_time:.2f} сек")
                
            except asyncio.TimeoutError:
                logger.error(f"Таймаут при подключении к {server_settings['name']} (логин: 3с, inbounds: 3с)")
                return None
            except Exception as e:
                logger.error(f"Ошибка при подключении к {server_settings['name']}: {e}")
                return None

            logger.info(f"Подключение к {server_settings['name']} успешно. Найдено {len(inbounds) if inbounds else 0} inbounds.")

            self.clients[server_id] = client
            return client

        except Exception as e:
            logger.error(f"Ошибка при создании X-UI клиента для сервера {server_id} ({server_settings['name']}): {e}")
            return None

    async def _find_inbound_by_id(self, client_api: AsyncApi, inbound_id: int, caller_info: str = None) -> Optional[Inbound]:
        try:
            import traceback
            # Получаем информацию о вызывающей функции для отладки
            if caller_info is None:
                stack = traceback.extract_stack()
                if len(stack) >= 2:
                    caller_info = f"{stack[-2].name}:{stack[-2].lineno}"
                else:
                    caller_info = "unknown"
            
            logger.debug(f"[FIND_INBOUND] Запрос inbound ID={inbound_id} из {caller_info}")
            # <<< ИЗМЕНЕНИЕ: Оборачиваем блокирующий вызов
            inbound = await client_api.inbound.get_by_id(inbound_id)
            if inbound:
                logger.debug(f"[FIND_INBOUND] ✅ Inbound {inbound_id} найден, тип: {type(inbound)}, вызвано из {caller_info}")
                if not hasattr(inbound, 'settings') or not inbound.settings:
                    logger.warning(f"[FIND_INBOUND] Inbound {inbound_id} получен, но не содержит 'settings'.")
                elif not hasattr(inbound.settings, 'clients'):
                    logger.warning(f"[FIND_INBOUND] Inbound {inbound_id} получен, settings есть, но нет 'clients'.")
                else:
                    clients_count = len(inbound.settings.clients) if inbound.settings.clients else 0
                    logger.debug(f"[FIND_INBOUND] Inbound {inbound_id} валиден, содержит settings и {clients_count} клиентов, вызвано из {caller_info}")
            else:
                logger.warning(f"[FIND_INBOUND] ❌ Inbound {inbound_id} не найден (вернул None), вызвано из {caller_info}")
            return inbound
        except Exception as e:
            error_msg = str(e)
            error_type = type(e).__name__
            logger.error(f"[FIND_INBOUND] ❌ Исключение при получении inbound {inbound_id}: {error_type}: {error_msg}")
            logger.error(f"[FIND_INBOUND] Полный traceback:", exc_info=True)
            # Пытаемся один раз перелогиниться при проблемах авторизации
            msg = error_msg.lower()
            if '401' in msg or 'unauth' in msg or 'not found' in msg or '404' in msg:
                if 'not found' in msg or '404' in msg:
                    logger.error(f"[FIND_INBOUND] Inbound {inbound_id} не существует на сервере!")
                    return None
                try:
                    logger.warning(f"[FIND_INBOUND] Ошибка авторизации при получении inbound {inbound_id}. Перелогин и повтор")
                    await client_api.login()
                    inbound = await client_api.inbound.get_by_id(inbound_id)
                    if inbound:
                        logger.info(f"[FIND_INBOUND] ✅ Inbound {inbound_id} найден после relogin")
                    else:
                        logger.warning(f"[FIND_INBOUND] ❌ Inbound {inbound_id} не найден после relogin (вернул None)")
                    return inbound
                except Exception as e2:
                    logger.error(f"[FIND_INBOUND] Ошибка при повторном получении inbound {inbound_id} после логина: {e2}")
                    return None
            return None

    def _get_flow_for_inbound(self, inbound: Inbound) -> str:
        """
        Определяет значение 'flow' для клиента на основе настроек inbound.
        Возвращает пустую строку, если flow не требуется.
        """
        try:
            # Проверяем, что stream_settings вообще существуют
            if not hasattr(inbound, 'stream_settings') or not inbound.stream_settings:
                return ""

            stream_settings = inbound.stream_settings
            security_type = getattr(stream_settings, 'security', None)
            network = getattr(stream_settings, 'network', None)

            # Явная проверка для XTLS
            if security_type == 'xtls' and hasattr(stream_settings, 'xtls_settings'):
                xtls_settings = getattr(stream_settings, 'xtls_settings', None)
                if xtls_settings and hasattr(xtls_settings, 'flow'):
                    if (network or '').lower() == 'tcp':
                        flow_value = xtls_settings.flow
                        logger.debug(f"Inbound ID {inbound.id} XTLS/TCP. flow='{flow_value}'")
                        return flow_value
                    else:
                        logger.debug(f"Inbound ID {inbound.id} XTLS но network='{network}'. flow не задаем.")

            # Явная проверка для Reality
            if security_type == 'reality' and hasattr(stream_settings, 'reality_settings'):
                # Для Reality flow 'xtls-rprx-vision' ТОЛЬКО при TCP
                if (network or '').lower() == 'tcp':
                    flow_value = "xtls-rprx-vision"
                    logger.debug(f"Inbound ID {inbound.id} Reality/TCP. flow='{flow_value}'")
                    return flow_value
                else:
                    logger.debug(f"Inbound ID {inbound.id} Reality но network='{network}'. flow не задаем.")

            # Для всех остальных случаев (ws, tcp без xtls/reality, etc.) flow не нужен
            logger.debug(f"Inbound ID {inbound.id} с security='{security_type}' не требует flow. Устанавливаем пустую строку.")
            return ""

        except Exception as e:
            logger.warning(f"Ошибка при определении flow для inbound ID {getattr(inbound, 'id', 'N/A')}: {e}. Возвращаем пустую строку.")
            return ""


    async def _find_client_by_email_or_uuid(self, xui_api_client: AsyncApi, inbound_id: int, identifier: str, telegram_id: Optional[int] = None) -> ClientSearchResult:
        """
        Поиск клиента по email или UUID.
        
        Оптимизация:
        1. Если identifier содержит '@' (email) - используем быстрый API метод get_by_email
        2. Если identifier это UUID - сначала пытаемся найти через email из БД (если telegram_id передан)
        3. Если не нашли через API - загружаем весь inbound и ищем в нем (fallback)
        
        Args:
            xui_api_client: API клиент X-UI
            inbound_id: ID inbound
            identifier: Email или UUID клиента
            telegram_id: Опционально - telegram_id для поиска email в БД (оптимизация для UUID)
        """
        try:
            api_error_occurred = False
            api_error_message = None
            
            # Случай 1: identifier это email (содержит '@')
            if '@' in identifier:
                try:
                    client_obj = await xui_api_client.client.get_by_email(identifier)
                    if client_obj:
                        if client_obj.inbound_id == inbound_id:
                            logger.debug(f"[FIND_CLIENT] Клиент найден через API по email: {identifier}")
                            return ClientSearchResult(client_obj, False)
                        else:
                            logger.debug(f"[FIND_CLIENT] Клиент найден, но на другом inbound: {client_obj.inbound_id} != {inbound_id}")
                    else:
                        # Клиент не найден через API - не загружаем весь inbound
                        logger.debug(f"[FIND_CLIENT] Клиент не найден через API по email: {identifier}")
                        return ClientSearchResult(None, False)  # not found, не ошибка API
                except Exception as e:
                    error_str = str(e).lower()
                    # Если это явная ошибка "not found" - не загружаем inbound
                    if 'not found' in error_str or '404' in error_str or 'does not exist' in error_str:
                        logger.debug(f"[FIND_CLIENT] Клиент не найден (not found) через API: {identifier}")
                        return ClientSearchResult(None, False)  # not found, не ошибка API
                    # Другие ошибки (например, проблемы с API) - используем fallback
                    logger.debug(f"[FIND_CLIENT] Ошибка API при поиске {identifier}: {e}, используем fallback")
                    api_error_occurred = True
                    api_error_message = str(e)
            
            # Случай 2: identifier это UUID, но у нас есть telegram_id - пытаемся найти email в БД
            if telegram_id and '@' not in identifier:
                try:
                    user_data = await db_helpers.get_user(telegram_id)
                    if user_data and user_data.get('xui_client_email'):
                        email_from_db = user_data['xui_client_email']
                        logger.debug(f"[FIND_CLIENT] Попытка поиска по email из БД: {email_from_db} (UUID: {identifier})")
                        try:
                            client_obj = await xui_api_client.client.get_by_email(email_from_db)
                            if client_obj:
                                if client_obj.inbound_id == inbound_id and (client_obj.id == identifier or client_obj.email == email_from_db):
                                    logger.debug(f"[FIND_CLIENT] Клиент найден через API по email из БД: {email_from_db}")
                                    return ClientSearchResult(client_obj, False)
                                else:
                                    logger.debug(f"[FIND_CLIENT] Клиент найден, но не совпадает UUID или inbound_id")
                            else:
                                # Клиент не найден через API - не загружаем весь inbound
                                logger.debug(f"[FIND_CLIENT] Клиент не найден через API по email из БД: {email_from_db}")
                                return ClientSearchResult(None, False)  # not found, не ошибка API
                        except Exception as e:
                            error_str = str(e).lower()
                            # Если это явная ошибка "not found" - не загружаем inbound
                            if 'not found' in error_str or '404' in error_str or 'does not exist' in error_str:
                                logger.debug(f"[FIND_CLIENT] Клиент не найден (not found) через API: {email_from_db}")
                                return ClientSearchResult(None, False)  # not found, не ошибка API
                            # Другие ошибки - используем fallback
                            logger.debug(f"[FIND_CLIENT] Ошибка API при поиске {email_from_db}: {e}, используем fallback")
                            api_error_occurred = True
                            api_error_message = str(e)
                    else:
                        # Нет email в БД - переходим к fallback
                        logger.debug(f"[FIND_CLIENT] Нет email в БД для telegram_id {telegram_id}, используем fallback")
                except Exception as e:
                    logger.debug(f"[FIND_CLIENT] Ошибка при получении email из БД для telegram_id {telegram_id}: {e}, используем fallback")
            
            # Случай 3: Загружаем весь inbound и ищем в нем (fallback только при ошибках API или если нет telegram_id)
            if api_error_occurred:
                logger.warning(f"[FIND_CLIENT] Загрузка всего inbound {inbound_id} для поиска клиента {identifier} (fallback из-за ошибки API: {api_error_message})")
            else:
                logger.debug(f"[FIND_CLIENT] Загрузка всего inbound {inbound_id} для поиска клиента {identifier} (fallback - нет telegram_id или email в БД)")
            inbound = await self._find_inbound_by_id(xui_api_client, inbound_id, caller_info="_find_client_by_email_or_uuid")
            if inbound and hasattr(inbound, 'settings') and inbound.settings and \
               hasattr(inbound.settings, 'clients') and inbound.settings.clients:
                for client_data in inbound.settings.clients:
                    if client_data.email == identifier or client_data.id == identifier:
                        logger.debug(f"[FIND_CLIENT] Клиент найден в загруженном inbound: {identifier}")
                        return ClientSearchResult(client_data, False)
            logger.debug(f"[FIND_CLIENT] Клиент не найден: {identifier}")
            # Если была ошибка API, возвращаем с флагом ошибки
            return ClientSearchResult(None, api_error_occurred)
        except Exception as e:
            logger.error(f"Ошибка при поиске клиента '{identifier}' в inbound {inbound_id}: {e}")
            return ClientSearchResult(None, True)  # Ошибка при поиске

    async def recreate_xui_user(self, server_settings: Dict, user_data: Dict) -> bool:
        client_api = await self.get_client(server_settings)
        if not client_api: return False

        inbound_id = server_settings['inbound_id']
        try:
            # Используем client_flow из настроек сервера
            flow_value = (server_settings.get('client_flow') or '').strip()

            client_to_add = Client(
                id=user_data['uuid'], email=user_data['email'], enable=True, flow=flow_value,
                tg_id=str(user_data['telegram_id']), total_gb=0, expiry_time=user_data['expiry_timestamp_ms'],
                limit_ip=user_data.get('limit_ip', 0), sub_id=user_data['uuid']
            )
        except Exception as e:
            logger.error(f"Ошибка подготовки данных для воссоздания: {e}", exc_info=True)
            return False

        try:
            # <<< ИЗМЕНЕНИЕ: Оборачиваем блокирующий вызов
            await client_api.client.add(inbound_id=inbound_id, clients=[client_to_add])
            return True
        except ValueError as ve:
            # ValueError из-за success=false в ответе X-UI API (py3xui бросает ValueError)
            error_msg = str(ve).lower()
            # Проверяем, может быть это дубликат email
            if "duplicate email" in error_msg or "duplicate" in error_msg:
                logger.warning(f"Дубликат {user_data['email']} на {server_settings['name']} (ValueError: {ve}). Удаление и повтор.")
                try:
                    # Пытаемся удалить существующего пользователя
                    await self.delete_xui_user(server_settings, user_data['email'])
                    # Небольшая задержка перед повторной попыткой
                    await asyncio.sleep(1)
                except Exception as delete_error:
                    logger.warning(f"Не удалось удалить существующего пользователя {user_data['email']}: {delete_error}")
                
                try:
                    # <<< ИЗМЕНЕНИЕ: Оборачиваем блокирующий вызов
                    await client_api.client.add(inbound_id=inbound_id, clients=[client_to_add])
                    return True
                except ValueError as ve2:
                    # Если все еще дубликат после удаления, считаем успехом (клиент уже существует)
                    error_msg2 = str(ve2).lower()
                    if "duplicate email" in error_msg2 or "duplicate" in error_msg2 or "not successful" in error_msg2:
                        logger.warning(f"Пользователь {user_data['email']} все еще существует после удаления. Возвращаем True.")
                        return True  # Считаем успехом, если пользователь уже существует
                    else:
                        logger.error(f"Вторая попытка воссоздания {user_data['email']} провалена (ValueError): {ve2}", exc_info=True)
                        # Логируем ошибку в БД
                        try:
                            await db_helpers.log_client_recreation_error(
                                telegram_id=user_data.get('telegram_id', 0),
                                client_uuid=user_data.get('uuid', ''),
                                server_id=server_settings.get('id'),
                                server_name=server_settings.get('name', 'Unknown'),
                                error_type='recreation_failed',
                                error_message=f"ValueError после удаления дубликата: {str(ve2)[:500]}"
                            )
                        except Exception:
                            pass
                        return False
                except Exception as e2:
                        logger.error(f"Вторая попытка воссоздания {user_data['email']} провалена: {e2}", exc_info=True)
                        # Логируем ошибку в БД
                        try:
                            await db_helpers.log_client_recreation_error(
                                telegram_id=user_data.get('telegram_id', 0),
                                client_uuid=user_data.get('uuid', ''),
                                server_id=server_settings.get('id'),
                                server_name=server_settings.get('name', 'Unknown'),
                                error_type='recreation_failed',
                                error_message=f"Ошибка при повторной попытке: {str(e2)[:500]}"
                            )
                        except Exception:
                            pass
                        return False
            else:
                # Другие ValueError (не дубликат) - пробуем relogin
                logger.warning(f"ValueError при добавлении {user_data['email']}: {ve}")
                # Не обрабатываем здесь, пусть падает дальше для обработки в общем блоке
                raise ve
        except Exception as e:
            # Если проблема с авторизацией, делаем relogin и пробуем ещё раз
            emsg = str(e).lower()
            if '401' in emsg or 'unauth' in emsg:
                try:
                    logger.warning(f"Авторизация истекла при добавлении {user_data['email']}. Перелогин и повтор")
                    await client_api.login()
                    await client_api.client.add(inbound_id=inbound_id, clients=[client_to_add])
                    return True
                except Exception as e_retry:
                    logger.error(f"Повторная попытка add после логина провалена: {e_retry}")
                    # Логируем ошибку в БД
                    try:
                        await db_helpers.log_client_recreation_error(
                            telegram_id=user_data.get('telegram_id', 0),
                            client_uuid=user_data.get('uuid', ''),
                            server_id=server_settings.get('id'),
                            server_name=server_settings.get('name', 'Unknown'),
                            error_type='recreation_failed',
                            error_message=f"Ошибка после перелогина: {str(e_retry)[:500]}"
                        )
                    except Exception:
                        pass
                    return False
            else:
                logger.error(f"Ошибка воссоздания {user_data['email']}: {e}", exc_info=True)
                # Логируем ошибку в БД для отчета
                try:
                    await db_helpers.log_client_recreation_error(
                        telegram_id=user_data.get('telegram_id', 0),
                        client_uuid=user_data.get('uuid', ''),
                        server_id=server_settings.get('id'),
                        server_name=server_settings.get('name', 'Unknown'),
                        error_type='recreation_failed',
                        error_message=str(e)[:500]  # Ограничиваем длину сообщения
                    )
                except Exception as log_err:
                    logger.warning(f"Не удалось залогировать ошибку восстановления в БД: {log_err}")
                return False

    async def recreate_xui_users_batch(self, server_settings: Dict, users_data: List[Dict[str, Any]]):
        """
        Пытается добавить список клиентов одним запросом. При неудаче выполняет поштучно с существующей логикой.
        users_data: [{'uuid','email','expiry_timestamp_ms','telegram_id','limit_ip'}]
        Возвращает (success_list, failed_list), где элементы содержат исходный user_data и, для ошибок, поле 'error'.
        """
        logger.info(f"[BATCH] Начало recreate_xui_users_batch: {len(users_data)} пользователей, сервер ID={server_settings.get('id')}")
        success_list: List[Dict[str, Any]] = []
        failed_list: List[Dict[str, Any]] = []

        client_api = await self.get_client(server_settings)
        if not client_api:
            logger.error(f"[BATCH] ❌ Не удалось получить client_api для сервера {server_settings.get('id')}")
            for u in users_data:
                failed_list.append({"user": u, "error": "no_client_api"})
            return success_list, failed_list
        logger.info(f"[BATCH] ✅ client_api получен для сервера {server_settings.get('id')}")

        inbound_id = server_settings.get('inbound_id')
        if not inbound_id:
            logger.error(f"[BATCH] ❌ inbound_id не указан в настройках сервера {server_settings.get('id')}")
            for u in users_data:
                failed_list.append({"user": u, "error": "no_inbound_id"})
            return success_list, failed_list
        
        logger.info(f"[BATCH] Проверяем существование inbound с ID={inbound_id}")
        inbound_exists = await self._find_inbound_by_id(client_api, inbound_id)
        if not inbound_exists:
            logger.error(f"[BATCH] ❌ Inbound с ID={inbound_id} не найден на сервере {server_settings.get('id')}")
            # Попробуем получить список всех inbound для диагностики
            try:
                all_inbounds = await client_api.inbound.list()
                inbound_ids = [inb.id for inb in all_inbounds] if all_inbounds else []
                logger.error(f"[BATCH] Доступные inbound IDs на сервере: {inbound_ids}")
            except Exception as diag_err:
                logger.error(f"[BATCH] Не удалось получить список inbound для диагностики: {diag_err}")
            for u in users_data:
                failed_list.append({"user": u, "error": "no_inbound"})
            return success_list, failed_list
        logger.info(f"[BATCH] ✅ Inbound найден: ID={inbound_id}")

        # Используем client_flow из настроек сервера
        flow_value = (server_settings.get('client_flow') or '').strip()

        client_objs: List[Client] = []
        for u in users_data:
            client_objs.append(Client(
                id=u['uuid'], email=u['email'], enable=True, flow=flow_value,
                tg_id=str(u['telegram_id']), total_gb=0, expiry_time=u['expiry_timestamp_ms'],
                limit_ip=u.get('limit_ip', 0), sub_id=u['uuid']
            ))

        # Пытаемся отправить одним запросом
        # Если клиентов слишком много, разбиваем на пакеты по 200
        MAX_BATCH_SIZE = 1000
        if len(client_objs) > MAX_BATCH_SIZE:
            logger.info(f"[BATCH] Клиентов слишком много ({len(client_objs)}), разбиваем на пакеты по {MAX_BATCH_SIZE}")
            chunk_size = MAX_BATCH_SIZE
            for chunk_start in range(0, len(users_data), chunk_size):
                chunk_end = min(chunk_start + chunk_size, len(users_data))
                chunk_users = users_data[chunk_start:chunk_end]
                chunk_clients = client_objs[chunk_start:chunk_end]
                try:
                    logger.info(f"[BATCH] Пакет {chunk_start//chunk_size + 1}: добавляем {len(chunk_clients)} клиентов")
                    await client_api.client.add(inbound_id=inbound_id, clients=chunk_clients)
                    logger.info(f"[BATCH] ✅ Пакет {chunk_start//chunk_size + 1} успешно добавлен!")
                    success_list.extend([{"user": u} for u in chunk_users])
                except ValueError as ve:
                    error_msg = str(ve)
                    logger.warning(f"[BATCH] ⚠️ Пакет {chunk_start//chunk_size + 1} не удался (ValueError): {error_msg}")
                    
                    # Проверяем, были ли клиенты добавлены, несмотря на ValueError
                    if "not successful" in error_msg.lower():
                        logger.info(f"[BATCH] Проверяем, были ли клиенты из пакета {chunk_start//chunk_size + 1} добавлены...")
                        check_count = min(5, len(chunk_users))
                        found_count = 0
                        try:
                            inbound = await self._find_inbound_by_id(client_api, inbound_id)
                            if inbound and hasattr(inbound, 'settings') and inbound.settings:
                                if hasattr(inbound.settings, 'clients') and inbound.settings.clients:
                                    existing_emails = {c.email.lower() for c in inbound.settings.clients if hasattr(c, 'email')}
                                    for i in range(check_count):
                                        if chunk_users[i]['email'].lower() in existing_emails:
                                            found_count += 1
                        except Exception as check_err:
                            logger.debug(f"[BATCH] Ошибка при проверке пакета: {check_err}")
                        
                        if found_count == check_count:
                            # Все проверенные клиенты найдены - считаем пакет успешным
                            logger.info(f"[BATCH] ✅ Пакет {chunk_start//chunk_size + 1}: все проверенные клиенты найдены. Считаем успешным!")
                            success_list.extend([{"user": u} for u in chunk_users])
                            continue  # Переходим к следующему пакету
                    
                    # Для этого пакета идём поштучно
                    for u in chunk_users:
                        try:
                            ok = await self.recreate_xui_user(server_settings, u)
                            if ok:
                                success_list.append({"user": u})
                            else:
                                failed_list.append({"user": u, "error": "single_add_failed"})
                        except Exception as ue:
                            failed_list.append({"user": u, "error": str(ue)})
                except Exception as chunk_err:
                    logger.error(f"[BATCH] ❌ Пакет {chunk_start//chunk_size + 1} не удался: {chunk_err}")
                    # Для этого пакета идём поштучно
                    for u in chunk_users:
                        try:
                            ok = await self.recreate_xui_user(server_settings, u)
                            if ok:
                                success_list.append({"user": u})
                            else:
                                failed_list.append({"user": u, "error": "single_add_failed"})
                        except Exception as ue:
                            failed_list.append({"user": u, "error": str(ue)})
            # Возвращаем результат после обработки всех пакетов
            logger.info(f"[BATCH] Завершено: успешно {len(success_list)}, ошибок {len(failed_list)}")
            return success_list, failed_list
        
        try:
            logger.info(f"[BATCH] Пытаемся добавить {len(client_objs)} клиентов одним запросом на сервер {server_settings.get('id')}")
            logger.info(f"[BATCH] Inbound ID: {inbound_id}, первый клиент: email={client_objs[0].email if client_objs else 'N/A'}")
            
            # Пробуем вызвать напрямую через _post, чтобы перехватить ответ
            logger.info(f"[BATCH] Вызываем client_api.client.add с {len(client_objs)} клиентами...")
            await client_api.client.add(inbound_id=inbound_id, clients=client_objs)
            # Если прошло без исключения, считаем всех успешными
            logger.info(f"[BATCH] ✅ Успешно добавлено {len(client_objs)} клиентов одним запросом!")
            success_list = [{"user": u} for u in users_data]
            return success_list, failed_list
        except ValueError as ve:
            # ValueError из-за success=false в ответе - возможно, некоторые клиенты уже существуют
            error_msg = str(ve)
            error_type = type(ve).__name__
            logger.warning(f"[BATCH] ⚠️ ValueError при batch add: {error_type}: {error_msg}")
            
            # Если это ошибка "not successful", но HTTP был 200, возможно клиенты все равно добавились
            # Проверяем несколько случайных клиентов, чтобы понять, были ли они добавлены
            if "not successful" in error_msg.lower():
                logger.info(f"[BATCH] X-UI API вернул success=false, но HTTP был 200. Проверяем, были ли клиенты добавлены...")
                # Проверяем первые 5 клиентов из batch
                check_count = min(5, len(users_data))
                found_count = 0
                try:
                    inbound = await self._find_inbound_by_id(client_api, inbound_id)
                    if inbound and hasattr(inbound, 'settings') and inbound.settings:
                        if hasattr(inbound.settings, 'clients') and inbound.settings.clients:
                            # Создаем множество email для быстрой проверки
                            existing_emails = {c.email.lower() for c in inbound.settings.clients if hasattr(c, 'email')}
                            for i in range(check_count):
                                if users_data[i]['email'].lower() in existing_emails:
                                    found_count += 1
                except Exception as check_err:
                    logger.debug(f"[BATCH] Ошибка при проверке клиентов: {check_err}")
                
                if found_count == check_count:
                    # Все проверенные клиенты найдены - считаем batch успешным
                    logger.info(f"[BATCH] ✅ Все проверенные клиенты ({found_count}/{check_count}) найдены на сервере. Считаем batch успешным!")
                    success_list = [{"user": u} for u in users_data]
                    return success_list, failed_list
                elif found_count > 0:
                    logger.warning(f"[BATCH] Найдено только {found_count}/{check_count} клиентов. Возможно частичный успех. Переходим на поштучную обработку.")
                else:
                    logger.warning(f"[BATCH] Клиенты не найдены на сервере. Переходим на поштучную обработку.")
            # Переходим на поштучную обработку
            # (продолжаем выполнение ниже для поштучной обработки)
        except Exception as e:
            emsg = str(e).lower()
            error_str = str(e)
            error_type = type(e).__name__
            logger.error(f"[BATCH] ❌ Ошибка при batch add ({len(client_objs)} клиентов): {error_type}: {error_str}")
            logger.error(f"[BATCH] Полный traceback:", exc_info=True)
            
            # Проверяем, может быть это ошибка дубликатов - тогда некоторые клиенты уже добавлены
            if "duplicate" in emsg or "already exists" in emsg:
                logger.warning(f"[BATCH] Обнаружены дубликаты. Возможно, некоторые клиенты уже были добавлены успешно.")
                # В этом случае можем попробовать проверить, какие клиенты были добавлены
                # Но для простоты просто переходим на поштучную обработку для точности
            
            # Попытка relogin при 401
            if '401' in emsg or 'unauth' in emsg:
                try:
                    logger.warning("[BATCH] Авторизация истекла, выполняем relogin и повтор")
                    await client_api.login()
                    await client_api.client.add(inbound_id=inbound_id, clients=client_objs)
                    logger.info(f"[BATCH] ✅ Успешно добавлено {len(client_objs)} клиентов после relogin!")
                    success_list = [{"user": u} for u in users_data]
                    return success_list, failed_list
                except Exception as e2:
                    logger.error(f"[BATCH] Повторная попытка после логина провалена: {e2}")
                    # Пойдём поштучно
            # Проверяем, может ли быть проблема с размером запроса
            elif 'timeout' in emsg or 'too large' in emsg or '413' in error_str or 'payload' in emsg:
                logger.warning(f"[BATCH] Похоже на проблему с размером запроса ({len(client_objs)} клиентов). Пробуем разбить на меньшие пакеты...")
                # Пробуем разбить на пакеты по 100
                chunk_size = 100
                for chunk_start in range(0, len(users_data), chunk_size):
                    chunk_end = min(chunk_start + chunk_size, len(users_data))
                    chunk_users = users_data[chunk_start:chunk_end]
                    chunk_clients = client_objs[chunk_start:chunk_end]
                    try:
                        logger.info(f"[BATCH] Пробуем пакет {chunk_start//chunk_size + 1}: {len(chunk_clients)} клиентов")
                        await client_api.client.add(inbound_id=inbound_id, clients=chunk_clients)
                        logger.info(f"[BATCH] ✅ Пакет {chunk_start//chunk_size + 1} успешно добавлен!")
                        success_list.extend([{"user": u} for u in chunk_users])
                    except Exception as chunk_err:
                        logger.error(f"[BATCH] Пакет {chunk_start//chunk_size + 1} не удался: {chunk_err}. Переходим на поштучную обработку для этого пакета")
                        # Для этого пакета идём поштучно
                        for u in chunk_users:
                            try:
                                ok = await self.recreate_xui_user(server_settings, u)
                                if ok:
                                    success_list.append({"user": u})
                                else:
                                    failed_list.append({"user": u, "error": "single_add_failed"})
                            except Exception as ue:
                                failed_list.append({"user": u, "error": str(ue)})
                # Если хотя бы что-то добавилось пакетами, возвращаем результат
                if success_list:
                    logger.info(f"[BATCH] Частично успешно: {len(success_list)} из {len(users_data)} добавлено пакетами")
                    return success_list, failed_list
                # Если ничего не добавилось, продолжаем на поштучную обработку всех
            else:
                logger.warning(f"[BATCH] Неизвестная ошибка. Переходим на поштучную обработку всех {len(users_data)} клиентов")

        # Фоллбэк на поштучное добавление
        # При поштучной обработке, если клиент уже существует, считаем это успехом
        for u in users_data:
            try:
                ok = await self.recreate_xui_user(server_settings, u)
                if ok:
                    success_list.append({"user": u})
                else:
                    # Проверяем, может быть клиент уже существует - тогда это успех
                    # Попробуем проверить существование клиента на сервере через API
                    try:
                        inbound_id = server_settings.get('inbound_id')
                        inbound = await self._find_inbound_by_id(client_api, inbound_id)
                        if inbound and hasattr(inbound, 'settings') and inbound.settings:
                            # Проверяем клиентов в settings
                            if hasattr(inbound.settings, 'clients') and inbound.settings.clients:
                                for c in inbound.settings.clients:
                                    if hasattr(c, 'email') and c.email.lower() == u['email'].lower():
                                        logger.info(f"[BATCH] Клиент {u['email']} уже существует на сервере, считаем успехом")
                                        success_list.append({"user": u})
                                        ok = True
                                        break
                    except Exception as check_err:
                        logger.debug(f"[BATCH] Не удалось проверить существование клиента {u['email']}: {check_err}")
                    
                    if not ok:
                        failed_list.append({"user": u, "error": "single_add_failed"})
            except ValueError as ve:
                # ValueError из-за success=false - возможно, клиент уже существует
                error_msg = str(ve).lower()
                if "duplicate email" in error_msg or "not successful" in error_msg or "duplicate" in error_msg:
                    logger.warning(f"[BATCH] Клиент {u['email']} уже существует (ValueError: {ve}). Считаем успехом.")
                    success_list.append({"user": u})
                else:
                    failed_list.append({"user": u, "error": f"ValueError: {ve}"})
            except Exception as ue:
                failed_list.append({"user": u, "error": str(ue)})

        # Логируем все ошибки из failed_list в таблицу client_recreation_errors
        for failed_item in failed_list:
            user_data = failed_item.get("user", {})
            error_msg = failed_item.get("error", "Unknown error")
            try:
                await db_helpers.log_client_recreation_error(
                    telegram_id=user_data.get('telegram_id', 0),
                    client_uuid=user_data.get('uuid', ''),
                    server_id=server_settings.get('id'),
                    server_name=server_settings.get('name', 'Unknown'),
                    error_type='batch_recreation_failed',
                    error_message=f"Ошибка при batch создании: {str(error_msg)[:400]}"
                )
            except Exception as log_err:
                logger.warning(f"Не удалось залогировать ошибку batch в БД: {log_err}")

        return success_list, failed_list

    async def create_xui_user(self, server_settings: Dict, telegram_id: int, days_valid: int, total_gb: int = 0, limit_ip: int = 0) -> Optional[Dict[str, Any]]:
        server_id = server_settings.get('id', 'N/A')
        server_name = server_settings.get('name', 'N/A')
        logger.info(f"[CREATE_XUI_USER] Начало создания пользователя {telegram_id} на сервере {server_id} ({server_name})")
        
        client_api = await self.get_client(server_settings)
        if not client_api:
            logger.error(f"[CREATE_XUI_USER] Не удалось получить API клиент для сервера {server_id} ({server_name})")
            return None

        try:
            inbound_id = server_settings['inbound_id']
            logger.debug(f"[CREATE_XUI_USER] Проверяем существование inbound {inbound_id} на сервере {server_id}")
            # Проверяем существование inbound (но не загружаем его полностью)
            inbound_exists = await self._find_inbound_by_id(client_api, inbound_id, caller_info="create_xui_user")
            if not inbound_exists:
                logger.error(f"[CREATE_XUI_USER] Inbound {inbound_id} не найден на сервере {server_id} ({server_name})")
                return None
            logger.debug(f"[CREATE_XUI_USER] Inbound {inbound_id} найден на сервере {server_id}")

            client_uuid = str(uuid.uuid4())
            email = f"tg{telegram_id}_{''.join(random.choices('abcdef0123456789', k=6))}@{app_conf.get('email_domain', 'vpn.bot')}"
            expiry_timestamp_ms = int((datetime.now() + timedelta(days=days_valid)).timestamp() * 1000)
            
            # Используем client_flow из настроек сервера
            flow_value = (server_settings.get('client_flow') or '').strip()

            new_client_obj = Client(
                id=client_uuid, email=email, enable=True, flow=flow_value, tg_id=str(telegram_id),
                total_gb=total_gb, expiry_time=expiry_timestamp_ms,
                limit_ip=limit_ip or server_settings.get('default_limit_ip', 0), sub_id=client_uuid
            )
            # Оборачиваем блокирующий вызов
            await client_api.client.add(inbound_id=inbound_id, clients=[new_client_obj])

            logger.info(f"Клиент {email} создан на сервере {server_settings['id']}.")
            return {
                "uuid": client_uuid, "email": email,
                "expiry_timestamp_ms": expiry_timestamp_ms, "server_id": server_settings['id']
            }
        except Exception as e:
            logger.error(f"Критическая ошибка создания X-UI юзера для {telegram_id}: {e}", exc_info=True)
            return None

    async def update_xui_user_subscription(self, server_settings: Dict, client_uuid: str, new_days_valid: int, current_expiry_ms: Optional[int] = None, total_gb: int = 0, limit_ip: int = 0) -> Optional[Dict[str, Any]]:
        client_api = await self.get_client(server_settings)
        if not client_api: return None

        try:
            inbound_id = server_settings['inbound_id']
            telegram_user_id = server_settings.get('telegram_id')
            if not telegram_user_id:
                logger.error(f"Нет telegram_id для обновления подписки {client_uuid}")
                return None

            search_result = await self._find_client_by_email_or_uuid(client_api, inbound_id, client_uuid, telegram_user_id)
            client_from_xui = search_result.client

            if not client_from_xui:
                # Если была ошибка API - не воссоздаем, логируем ошибку и продолжаем на других серверах
                if search_result.is_api_error:
                    logger.warning(f"Ошибка API при поиске клиента {client_uuid} на сервере {server_settings.get('name', 'Unknown')}. Пропускаем восстановление.")
                    await db_helpers.log_client_recreation_error(
                        telegram_id=telegram_user_id,
                        client_uuid=client_uuid,
                        server_id=server_settings.get('id'),
                        server_name=server_settings.get('name', 'Unknown'),
                        error_type='api_error',
                        error_message=f"Ошибка API при поиске клиента, восстановление пропущено"
                    )
                    return None  # Возвращаем None, чтобы продолжить на других серверах
                
                # Если клиент действительно не найден (not found) - пытаемся его воссоздать
                logger.warning(f"Клиент {client_uuid} не найден в X-UI. Попытка восстановления...")
                user_db_data = await db_helpers.get_user(telegram_user_id)
                email_from_db = user_db_data['xui_client_email'] if user_db_data else None
                if not email_from_db:
                     logger.error(f"Нет email в БД для {client_uuid}, не могу восстановить.")
                     return None

                base_time = datetime.fromtimestamp(current_expiry_ms / 1000) if current_expiry_ms and current_expiry_ms > datetime.now().timestamp() * 1000 else datetime.now()
                new_expiry_timestamp_ms = int((base_time + timedelta(days=new_days_valid)).timestamp() * 1000)

                recreate_success = await self.recreate_xui_user(server_settings, {
                    'uuid': client_uuid, 'email': email_from_db, 'expiry_timestamp_ms': new_expiry_timestamp_ms,
                    'telegram_id': telegram_user_id, 'limit_ip': limit_ip
                })
                
                # Если восстановление не удалось - логируем ошибку
                if not recreate_success:
                    await db_helpers.log_client_recreation_error(
                        telegram_id=telegram_user_id,
                        client_uuid=client_uuid,
                        server_id=server_settings.get('id'),
                        server_name=server_settings.get('name', 'Unknown'),
                        error_type='recreation_failed',
                        error_message=f"Не удалось восстановить клиента на сервере"
                    )
                
                return {"uuid": client_uuid, "email": email_from_db, "expiry_timestamp_ms": new_expiry_timestamp_ms, "server_id": server_settings['id']} if recreate_success else None

            # Если клиент найден, обновляем его
            base_time = datetime.fromtimestamp(current_expiry_ms / 1000) if current_expiry_ms and current_expiry_ms > datetime.now().timestamp() * 1000 else datetime.now()
            new_expiry_timestamp_ms = int((base_time + timedelta(days=new_days_valid)).timestamp() * 1000)

            updated_client_obj = Client.model_validate(client_from_xui.model_dump())
            updated_client_obj.expiry_time = new_expiry_timestamp_ms
            updated_client_obj.enable = True
            updated_client_obj.total_gb = total_gb
            updated_client_obj.limit_ip = limit_ip or client_from_xui.limit_ip
            updated_client_obj.inbound_id = inbound_id

            # <<< ИЗМЕНЕНИЕ: Оборачиваем блокирующий вызов
            await client_api.client.update(client_uuid=client_uuid, client=updated_client_obj)

            logger.info(f"Клиент {client_uuid} обновлен.")
            return {
                "uuid": client_uuid, "email": client_from_xui.email,
                "expiry_timestamp_ms": new_expiry_timestamp_ms, "server_id": server_settings['id']
            }
        except Exception as e:
            logger.error(f"Критическая ошибка обновления X-UI юзера {client_uuid}: {e}", exc_info=True)
            return None

    async def update_xui_user_limit_ip(self, server_settings: Dict, client_uuid: str, limit_ip: int) -> bool:
        """
        Обновляет только лимит устройств для клиента X-UI
        """
        client_api = await self.get_client(server_settings)
        if not client_api: 
            return False

        try:
            inbound_id = server_settings['inbound_id']
            
            # Находим клиента
            search_result = await self._find_client_by_email_or_uuid(client_api, inbound_id, client_uuid)
            client_from_xui = search_result.client
            if not client_from_xui:
                logger.warning(f"Клиент {client_uuid} не найден для обновления limit_ip")
                return False

            # Создаем обновленный объект клиента
            updated_client_obj = Client.model_validate(client_from_xui.model_dump())
            updated_client_obj.limit_ip = limit_ip
            updated_client_obj.inbound_id = inbound_id

            # Обновляем клиента
            await client_api.client.update(client_uuid=client_uuid, client=updated_client_obj)
            
            logger.info(f"Лимит устройств для клиента {client_uuid} обновлен на {limit_ip}")
            return True
            
        except Exception as e:
            logger.error(f"Ошибка обновления limit_ip для клиента {client_uuid}: {e}")
            return False

    async def delete_xui_user(self, server_settings: Dict, client_uuid_or_email: str, telegram_id: Optional[int] = None) -> bool:
        """
        Удаляет клиента X-UI по UUID или email.
        
        Args:
            server_settings: Настройки сервера
            client_uuid_or_email: UUID или email клиента
            telegram_id: Опционально - telegram_id для оптимизации поиска (если передан UUID, сначала ищет по email из БД)
        """
        client_api = await self.get_client(server_settings)
        if not client_api: return False

        try:
            inbound_id = server_settings['inbound_id']

            # Если передан UUID (не email) и нет telegram_id, пытаемся найти email по UUID в БД
            if '@' not in client_uuid_or_email and not telegram_id:
                try:
                    # Пытаемся найти пользователя по UUID в БД для получения email
                    user_data = await db_helpers.get_user_by_uuid(client_uuid_or_email)
                    if user_data and user_data.get('xui_client_email'):
                        telegram_id = user_data.get('telegram_id')
                        logger.debug(f"[DELETE] Найден email по UUID {client_uuid_or_email} в БД, используем для оптимизации поиска")
                except Exception as e:
                    logger.debug(f"[DELETE] Не удалось найти email по UUID {client_uuid_or_email} в БД: {e}")

            search_result = await self._find_client_by_email_or_uuid(client_api, inbound_id, client_uuid_or_email, telegram_id)
            found_client = search_result.client
            if not found_client or not found_client.id:
                 # Клиент не найден - это нормально, возможно уже удален или не существует
                 logger.debug(f"Клиент '{client_uuid_or_email}' не найден для удаления (возможно уже удален или не существует).")
                 return True # Считаем успехом, если и так нету

            # Оборачиваем блокирующий вызов
            await client_api.client.delete(inbound_id=inbound_id, client_uuid=found_client.id)
            logger.info(f"Клиент '{client_uuid_or_email}' удален.")
            return True
        except Exception as e:
            logger.error(f"Ошибка удаления X-UI юзера '{client_uuid_or_email}': {e}")
            return False

    async def set_xui_user_enabled(self, server_settings: Dict, client_uuid_or_email: str, enabled: bool) -> bool:
        """
        Включает/отключает клиента (enable flag) на X-UI. Возвращает True при успехе.
        """
        client_api = await self.get_client(server_settings)
        if not client_api:
            logger.warning(f"Не удалось получить API клиент для сервера {server_settings.get('name', 'Unknown')} при изменении enable")
            return False

        try:
            inbound_id = server_settings['inbound_id']
            search_result = await self._find_client_by_email_or_uuid(client_api, inbound_id, client_uuid_or_email)
            client_from_xui = search_result.client
            if not client_from_xui:
                logger.warning(f"Клиент {client_uuid_or_email} не найден для изменения enable={enabled}")
                return False

            # Создаем обновленный объект клиента
            updated_client_obj = Client.model_validate(client_from_xui.model_dump())
            updated_client_obj.enable = enabled
            updated_client_obj.inbound_id = inbound_id

            # Обновляем клиента
            await client_api.client.update(client_uuid=client_from_xui.id, client=updated_client_obj)
            logger.info(f"Клиент {client_uuid_or_email} на сервере {server_settings.get('name', 'Unknown')} установлен enable={enabled}")
            return True
        except Exception as e:
            logger.error(f"Ошибка изменения enable для клиента {client_uuid_or_email}: {e}")
            return False

    async def get_server_stats(self, server_settings: Dict) -> Optional[Dict[str, Any]]:
        """
        Получает полную статистику сервера X-UI
        """
        client_api = await self.get_client(server_settings)
        if not client_api: return None

        try:
            # Получаем статус сервера
            status = await client_api.server.get_status()
            if not status:
                logger.warning(f"Не удалось получить статус сервера {server_settings.get('name', 'Unknown')}")
                return None

            # Отладочная информация
            logger.debug(f"Тип status для {server_settings.get('name', 'Unknown')}: {type(status)}")
            logger.debug(f"Status объект: {status}")

            # Конвертируем объект status в словарь, если это не словарь
            if not isinstance(status, dict):
                try:
                    # Пытаемся конвертировать объект в словарь
                    status_dict = status.__dict__ if hasattr(status, '__dict__') else {}
                    # Если есть метод to_dict, используем его
                    if hasattr(status, 'to_dict'):
                        status_dict = status.to_dict()
                    # Если есть метод dict, используем его
                    elif hasattr(status, 'dict'):
                        status_dict = status.dict()
                    else:
                        # Пытаемся получить все атрибуты
                        status_dict = {attr: getattr(status, attr) for attr in dir(status) 
                                     if not attr.startswith('_') and not callable(getattr(status, attr))}
                    
                    logger.debug(f"Конвертированный status_dict: {status_dict}")
                except Exception as e:
                    logger.warning(f"Не удалось конвертировать статус в словарь: {e}")
                    status_dict = {}
            else:
                status_dict = status

            # Получаем количество активных клиентов
            try:
                inbound_id = server_settings['inbound_id']
                inbound = await self._find_inbound_by_id(client_api, inbound_id)
                active_users = 0
                if inbound and hasattr(inbound, 'settings') and inbound.settings and \
                   hasattr(inbound.settings, 'clients') and inbound.settings.clients:
                    active_users = len(inbound.settings.clients)
            except Exception as e:
                logger.warning(f"Не удалось получить количество активных клиентов: {e}")
                active_users = 0

            # Добавляем количество активных клиентов к статусу
            status_dict['active_users'] = active_users

            # Добавляем количество онлайн-клиентов, если доступно
            try:
                online_count = await self.get_online_clients_count(server_settings)
                if online_count is not None:
                    status_dict['online_users'] = online_count
            except Exception as e:
                logger.debug(f"Не удалось получить online_users: {e}")

            return status_dict

        except Exception as e:
            logger.error(f"Ошибка получения статистики сервера {server_settings.get('name', 'Unknown')}: {e}")
            return None

    async def get_active_clients_count_for_inbound(self, server_settings: Dict) -> Optional[int]:
        """
        Получает количество активных клиентов для конкретного inbound
        """
        client_api = await self.get_client(server_settings)
        if not client_api: return None

        try:
            inbound_id = server_settings['inbound_id']
            inbound = await self._find_inbound_by_id(client_api, inbound_id)
            
            if inbound and hasattr(inbound, 'settings') and inbound.settings and \
               hasattr(inbound.settings, 'clients') and inbound.settings.clients:
                return len(inbound.settings.clients)
            return 0
        except Exception as e:
            logger.error(f"Ошибка получения количества клиентов для сервера {server_settings.get('name', 'Unknown')}: {e}")
            return None

    async def get_online_clients_emails(self, server_settings: Dict) -> Optional[List[str]]:
        """
        Возвращает список email онлайн-клиентов с сервера X-UI (по данным py3xui).
        """
        client_api = await self.get_client(server_settings)
        if not client_api:
            return None

        try:
            emails = await client_api.client.online()
            return emails or []
        except Exception as e:
            logger.error(f"Ошибка получения списка онлайн-клиентов для {server_settings.get('name', 'Unknown')}: {e}")
            return None

    async def get_online_clients_count(self, server_settings: Dict) -> Optional[int]:
        """
        Возвращает количество онлайн-клиентов (по данным py3xui).
        """
        try:
            emails = await self.get_online_clients_emails(server_settings)
            return len(emails) if emails is not None else None
        except Exception as e:
            logger.error(f"Ошибка получения количества онлайн-клиентов для {server_settings.get('name', 'Unknown')}: {e}")
            return None

    async def get_user_traffic_stats(self, server_settings: Dict, user_uuid: str) -> Optional[Dict[str, Any]]:
        """
        Получает статистику трафика для конкретного пользователя
        """
        # Проверяем кэш
        cache_key = f"{server_settings.get('id', 'unknown')}_{user_uuid}"
        current_time = time.time()
        
        if cache_key in self.traffic_cache:
            cached_data = self.traffic_cache[cache_key]
            if current_time - cached_data.get('timestamp', 0) < self.cache_timeout:
                logger.debug(f"Используем кэшированную статистику для {user_uuid}")
                # ВАЖНО: не кэшировать флаг enable — обновим его прямо сейчас из X-UI
                try:
                    client_api_live = await self.get_client(server_settings)
                    if client_api_live:
                        inbound_id_live = server_settings['inbound_id']
                        inbound_live = await self._find_inbound_by_id(client_api_live, inbound_id_live)
                        if inbound_live:
                            search_result_live = await self._find_client_by_email_or_uuid(client_api_live, inbound_id_live, user_uuid)
                            client_live = search_result_live.client
                            if client_live:
                                stats_cached = dict(cached_data.get('stats') or {})
                                stats_cached['enable'] = getattr(client_live, 'enable', stats_cached.get('enable', False))
                                return stats_cached
                except Exception:
                    # На ошибке возвращаем кэш как есть
                    pass
                return cached_data.get('stats')
            else:
                # Удаляем устаревший кэш
                del self.traffic_cache[cache_key]
        
        # Настройки уже должны быть загружены, не перезагружаем их
        client_api = await self.get_client(server_settings)
        if not client_api: 
            logger.warning(f"Не удалось получить клиент API для сервера {server_settings.get('name', 'Unknown')}")
            return None

        try:
            inbound_id = server_settings['inbound_id']
            inbound = await self._find_inbound_by_id(client_api, inbound_id)
            if not inbound:
                logger.warning(f"Inbound {inbound_id} не найден на сервере {server_settings.get('name', 'Unknown')}")
                return None

            # Ищем клиента по UUID
            search_result = await self._find_client_by_email_or_uuid(client_api, inbound_id, user_uuid)
            client = search_result.client
            if not client:
                logger.warning(f"Клиент {user_uuid} не найден в inbound {inbound_id} на сервере {server_settings.get('name', 'Unknown')}")
                return None

            logger.debug(f"Найден клиент {user_uuid} на сервере {server_settings.get('name', 'Unknown')}")
            logger.debug(f"Атрибуты клиента: {[attr for attr in dir(client) if not attr.startswith('_')]}")
            
            # Отладочная информация о доступных методах API
            logger.debug(f"Доступные методы client_api.client: {[attr for attr in dir(client_api.client) if not attr.startswith('_')]}")
            logger.debug(f"Доступные методы client_api.inbound: {[attr for attr in dir(client_api.inbound) if not attr.startswith('_')]}")

            # Получаем статистику клиента
            stats = {
                'uuid': user_uuid,
                'email': getattr(client, 'email', ''),
                'total_gb': getattr(client, 'total_gb', 0),
                'up': getattr(client, 'up', 0),
                'down': getattr(client, 'down', 0),
                'enable': getattr(client, 'enable', False),
                'expiry_time': getattr(client, 'expiry_time', 0),
                'limit_ip': getattr(client, 'limit_ip', 0)
            }
            
            # Проверяем поле total, возможно там хранится лимит трафика
            if hasattr(client, 'total') and getattr(client, 'total', 0) > 0:
                stats['total_gb'] = getattr(client, 'total', 0)
                logger.debug(f"Найден лимит трафика в поле 'total': {stats['total_gb']} GB")
            
            # Проверяем все возможные поля для статистики трафика
            logger.debug(f"Проверяем все поля клиента для статистики трафика:")
            for field in ['up', 'down', 'total_gb', 'total', 'traffic_up', 'traffic_down', 'used_traffic']:
                if hasattr(client, field):
                    value = getattr(client, field, 0)
                    logger.debug(f"  {field}: {value}")
                    if field in ['up', 'down'] and value > 0:
                        stats[field] = value
                    elif field in ['total_gb', 'total'] and value > 0:
                        stats['total_gb'] = value

            logger.debug(f"Сырые данные трафика для {user_uuid}: up={stats['up']}, down={stats['down']}, total_gb={stats['total_gb']}")

            # Попробуем получить статистику через API, если она доступна
            try:
                # Используем метод get_traffic_by_id для получения статистики клиента
                logger.debug(f"Пробуем получить статистику через get_traffic_by_id для {user_uuid}")
                client_stats = await client_api.client.get_traffic_by_id(user_uuid)
                if client_stats:
                    logger.debug(f"Получена статистика через get_traffic_by_id для {user_uuid}: {client_stats}")
                    # Обновляем данные из API - исправляем проблему с обновлением
                    if isinstance(client_stats, list) and len(client_stats) > 0:
                        # API возвращает список, берем первый элемент
                        client_stat = client_stats[0]
                        logger.debug(f"Обрабатываем первый элемент из списка: {client_stat}")
                        if hasattr(client_stat, 'up'):
                            stats['up'] = client_stat.up
                            logger.debug(f"Обновлен up: {stats['up']}")
                        if hasattr(client_stat, 'down'):
                            stats['down'] = client_stat.down
                            logger.debug(f"Обновлен down: {stats['down']}")
                        if hasattr(client_stat, 'total_gb'):
                            stats['total_gb'] = client_stat.total_gb
                            logger.debug(f"Обновлен total_gb: {stats['total_gb']}")
                    elif hasattr(client_stats, 'up'):
                        # API возвращает объект напрямую
                        stats['up'] = client_stats.up
                        logger.debug(f"Обновлен up: {stats['up']}")
                    if hasattr(client_stats, 'down'):
                        stats['down'] = client_stats.down
                        logger.debug(f"Обновлен down: {stats['down']}")
                    if hasattr(client_stats, 'total_gb'):
                        stats['total_gb'] = client_stats.total_gb
                        logger.debug(f"Обновлен total_gb: {stats['total_gb']}")
            except Exception as e:
                logger.debug(f"Не удалось получить статистику через get_traffic_by_id для {user_uuid}: {e}")
                
                # Попробуем альтернативный способ - получить статистику через reset_stats
                try:
                    logger.debug(f"Пробуем получить статистику через reset_stats для {user_uuid}")
                    # Сначала получаем текущую статистику, затем сбрасываем и получаем снова
                    # Это может помочь получить актуальные данные
                    inbound_stats = await client_api.inbound.reset_stats(inbound_id=inbound_id)
                    if inbound_stats:
                        logger.debug(f"Получена статистика через reset_stats для {user_uuid}: {inbound_stats}")
                        # Ищем статистику для нашего клиента
                        for client_stat in inbound_stats:
                            if hasattr(client_stat, 'id') and client_stat.id == user_uuid:
                                logger.debug(f"Найдена статистика для клиента {user_uuid}: {client_stat}")
                                if hasattr(client_stat, 'up'):
                                    stats['up'] = client_stat.up
                                if hasattr(client_stat, 'down'):
                                    stats['down'] = client_stat.down
                                if hasattr(client_stat, 'total_gb'):
                                    stats['total_gb'] = client_stat.total_gb
                                break
                except Exception as e2:
                    logger.debug(f"Не удалось получить статистику через reset_stats для {user_uuid}: {e2}")
                    
                    # Попробуем получить статистику через reset_client_stats
                    try:
                        logger.debug(f"Пробуем получить статистику через reset_client_stats для {user_uuid}")
                        client_stats = await client_api.inbound.reset_client_stats(inbound_id=inbound_id, client_uuid=user_uuid)
                        if client_stats:
                            logger.debug(f"Получена статистика через reset_client_stats для {user_uuid}: {client_stats}")
                            if hasattr(client_stats, 'up'):
                                stats['up'] = client_stats.up
                            if hasattr(client_stats, 'down'):
                                stats['down'] = client_stats.down
                            if hasattr(client_stats, 'total_gb'):
                                stats['total_gb'] = client_stats.total_gb
                    except Exception as e3:
                        logger.debug(f"Не удалось получить статистику через reset_client_stats для {user_uuid}: {e3}")

            # Вычисляем использованный трафик
            total_used = stats['up'] + stats['down']
            stats['total_used_gb'] = total_used / (1024**3) if total_used > 0 else 0
            stats['up_gb'] = stats['up'] / (1024**3) if stats['up'] > 0 else 0
            stats['down_gb'] = stats['down'] / (1024**3) if stats['down'] > 0 else 0

            # Определяем статус использования трафика
            if stats['total_gb'] > 0:
                stats['usage_percent'] = (stats['total_used_gb'] / stats['total_gb']) * 100
                stats['has_traffic_limit'] = True
            else:
                stats['usage_percent'] = 0
                stats['has_traffic_limit'] = False

            logger.debug(f"Итоговая статистика для {user_uuid}: {stats}")
            
            # Добавляем информацию о том, что статистика может быть неактуальной
            if stats['up'] == 0 and stats['down'] == 0:
                logger.info(f"Статистика трафика для {user_uuid} показывает 0. Это может означать:")
                logger.info(f"1. Пользователь еще не использовал VPN")
                logger.info(f"2. Статистика не обновилась в X-UI (может потребоваться время)")
                logger.info(f"3. Проблема с получением статистики из X-UI")
                logger.info(f"4. Статистика обновляется только при активном использовании VPN")
                logger.info(f"5. Возможно, нужно перезапустить X-UI сервис для обновления статистики")
            
            # Кэшируем результат
            self.traffic_cache[cache_key] = {
                'timestamp': current_time,
                'stats': stats
            }

            return stats

        except Exception as e:
            logger.error(f"Ошибка получения статистики трафика для пользователя {user_uuid} на сервере {server_settings.get('name', 'Unknown')}: {e}")
            return None

    async def get_all_users_traffic_stats_batch(self, server_settings: Dict) -> Dict[str, Dict[str, Any]]:
        """
        Получает статистику трафика для ВСЕХ пользователей на сервере одним запросом
        Возвращает словарь {user_uuid: stats}
        """
        client_api = await self.get_client(server_settings)
        if not client_api: 
            logger.warning(f"Не удалось получить клиент API для сервера {server_settings.get('name', 'Unknown')}")
            return {}

        try:
            inbound_id = server_settings['inbound_id']
            inbound = await self._find_inbound_by_id(client_api, inbound_id)
            if not inbound:
                logger.warning(f"Inbound {inbound_id} не найден на сервере {server_settings.get('name', 'Unknown')}")
                return {}

            # Получаем всех клиентов из inbound одним запросом
            if not hasattr(inbound, 'settings') or not inbound.settings or \
               not hasattr(inbound.settings, 'clients') or not inbound.settings.clients:
                logger.warning(f"Нет клиентов в inbound {inbound_id}")
                return {}

            all_stats = {}
            
            # Получаем статистику для всех клиентов одним запросом через reset_stats
            try:
                logger.debug(f"Получаем статистику для всех клиентов inbound {inbound_id}")
                inbound_stats = await client_api.inbound.reset_stats(inbound_id=inbound_id)
                
                if inbound_stats:
                    logger.debug(f"Получена статистика для {len(inbound_stats)} клиентов")
                    
                    # Создаем словарь для быстрого поиска по ID клиента
                    stats_by_id = {}
                    for client_stat in inbound_stats:
                        if hasattr(client_stat, 'id'):
                            stats_by_id[client_stat.id] = client_stat
                    
                    # Обрабатываем каждого клиента
                    for client in inbound.settings.clients:
                        user_uuid = getattr(client, 'id', None)
                        if not user_uuid:
                            continue
                            
                        # Получаем статистику для этого клиента
                        client_stat = stats_by_id.get(user_uuid)
                        
                        stats = {
                            'uuid': user_uuid,
                            'email': getattr(client, 'email', ''),
                            'total_gb': getattr(client, 'total_gb', 0),
                            'up': 0,
                            'down': 0,
                            'enable': getattr(client, 'enable', False),
                            'expiry_time': getattr(client, 'expiry_time', 0),
                            'limit_ip': getattr(client, 'limit_ip', 0)
                        }
                        
                        # Проверяем поле total для лимита трафика
                        if hasattr(client, 'total') and getattr(client, 'total', 0) > 0:
                            stats['total_gb'] = getattr(client, 'total', 0)
                        
                        # Обновляем статистику из полученных данных
                        if client_stat:
                            if hasattr(client_stat, 'up'):
                                stats['up'] = client_stat.up
                            if hasattr(client_stat, 'down'):
                                stats['down'] = client_stat.down
                            if hasattr(client_stat, 'total_gb'):
                                stats['total_gb'] = client_stat.total_gb
                        
                        # Вычисляем использованный трафик
                        total_used = stats['up'] + stats['down']
                        stats['total_used_gb'] = total_used / (1024**3) if total_used > 0 else 0
                        stats['up_gb'] = stats['up'] / (1024**3) if stats['up'] > 0 else 0
                        stats['down_gb'] = stats['down'] / (1024**3) if stats['down'] > 0 else 0
                        
                        # Определяем статус использования трафика
                        if stats['total_gb'] > 0:
                            stats['usage_percent'] = (stats['total_used_gb'] / stats['total_gb']) * 100
                            stats['has_traffic_limit'] = True
                        else:
                            stats['usage_percent'] = 0
                            stats['has_traffic_limit'] = False
                        
                        all_stats[user_uuid] = stats
                        
                        # Кэшируем результат
                        cache_key = f"{server_settings.get('id', 'unknown')}_{user_uuid}"
                        self.traffic_cache[cache_key] = {
                            'timestamp': time.time(),
                            'stats': stats
                        }
                
                logger.info(f"Получена статистика трафика для {len(all_stats)} пользователей на сервере {server_settings.get('name', 'Unknown')}")
                return all_stats
                
            except Exception as e:
                logger.error(f"Ошибка получения пакетной статистики для сервера {server_settings.get('name', 'Unknown')}: {e}")
                return {}

        except Exception as e:
            logger.error(f"Ошибка получения пакетной статистики трафика для сервера {server_settings.get('name', 'Unknown')}: {e}")
            return {}

    async def get_basic_server_stats(self, server_settings: Dict) -> Optional[Dict[str, Any]]:
        """
        Получает базовую статистику сервера (альтернативный метод)
        """
        client_api = await self.get_client(server_settings)
        if not client_api: return None

        try:
            # Получаем статус сервера
            status = await client_api.server.get_status()
            if not status:
                return None

            # Отладочная информация
            logger.debug(f"Тип status для {server_settings.get('name', 'Unknown')}: {type(status)}")
            try:
                logger.debug(f"Доступные атрибуты/ключи status: {list(status.keys()) if isinstance(status, dict) else [a for a in dir(status) if not a.startswith('_')]}")
            except Exception:
                pass

            # Создаем базовый словарь с основными полями
            stats = {}

            def _get(obj, attr_name, default=None):
                if isinstance(obj, dict):
                    return obj.get(attr_name, default)
                return getattr(obj, attr_name, default)

            def _get_multi(obj, names, default=None):
                for n in names:
                    v = _get(obj, n, None)
                    if v is not None:
                        return v
                return default

            try:
                # CPU
                cpu_val = _get_multi(status, ['cpu'])
                if cpu_val is not None:
                    stats['cpu'] = cpu_val
                cpu_cores = _get_multi(status, ['cpuCores', 'cpu_cores'])
                if cpu_cores is not None:
                    stats['cpuCores'] = cpu_cores
                cpu_mhz = _get_multi(status, ['cpuSpeedMhz', 'cpu_speed_mhz'])
                if cpu_mhz is not None:
                    stats['cpuSpeedMhz'] = cpu_mhz

                # Memory
                mem_obj = _get_multi(status, ['mem'])
                if mem_obj is not None:
                    stats['mem'] = {
                        'current': _get(mem_obj, 'current', 0),
                        'total': _get(mem_obj, 'total', 0)
                    }

                # Disk
                disk_obj = _get_multi(status, ['disk'])
                if disk_obj is not None:
                    stats['disk'] = {
                        'current': _get(disk_obj, 'current', 0),
                        'total': _get(disk_obj, 'total', 0)
                    }

                # Swap
                swap_obj = _get_multi(status, ['swap'])
                if swap_obj is not None:
                    stats['swap'] = {
                        'current': _get(swap_obj, 'current', 0),
                        'total': _get(swap_obj, 'total', 0)
                    }

                # Xray
                xray_obj = _get_multi(status, ['xray'])
                if xray_obj is not None:
                    stats['xray'] = {
                        'state': _get(xray_obj, 'state', 'unknown'),
                        'version': _get(xray_obj, 'version', 'unknown'),
                        'errorMsg': _get(xray_obj, 'errorMsg', '')
                    }

                # Scalars
                uptime_val = _get_multi(status, ['uptime'])
                if uptime_val is not None:
                    stats['uptime'] = uptime_val
                loads_val = _get_multi(status, ['loads'])
                if loads_val is not None:
                    stats['loads'] = loads_val
                tcp_count = _get_multi(status, ['tcpCount', 'tcp_count'])
                if tcp_count is not None:
                    stats['tcpCount'] = tcp_count
                udp_count = _get_multi(status, ['udpCount', 'udp_count'])
                if udp_count is not None:
                    stats['udpCount'] = udp_count

                # NetIO
                netio_obj = _get_multi(status, ['netIO', 'net_io'])
                if netio_obj is not None:
                    stats['netIO'] = {
                        'up': _get(netio_obj, 'up', 0),
                        'down': _get(netio_obj, 'down', 0)
                    }

                # NetTraffic
                nettraffic_obj = _get_multi(status, ['netTraffic', 'net_traffic'])
                if nettraffic_obj is not None:
                    stats['netTraffic'] = {
                        'sent': _get(nettraffic_obj, 'sent', 0),
                        'recv': _get(nettraffic_obj, 'recv', 0)
                    }

                # Public IP
                publicip_obj = _get_multi(status, ['publicIP', 'public_ip'])
                if publicip_obj is not None:
                    stats['publicIP'] = {
                        'ipv4': _get(publicip_obj, 'ipv4', 'N/A'),
                        'ipv6': _get(publicip_obj, 'ipv6', 'N/A')
                    }

                # AppStats
                appstats_obj = _get(status, 'appStats')
                if appstats_obj is not None:
                    stats['appStats'] = {
                        'threads': _get(appstats_obj, 'threads', 0),
                        'mem': _get(appstats_obj, 'mem', 0),
                        'uptime': _get(appstats_obj, 'uptime', 0)
                    }

            except Exception as e:
                logger.warning(f"Ошибка извлечения полей статуса: {e}")

            # Получаем количество активных клиентов
            try:
                inbound_id = server_settings['inbound_id']
                inbound = await self._find_inbound_by_id(client_api, inbound_id)
                active_users = 0
                if inbound and hasattr(inbound, 'settings') and inbound.settings and \
                   hasattr(inbound.settings, 'clients') and inbound.settings.clients:
                    active_users = len(inbound.settings.clients)
                stats['active_users'] = active_users
            except Exception as e:
                logger.warning(f"Не удалось получить количество активных клиентов: {e}")
                stats['active_users'] = 0

            # Получаем количество онлайн-клиентов (по py3xui)
            try:
                online_count = await self.get_online_clients_count(server_settings)
                if online_count is not None:
                    stats['online_users'] = online_count
            except Exception as e:
                logger.debug(f"Не удалось получить online_users: {e}")

            logger.debug(f"Итоговая статистика для {server_settings.get('name', 'Unknown')}: {stats}")
            return stats

        except Exception as e:
            logger.error(f"Ошибка получения базовой статистики сервера {server_settings.get('name', 'Unknown')}: {e}")
            return None

    async def get_user_traffic_stats_multi(self, user_uuid: str, servers: List[Dict]) -> Dict[str, Dict[str, Any]]:
        """
        Получает статистику трафика для пользователя по всем серверам в multi режиме
        Возвращает словарь {server_id: stats}
        """
        logger.info(f"DEBUG: get_user_traffic_stats_multi вызван для {user_uuid} с {len(servers)} серверами")
        
        all_stats = {}
        
        # Создаем задачи для параллельного получения статистики по всем переданным серверам
        tasks = []
        for server in servers:
            logger.info(f"DEBUG: Подготовка задачи для сервера {server.get('name', 'Unknown')} (ID: {server.get('id')}) - is_location: {server.get('is_location', False)}")
            try:
                task = self._get_single_server_traffic(server, user_uuid)
                tasks.append((server.get('id'), server.get('name'), task))
                logger.info(f"DEBUG: Добавлен сервер {server.get('name')} в задачи")
            except Exception as e:
                logger.warning(f"DEBUG: Пропуск сервера при подготовке задачи: {e}")
        
        logger.info(f"DEBUG: Создано {len(tasks)} задач для серверов (включая основной и локации)")
        
        if not tasks:
            logger.warning(f"Нет серверов для получения трафика пользователя {user_uuid}")
            return {}
        
        # Выполняем все задачи параллельно
        for server_id, server_name, task in tasks:
            try:
                logger.info(f"DEBUG: Выполняем задачу для сервера {server_name}")
                stats = await task
                if stats:
                    all_stats[server_id] = {
                        'server_name': server_name,
                        'stats': stats
                    }
                    logger.info(f"DEBUG: Успешно получена статистика для сервера {server_name}")
                else:
                    all_stats[server_id] = {
                        'server_name': server_name,
                        'stats': None,
                        'error': 'Не удалось получить статистику'
                    }
                    logger.warning(f"DEBUG: Не удалось получить статистику для сервера {server_name}")
            except Exception as e:
                logger.error(f"Ошибка получения трафика для {user_uuid} на сервере {server_name}: {e}")
                all_stats[server_id] = {
                    'server_name': server_name,
                    'stats': None,
                    'error': str(e)
                }
        
        logger.info(f"DEBUG: get_user_traffic_stats_multi завершен, возвращает {len(all_stats)} серверов")
        return all_stats
    
    async def _get_single_server_traffic(self, server: Dict, user_uuid: str) -> Optional[Dict[str, Any]]:
        """
        Вспомогательный метод для получения трафика с одного сервера
        """
        logger.info(f"DEBUG: _get_single_server_traffic вызван для сервера {server.get('name', 'Unknown')} и пользователя {user_uuid}")
        
        try:
            client_api = await self.get_client(server)
            if not client_api:
                logger.warning(f"DEBUG: Не удалось получить клиент API для сервера {server.get('name', 'Unknown')}")
                return None
            
            logger.info(f"DEBUG: Клиент API получен для сервера {server.get('name', 'Unknown')}")
            
            inbound_id = server['inbound_id']
            inbound = await self._find_inbound_by_id(client_api, inbound_id)
            if not inbound:
                logger.warning(f"DEBUG: Не найден inbound {inbound_id} для сервера {server.get('name', 'Unknown')}")
                return None
            
            logger.info(f"DEBUG: Inbound {inbound_id} найден для сервера {server.get('name', 'Unknown')}")
            
            # Ищем клиента по UUID
            search_result = await self._find_client_by_email_or_uuid(client_api, inbound_id, user_uuid)
            client = search_result.client
            if not client:
                logger.warning(f"DEBUG: Клиент {user_uuid} не найден на сервере {server.get('name', 'Unknown')}")
                return None
            
            logger.info(f"DEBUG: Клиент {user_uuid} найден на сервере {server.get('name', 'Unknown')}")
            
            # Получаем статистику клиента
            stats = {
                'uuid': user_uuid,
                'email': getattr(client, 'email', ''),
                'total_gb': getattr(client, 'total_gb', 0),
                'up': getattr(client, 'up', 0),
                'down': getattr(client, 'down', 0),
                'enable': getattr(client, 'enable', False),
                'expiry_time': getattr(client, 'expiry_time', 0),
                'limit_ip': getattr(client, 'limit_ip', 0)
            }
            
            logger.info(f"DEBUG: Базовая статистика клиента: up={stats['up']}, down={stats['down']}, total_gb={stats['total_gb']}")
            
            # Проверяем поле total для лимита трафика
            if hasattr(client, 'total') and getattr(client, 'total', 0) > 0:
                stats['total_gb'] = getattr(client, 'total', 0)
                logger.info(f"DEBUG: Обновлен total_gb из поля total: {stats['total_gb']}")
            
            # Попробуем получить статистику через API
            try:
                logger.info(f"DEBUG: Пытаемся получить статистику через API для {user_uuid}")
                client_stats = await client_api.client.get_traffic_by_id(user_uuid)
                if client_stats:
                    logger.info(f"DEBUG: API вернул статистику: {client_stats}")
                    if isinstance(client_stats, list) and len(client_stats) > 0:
                        # API возвращает список, берем первый элемент
                        client_stat = client_stats[0]
                        if hasattr(client_stat, 'up'):
                            stats['up'] = client_stat.up
                        if hasattr(client_stat, 'down'):
                            stats['down'] = client_stat.down
                        if hasattr(client_stat, 'total_gb'):
                            stats['total_gb'] = client_stat.total_gb
                        logger.info(f"DEBUG: Обновлена статистика из API (список): up={stats['up']}, down={stats['down']}")
                    else:
                        # API возвращает объект напрямую
                        if hasattr(client_stats, 'up'):
                            stats['up'] = client_stats.up
                        if hasattr(client_stats, 'down'):
                            stats['down'] = client_stats.down
                        if hasattr(client_stats, 'total_gb'):
                            stats['total_gb'] = client_stats.total_gb
                        logger.info(f"DEBUG: Обновлена статистика из API (объект): up={stats['up']}, down={stats['down']}")
                else:
                    logger.info(f"DEBUG: API не вернул статистику")
            except Exception as e:
                logger.debug(f"Не удалось получить статистику через API для {user_uuid} на сервере {server.get('name', 'Unknown')}: {e}")
            
            # Вычисляем использованный трафик
            total_used = stats['up'] + stats['down']
            stats['total_used_gb'] = total_used / (1024**3) if total_used > 0 else 0
            stats['up_gb'] = stats['up'] / (1024**3) if stats['up'] > 0 else 0
            stats['down_gb'] = stats['down'] / (1024**3) if stats['down'] > 0 else 0
            
            # Определяем статус использования трафика
            if stats['total_gb'] > 0:
                stats['usage_percent'] = (stats['total_used_gb'] / stats['total_gb']) * 100
                stats['has_traffic_limit'] = True
            else:
                stats['usage_percent'] = 0
                stats['has_traffic_limit'] = False
            
            logger.info(f"DEBUG: Финальная статистика: total_used_gb={stats['total_used_gb']}, usage_percent={stats['usage_percent']}")
            return stats
            
        except Exception as e:
            logger.error(f"Ошибка получения трафика для {user_uuid} на сервере {server.get('name', 'Unknown')}: {e}")
            return None


    async def restart_xray_legacy(self, server_settings: Dict) -> bool:
        """Перезапуск Xray через старые методы (< 2.6.7): server.restartXrayService и аналоги.
        Пробует сначала Python-методы клиента, затем прямой POST на server/restartXrayService.
        """
        try:
            client_api = await self.get_client(server_settings)
            if not client_api:
                return False
            # 1) py3xui объект server
            try:
                srv = getattr(client_api, 'server', None)
                for name in ('restartXrayService', 'restart_xray', 'reload_xray', 'restart'):
                    if srv and hasattr(srv, name):
                        fn = getattr(srv, name)
                        res = await fn()
                        return True if (res is None or res is True) else bool(res)
            except Exception:
                pass
            # 2) Прямой POST на server/restartXrayService
            try:
                import httpx as _httpx
                _url_builder = getattr(client_api.client, "_url", None)
                _cookies = getattr(client_api.client, "cookies", {})
                if callable(_url_builder):
                    url = _url_builder("server/restartXrayService")
                    async with _httpx.AsyncClient(cookies=_cookies, verify=False, follow_redirects=True, timeout=15) as hc:
                        resp = await hc.post(url, headers={"Accept": "application/json"})
                        return resp.status_code == 200
            except Exception:
                pass
            return False
        except Exception:
            return False

    async def restart_xray_panel_api(self, server_settings: Dict) -> bool:
        """Перезапуск Xray через panel/api/server/restartXrayService (>= 2.7.0)."""
        try:
            client_api = await self.get_client(server_settings)
            if not client_api:
                return False
            try:
                import httpx as _httpx
                _url_builder = getattr(client_api.client, "_url", None)
                _cookies = getattr(client_api.client, "cookies", {})
                if callable(_url_builder):
                    url = _url_builder("panel/api/server/restartXrayService")
                    async with _httpx.AsyncClient(cookies=_cookies, verify=False, follow_redirects=True, timeout=15) as hc:
                        resp = await hc.post(url, headers={"Accept": "application/json"})
                        return resp.status_code == 200
            except Exception:
                pass
            return False
        except Exception:
            return False


    async def delete_depleted_clients(self, server_settings: Dict, all_inbounds: bool = False) -> bool:
        """Удаляет клиентов с исчерпанным лимитом/сроком через API delDepletedClients.
        Если all_inbounds=True — передаём -1, иначе используем inbound_id из настроек.
        Возвращает True при успехе.
        """
        try:
            client_api = await self.get_client(server_settings)
            if not client_api:
                return False
            target_id = -1 if all_inbounds else int(server_settings.get('inbound_id') or -1)
            # 1) Пытаемся вызвать метод клиента, если существует
            try:
                if hasattr(client_api.inbound, 'del_depleted_clients'):
                    res = await client_api.inbound.del_depleted_clients(target_id)
                    return True if (res is None or res is True) else bool(res)
                if hasattr(client_api.inbound, 'delDepletedClients'):
                    res = await client_api.inbound.delDepletedClients(target_id)
                    return True if (res is None or res is True) else bool(res)
            except Exception:
                pass
            # 2) Фолбэк — прямой HTTP вызов panel/api
            try:
                import httpx as _httpx
                _url_builder = getattr(client_api.client, "_url", None)
                _cookies = getattr(client_api.client, "cookies", {})
                if callable(_url_builder):
                    endpoint = f"panel/api/inbounds/delDepletedClients/{target_id}"
                    url = _url_builder(endpoint)
                    async with _httpx.AsyncClient(cookies=_cookies, verify=False, follow_redirects=True, timeout=15) as hc:
                        resp = await hc.post(url, headers={"Accept": "application/json"})
                        return resp.status_code == 200
            except Exception:
                pass
            return False
        except Exception:
            return False

xui_manager_instance = XUIManager()

    