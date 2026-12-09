"""重新训练触发判定：按滚动表现判断是否需要重训，并生成推送文案。

判定与推送分离：``evaluate_retrain_need`` 只做纯计算，``push_retrain_advice``
负责发送，便于在测试中替换告警通道。所有阈值均可通过 ``RetrainThresholds`` 覆盖。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

try:  # pandas 只在把净值序列换算成月度收益时需要
    import pandas as pd
except Exception:  # pragma: no cover - 框架其余部分不依赖该模块
    pd = None


@dataclass
class RetrainThresholds:
    """触发阈值。默认值对应「滚动一年明显变差且近半年在亏」。"""

    calmar_window_months: int = 12
    short_window_months: int = 6
    calmar_floor: float = 0.8
    drawdown_ceiling: float = 0.25
    cooldown_months: int = 6
    min_history_months: int = 12


@dataclass
class RetrainDecision:
    """判定结果。``needed`` 为 True 时才建议进入重训流程。"""

    needed: bool
    reasons: List[str] = field(default_factory=list)
    metrics: Dict[str, float] = field(default_factory=dict)
    triggered_by: List[str] = field(default_factory=list)


def _compound(values: Sequence[float]) -> float:
    """把一串收益率复利合成总收益。"""
    product = 1.0
    for value in values:
        product *= 1.0 + float(value)
    return product - 1.0


def _max_drawdown(values: Sequence[float]) -> float:
    """用月度收益推算最大回撤，返回正数。"""
    equity = 1.0
    peak = 1.0
    worst = 0.0
    for value in values:
        equity *= 1.0 + float(value)
        peak = max(peak, equity)
        if peak > 0:
            worst = max(worst, 1.0 - equity / peak)
    return worst


def monthly_returns_from_equity(equity) -> List[float]:
    """把按日净值序列换算成月度收益率列表，缺失值跳过。"""
    if pd is None or equity is None:
        return []
    series = pd.Series(equity).dropna()
    if series.empty:
        return []
    if not isinstance(series.index, pd.DatetimeIndex):
        return []
    # 新版 pandas 用 'ME' 表示月末，旧版只认 'M'，两种都要兼容
    try:
        resampled = series.resample('ME').last()
    except ValueError:
        resampled = series.resample('M').last()
    monthly = resampled.pct_change().dropna()
    return [float(value) for value in monthly.tolist() if math.isfinite(float(value))]


def evaluate_retrain_need(
    monthly_returns: Sequence[float],
    months_since_last_train: Optional[int],
    thresholds: Optional[RetrainThresholds] = None,
) -> RetrainDecision:
    """按滚动表现判断是否需要重训。

    触发条件为「长期变差 且 短期在亏 且 过了冷却期」，三条同时满足才算触发：
    1. 长期变差：滚动卡玛低于阈值，或滚动最大回撤超过上限；
    2. 短期在亏：近半年复利收益为负；
    3. 冷却期：距离上次训练不少于 ``cooldown_months`` 个月。

    只看短期回撤就重训等于用近期行情拟合参数，因此长期条件必须同时成立。
    """
    limits = thresholds or RetrainThresholds()
    values = []
    for value in (monthly_returns or []):
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            values.append(number)
    metrics = {'history_months': float(len(values))}

    # 窗口长度必须为正，否则 ``values[-0:]`` 会退化成整段序列
    long_window = max(1, int(limits.calmar_window_months))
    short_window = max(1, int(limits.short_window_months))
    long_values = values[-long_window:] if values else []
    short_values = values[-short_window:] if values else []

    # 总历史不足时前面已提前返回，这里只要窗口非空就应当计算，
    # 不能用 min_history_months 再挡一次，否则短窗口配置会把卡玛静默记成 0 并误触发
    if long_values:
        long_return = _compound(long_values)
        long_mdd = _max_drawdown(long_values)
        annual_proxy = long_return * (12.0 / len(long_values))
        metrics['long_return_pct'] = long_return * 100.0
        metrics['long_drawdown_pct'] = long_mdd * 100.0
        metrics['long_calmar'] = (annual_proxy / long_mdd) if long_mdd > 0 else (
            99.0 if annual_proxy > 0 else 0.0)
    else:
        long_return = 0.0
        long_mdd = 0.0
        metrics['long_return_pct'] = 0.0
        metrics['long_drawdown_pct'] = 0.0
        metrics['long_calmar'] = 0.0

    short_return = _compound(short_values) if short_values else 0.0
    metrics['short_return_pct'] = short_return * 100.0

    reasons: List[str] = []
    triggered: List[str] = []

    if len(values) < limits.min_history_months:
        reasons.append('历史不足 %d 个月，不判定' % limits.min_history_months)
        return RetrainDecision(False, reasons, metrics, triggered)

    long_bad = False
    if metrics['long_calmar'] < limits.calmar_floor:
        long_bad = True
        triggered.append('calmar')
        reasons.append('滚动 %d 个月卡玛 %.2f 低于 %.2f'
                       % (len(long_values), metrics['long_calmar'], limits.calmar_floor))
    if metrics['long_drawdown_pct'] > limits.drawdown_ceiling * 100.0:
        long_bad = True
        triggered.append('drawdown')
        reasons.append('滚动 %d 个月最大回撤 %.1f%% 超过 %.0f%%'
                       % (len(long_values), metrics['long_drawdown_pct'],
                          limits.drawdown_ceiling * 100.0))

    short_bad = short_return < 0.0
    if short_bad:
        triggered.append('short_loss')
        reasons.append('近 %d 个月收益 %.2f%%' % (len(short_values), short_return * 100.0))
    else:
        reasons.append('近 %d 个月收益 %.2f%%，短期未亏损' % (len(short_values), short_return * 100.0))

    if months_since_last_train is None:
        cooled = False
        reasons.append('缺少上次训练时间，按冷却期未满处理')
    else:
        cooled = months_since_last_train >= limits.cooldown_months
        if not cooled:
            reasons.append('距上次训练仅 %d 个月，未满 %d 个月冷却期'
                           % (months_since_last_train, limits.cooldown_months))

    needed = bool(long_bad and short_bad and cooled)
    if not needed:
        reasons.append('不满足「长期变差 + 短期在亏 + 冷却期满」的联合条件')
    return RetrainDecision(needed, reasons, metrics, triggered)


def format_message(decision: RetrainDecision, strategy: str = '') -> str:
    """生成推送正文，触发时在首行明确标记。"""
    head = '【建议重新训练】' if decision.needed else '【暂不需要重训】'
    lines = ['%s %s' % (head, strategy) if strategy else head]
    for key, label in (('long_calmar', '滚动卡玛'),
                       ('long_drawdown_pct', '滚动回撤%'),
                       ('short_return_pct', '近半年收益%'),
                       ('long_return_pct', '滚动收益%')):
        if key in decision.metrics:
            value = decision.metrics[key]
            if key == 'long_calmar' and value >= 99.0:
                lines.append('%s: 无回撤' % label)
            else:
                lines.append('%s: %.2f' % (label, value))
    lines.append('判据: ' + '；'.join(decision.reasons))
    return '\n'.join(lines)


def push_retrain_advice(
    decision: RetrainDecision,
    strategy: str = '',
    alarm=None,
) -> bool:
    """把判定结果推送到告警通道。未注入通道时使用框架默认告警管理器。"""
    try:
        if alarm is None:
            from alarms.manager import AlarmManager

            alarm = AlarmManager()
        level = 'WARN' if decision.needed else 'INFO'
        alarm.push_text(format_message(decision, strategy), level=level)
        return True
    except Exception:
        return False


def check_and_push(
    monthly_returns: Sequence[float],
    months_since_last_train: Optional[int],
    strategy: str = '',
    thresholds: Optional[RetrainThresholds] = None,
    alarm=None,
) -> RetrainDecision:
    """每日任务的单行入口：判定 + 推送，返回判定结果供日志记录。"""
    decision = evaluate_retrain_need(monthly_returns, months_since_last_train, thresholds)
    push_retrain_advice(decision, strategy, alarm=alarm)
    return decision
