"""分组交叉验证的判定与容错测试。"""
from __future__ import annotations

import pytest

from common.pool_validation import (
    STATUS_DEGRADED,
    STATUS_ERROR,
    STATUS_IMPROVED,
    STATUS_NEUTRAL,
    ValidationThresholds,
    format_report,
    run_group_validation,
)


def _runner_from(mapping, calls=None):
    """构造一个按 (分组名) 返回固定指标的假回测器。"""
    def runner(symbols, params):
        key = (tuple(symbols), params.get('tag'))
        if calls is not None:
            calls.append(key)
        return dict(mapping[key])
    return runner


def test_both_metrics_better_is_improved():
    groups = {'g1': ['A']}
    runner = _runner_from({
        (('A',), 'on'): {'total_return_pct': 40.0, 'mdd': 20.0},
        (('A',), 'off'): {'total_return_pct': 30.0, 'mdd': 30.0},
    })
    report = run_group_validation(groups, runner, {'tag': 'on'}, {'tag': 'off'})
    assert report.groups[0].status == STATUS_IMPROVED
    assert report.groups[0].return_delta == pytest.approx(10.0)
    assert report.groups[0].drawdown_delta == pytest.approx(-10.0)
    assert report.passed is True


def test_return_drop_beyond_threshold_is_degraded():
    groups = {'g1': ['A']}
    runner = _runner_from({
        (('A',), 'on'): {'total_return_pct': 20.0, 'mdd': 25.0},
        (('A',), 'off'): {'total_return_pct': 30.0, 'mdd': 25.0},
    })
    report = run_group_validation(groups, runner, {'tag': 'on'}, {'tag': 'off'})
    assert report.groups[0].status == STATUS_DEGRADED
    assert report.passed is False


def test_drawdown_worsen_beyond_threshold_is_degraded():
    groups = {'g1': ['A']}
    runner = _runner_from({
        (('A',), 'on'): {'total_return_pct': 30.0, 'mdd': 45.0},
        (('A',), 'off'): {'total_return_pct': 30.0, 'mdd': 20.0},
    })
    report = run_group_validation(groups, runner, {'tag': 'on'}, {'tag': 'off'})
    assert report.groups[0].status == STATUS_DEGRADED


def test_small_changes_are_neutral():
    groups = {'g1': ['A']}
    runner = _runner_from({
        (('A',), 'on'): {'total_return_pct': 30.5, 'mdd': 22.0},
        (('A',), 'off'): {'total_return_pct': 30.0, 'mdd': 20.0},
    })
    report = run_group_validation(groups, runner, {'tag': 'on'}, {'tag': 'off'})
    assert report.groups[0].status == STATUS_NEUTRAL
    assert report.passed is True


def test_fraction_metrics_are_scaled_to_percentage_points():
    # get_performance_metrics 口径：annual_return / max_drawdown 是小数
    groups = {'g1': ['A']}
    runner = _runner_from({
        (('A',), 'on'): {'annual_return': 0.30, 'max_drawdown': 0.20},
        (('A',), 'off'): {'annual_return': 0.20, 'max_drawdown': 0.30},
    })
    report = run_group_validation(groups, runner, {'tag': 'on'}, {'tag': 'off'})
    assert report.groups[0].return_delta == pytest.approx(10.0)
    assert report.groups[0].drawdown_delta == pytest.approx(-10.0)
    assert report.groups[0].status == STATUS_IMPROVED


def test_runner_exception_is_isolated_per_group():
    groups = {'bad': ['A'], 'good': ['B']}

    def runner(symbols, params):
        if symbols == ['A']:
            raise RuntimeError('data missing')
        return {'total_return_pct': 10.0, 'mdd': 10.0}

    report = run_group_validation(groups, runner, {'tag': 'on'}, {'tag': 'off'})
    assert report.groups[0].status == STATUS_ERROR
    assert 'data missing' in report.groups[0].reason
    assert report.groups[1].status == STATUS_NEUTRAL
    assert report.passed is False  # 有分组无法评估时结论视为不通过


def test_missing_metrics_mark_error():
    groups = {'g1': ['A']}
    runner = _runner_from({
        (('A',), 'on'): {'sharpe': 1.0},
        (('A',), 'off'): {'total_return_pct': 10.0, 'mdd': 10.0},
    })
    report = run_group_validation(groups, runner, {'tag': 'on'}, {'tag': 'off'})
    assert report.groups[0].status == STATUS_ERROR
    assert '候选参数' in report.groups[0].reason


