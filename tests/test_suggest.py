"""Проверки подсказок похожих названий (difflib) — задача 4."""

from bot.services.suggest import suggest_similar

COLLECTIONS = ["Xmas Stocking", "Lol Pop", "Plush Pepe", "Snoop Cigar", "Evil Eye"]


class TestSuggestSimilar:
    def test_typo_in_collection_name(self):
        assert suggest_similar("Xmas Stockin", COLLECTIONS) == ["Xmas Stocking"]

    def test_missing_letter(self):
        assert "Lol Pop" in suggest_similar("Lol Po", COLLECTIONS)

    def test_case_insensitive_exact_is_not_a_suggestion(self):
        # Точное совпадение без учёта регистра — не «похожее название»:
        # подсказка вызывается только когда точного совпадения нет
        # (маршрутизатор сначала ищет точное, см. тесты GiftService).
        assert suggest_similar("xmas stocking", COLLECTIONS) == []

    def test_limit_three(self):
        candidates = ["Aaa One", "Aaa Two", "Aaa Three", "Aaa Four", "Zzz"]
        result = suggest_similar("Aaa Onx", candidates)
        assert len(result) <= 3

    def test_no_match_returns_empty(self):
        assert suggest_similar("zzzzzzzz", COLLECTIONS) == []

    def test_empty_candidates(self):
        assert suggest_similar("Xmas", []) == []

    def test_empty_value(self):
        assert suggest_similar("", COLLECTIONS) == []

    def test_exact_match_excluded(self):
        # Точное совпадение (без учёта регистра) не «похоже название»:
        # подсказка вызывается только когда точного совпадения нет.
        assert suggest_similar("lol pop", COLLECTIONS) == []

    def test_short_typo_in_model_name(self):
        assert suggest_similar("Sno", ["Snow", "Rain"]) == ["Snow"]

    def test_preserves_duplicates_original(self):
        result = suggest_similar("Snowy", ["Snow Man", "Snowman"])
        assert result and all(name in ("Snow Man", "Snowman") for name in result)
