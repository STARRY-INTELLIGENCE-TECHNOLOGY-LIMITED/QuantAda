"""重新训练触发判定的边界测试。"""
from __future__ import annotations

import math

import pandas as pd
import pytest

from common.retrain_trigger import (
    RetrainThresholds,
    evaluate_retrain_need,
    format_message,
    monthly_returns_from_equity,
    push_retrain_advice,
)


def _flat(months, rate):
    return [rate] * months


def test_insufficient_history_never_triggers():
    decision = evaluate_retrain_need(_flat(6, -0.05), months_since_last_train=12)
    assert decision.needed is False
    assert decision.metrics['history_months'] == 6


def test_healthy_history_does_not_trigger():
    decision = evaluate_retrain_need(_flat(24, 0.02), months_since_last_train=12)
    assert decision.needed is False
    assert decision.metrics['long_calmar'] > 1.0


def test_long_bad_and_short_loss_triggers():
    # 前 6 个月小赚，后 6 个月连续亏损：滚动卡玛低、回撤大、近半年为负
    returns = _flat(6, 0.01) + _flat(6, -0.06)
    decision = evaluate_retrain_need(returns, months_since_last_train=12)
    assert decision.needed is True
    assert 'calmar' in decision.triggered_by or 'drawdown' in decision.triggered_by
    assert 'short_loss' in decision.triggered_by


def test_long_bad_but_short_positive_does_not_trigger():
    # 回撤已经很大，但近半年在赚钱：此时重训等于追涨杀跌
    returns = _flat(12, -0.02) + _flat(6, 0.05)
    decision = evaluate_retrain_need(returns, months_since_last_train=12)
    assert decision.needed is False


def test_cooldown_blocks_trigger():
    returns = _flat(6, 0.01) + _flat(6, -0.06)
    decision = evaluate_retrain_need(returns, months_since_last_train=2)
    assert decision.needed is False
    assert any('冷却期' in reason for reason in decision.reasons)


def test_missing_last_train_month_blocks_trigger():
    returns = _flat(6, 0.01) + _flat(6, -0.06)
    decision = evaluate_retrain_need(returns, months_since_last_train=None)
    assert decision.needed is False


def test_custom_thresholds_are_respected():
    returns = _flat(6, 0.01) + _flat(6, -0.03)
    strict = RetrainThresholds(calmar_floor=5.0, drawdown_ceiling=0.01)
    decision = evaluate_retrain_need(returns, months_since_last_train=12, thresholds=strict)
    assert decision.needed is True


def test_empty_input_is_safe():
    decision = evaluate_retrain_need([], months_since_last_train=12)
    assert decision.needed is False
    assert decision.metrics['history_months'] == 0.0


def test_nan_values_are_ignored():
    returns = [0.01, float('nan'), 0.02] * 8
    decision = evaluate_retrain_need(returns, months_since_last_train=12)
    assert math.isfinite(decision.metrics['long_calmar'])


def test_monthly_returns_from_equity_requires_datetime_index():
    assert monthly_returns_from_equity([1.0, 1.1, 1.2]) == []
    index = pd.date_range('2025-01-01', periods=4, freq='MS')
    equity = pd.Series([1.0, 1.1, 1.05, 1.2], index=index)
    returns = monthly_returns_from_equity(equity)
    assert len(returns) == 3
    assert returns[0] == pytest.approx(0.1)


def test_format_message_marks_when_needed():
    returns = _flat(6, 0.01) + _flat(6, -0.06)
    decision = evaluate_retrain_need(returns, months_since_last_train=12)
    text = format_message(decision, '测试策略')
    assert text.startswith('【建议重新训练】')
    assert '判据' in text


def test_format_message_marks_when_not_needed():
    decision = evaluate_retrain_need(_flat(24, 0.02), months_since_last_train=12)
    text = format_message(decision)
    assert text.startswith('【暂不需要重训】')


class _RecordingAlarm:
    def __init__(self):
        self.calls = []

    def push_text(self, content, level='INFO'):
        self.calls.append((content, level))
        return True


def test_push_uses_injected_alarm():
    returns = _flat(6, 0.01) + _flat(6, -0.06)
    decision = evaluate_retrain_need(returns, months_since_last_train=12)
    alarm = _RecordingAlarm()
    assert push_retrain_advice(decision, '测试策略', alarm=alarm) is True
    assert len(alarm.calls) == 1
    assert alarm.calls[0][1] == 'WARN'


def test_push_failure_is_not_raised():
    class _BrokenAlarm:
        def push_text(self, content, level='INFO'):
            raise RuntimeError('webhook down')

    decision = evaluate_retrain_need(_flat(24, 0.02), months_since_last_train=12)
    assert push_retrain_advice(decision, '测试策略', alarm=_BrokenAlarm()) is False


def test_short_calmar_window_still_computes_real_calmar():
    # 长窗口只取 6 个月时曾被 min_history_months 误挡，卡玛记 0 导致必然触发
    returns = [0.10, 0.10, 0.10, -0.01, -0.01, -0.01] * 2
    thresholds = RetrainThresholds(calmar_window_months=6, short_window_months=2)
    decision = evaluate_retrain_need(returns, months_since_last_train=12, thresholds=thresholds)
    assert decision.metrics['long_calmar'] > 1.0
    assert decision.needed is False


def test_zero_calmar_window_does_not_use_whole_series():
    # values[-0:] 会退化成整段序列；窗口必须按 1 个月处理
    returns = _flat(11, -0.05) + [0.10]
    thresholds = RetrainThresholds(calmar_window_months=0)
    decision = evaluate_retrain_need(returns, months_since_last_train=12, thresholds=thresholds)
    assert decision.metrics['long_return_pct'] == pytest.approx(10.0)


def test_non_numeric_entries_are_skipped():
    returns = [0.01, None, 'bad', 0.02, float('inf')] * 4
    decision = evaluate_retrain_need(returns, months_since_last_train=12)
    assert decision.metrics['history_months'] == 8.0
