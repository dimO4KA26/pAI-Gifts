"""Общие помощники тестов: образцы ответов, поддельные часы и HTTP-транспорт.

Тесты НЕ ходят в сеть: ответы Thermos подменяются через httpx.MockTransport
на сохранённых образцах настоящих ответов (tests/samples/, без личных данных).
Часы и sleep подменяются, чтобы тесты пауз и повторов шли мгновенно.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Optional

import httpx
import pytest

from bot.sources.thermos import ThermosSource

SAMPLES_DIR = Path(__file__).parent / "samples"


def load_sample(name: str) -> Any:
    """Прочитать образец ответа из tests/samples/."""
    return json.loads((SAMPLES_DIR / name).read_text(encoding="utf-8"))


class FakeClock:
    """Поддельные часы: sleep не ждёт по-настоящему, а двигает время вперёд."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def advance(self, seconds: float) -> None:
        self.now += seconds


class RecordingTransport:
    """HTTP-транспорт для тестов: запоминает запросы, отдаёт заготовленные ответы.

    responses — список функций (request -> httpx.Response) либо готовых
    httpx.Response, выдаются по очереди; последний элемент повторяется,
    если запросов больше, чем ответов.
    """

    def __init__(
        self, responses: list[httpx.Response | Callable[[httpx.Request], httpx.Response]]
    ) -> None:
        assert responses, "нужен хотя бы один ответ"
        self._responses = responses
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        index = min(len(self.requests), len(self._responses) - 1)
        self.requests.append(request)
        item = self._responses[index]
        if callable(item):
            return item(request)
        return item

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


def json_response(
    data: Any, status: int = 200, headers: Optional[dict[str, str]] = None
) -> httpx.Response:
    return httpx.Response(status, json=data, headers=headers)


def make_source(
    responses: list[httpx.Response | Callable[[httpx.Request], httpx.Response]],
    *,
    clock: Optional[FakeClock] = None,
    **kwargs: Any,
) -> tuple[ThermosSource, RecordingTransport, FakeClock]:
    """Собрать ThermosSource с поддельным транспортом и часами (без сети)."""
    fake_clock = clock if clock is not None else FakeClock()
    recording = RecordingTransport(responses)
    client = httpx.Client(transport=recording.transport())
    source = ThermosSource(
        client=client,
        clock=fake_clock.clock,
        sleep=fake_clock.sleep,
        **kwargs,
    )
    return source, recording, fake_clock


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock()
