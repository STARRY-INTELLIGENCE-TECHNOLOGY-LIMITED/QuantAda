import math

import numpy as np
import pandas as pd
import pytest

from common.market_temperature import (
    bond_temperature,
    equal_weight_multiple,
    estimate_longterm_allocation,
    pool_multiple,
    pool_temperature,
    rolling_percentile,
    temperature_band,
    temperature_exposure,
    temperature_zone,
    valuation_temperature,
)


def _weekly(values, start="2010-01-01"):
    return pd.Series(values, index=pd.date_range(start, periods=len(values), freq="7D"), dtype=float)


def _walk(seed, n, start, scale):
    rng = np.random.default_rng(seed)
    return _weekly(start + np.cumsum(rng.normal(0, scale, n)))


def test_equal_weight_multiple_is_harmonic_mean_of_positive_values():
    # 公开说明中的示例：三只股票 PE 为 50、20、100 时，等权 PE 为 37.5；第二日 51.5、21、98 为 38.8。
    assert equal_weight_multiple([50, 20, 100]) == pytest.approx(37.5)
    assert equal_weight_multiple([51.5, 21, 98]) == pytest.approx(38.84, abs=0.01)
    assert equal_weight_multiple([50, 20, 100, -5, 0, float("nan"), float("inf")]) == pytest.approx(37.5)
    assert math.isnan(equal_weight_multiple([-1, 0, float("nan")]))


def test_pool_multiple_equal_weight_matches_scalar_helper_and_excludes_invalid():
    index = pd.date_range("2024-01-05", periods=2, freq="7D")
    panel = pd.DataFrame({"A": [50.0, 51.5], "B": [20.0, 21.0], "C": [100.0, 98.0], "D": [-3.0, float("nan")]}, index=index)
    result = pool_multiple(panel)
    assert result["multiple"].iloc[0] == pytest.approx(37.5)
    assert result["multiple"].iloc[1] == pytest.approx(38.84, abs=0.01)
    assert list(result["n_valid"]) == [3, 3]


def test_pool_multiple_members_weights_and_min_members():
    index = pd.date_range("2024-01-05", periods=2, freq="7D")
    panel = pd.DataFrame({"A": [10.0, 10.0], "B": [20.0, 20.0], "C": [40.0, 40.0]}, index=index)
    # 静态成员列表：只含 A、B 时等权调和平均为 2/(1/10+1/20)。
    assert pool_multiple(panel, members=["A", "B"])["multiple"].iloc[0] == pytest.approx(2 / (0.1 + 0.05))
    # 点时成员：第二日 B 退出，只剩 A。
    mask = pd.DataFrame({"A": [True, True], "B": [True, False], "C": [False, False]}, index=index)
    result = pool_multiple(panel, members=mask)
    assert list(result["n_valid"]) == [2, 1]
    assert result["multiple"].iloc[1] == pytest.approx(10.0)
    # 市值加权调和平均：Σw / Σ(w/x)，市值越大的成分权重越大。
    weights = pd.DataFrame({"A": [3.0, 3.0], "B": [1.0, 1.0], "C": [1.0, 1.0]}, index=index)
    assert pool_multiple(panel, weights=weights)["multiple"].iloc[0] == pytest.approx(5 / (3 / 10 + 1 / 20 + 1 / 40))
    # 有效成员不足 min_members 的日期为 NaN。
    assert pool_multiple(panel, members=mask, min_members=2)["multiple"].iloc[1] != pool_multiple(panel, members=mask)["multiple"].iloc[1]
    assert math.isnan(pool_multiple(panel, members=mask, min_members=2)["multiple"].iloc[1])


def test_rolling_percentile_extremes_min_periods_and_span():
    rising = _weekly(range(1, 61))
    out = rolling_percentile(rising, window_days=10_000, min_periods=30)
    assert out.iloc[:29].isna().all()
    assert (out.iloc[29:] == 100.0).all()
    assert (rolling_percentile(_weekly(range(60, 0, -1)), window_days=10_000, min_periods=30).iloc[29:] == 0.0).all()
    # 有效历史跨度不足 min_span_days 的日期为 NaN。
    spanned = rolling_percentile(rising, window_days=10_000, min_periods=2, min_span_days=7 * 40)
    assert spanned.iloc[:40].isna().all() and spanned.iloc[40] == 100.0


def test_rolling_percentile_only_looks_at_window():
    values = _weekly([100.0] * 40 + [10.0] * 39 + [11.0])
    wide = rolling_percentile(values, window_days=10_000, min_periods=5).iloc[-1]
    narrow = rolling_percentile(values, window_days=7 * 30, min_periods=5).iloc[-1]
    # 宽窗口内有 39 个值低于 11、另有 40 个高于 11，其余 79 个观测中严格更小的占 39/79。
    assert wide == pytest.approx(100.0 * 39 / 79)
    assert narrow == 100.0


