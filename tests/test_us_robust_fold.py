"""us_robust_fold 的分年度收益合成与降级行为测试。"""
from __future__ import annotations

import datetime
import math
from types import SimpleNamespace

import pytest

from metrics.us_robust import evaluate as baseline_evaluate
from metrics.us_robust_fold import evaluate, fold_returns_from_strategy, yearly_returns_pct


def _stats():
    return {
        'mdd': 8.0,
        'total_return_pct': 60.0,
        'years': 2.0,
        'total_trades': 40,
        'sharpe': 1.8,
        'calmar': 3.75,
        'profit_factor': 1.8,
        'monthly_win_rate': 0.60,
    }


def _strat(monthly):
    return SimpleNamespace(
        analyzers=SimpleNamespace(
            getbyname=lambda _name: SimpleNamespace(get_analysis=lambda: dict(monthly))
        )
    )


def _flat_months(year, rate):
    return {'%d-%02d' % (year, month): rate for month in range(1, 13)}


def test_complete_year_is_compounded():
    yearly = yearly_returns_pct(_flat_months(2024, 0.01))
    assert len(yearly) == 1
    assert yearly[0] == pytest.approx((1.01 ** 12 - 1) * 100)


def test_partial_year_is_skipped():
    monthly = _flat_months(2024, 0.01)
    del monthly['2024-12']
    assert yearly_returns_pct(monthly) == []


def test_unparseable_and_nan_entries_are_ignored():
    monthly = _flat_months(2024, 0.01)
    monthly['bad-key'] = 0.5
    monthly['2024-13'] = float('nan')
    yearly = yearly_returns_pct(monthly)
    assert len(yearly) == 1


def test_datetime_keys_are_supported():
    import datetime

    monthly = {datetime.datetime(2024, month, 28): 0.01 for month in range(1, 13)}
    assert len(yearly_returns_pct(monthly)) == 1


def test_fold_returns_from_strategy_handles_missing_analyzers():
    assert fold_returns_from_strategy(None) == []
    assert fold_returns_from_strategy(SimpleNamespace()) == []


def test_score_degrades_to_baseline_without_complete_years():
    stats = _stats()
    strat = _strat({'2024-01': 0.01, '2024-02': 0.02})
    assert evaluate(stats, strat=strat) == baseline_evaluate(stats, strat=strat)


def test_higher_dispersion_scores_lower_with_equal_total_return():
    # 两组都有两个完整年度：一组收益集中在一两年，另一组两年都平稳
    uneven = _flat_months(2023, 0.0)
    uneven.update({'2023-06': 0.50})
    uneven.update(_flat_months(2024, -0.008))
    even = _flat_months(2023, 0.006434)
    even.update(_flat_months(2024, 0.006434))

    score_uneven = evaluate(_stats(), strat=_strat(uneven))
    score_even = evaluate(_stats(), strat=_strat(even))
    assert math.isfinite(score_uneven)
    assert score_even > score_uneven


def test_explicit_fold_stat_wins_over_strategy():
    stats = _stats()
    stats['fold_annual_returns_pct'] = [30.0, 25.0]
    strat = _strat(_flat_months(2024, -0.20))
    assert evaluate(stats, strat=strat) == baseline_evaluate(stats, strat=strat)


def test_input_stats_are_not_mutated():
    stats = _stats()
    evaluate(stats, strat=_strat(_flat_months(2024, 0.01)))
    assert 'fold_annual_returns_pct' not in stats
