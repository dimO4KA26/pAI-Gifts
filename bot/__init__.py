"""Пакет бота pAI-Gifts.

Слои (см. docs/ARCHITECTURE.md): telegram — приём и отправка сообщений,
services — логика (разбор команд, доступ, поиск, форматирование), sources —
источники данных (Thermos), storage — база (появится позже).

Точка запуска: bot/main.py — команда «python -m bot.main» или
start.bat / start.sh, которые сами создают окружение и ставят зависимости.
"""
