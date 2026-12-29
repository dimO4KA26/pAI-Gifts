#!/usr/bin/env bash
# Запуск бота pAI-Gifts на Linux/macOS: создаёт виртуальное окружение,
# ставит зависимости из requirements.txt и запускает python -m bot.main.
set -euo pipefail

cd "$(dirname "$0")"

# Выбираем интерпретатор: python3 или python.
if command -v python3 >/dev/null 2>&1; then
  PYTHON=python3
else
  PYTHON=python
fi

# Нужен Python 3.11 или новее.
if ! "$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
  echo "Нужен Python 3.11 или новее, а '$PYTHON' — старая версия:"
  "$PYTHON" --version || true
  echo "Установите Python 3.11+ (https://www.python.org/downloads/) и запустите скрипт снова."
  exit 1
fi

# Виртуальное окружение: создаём при первом запуске.
if [ ! -d .venv ]; then
  echo "Создаю виртуальное окружение .venv (первый запуск)..."
  "$PYTHON" -m venv .venv
fi

# Активируем окружение и ставим/обновляем зависимости.
# shellcheck disable=SC1091
source .venv/bin/activate
if ! python -m pip install --quiet -r requirements.txt; then
  echo "Не удалось установить зависимости из requirements.txt."
  echo "Проверьте интернет (при первом запуске он нужен) и запустите скрипт снова."
  exit 1
fi

# Напоминалка про настройки (бот без .env сам напечатает инструкцию).
if [ ! -f .env ] && [ -f .env.example ]; then
  echo "Подсказка: файла .env нет. Скопируйте .env.example в .env и впишите BOT_TOKEN и OWNER_ID."
fi

exec python -m bot.main
