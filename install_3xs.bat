@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul

echo.
echo === Установщик для ПК 3XUIStore ===
echo Этот скрипт создаст виртуальные окружения и установит зависимости.
echo.

rem Check Python availability
where python >nul 2>nul
if errorlevel 1 (
    echo [ОШИБКА] Python не найден в PATH. Установите Python 3 и запустите скрипт заново.
    exit /b 1
)

rem Create root venv (bot)
if not exist "venv\Scripts\python.exe" (
    echo Создаю виртуальное окружение для бота...
    python -m venv venv
)

echo Обновляю pip в окружении бота...
call "venv\Scripts\python.exe" -m pip install --upgrade pip
echo Устанавливаю зависимости для бота...
call "venv\Scripts\pip.exe" install -r service\requirements.txt

rem Create web_admin venv
if not exist "web_admin\venv\Scripts\python.exe" (
    echo Создаю виртуальное окружение для web_admin...
    python -m venv web_admin\venv
)

echo Обновляю pip в окружении web_admin...
call "web_admin\venv\Scripts\python.exe" -m pip install --upgrade pip
echo Устанавливаю зависимости для web_admin...
call "web_admin\venv\Scripts\pip.exe" install -r service\requirements.txt

rem Create xuiweb venv
if not exist "xuiweb\venv\Scripts\python.exe" (
    echo Создаю виртуальное окружение для xuiweb...
    python -m venv xuiweb\venv
)

echo Обновляю pip в окружении xuiweb...
call "xuiweb\venv\Scripts\python.exe" -m pip install --upgrade pip
echo Устанавливаю зависимости для xuiweb...
if exist service\xuiweb.txt (
    call "xuiweb\venv\Scripts\pip.exe" install -r service\xuiweb.txt
) else (
    rem резерв: используем общие зависимости, если файл отсутствует
    call "xuiweb\venv\Scripts\pip.exe" install -r service\requirements.txt
)

echo.
echo === Установка успешно завершена ===
echo Для запуска всех сервисов используйте start.bat
echo.
exit /b 0


