"""us_robust 的候选变体：补齐分年度稳定性，等待下一轮美股训练自行证明。

与 us_robust 的差别只有一处：从回测结果里自行合成完整自然年度的收益，填进
us_robust 早就预留、但优化器链路从未写入的 ``fold_annual_returns_pct``。
没有完整年度时自动退化为 us_robust，评分与旧指标一致。

这样既不动 us_robust 的既有口径，也不改 optimizer 的打分链路，纯粹作为候选
放进 ``--metric`` 列表里陪跑。
"""

from __future__ import annotations

import math

from metrics.us_robust import evaluate as _baseline_evaluate

# 与 us_robust 同代公式；基座公式换代时同步递增，避免旧 Study 被误续传
METRIC_VERSION = 2

# 一个自然年度至少要有这么多个月的收益，才计入分年度样本；残年不计，避免半年行情冒充全年
COMPLETE_YEAR_MIN_MONTHS = 12


def _year_of(key):
    """从月度收益键里取出公历年，兼容 datetime 与 '2026-01' 之类的字符串。"""
    if hasattr(key, 'year'):
        try:
            return int(key.year)
        except (TypeError, ValueError):
            pass
    digits = ''.join(character for character in str(key) if character.isdigit())
    if len(digits) >= 4:
        try:
            return int(digits[:4])
        except ValueError:
            return None
    return None


def yearly_returns_pct(monthly_returns) -> list:
    """把月度收益按自然年度复利合成百分比年收益；不足十二个月的年度跳过。"""
    grouped = {}
    for key, value in (monthly_returns or {}).items():
        try:
            rate = float(value)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(rate):
            continue
        year = _year_of(key)
        if year is None:
            continue
        grouped.setdefault(year, []).append(rate)

    yearly = []
    for year in sorted(grouped):
        rates = grouped[year]
        if len(rates) < COMPLETE_YEAR_MIN_MONTHS:
            continue
        product = 1.0
        for rate in rates:
            product *= 1.0 + rate
        yearly.append((product - 1.0) * 100.0)
    return yearly


def fold_returns_from_strategy(strat) -> list:
    """从策略对象的月度收益分析器里取出分年度收益；任何异常都返回空列表。"""
    if strat is None:
        return []
    try:
        analyzer = strat.analyzers.getbyname('timereturn_monthly')
        monthly_returns = analyzer.get_analysis() or {}
        return yearly_returns_pct(monthly_returns)
    except Exception:
        return []


def evaluate(stats, strat=None, args=None) -> float:
    """在补齐分年度收益后直接委托 us_robust 打分，其余逻辑完全复用。"""
    merged = dict(stats) if isinstance(stats, dict) else {}
    if not merged.get('fold_annual_returns_pct'):
        folds = fold_returns_from_strategy(strat)
        if folds:
            merged['fold_annual_returns_pct'] = folds
    return _baseline_evaluate(merged, strat=strat, args=args)
