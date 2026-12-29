"""Собственные ошибки слоя логики (services).

Отличаются от ошибок источников (bot/sources/exceptions.py): здесь это ошибки
того, что ЧЕЛОВЕК написал команду в неверном формате. Ловятся внутри services
и превращаются в понятный текст ответа, до traceback дело не доходит.
"""

from __future__ import annotations


class SearchCommandError(ValueError):
    """Команда (/search, /models) написана в неверном формате или в ней ошибка."""
