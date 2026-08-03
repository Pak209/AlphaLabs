"""Shared test fixtures.

The Polygon news fetcher throttles itself for the free tier (a real
``time.sleep`` between per-symbol requests — see
``live_sources._NEWS_DEFAULT_INTERVAL``). That is correct in production and
pure waste in tests, where a multi-symbol fetch would otherwise burn 15s per
extra symbol on a mocked HTTP layer. Disable it globally; the tests that care
about throttling behavior set the env var themselves.
"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _no_provider_throttle(monkeypatch):
    monkeypatch.setenv("POLYGON_NEWS_MIN_INTERVAL_SEC", "0")
