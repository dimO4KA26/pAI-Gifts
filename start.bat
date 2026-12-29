@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

rem Запуск бота pAI-Gifts на Windows: создаёт виртуальное окружение,
rem ставит зависимости из requirements.txt и запускает python -m bot.main.

rem Выбираем интерпретатор: сначала py-лаунчер, потом python.
set "PYTHON=python"
where py >nul 2>nul
if %errorlevel%==0 set "PYTHON=py"

rem Нужен Python 3.11 или новее.
%PYTHON% -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
if errorlevel 1 (
  echo Нужен Python 3.11 или новее. Установите его с https://www.python.org/downloads/
  echo ^(при установке отметьте галочку Add python.exe to PATH^) и запустите start.bat снова.
  pause
  exit /b 1
)

rem Виртуальное окружение: создаём при первом запуске.
if not exist .venv (
  echo Создаю виртуальное окружение .venv ^(первый запуск^)...
  %PYTHON% -m venv .venv
)

call .venv\Scripts\activate.bat
python -m pip install --quiet -r requirements.txt
if errorlevel 1 (
  echo Не удалось установить зависимости из requirements.txt.
  echo Проверьте интернет и запустите start.bat снова.
  pause
  exit /b 1
)

if not exist .env (
  echo Подсказка: файла .env нет. Скопируйте .env.example в .env и впишите BOT_TOKEN и OWNER_ID.
)

python -m bot.main

echo.
echo Бот остановлен.
pause
