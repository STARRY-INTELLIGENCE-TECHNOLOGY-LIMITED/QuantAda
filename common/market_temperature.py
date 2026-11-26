"""估值温度计：按公开方法论估算全市场、标的池、单只股票或 ETF 的估值温度，纯计算，与券商、SDK、账户路由无关。

公开口径（有知有行「知行温度计」说明）：全部 A 股、PE 与 PB、等权，在包含两轮完整牛熊周期的历史内取位置；温度越高估值越贵。
官方没有公布窗口长度与 PE/PB 权重。本模块的默认值不是单点最优，而是对公开序列拟合出的平坦区间的中心，并保持简单：
窗口 11 年、PE 与 PB 各占一半。拟合对象是 2005 至 2026 年的公开全市场温度序列与 GM 全 A 估值截面。

精度与不确定性（对照公开序列，周频）：
1. 窗口取 8 至 13 年时同一天的温度平均相差约 10 度，温度不可能比约 ±5 度更精确，请把它当作区间而不是精确读数。
2. 全市场 2019 年以来平均绝对误差约 3 度。滚动起点的样本外检验显示，只用训练数据选参数的结果比固定的简单参数更差，
   所以默认值不随数据重新调参。
3. 标的池（指数、ETF、自选池）没有被官方指数温度验证：对十个指数、六个月官方指数温度的对照，等权口径平均误差约 9 度，
   各指数之间从 1.5 度到 28 度不等，没有任何一种加权口径在所有指数上占优，因此加权方式由调用方显式选择。
4. 这是估算而不是官方算法；调用方可以显式传参覆盖。

点时语义：任意时点的温度只依赖该时点及更早的数据，追加未来数据不会改变已有结果，因此回测可重复。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

DEFAULT_WINDOW_DAYS = 4018
DEFAULT_PE_WEIGHT = 0.5
DEFAULT_WINSOR = 0.01
DEFAULT_MIN_SPAN_RATIO = 0.8
DEFAULT_BAND_YEARS = (9, 11, 13)
DEFAULT_BOND_WINDOW_DAYS = 1095
DEFAULT_MIN_PERIODS = 30

# 长钱账户新钱买入比例的线性近似（现金恒为 20%）；仅在已观察到的温度区间 0 至 66 内有数据支撑。
_LONGTERM_CASH_RATIO = 0.20
_LONGTERM_STOCK_INTERCEPT = 0.6884
_LONGTERM_STOCK_SLOPE = -0.002699


def _winsorize(values, fraction):
    """缩尾：每侧把 floor(fraction * n) 个极端值替换为相邻的下一个值；成员不足以裁剪至少一只时原样返回。

    调和平均等于 N / Σ(1/x)，极低的倍数（壳股、退市风险股的 PB 只有 0.03 这类）会主导分母，缩尾限制单只股票的影响。
    """
    if not 0.0 <= float(fraction) < 0.5:
        raise ValueError("winsor 必须在 [0, 0.5) 之间")
    size = values.size
    trim = int(np.floor(float(fraction) * size))
    if trim < 1:
        return values
    ordered = np.sort(values)
    return np.clip(values, ordered[trim], ordered[size - 1 - trim])


def equal_weight_multiple(values, winsor=DEFAULT_WINSOR):
    """等权指数估值倍数：对全部成分股的 PE（或 PB）取调和平均，忽略非正与非有限值。

    等权组合每只股票投入相同金额，净利润（净资产）之和为各股 1/倍数 之和，因此组合倍数是调和平均，不是算术平均。
    winsor 是每侧缩尾比例（默认 1%），成分股少于 100 只时不裁剪。没有可用成分股时返回 NaN。
    """
    array = np.asarray(values, dtype=float).ravel()
    array = array[np.isfinite(array) & (array > 0)]
    if array.size == 0:
        return float("nan")
    array = _winsorize(array, winsor)
    return float(array.size / np.sum(1.0 / array))


def pool_multiple(panel, members=None, weights=None, min_members=1, winsor=DEFAULT_WINSOR):
    """标的池逐日估值倍数：成员 PE（或 PB）的加权调和平均，返回含 multiple 与 n_valid 两列的 DataFrame。

    panel 是「日期 x 标的」的倍数面板。members 可以是 None（全部列）、标的列表（静态池），或与 panel 对齐的布尔 DataFrame
    （逐日点时成员，缺失视为非成员）。weights 为 None 时等权，也可以传入与 panel 对齐的市值等权重面板。
    非正、非有限的倍数（例如亏损股的 PE）与非正权重的成员当日被排除；有效成员少于 min_members 的日期为 NaN。
    winsor 是逐日对倍数的每侧缩尾比例（默认 1%，成员少于 100 只时自动不裁剪；传 0 关闭）。
    被排除的亏损股占比会随时期变化（A 股从 2018 年的约 11% 升至 2026 年的约 32%），n_valid 可用来监控这种漂移。
    """
    values = pd.DataFrame(panel, dtype=float)
    valid = values.notna() & np.isfinite(values) & (values > 0)
    if isinstance(members, pd.DataFrame):
        valid &= members.reindex_like(values).fillna(False).astype(bool)
    elif members is not None:
        valid &= values.columns.isin(list(members))
    if weights is None:
        weight = pd.DataFrame(1.0, index=values.index, columns=values.columns)
    else:
        weight = pd.DataFrame(weights, dtype=float).reindex_like(values)
        valid &= weight.notna() & np.isfinite(weight) & (weight > 0)
    weight = weight.where(valid)
    multiples = values.where(valid)
    if winsor:
        grid = multiples.to_numpy(dtype=float, copy=True)
        for row in grid:
            present = ~np.isnan(row)
            if present.any():
                row[present] = _winsorize(row[present], winsor)
        multiples = pd.DataFrame(grid, index=values.index, columns=values.columns)
    multiple = weight.sum(axis=1) / (weight / multiples).sum(axis=1)
    count = valid.sum(axis=1)
    return pd.DataFrame({"multiple": multiple.where(count >= max(int(min_members), 1)), "n_valid": count})


def rolling_percentile(series, window_days, min_periods=DEFAULT_MIN_PERIODS, min_span_days=None):
    """时间窗口内的历史分位（0 至 100）：窗口为 [t - window_days, t]，并列值按中间秩计算。

    分位 = (严格小于当前值的个数 + 0.5 * 与当前值相等的其他个数) / (有效观测数 - 1)。没有并列时等于「严格小于的比例」；
    常数序列得到 50，而不是被读成最低温度，停牌导致数值长期不变的序列也不会被系统性低估。
    索引必须是严格递增的 DatetimeIndex（不接受重复时间戳）。窗口内有效观测少于 min_periods、当前值缺失，
    或有效历史跨度小于 min_span_days 时返回 NaN。
    """
    values = pd.Series(series, dtype=float)
    if not isinstance(values.index, pd.DatetimeIndex) or not values.index.is_monotonic_increasing or not values.index.is_unique:
        raise ValueError("series 必须使用严格递增的 DatetimeIndex")
    if window_days <= 0:
        raise ValueError("window_days 必须大于 0")

    def _rank(window):
        last = window[-1]
        valid = window[~np.isnan(window)]
        if np.isnan(last) or valid.size < 2:
            return np.nan
        below = float(np.sum(valid < last))
        ties = float(np.sum(valid == last)) - 1.0
        return 100.0 * (below + 0.5 * ties) / (valid.size - 1)

    ranked = values.rolling(f"{int(window_days)}D", min_periods=int(min_periods), closed="both").apply(_rank, raw=True)
    first = values.first_valid_index()
    if min_span_days and first is not None:
        ranked = ranked.where((values.index - first) >= pd.Timedelta(days=float(min_span_days)))
    return ranked


def valuation_temperature(
    pe,
    pb,
    window_days=DEFAULT_WINDOW_DAYS,
    pe_weight=DEFAULT_PE_WEIGHT,
    min_periods=DEFAULT_MIN_PERIODS,
    min_span_ratio=DEFAULT_MIN_SPAN_RATIO,
):
    """估值温度（0 至 100）：PE 与 PB 各自窗口分位按 pe_weight 加权，倍数越高温度越高。

    pe、pb 是按日期排列的估值倍数序列，全市场可用 equal_weight_multiple 逐日计算，标的池可用 pool_multiple。
    只有一条腿有值的日期（例如亏损股没有 PE）退化为另一条腿，不会被当作缺失。
    有效历史跨度不足窗口的 min_span_ratio 倍时返回 NaN，避免用不完整的历史给出误导性的读数。
    """
    if not 0.0 <= float(pe_weight) <= 1.0:
        raise ValueError("pe_weight 必须在 0 到 1 之间")
    span = float(window_days) * float(min_span_ratio)
    pe_rank = rolling_percentile(pe, window_days, min_periods, span)
    pb_rank = rolling_percentile(pb, window_days, min_periods, span)
    pe_rank, pb_rank = pe_rank.align(pb_rank, join="outer")
    weight_pe = float(pe_weight) * pe_rank.notna()
    weight_pb = (1.0 - float(pe_weight)) * pb_rank.notna()
    total = weight_pe + weight_pb
    combined = (weight_pe * pe_rank.fillna(0.0) + weight_pb * pb_rank.fillna(0.0)) / total.where(total > 0)
    return combined


def temperature_band(pe, pb, windows_years=DEFAULT_BAND_YEARS, pe_weight=DEFAULT_PE_WEIGHT, **kwargs):
    """窗口敏感度区间：在多个窗口长度下计算温度，返回 low、mid（中位数）、high 三列。

    官方窗口未知，区间宽度直接反映温度对窗口假设的依赖程度；区间越宽，读数越不可靠。
    """
    columns = [
        valuation_temperature(pe, pb, int(float(years) * 365.25), pe_weight, **kwargs).rename(years)
        for years in windows_years
    ]
    table = pd.concat(columns, axis=1)
    return pd.DataFrame({"low": table.min(axis=1), "mid": table.median(axis=1), "high": table.max(axis=1)})


def pool_temperature(
    pe_panel,
    pb_panel,
    members=None,
    weights=None,
    min_members=5,
    window_days=DEFAULT_WINDOW_DAYS,
    pe_weight=DEFAULT_PE_WEIGHT,
    min_span_ratio=DEFAULT_MIN_SPAN_RATIO,
    winsor=DEFAULT_WINSOR,
):
    """标的池估值温度：先把池内成员合成逐日估值倍数，再计算温度，并附覆盖度诊断。

    适用于指数成分、自选 ETF 或股票池。ETF 本身没有 PE/PB，应传入它的成分股或跟踪指数成分股的面板与权重。
    单只股票令 pe_panel、pb_panel 只含该股一列并设 min_members=1。
    返回列：temperature、pe_pct、pb_pct、pe_multiple、pb_multiple、n_pe、n_pb；n_pe 与 n_pb 是当日有效成员数，
    成员过少时温度不可靠，调用方应结合 min_members 与这两列判断。
    """
    pe_pool = pool_multiple(pe_panel, members, weights, min_members, winsor)
    pb_pool = pool_multiple(pb_panel, members, weights, min_members, winsor)
    span = float(window_days) * float(min_span_ratio)
    pe_pct = rolling_percentile(pe_pool["multiple"], window_days, DEFAULT_MIN_PERIODS, span)
    pb_pct = rolling_percentile(pb_pool["multiple"], window_days, DEFAULT_MIN_PERIODS, span)
    temperature = valuation_temperature(
        pe_pool["multiple"], pb_pool["multiple"], window_days, pe_weight, DEFAULT_MIN_PERIODS, min_span_ratio,
    )
    return pd.DataFrame({
        "temperature": temperature, "pe_pct": pe_pct, "pb_pct": pb_pct,
        "pe_multiple": pe_pool["multiple"], "pb_multiple": pb_pool["multiple"],
        "n_pe": pe_pool["n_valid"], "n_pb": pb_pool["n_valid"],
    })


def bond_temperature(yield_series, window_days=DEFAULT_BOND_WINDOW_DAYS, min_periods=DEFAULT_MIN_PERIODS):
    """债市温度（0 至 100）：10 年期国债收益率越低债越贵，温度取 -收益率 的窗口分位。窗口 3 年，对照公开序列平均误差约 0.8 度。"""
    return rolling_percentile(-pd.Series(yield_series, dtype=float), window_days, min_periods)


def temperature_zone(temperature):
    """温带：低于 30 度为低估，30 至 70 度为中估，70 度及以上为高估；缺失值返回 None。"""
    if temperature is None or not np.isfinite(temperature):
        return None
    if temperature < 30:
        return "低估"
    if temperature < 70:
        return "中估"
    return "高估"


def temperature_exposure(temperature, knots):
    """按调用方给定的锚点把温度线性插值成目标仓位（0 至 1），用于低温加仓、高温减仓。

    knots 是 (温度, 仓位) 序列，温度须严格递增；温度超出首尾锚点时取端点仓位。
    锚点是投资策略而不是复现结果，因此不提供默认值。例如 [(0, 1.0), (30, 0.7), (70, 0.3), (100, 0.0)]。
    """
    points = [(float(t), float(e)) for t, e in knots]
    if len(points) < 2 or any(b[0] <= a[0] for a, b in zip(points, points[1:])):
        raise ValueError("knots 至少需要两个温度严格递增的锚点")
    if temperature is None or not np.isfinite(temperature):
        return float("nan")
    xs, ys = zip(*points)
    return float(np.clip(np.interp(float(temperature), xs, ys), 0.0, 1.0))


def estimate_longterm_allocation(temperature):
    """估算长钱账户「当日新钱买入比例」：现金恒为 20%，股票随温度线性下降，其余为债券。

    该比例会随账户已有持仓调整，不是温度的单值函数；线性近似的残差可达约 10 个百分点，只用于粗略估计。
    返回 {"stock", "bond", "cash"}，三者之和为 1。
    """
    if temperature is None or not np.isfinite(temperature):
        return {"stock": float("nan"), "bond": float("nan"), "cash": _LONGTERM_CASH_RATIO}
    stock = float(np.clip(_LONGTERM_STOCK_INTERCEPT + _LONGTERM_STOCK_SLOPE * float(temperature), 0.0, 1.0 - _LONGTERM_CASH_RATIO))
    return {"stock": stock, "bond": 1.0 - _LONGTERM_CASH_RATIO - stock, "cash": _LONGTERM_CASH_RATIO}