def test_empty_group_is_error():
    report = run_group_validation({'empty': []}, lambda s, p: {}, {'tag': 'on'}, {'tag': 'off'})
    assert report.groups[0].status == STATUS_ERROR
    assert report.passed is False


def test_majority_rule_allows_one_degraded_group():
    groups = {'a': ['A'], 'b': ['B'], 'c': ['C']}
    runner = _runner_from({
        (('A',), 'on'): {'total_return_pct': 10.0, 'mdd': 10.0},
        (('A',), 'off'): {'total_return_pct': 10.0, 'mdd': 10.0},
        (('B',), 'on'): {'total_return_pct': 10.0, 'mdd': 10.0},
        (('B',), 'off'): {'total_return_pct': 10.0, 'mdd': 10.0},
        (('C',), 'on'): {'total_return_pct': 1.0, 'mdd': 10.0},
        (('C',), 'off'): {'total_return_pct': 10.0, 'mdd': 10.0},
    })
    report = run_group_validation(groups, runner, {'tag': 'on'}, {'tag': 'off'})
    assert report.degraded_count == 1
    assert report.passed is True


def test_strict_rule_rejects_one_degraded_group():
    groups = {'a': ['A'], 'b': ['B']}
    runner = _runner_from({
        (('A',), 'on'): {'total_return_pct': 10.0, 'mdd': 10.0},
        (('A',), 'off'): {'total_return_pct': 10.0, 'mdd': 10.0},
        (('B',), 'on'): {'total_return_pct': 1.0, 'mdd': 10.0},
        (('B',), 'off'): {'total_return_pct': 10.0, 'mdd': 10.0},
    })
    report = run_group_validation(groups, runner, {'tag': 'on'}, {'tag': 'off'},
                                  thresholds=ValidationThresholds(require_majority=False))
    assert report.passed is False


def test_no_baseline_marks_error():
    groups = {'g1': ['A']}
    runner = _runner_from({(('A',), 'on'): {'total_return_pct': 10.0, 'mdd': 10.0}})
    report = run_group_validation(groups, runner, {'tag': 'on'}, None)
    assert report.groups[0].status == STATUS_ERROR
    assert report.passed is False


def test_runner_receives_symbols_and_params_copy():
    groups = {'g1': ['A', 'B']}
    seen = []
    params = {'tag': 'on', 'level': 3}

    def runner(symbols, kw):
        seen.append((list(symbols), dict(kw)))
        kw['level'] = 99  # 污染传入副本不应影响外层参数
        return {'total_return_pct': 10.0, 'mdd': 10.0}

    run_group_validation(groups, runner, params, params)
    assert seen[0][0] == ['A', 'B']
    assert params == {'tag': 'on', 'level': 3}


def test_format_report_contains_deltas_and_verdict():
    groups = {'g1': ['A']}
    runner = _runner_from({
        (('A',), 'on'): {'total_return_pct': 40.0, 'mdd': 20.0},
        (('A',), 'off'): {'total_return_pct': 30.0, 'mdd': 30.0},
    })
    report = run_group_validation(groups, runner, {'tag': 'on'}, {'tag': 'off'})
    text = format_report(report)
    assert '+10.00pp' in text
    assert '-10.00pp' in text
    assert '结论：通过' in text


def test_format_report_handles_empty_groups():
    report = run_group_validation({}, lambda s, p: {}, {}, {})
    assert format_report(report) == '分组交叉验证：无可用分组'
    assert report.passed is False


def test_logger_receives_one_line_per_group():
    groups = {'g1': ['A'], 'g2': ['B']}
    runner = _runner_from({
        (('A',), 'on'): {'total_return_pct': 40.0, 'mdd': 20.0},
        (('A',), 'off'): {'total_return_pct': 30.0, 'mdd': 30.0},
        (('B',), 'on'): {'total_return_pct': 30.0, 'mdd': 30.0},
        (('B',), 'off'): {'total_return_pct': 30.0, 'mdd': 30.0},
    })
    lines = []
    run_group_validation(groups, runner, {'tag': 'on'}, {'tag': 'off'}, logger=lines.append)
    assert lines == ['[GroupValidation] g1: 改善', '[GroupValidation] g2: 持平']