def test_rolling_percentile_requires_sorted_datetime_index():
    with pytest.raises(ValueError):
        rolling_percentile(pd.Series([1.0, 2.0, 3.0]), window_days=30)
    with pytest.raises(ValueError):
        rolling_percentile(_weekly([1.0, 2.0, 3.0]).iloc[::-1], window_days=30)
    duplicated = pd.Series([1.0, 2.0, 3.0], index=pd.to_datetime(["2024-01-05", "2024-01-05", "2024-01-12"]))
    with pytest.raises(ValueError):
        rolling_percentile(duplicated, window_days=30)


def test_rolling_percentile_ties_use_mid_rank():
    # 常数序列不应被读成最低温度；停牌导致数值长期不变同理。
    constant = rolling_percentile(_weekly([5.0] * 60), window_days=10_000, min_periods=30)
    assert (constant.iloc[29:] == 50.0).all()
    # 最后一个值与历史上一个值并列：严格更小的 2 个，并列另有 1 个，(2 + 0.5) / 3。
    tied = rolling_percentile(_weekly([1.0, 2.0, 3.0, 3.0]), window_days=10_000, min_periods=2)
    assert tied.iloc[-1] == pytest.approx(100.0 * 2.5 / 3)
    # 没有并列时与「严格小于的比例」一致。
    assert rolling_percentile(_weekly([1.0, 5.0, 3.0]), window_days=10_000, min_periods=2).iloc[-1] == pytest.approx(50.0)


def test_winsor_limits_the_influence_of_extreme_low_multiples():
    rng = np.random.default_rng(4)
    normal = rng.uniform(8.0, 40.0, 299)
    with_outlier = np.append(normal, 1e-9)            # 一只倍数几乎为零的壳股会主导调和平均
    raw = equal_weight_multiple(with_outlier, winsor=0)
    trimmed = equal_weight_multiple(with_outlier)
    assert raw < 0.001
    assert trimmed == pytest.approx(equal_weight_multiple(normal), rel=0.1)
    # 成员少于 100 只时 floor(1% * n) 为 0，不裁剪，文档中的 3 只股票示例保持精确。
    assert equal_weight_multiple([50, 20, 100]) == pytest.approx(37.5)
    with pytest.raises(ValueError):
        equal_weight_multiple(with_outlier, winsor=0.6)


def test_pool_multiple_winsor_trims_only_floor_fraction_per_side():
    index = pd.date_range("2024-01-05", periods=1, freq="7D")
    values = np.arange(1.0, 251.0)                    # 250 只：1% 即每侧 floor(2.5) = 2 只
    panel = pd.DataFrame([values], index=index, columns=[f"S{i}" for i in range(250)])
    trimmed = np.clip(values, values[2], values[247])
    expected = 250 / np.sum(1.0 / trimmed)
    assert pool_multiple(panel)["multiple"].iloc[0] == pytest.approx(expected)
    assert pool_multiple(panel, winsor=0)["multiple"].iloc[0] == pytest.approx(250 / np.sum(1.0 / values))


def test_valuation_temperature_weights_pe_and_pb_percentiles():
    pe = _weekly(range(1, 61))
    pb = _weekly(range(60, 0, -1))
    kwargs = dict(window_days=10_000, min_periods=30, min_span_ratio=0.0)
    assert valuation_temperature(pe, pb, pe_weight=0.5, **kwargs).iloc[-1] == pytest.approx(50.0)
    assert valuation_temperature(pe, pb, pe_weight=1.0, **kwargs).iloc[-1] == pytest.approx(100.0)
    assert valuation_temperature(pe, pb, pe_weight=0.0, **kwargs).iloc[-1] == pytest.approx(0.0)
    with pytest.raises(ValueError):
        valuation_temperature(pe, pb, pe_weight=1.5)


def test_valuation_temperature_falls_back_to_available_leg_and_requires_history_span():
    pb = _weekly(range(1, 61))
    pe = pb.copy()
    pe.iloc[30:] = float("nan")                      # 亏损股：PE 缺失，应只用 PB
    kwargs = dict(window_days=10_000, min_periods=5, min_span_ratio=0.0)
    assert valuation_temperature(pe, pb, **kwargs).iloc[-1] == 100.0
    assert valuation_temperature(pe * float("nan"), pb, **kwargs).iloc[-1] == 100.0
    # 默认要求有效历史跨度达到窗口的 80%：60 周远不足 11 年，应为 NaN。
    assert valuation_temperature(pb, pb).isna().all()


def test_valuation_temperature_is_point_in_time():
    pe, pb = _walk(7, 400, 20, 1.0), _walk(8, 400, 2, 0.1)
    full = valuation_temperature(pe, pb, window_days=3000, min_span_ratio=0.5)
    cut = valuation_temperature(pe.iloc[:300], pb.iloc[:300], window_days=3000, min_span_ratio=0.5)
    pd.testing.assert_series_equal(full.iloc[:300], cut)


