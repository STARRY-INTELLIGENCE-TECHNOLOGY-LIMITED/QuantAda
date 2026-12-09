"""分组交叉验证：把一套参数放到与训练池无关的独立标的池上复核，判断其迁移性。

本模块只负责编排与判定，不导入 Backtester，也不依赖任何券商或 SDK：
- groups：{分组名: [标的代码, ...]}，由调用方提供（选股器里的 validation_groups 即可）。
- runner：注入的回测函数，签名 runner(symbols, params) -> dict，返回指标字典。

因此任意策略、任意选股器都能复用同一套判定口径，且完全不经过 optimizer 的搜索流程。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional


# 收益指标候选键及其到百分点的换算系数；兼容 optimizer stats 与 get_performance_metrics 两套口径
_RETURN_KEYS = (
    ('annual_return_pct', 1.0),
    ('total_return_pct', 1.0),
    ('annual_return', 100.0),
    ('total_return', 100.0),
)
_DRAWDOWN_KEYS = (
    ('max_drawdown_pct', 1.0),
    ('mdd', 1.0),
    ('max_drawdown', 100.0),
    ('drawdown', 100.0),
)

STATUS_IMPROVED = 'improved'
STATUS_NEUTRAL = 'neutral'
STATUS_DEGRADED = 'degraded'
STATUS_ERROR = 'error'

_STATUS_TEXT = {
    STATUS_IMPROVED: '改善',
    STATUS_NEUTRAL: '持平',
    STATUS_DEGRADED: '退化',
    STATUS_ERROR: '无法评估',
}


@dataclass
class ValidationThresholds:
    """判定阈值，单位统一为百分点。"""

    max_return_drop_pct: float = 5.0       # 收益相对基线允许的下滑幅度
    max_drawdown_worsen_pct: float = 5.0   # 回撤相对基线允许的扩大幅度
    require_majority: bool = True          # True 表示多数分组不退化即通过，False 表示要求全部分组


@dataclass
class GroupResult:
    """单个分组的复核结果。"""

    name: str
    symbols: List[str]
    status: str
    return_delta: float = 0.0      # 候选减去基线的收益变化，正数代表更好
    drawdown_delta: float = 0.0    # 候选减去基线的回撤变化，正数代表回撤扩大
    candidate: Dict[str, float] = field(default_factory=dict)
    baseline: Dict[str, float] = field(default_factory=dict)
    reason: str = ''


@dataclass
class ValidationReport:
    """整体复核报告。"""

    groups: List[GroupResult]
    passed: bool
    summary: str

    @property
    def improved_count(self) -> int:
        return sum(1 for g in self.groups if g.status == STATUS_IMPROVED)

    @property
    def degraded_count(self) -> int:
        return sum(1 for g in self.groups if g.status == STATUS_DEGRADED)

    @property
    def error_count(self) -> int:
        return sum(1 for g in self.groups if g.status == STATUS_ERROR)


def _read_metric(metrics, candidates) -> Optional[float]:
    """按候选键顺序读取第一个有效数值，并按换算系数折算为百分点。"""
    if not isinstance(metrics, dict):
        return None
    for key, scale in candidates:
        if key not in metrics:
            continue
        try:
            value = float(metrics[key])
        except (TypeError, ValueError):
            continue
        if value != value:  # NaN
            continue
        return value * scale
    return None


def _read_returns(metrics):
    """返回 (收益百分点, 回撤百分点)；缺失项为 None，回撤统一取绝对值。"""
    ret = _read_metric(metrics, _RETURN_KEYS)
    mdd = _read_metric(metrics, _DRAWDOWN_KEYS)
    if mdd is not None:
        mdd = abs(mdd)
    return ret, mdd


def _classify(return_delta, drawdown_delta, thresholds) -> str:
    """按收益与回撤的变化方向给出分组状态。"""
    if return_delta < -thresholds.max_return_drop_pct:
        return STATUS_DEGRADED
    if drawdown_delta > thresholds.max_drawdown_worsen_pct:
        return STATUS_DEGRADED
    if return_delta > 0 and drawdown_delta <= 0:
        return STATUS_IMPROVED
    return STATUS_NEUTRAL


def run_group_validation(groups: Dict[str, List[str]],
                         runner: Callable[[List[str], Dict], Dict],
                         candidate_params: Dict,
                         baseline_params: Optional[Dict] = None,
                         thresholds: Optional[ValidationThresholds] = None,
                         logger: Optional[Callable] = None) -> ValidationReport:
    """逐组回测候选参数与基线参数，并给出整体结论。

    baseline_params 为空时只跑候选参数：此时无法计算变化幅度，全部分组记为无法评估。
    """
    thresholds = thresholds or ValidationThresholds()
    candidate_params = candidate_params or {}
    results: List[GroupResult] = []

    for name, symbols in (groups or {}).items():
        symbols = list(symbols or [])
        if not symbols:
            results.append(GroupResult(name=name, symbols=symbols, status=STATUS_ERROR,
                                       reason='空标的池'))
            continue

        try:
            candidate = runner(symbols, dict(candidate_params)) or {}
            baseline = (runner(symbols, dict(baseline_params)) or {}) if baseline_params is not None else {}
        except Exception as exc:  # 单组失败不影响其他分组
            results.append(GroupResult(name=name, symbols=symbols, status=STATUS_ERROR,
                                       reason='回测异常: %s' % exc))
            continue

        cand_ret, cand_mdd = _read_returns(candidate)
        base_ret, base_mdd = _read_returns(baseline)
        if cand_ret is None or cand_mdd is None:
            results.append(GroupResult(name=name, symbols=symbols, status=STATUS_ERROR,
                                       reason='候选参数缺少收益或回撤指标'))
            continue
        if base_ret is None or base_mdd is None:
            results.append(GroupResult(name=name, symbols=symbols, status=STATUS_ERROR,
                                       reason='基线参数缺少收益或回撤指标'))
            continue

        return_delta = cand_ret - base_ret
        drawdown_delta = cand_mdd - base_mdd
        status = _classify(return_delta, drawdown_delta, thresholds)
        results.append(GroupResult(
            name=name,
            symbols=symbols,
            status=status,
            return_delta=return_delta,
            drawdown_delta=drawdown_delta,
            candidate={'return_pct': cand_ret, 'drawdown_pct': cand_mdd},
            baseline={'return_pct': base_ret, 'drawdown_pct': base_mdd},
        ))
        if logger is not None:
            logger('[GroupValidation] %s: %s' % (name, _STATUS_TEXT.get(status, status)))

    return _build_report(results, thresholds)


def _build_report(results, thresholds) -> ValidationReport:
    """构造报告，摘要基于最终结论生成，避免先判定后拼装造成的不一致。"""
    passed = _judge(results, thresholds)
    report = ValidationReport(groups=results, passed=passed, summary='')
    report.summary = format_report(report)
    return report


def _judge(results, thresholds) -> bool:
    """只有一个分组都没有异常时，才可能判定通过。"""
    if not results:
        return False
    if any(item.status == STATUS_ERROR for item in results):
        return False
    ok_count = sum(1 for item in results if item.status != STATUS_DEGRADED)
    if thresholds.require_majority:
        return ok_count * 2 > len(results)
    return ok_count == len(results)


def format_report(report: ValidationReport) -> str:
    """把报告格式化为便于贴入日志或推送的中文文本。"""
    if not report.groups:
        return '分组交叉验证：无可用分组'

    total = len(report.groups)
    lines = ['分组交叉验证：%d/%d 分组未退化' % (total - report.degraded_count - report.error_count, total)]
    width = max(len(item.name) for item in report.groups)
    for item in report.groups:
        label = _STATUS_TEXT.get(item.status, item.status)
        if item.status == STATUS_ERROR:
            lines.append('  %-*s  无法评估（%s）' % (width, item.name, item.reason))
            continue
        lines.append('  %-*s  收益 %+6.2fpp  回撤 %+6.2fpp  %s'
                     % (width, item.name, item.return_delta, item.drawdown_delta, label))
    lines.append('结论：%s' % ('通过' if report.passed else '不通过'))
    if report.error_count:
        lines.append('注意：%d 个分组回测失败，结论视为不通过' % report.error_count)
    return '\n'.join(lines)
