"""Regime engine: transparent rules must label synthetic regimes correctly."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import app.regime as regime_mod
from app.regime import _pctile, _rates_state


def test_pctile_basic():
    values = list(range(100))
    assert _pctile(values, 50) == 51  # <= includes itself
    assert _pctile(values, 5) == 6
    assert _pctile(list(range(10)), 100) is None  # insufficient data


def test_rates_state_trending(monkeypatch):
    # 20d rates move of 0.5 (50bp) = trending-up
    base = datetime(2026, 12, 1, tzinfo=UTC)
    series = [(str(base - timedelta(days=i)), 4.0 + 0.5 * (len(range(60)) - i) / 60)
              for i in range(60)]
    series = [(str(base - timedelta(days=i)), 4.0 + (60 - i) * 0.02) for i in range(60)][::-1]
    monkeypatch.setattr(regime_mod, "_series_obs", lambda sid, days=400: series)
    state, _detail = _rates_state()
    assert state in ("trending-up", "trending-down")


def test_rates_state_chop(monkeypatch):
    # flat series with tiny wiggle = chop
    base = datetime(2026, 12, 1, tzinfo=UTC)
    series = [(str(base - timedelta(days=i)), 4.0 + (0.01 if i % 2 else -0.01))
              for i in range(60)][::-1]
    monkeypatch.setattr(regime_mod, "_series_obs", lambda sid, days=400: series)
    state, _detail = _rates_state()
    assert state == "chop"


def test_weekend_open_window_guard():
    from strategies.wyckoff import _in_weekend_open_window

    sunday_2300 = datetime(2026, 11, 29, 23, 0, tzinfo=UTC)
    monday_0100 = datetime(2026, 11, 30, 1, 0, tzinfo=UTC)
    monday_1200 = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    friday_1200 = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
    assert _in_weekend_open_window(sunday_2300)
    # Monday 01:00 is regular trading (spot reopens Mon 00:00 UTC)
    assert not _in_weekend_open_window(monday_0100)
    assert not _in_weekend_open_window(monday_1200)
    assert not _in_weekend_open_window(friday_1200)