def test_temperature_band_orders_windows_and_is_wider_than_a_point():
    pe, pb = _walk(1, 700, 20, 1.0), _walk(2, 700, 2, 0.1)
    band = temperature_band(pe, pb, windows_years=(4, 6, 8), min_span_ratio=0.5)
    valid = band.dropna()
    assert len(valid) > 0
    assert (valid["low"] <= valid["mid"]).all() and (valid["mid"] <= valid["high"]).all()
    assert (valid["high"] - valid["low"]).max() > 0


def test_pool_temperature_reports_coverage_and_handles_single_stock():
    index = pd.date_range("2000-01-07", periods=300, freq="7D")
    rng = np.random.default_rng(3)
    pe = pd.DataFrame(20 + np.cumsum(rng.normal(0, 0.5, (300, 6)), axis=0), index=index, columns=list("ABCDEF"))
    pb = pe / 10
    pe["F"] = -1.0                                     # F 一直亏损，没有有效 PE
    result = pool_temperature(pe, pb, min_members=3, window_days=3000, min_span_ratio=0.5)
    assert list(result.columns) == ["temperature", "pe_pct", "pb_pct", "pe_multiple", "pb_multiple", "n_pe", "n_pb"]
    assert result["n_pe"].iloc[-1] == 5 and result["n_pb"].iloc[-1] == 6
    assert result["temperature"].iloc[-1] == pytest.approx(0.5 * result["pe_pct"].iloc[-1] + 0.5 * result["pb_pct"].iloc[-1])
    # 单只亏损股：没有 PE，只用 PB，n_pe 为 0。
    single = pool_temperature(pe[["F"]], pb[["F"]], min_members=1, window_days=3000, min_span_ratio=0.5)
    assert single["n_pe"].iloc[-1] == 0 and single["pe_pct"].isna().all()
    assert single["temperature"].iloc[-1] == pytest.approx(single["pb_pct"].iloc[-1])


def test_pool_temperature_is_point_in_time_with_changing_members():
    index = pd.date_range("2000-01-07", periods=300, freq="7D")
    rng = np.random.default_rng(5)
    pe = pd.DataFrame(20 + np.cumsum(rng.normal(0, 0.5, (300, 5)), axis=0), index=index, columns=list("ABCDE"))
    pb = pe / 10
    members = pd.DataFrame(True, index=index, columns=pe.columns)
    members.loc[index[150:], "E"] = False
    kwargs = dict(min_members=3, window_days=3000, min_span_ratio=0.5)
    full = pool_temperature(pe, pb, members=members, **kwargs)
    cut = pool_temperature(pe.iloc[:250], pb.iloc[:250], members=members.iloc[:250], **kwargs)
    pd.testing.assert_series_equal(full["temperature"].iloc[:250], cut["temperature"])


def test_bond_temperature_is_higher_when_yield_is_lower():
    falling_yield = _weekly(np.linspace(0.04, 0.016, 80))
    assert bond_temperature(falling_yield, window_days=10_000, min_periods=30).iloc[-1] == 100.0
    rising_yield = _weekly(np.linspace(0.016, 0.04, 80))
    assert bond_temperature(rising_yield, window_days=10_000, min_periods=30).iloc[-1] == 0.0


def test_temperature_zone_boundaries():
    assert temperature_zone(0) == "低估"
    assert temperature_zone(29.9) == "低估"
    assert temperature_zone(30) == "中估"
    assert temperature_zone(69.9) == "中估"
    assert temperature_zone(70) == "高估"
    assert temperature_zone(float("nan")) is None
    assert temperature_zone(None) is None


def test_temperature_exposure_interpolates_and_clips():
    knots = [(0, 1.0), (30, 0.7), (70, 0.3), (100, 0.0)]
    assert temperature_exposure(0, knots) == 1.0
    assert temperature_exposure(15, knots) == pytest.approx(0.85)
    assert temperature_exposure(50, knots) == pytest.approx(0.5)
    assert temperature_exposure(120, knots) == 0.0
    assert temperature_exposure(-5, knots) == 1.0
    assert math.isnan(temperature_exposure(float("nan"), knots))
    with pytest.raises(ValueError):
        temperature_exposure(50, [(0, 1.0)])
    with pytest.raises(ValueError):
        temperature_exposure(50, [(0, 1.0), (0, 0.5)])


def test_estimate_longterm_allocation_keeps_cash_fixed_and_sums_to_one():
    for temperature in (0, 36, 66, 100):
        allocation = estimate_longterm_allocation(temperature)
        assert allocation["cash"] == pytest.approx(0.20)
        assert sum(allocation.values()) == pytest.approx(1.0)
        assert 0.0 <= allocation["stock"] <= 0.80
    assert estimate_longterm_allocation(10)["stock"] > estimate_longterm_allocation(60)["stock"]
    assert math.isnan(estimate_longterm_allocation(float("nan"))["stock"])
