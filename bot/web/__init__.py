"""Веб-слой Mini App: aiohttp-сервер, проверка initData и JSON API.

Слой только принимает HTTP-запросы и отдаёт JSON. Логика — в bot/services
(GiftService, DealService, FilterService, NotificationService), хранилище —
в bot/storage (FilterStorage). Сюда не относятся ни sources, ни Telegram-
отправка сообщений. Импорт aiohttp разрешён только в bot/web и bot/telegram-
совместимых местах (см. tests/test_architecture.py).
"""
