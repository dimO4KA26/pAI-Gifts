"""Простая проверка каркаса: проект должен импортироваться без ошибок.

Импорт (import) — это подключение своих папок-модулей.
Если все папки на месте и в них нет ошибок, тест проходит.
"""


def test_project_imports():
    import bot
    import bot.services
    import bot.sources
    import bot.storage
    import bot.telegram

    assert bot is not None
    assert bot.telegram is not None
    assert bot.services is not None
    assert bot.sources is not None
    assert bot.storage is not None
