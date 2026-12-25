from datetime import datetime
from types import SimpleNamespace

import pandas as pd
import pytest

from strategies.base_strategy import BaseStrategy


class DummyStrategy(BaseStrategy):
    def init(self):
        pass

    def next(self):
        pass


class DummyData:
    def __init__(self, name, index=None):
        self._name = name
        if index is None:
            index = [
                datetime(2026, 4, 20, 14, 45, 0),
                datetime(2026, 4, 21, 14, 45, 0),
            ]
        self.p = SimpleNamespace()
        self.p.dataname = pd.DataFrame(
            {"close": [100.0] * len(index)},
            index=index,
        )


class DummyBroker:
    def __init__(self, cash=0.0, rebalance_cash=None, datas=None):
        self.is_live = True
        self.datas = datas if datas is not None else [DummyData("AAPL.SMART")]
        self._cash = cash
        self._rebalance_cash = rebalance_cash

    def log(self, txt, dt=None):
        return None

    def get_pending_orders(self):
        return []

    def getposition(self, data):
        return SimpleNamespace(size=3.0, price=0.0)

    def get_current_price(self, data):
        return 100.0

    def get_cash(self):
        return self._cash

    def get_rebalance_cash(self):
        if self._rebalance_cash is None:
            raise RuntimeError("rebalance cash unavailable")
        return self._rebalance_cash


def test_strategy_isolated_capital_prefers_rebalance_cash(monkeypatch):
    """
    资金口径回归:
    策略分配资金应优先使用 broker.get_rebalance_cash，避免与下单资金语义撕裂。
    """
    broker = DummyBroker(cash=1000.0, rebalance_cash=200.0)
    strategy = DummyStrategy(broker=broker, params={})

    allocatable, current_positions = strategy.get_strategy_isolated_capital()

    # 受管市值 managed_market_value = 3 * 100 = 300。
    assert allocatable == pytest.approx(500.0), "策略分配资金应采用 rebalance_cash + managed_value。"
    assert len(current_positions) == 1, "应识别到 1 个受管持仓。"


def test_strategy_isolated_capital_applies_derivative_contract_multiplier():
    class OptionBroker(DummyBroker):
        def get_contract_multiplier(self, data):
            return 100.0

    data = DummyData("US.AAPL260918P320000")
    broker = OptionBroker(cash=1000.0, rebalance_cash=200.0, datas=[data])
    strategy = DummyStrategy(broker=broker, params={})

    allocatable, current_positions = strategy.get_strategy_isolated_capital()

    assert allocatable == pytest.approx(30200.0)
    assert current_positions[data] == pytest.approx(30000.0)


def test_strategy_isolated_capital_includes_signed_short_option_risk():
    """Short Put 不得从策略隔离资金盘点中消失。"""
    option = DummyData("US.AAPL260918P320000")
    option.p.dataname["option_type"] = "PUT"

    class ShortOptionBroker(DummyBroker):
        def getposition(self, data):
            return SimpleNamespace(size=-2.0, price=5.0)

        def get_contract_multiplier(self, data):
            return 100.0

    broker = ShortOptionBroker(
        cash=10000.0,
        rebalance_cash=10000.0,
        datas=[option],
    )
    strategy = DummyStrategy(broker=broker, params={})

    allocatable, current_positions = strategy.get_strategy_isolated_capital()

    assert current_positions[option] == pytest.approx(-20000.0)
    assert allocatable == pytest.approx(-10000.0)


def test_strategy_isolated_capital_does_not_double_count_csp_collateral():
    option = DummyData("US.AAPL260918P320000")
    option.p.dataname["option_type"] = "PUT"

    class CspBroker(DummyBroker):
        def getposition(self, data):
            return SimpleNamespace(size=-1.0, price=5.0)

        def get_contract_multiplier(self, data):
            return 100.0

        def get_rebalance_cash(self):
            return 1000.0

        def get_rebalance_position_value(self, data, signed_size, price, market_value):
            return 0.0

    broker = CspBroker(cash=10000.0, rebalance_cash=10000.0, datas=[option])
    strategy = DummyStrategy(broker=broker, params={})

    allocatable, current_positions = strategy.get_strategy_isolated_capital()

    assert current_positions[option] == pytest.approx(-10000.0)
    assert allocatable == pytest.approx(1000.0)


def test_strategy_isolated_capital_fallbacks_to_get_cash_on_rebalance_error(monkeypatch):
    """
    稳定性回归:
    get_rebalance_cash 异常时，策略层应回退 get_cash，不能中断调仓流程。
    """
    broker = DummyBroker(cash=1000.0, rebalance_cash=None)
    broker.is_live = False
    strategy = DummyStrategy(broker=broker, params={})

    allocatable, _ = strategy.get_strategy_isolated_capital()

    # fallback：get_cash + 受管市值 managed_market_value = 1000 + 300。
    assert allocatable == pytest.approx(1300.0), "rebalance 口径异常时应回退到 get_cash 口径。"


def test_strategy_isolated_capital_fails_closed_on_live_rebalance_cash_error():
    broker = DummyBroker(cash=1000.0, rebalance_cash=None)
    strategy = DummyStrategy(broker=broker, params={})

    with pytest.raises(RuntimeError, match="获取调仓资金口径失败"):
        strategy.get_strategy_isolated_capital()


def test_strategy_isolated_capital_backtest_ignores_pending_orders(monkeypatch):
    """
    回测路径回归:
    回测假定订单按计划执行，不应读取实盘 pending 订单修正仓位。
    """
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0)
    broker.is_live = False
    pending_calls = []

    def _raise_if_called():
        pending_calls.append(True)
        raise AssertionError("回测路径不应查询实盘在途订单。")

    broker.get_pending_orders = _raise_if_called
    strategy = DummyStrategy(broker=broker, params={})

    allocatable, current_positions = strategy.get_strategy_isolated_capital()

    assert pending_calls == []
    assert allocatable == pytest.approx(1300.0)
    assert len(current_positions) == 1


def test_strategy_isolated_capital_live_fails_closed_on_untrusted_pending_snapshot():
    """Live 资金规划不得把不可用的 pending 快照重新解释为空快照。"""
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0)

    def _untrusted_pending():
        broker._last_pending_orders_fetch_failed = True
        broker._last_pending_orders_fetch_error = "counter timeout"
        return []

    broker.get_pending_orders = _untrusted_pending
    strategy = DummyStrategy(broker=broker, params={})

    with pytest.raises(RuntimeError, match="本轮调仓已中止"):
        strategy.get_strategy_isolated_capital()


def test_notify_order_prefers_execution_dt_for_logs(monkeypatch):
    """
    成交日志时间回归:
    notify_order 应优先使用订单真实执行时间，而不是 broker 当前触发时间。
    """
    class RecordingBroker(DummyBroker):
        def __init__(self):
            super().__init__(cash=0.0, rebalance_cash=0.0)
            self.log_calls = []

        def log(self, txt, dt=None):
            self.log_calls.append({"txt": txt, "dt": dt})

    class DummyOrder:
        def __init__(self):
            self.executed = SimpleNamespace(
                size=100.0,
                price=10.0,
                value=1000.0,
                comm=0.0,
                dt=datetime(2026, 4, 8, 14, 45, 33),
            )

        def is_completed(self):
            return True

        def is_buy(self):
            return False

        def is_sell(self):
            return True

        def is_rejected(self):
            return False

    broker = RecordingBroker()
    strategy = DummyStrategy(broker=broker, params={})

    strategy.notify_order(DummyOrder())

    assert len(broker.log_calls) == 1, "成交日志应被记录一次。"
    assert broker.log_calls[0]["dt"].isoformat() == "2026-04-08T14:45:33", "成交日志应使用真实执行时间。"


def test_should_execute_rebalance_defaults_to_every_bar(monkeypatch):
    """
    兼容性回归:
    未配置 rebalance_when 时，execute_rebalance 仍应保持每个 bar 可执行。
    """
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0)
    strategy = DummyStrategy(broker=broker, params={})

    assert strategy.should_execute_rebalance(target_symbols=broker.datas), "默认行为应保持每个 bar 允许调仓。"


def test_should_execute_rebalance_weekly_blocks_same_week(monkeypatch):
    """
    调仓时点回归:
    weekly 模式下，同一自然周内的后续 bar 不应再次触发等权调仓。
    """
    data = DummyData(
        "AAPL.SMART",
        index=[
            datetime(2026, 4, 20, 14, 45, 0),  # 星期一
            datetime(2026, 4, 21, 14, 45, 0),  # 星期二
        ],
    )
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0, datas=[data])
    strategy = DummyStrategy(broker=broker, params={"rebalance_when": "weekly"})

    assert not strategy.should_execute_rebalance(target_symbols=[data]), "同一周内不应重复触发 weekly 调仓。"


def test_should_execute_rebalance_weekly_allows_new_week(monkeypatch):
    """
    调仓时点回归:
    weekly 模式下，跨周后的首个 bar 应允许执行调仓。
    """
    data = DummyData(
        "AAPL.SMART",
        index=[
            datetime(2026, 4, 24, 14, 45, 0),  # 星期五
            datetime(2026, 4, 27, 14, 45, 0),  # 下周一
        ],
    )
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0, datas=[data])
    strategy = DummyStrategy(broker=broker, params={"rebalance_when": "weekly"})

    assert strategy.should_execute_rebalance(target_symbols=[data]), "跨周首个 bar 应允许 weekly 调仓。"


def test_should_execute_rebalance_monthly_allows_new_month(monkeypatch):
    """
    调仓时点回归:
    monthly 模式下，跨月后的首个 bar 应允许执行调仓。
    """
    data = DummyData(
        "AAPL.SMART",
        index=[
            datetime(2026, 4, 30, 14, 45, 0),
            datetime(2026, 5, 4, 14, 45, 0),
        ],
    )
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0, datas=[data])
    strategy = DummyStrategy(broker=broker, params={"rebalance_when": "monthly"})

    assert strategy.should_execute_rebalance(target_symbols=[data]), "跨月首个 bar 应允许 monthly 调仓。"


def test_execute_rebalance_skips_plan_when_weekly_gate_not_due(monkeypatch):
    """
    调仓主流程回归:
    非调仓周内不应生成计划，也不应进入执行器。
    """
    import common.rebalancer as rebalancer_module
    import common.order_executor as order_executor_module

    calculate_calls = []
    execute_calls = []

    def fake_calculate_plan(**kwargs):
        calculate_calls.append(kwargs)
        return {"sell_clear": [], "reduce": [], "increase": [], "target_per_stock": 0.0}

    class DummyExecutor:
        def __init__(self, broker):
            self.broker = broker

        def execute_plan(self, plan):
            execute_calls.append(plan)

    monkeypatch.setattr(
        rebalancer_module.PortfolioRebalancer,
        "calculate_plan",
        staticmethod(fake_calculate_plan),
    )
    monkeypatch.setattr(order_executor_module, "OrderExecutor", DummyExecutor)

    data = DummyData(
        "AAPL.SMART",
        index=[
            datetime(2026, 4, 20, 14, 45, 0),
            datetime(2026, 4, 21, 14, 45, 0),
        ],
    )
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0, datas=[data])
    strategy = DummyStrategy(broker=broker, params={"rebalance_when": "weekly"})

    strategy.execute_rebalance(target_symbols=[data], top_k=1, rebalance_threshold=0.2)

    assert calculate_calls == [], "非调仓周内不应生成调仓计划。"
    assert execute_calls == [], "非调仓周内不应进入执行器。"


def test_execute_rebalance_runs_plan_when_weekly_gate_due(monkeypatch):
    """
    调仓主流程回归:
    到达新交易周时，应正常生成计划并交给执行器。
    """
    import common.rebalancer as rebalancer_module
    import common.order_executor as order_executor_module

    calculate_calls = []
    execute_calls = []

    def fake_calculate_plan(**kwargs):
        calculate_calls.append(kwargs)
        return {"sell_clear": [], "reduce": [], "increase": [], "target_per_stock": 0.0}

    class DummyExecutor:
        def __init__(self, broker):
            self.broker = broker

        def execute_plan(self, plan):
            execute_calls.append(plan)

    monkeypatch.setattr(
        rebalancer_module.PortfolioRebalancer,
        "calculate_plan",
        staticmethod(fake_calculate_plan),
    )
    monkeypatch.setattr(order_executor_module, "OrderExecutor", DummyExecutor)

    data = DummyData(
        "AAPL.SMART",
        index=[
            datetime(2026, 4, 24, 14, 45, 0),
            datetime(2026, 4, 27, 14, 45, 0),
        ],
    )
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0, datas=[data])
    strategy = DummyStrategy(broker=broker, params={"rebalance_when": "weekly"})

    strategy.execute_rebalance(target_symbols=[data], top_k=1, rebalance_threshold=0.2)

    assert len(calculate_calls) == 1, "新交易周应正常生成调仓计划。"
    assert len(execute_calls) == 1, "新交易周应将计划交给执行器。"


def test_execute_rebalance_pushes_plan_immediately_in_live(monkeypatch):
    import common.rebalancer as rebalancer_module
    import common.order_executor as order_executor_module
    import strategies.base_strategy as strategy_module

    pushed = []

    def fake_calculate_plan(**kwargs):
        return {"sell_clear": [], "reduce": [], "increase": [], "target_per_stock": 1000.0}

    class DummyExecutor:
        def __init__(self, broker):
            self.broker = broker

        def execute_plan(self, plan):
            return None

    monkeypatch.setattr(strategy_module.config, "PRINT_PLAN", True)
    monkeypatch.setattr(strategy_module.config, "LOG", False)
    monkeypatch.setattr(rebalancer_module.PortfolioRebalancer, "calculate_plan", staticmethod(fake_calculate_plan))
    monkeypatch.setattr(rebalancer_module.PortfolioRebalancer, "_log_plan", staticmethod(lambda *args: "live plan"))
    monkeypatch.setattr(order_executor_module, "OrderExecutor", DummyExecutor)
    monkeypatch.setattr(strategy_module.runtime_notifications, "push_plan", lambda content, level="INFO": pushed.append((content, level)) or True)
    monkeypatch.setattr(strategy_module.runtime_notifications, "defer_plan", lambda content, level="INFO": pytest.fail("live 不应缓存计划"))

    data = DummyData("AAPL.SMART")
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0, datas=[data])
    strategy = DummyStrategy(broker=broker, params={})

    strategy.execute_rebalance(target_symbols=[data], top_k=1, rebalance_threshold=0.2)

    assert pushed == [("live plan", "INFO")]


def test_execute_rebalance_defers_plan_in_backtest(monkeypatch):
    import common.rebalancer as rebalancer_module
    import common.order_executor as order_executor_module
    import strategies.base_strategy as strategy_module

    deferred = []

    def fake_calculate_plan(**kwargs):
        return {"sell_clear": [], "reduce": [], "increase": [], "target_per_stock": 1000.0}

    class DummyExecutor:
        def __init__(self, broker):
            self.broker = broker

        def execute_plan(self, plan):
            return None

    monkeypatch.setattr(strategy_module.config, "PRINT_PLAN", True)
    monkeypatch.setattr(strategy_module.config, "LOG", False)
    monkeypatch.setattr(rebalancer_module.PortfolioRebalancer, "calculate_plan", staticmethod(fake_calculate_plan))
    monkeypatch.setattr(rebalancer_module.PortfolioRebalancer, "_log_plan", staticmethod(lambda *args: "backtest plan"))
    monkeypatch.setattr(order_executor_module, "OrderExecutor", DummyExecutor)
    monkeypatch.setattr(strategy_module.runtime_notifications, "push_plan", lambda content, level="INFO": pytest.fail("backtest 不应立即推送计划"))
    monkeypatch.setattr(strategy_module.runtime_notifications, "defer_plan", lambda content, level="INFO": deferred.append((content, level)) or True)

    data = DummyData("AAPL.SMART")
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0, datas=[data])
    broker.is_live = False
    strategy = DummyStrategy(broker=broker, params={})

    strategy.execute_rebalance(target_symbols=[data], top_k=1, rebalance_threshold=0.2)

    assert deferred == [("backtest plan", "INFO")]


def test_publish_rankings_pushes_immediately_in_live(monkeypatch):
    import strategies.base_strategy as strategy_module

    pushed = []

    monkeypatch.setattr(strategy_module.config, "PRINT_PLAN", True)
    monkeypatch.setattr(
        strategy_module.runtime_notifications,
        "push_plan",
        lambda content, level="INFO": pushed.append((content, level)) or True,
    )
    monkeypatch.setattr(
        strategy_module.runtime_notifications,
        "defer_plan",
        lambda *args, **kwargs: pytest.fail("live 不应缓存排名快照"),
    )

    data = DummyData("AAPL.SMART")
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0, datas=[data])
    strategy = DummyStrategy(broker=broker, params={})

    assert strategy.publish_rankings([(data, 1.23456789)], dt=datetime(2026, 4, 21)) is True

    assert len(pushed) == 1
    assert "### ranked_symbols" in pushed[0][0]
    assert "AAPL.SMART `1.234568`" in pushed[0][0]


def test_publish_rankings_defers_last_snapshot_in_backtest(monkeypatch):
    import strategies.base_strategy as strategy_module

    deferred = []

    monkeypatch.setattr(strategy_module.config, "PRINT_PLAN", True)
    monkeypatch.setattr(
        strategy_module.runtime_notifications,
        "push_plan",
        lambda *args, **kwargs: pytest.fail("backtest 不应立即推送排名快照"),
    )
    monkeypatch.setattr(
        strategy_module.runtime_notifications,
        "defer_plan",
        lambda content, level="INFO", key="plan": deferred.append((content, level, key)) or True,
    )

    data = DummyData("AAPL.SMART")
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0, datas=[data])
    broker.is_live = False
    strategy = DummyStrategy(broker=broker, params={})

    assert strategy.publish_rankings([(data, 2.0)], dt=datetime(2026, 4, 21)) is True

    assert len(deferred) == 1
    assert deferred[0][2] == "rankings"
    assert "AAPL.SMART `2.000000`" in deferred[0][0]


def test_publish_rankings_renders_notes_and_none_score(monkeypatch):
    """上下文行插入在时间行之后，score=None 只输出标的名称。"""
    import strategies.base_strategy as strategy_module

    pushed = []
    monkeypatch.setattr(strategy_module.config, "PRINT_PLAN", True)
    monkeypatch.setattr(
        strategy_module.runtime_notifications,
        "push_plan",
        lambda content, level="INFO": pushed.append((content, level)) or True,
    )

    data = DummyData("SHSE.515450")
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0, datas=[data])
    strategy = DummyStrategy(broker=broker, params={})

    assert strategy.publish_rankings(
        [(data, None)],
        title="regime_defensive",
        dt=datetime(2026, 12, 23, 14, 45),
        notes=["- **基准**: 收盘 4.000，MA200 4.200，偏离 -4.76%"],
    ) is True

    content = pushed[0][0]
    assert "### regime_defensive" in content
    assert "**时间**" in content
    assert content.index("**时间**") < content.index("**基准**") < content.index("1. SHSE.515450")
    assert "0.000000" not in content
    assert "### ranked_symbols" not in content


def test_publish_rankings_respects_print_plan_switch(monkeypatch):
    import strategies.base_strategy as strategy_module

    monkeypatch.setattr(strategy_module.config, "PRINT_PLAN", False)
    monkeypatch.setattr(
        strategy_module.runtime_notifications,
        "push_plan",
        lambda *args, **kwargs: pytest.fail("PRINT_PLAN=False 不应推送排名快照"),
    )
    monkeypatch.setattr(
        strategy_module.runtime_notifications,
        "defer_plan",
        lambda *args, **kwargs: pytest.fail("PRINT_PLAN=False 不应缓存排名快照"),
    )

    strategy = DummyStrategy(
        broker=DummyBroker(cash=1000.0, rebalance_cash=1000.0),
        params={},
    )

    assert strategy.publish_rankings([]) is False


def test_publish_rankings_prefers_runtime_print_plan_snapshot(monkeypatch):
    """LiveTrader 的本轮 PRINT_PLAN 覆盖不能被模块默认值遮蔽。"""
    import strategies.base_strategy as strategy_module

    pushed = []
    monkeypatch.setattr(strategy_module.config, "PRINT_PLAN", False)
    monkeypatch.setattr(
        strategy_module.runtime_notifications,
        "push_plan",
        lambda content, level="INFO": pushed.append((content, level)) or True,
    )

    class RuntimeBroker(DummyBroker):
        @staticmethod
        def _runtime_setting(name, default=None):
            return {"PRINT_PLAN": True}.get(name, default)

    data = DummyData("AAPL.SMART")
    strategy = DummyStrategy(
        broker=RuntimeBroker(cash=1000.0, rebalance_cash=1000.0, datas=[data]),
        params={},
    )

    assert strategy.publish_rankings([(data, 1.0)]) is True
    assert len(pushed) == 1


def test_should_execute_rebalance_respects_rebalance_when_skip(monkeypatch):
    """
    显式调仓信号回归:
    rebalance_when='skip' 时，应跳过本次正式调仓，不受默认频率影响。
    """
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0)
    strategy = DummyStrategy(broker=broker, params={})

    assert not strategy.should_execute_rebalance(
        target_symbols=broker.datas,
        rebalance_when='skip',
    ), "显式 rebalance_when='skip' 时应跳过调仓。"


def test_should_execute_rebalance_respects_rebalance_when_next(monkeypatch):
    """
    显式调仓信号回归:
    rebalance_when='next' 时，应允许本次正式调仓，不受频率门控限制。
    """
    data = DummyData(
        "AAPL.SMART",
        index=[
            datetime(2026, 4, 20, 14, 45, 0),
            datetime(2026, 4, 21, 14, 45, 0),
        ],
    )
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0, datas=[data])
    strategy = DummyStrategy(broker=broker, params={"rebalance_when": "weekly"})

    assert strategy.should_execute_rebalance(
        target_symbols=[data],
        rebalance_when='next',
    ), "显式 rebalance_when='next' 时应允许本次正式调仓。"


def test_execute_rebalance_skips_plan_when_rebalance_when_skip(monkeypatch):
    """
    显式调仓主流程回归:
    rebalance_when='skip' 时，即使默认频率是 bar，也不应生成计划。
    """
    import common.rebalancer as rebalancer_module
    import common.order_executor as order_executor_module

    calculate_calls = []
    execute_calls = []

    def fake_calculate_plan(**kwargs):
        calculate_calls.append(kwargs)
        return {"sell_clear": [], "reduce": [], "increase": [], "target_per_stock": 0.0}

    class DummyExecutor:
        def __init__(self, broker):
            self.broker = broker

        def execute_plan(self, plan):
            execute_calls.append(plan)

    monkeypatch.setattr(
        rebalancer_module.PortfolioRebalancer,
        "calculate_plan",
        staticmethod(fake_calculate_plan),
    )
    monkeypatch.setattr(order_executor_module, "OrderExecutor", DummyExecutor)

    data = DummyData("AAPL.SMART")
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0, datas=[data])
    strategy = DummyStrategy(broker=broker, params={})

    strategy.execute_rebalance(
        target_symbols=[data],
        top_k=1,
        rebalance_threshold=0.2,
        rebalance_when='skip',
    )

    assert calculate_calls == [], "显式 rebalance_when='skip' 时不应生成调仓计划。"
    assert execute_calls == [], "显式 rebalance_when='skip' 时不应进入执行器。"


def test_execute_rebalance_runs_plan_when_rebalance_when_next(monkeypatch):
    """
    显式调仓主流程回归:
    rebalance_when='next' 时，应按本次正式调仓生成计划并执行。
    """
    import common.rebalancer as rebalancer_module
    import common.order_executor as order_executor_module

    calculate_calls = []
    execute_calls = []

    def fake_calculate_plan(**kwargs):
        calculate_calls.append(kwargs)
        return {"sell_clear": [], "reduce": [], "increase": [], "target_per_stock": 0.0}

    class DummyExecutor:
        def __init__(self, broker):
            self.broker = broker

        def execute_plan(self, plan):
            execute_calls.append(plan)

    monkeypatch.setattr(
        rebalancer_module.PortfolioRebalancer,
        "calculate_plan",
        staticmethod(fake_calculate_plan),
    )
    monkeypatch.setattr(order_executor_module, "OrderExecutor", DummyExecutor)

    data = DummyData(
        "AAPL.SMART",
        index=[
            datetime(2026, 4, 20, 14, 45, 0),
            datetime(2026, 4, 21, 14, 45, 0),
        ],
    )
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0, datas=[data])
    strategy = DummyStrategy(broker=broker, params={"rebalance_when": "weekly"})

    strategy.execute_rebalance(
        target_symbols=[data],
        top_k=1,
        rebalance_threshold=0.2,
        rebalance_when='next',
    )

    assert len(calculate_calls) == 1, "显式 rebalance_when='next' 时应生成调仓计划。"
    assert len(execute_calls) == 1, "显式 rebalance_when='next' 时应进入执行器。"


def test_should_execute_rebalance_rejects_invalid_rebalance_when(monkeypatch):
    """
    参数校验回归:
    非法 rebalance_when 应直接报错，避免静默回退为 bar。
    """
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0)
    strategy = DummyStrategy(broker=broker, params={})

    with pytest.raises(ValueError, match="Invalid rebalance_when"):
        strategy.should_execute_rebalance(
            target_symbols=broker.datas,
            rebalance_when='every_bar',
        )


def test_execute_rebalance_skips_unknown_targets_and_pushes_warning(monkeypatch):
    import common.rebalancer as rebalancer_module
    import common.order_executor as order_executor_module

    pushed = []
    calculate_calls = []

    class DummyAlarmManager:
        def push_text(self, content, level="INFO"):
            pushed.append({"content": content, "level": level})

    def fake_calculate_plan(**kwargs):
        calculate_calls.append(kwargs)
        return {"sell_clear": [], "reduce": [], "increase": [], "target_per_stock": 0.0}

    class DummyExecutor:
        def __init__(self, broker):
            self.broker = broker

        def execute_plan(self, plan):
            return None

    monkeypatch.setattr(rebalancer_module.PortfolioRebalancer, "calculate_plan", staticmethod(fake_calculate_plan))
    monkeypatch.setattr(order_executor_module, "OrderExecutor", DummyExecutor)
    monkeypatch.setattr(
        "strategies.base_strategy.runtime_notifications.push_text",
        DummyAlarmManager().push_text,
    )

    data = DummyData("AAPL.SMART")
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0, datas=[data])
    strategy = DummyStrategy(broker=broker, params={})

    strategy.execute_rebalance(
        target_symbols=[SimpleNamespace(_name="MSFT.SMART"), data],
        top_k=1,
        rebalance_threshold=0.2,
    )

    assert len(calculate_calls) == 1
    assert calculate_calls[0]["target_symbols"] == [data], "未知目标应在进入 rebalancer 前被跳过。"
    assert len(pushed) == 1
    assert pushed[0]["level"] == "WARNING"
    assert "unknown_targets" in pushed[0]["content"]


def test_execute_rebalance_resolves_same_symbol_target_to_managed_data(monkeypatch):
    import common.rebalancer as rebalancer_module
    import common.order_executor as order_executor_module

    calculate_calls = []

    def fake_calculate_plan(**kwargs):
        calculate_calls.append(kwargs)
        return {"sell_clear": [], "reduce": [], "increase": [], "target_per_stock": 0.0}

    class DummyExecutor:
        def __init__(self, broker):
            self.broker = broker

        def execute_plan(self, plan):
            return None

    monkeypatch.setattr(rebalancer_module.PortfolioRebalancer, "calculate_plan", staticmethod(fake_calculate_plan))
    monkeypatch.setattr(order_executor_module, "OrderExecutor", DummyExecutor)

    managed = DummyData("AAPL.SMART")
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0, datas=[managed])
    strategy = DummyStrategy(broker=broker, params={})
    alias_target = DummyData("AAPL")

    strategy.execute_rebalance(
        target_symbols=[alias_target],
        top_k=1,
        rebalance_threshold=0.2,
    )

    assert len(calculate_calls) == 1
    assert calculate_calls[0]["target_symbols"] == [managed]


def test_execute_rebalance_aliases_venue_suffix_with_unattended_warning(monkeypatch):
    """Venue 别名保留现有计划路径，但只推送一次 IM 告警。"""
    import common.order_executor as order_executor_module
    import common.rebalancer as rebalancer_module

    pushed = []
    calculate_calls = []

    class DummyExecutor:
        def __init__(self, broker):
            self.broker = broker

        def execute_plan(self, plan):
            return None

    def fake_calculate_plan(**kwargs):
        calculate_calls.append(kwargs)
        return {"sell_clear": [], "reduce": [], "increase": [], "target_per_stock": 0.0}

    monkeypatch.setattr(
        rebalancer_module.PortfolioRebalancer,
        "calculate_plan",
        staticmethod(fake_calculate_plan),
    )
    monkeypatch.setattr(order_executor_module, "OrderExecutor", DummyExecutor)
    monkeypatch.setattr(
        "strategies.base_strategy.runtime_notifications.push_text",
        lambda content, level="INFO": pushed.append((content, level)) or True,
    )

    managed = DummyData("AAPL.SMART")
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0, datas=[managed])
    strategy = DummyStrategy(broker=broker, params={})

    strategy.execute_rebalance(
        target_symbols=[SimpleNamespace(_name="AAPL.ARCA")],
        top_k=1,
        rebalance_threshold=0.2,
        rebalance_when="next",
    )

    assert calculate_calls[0]["target_symbols"] == [managed]
    assert len(pushed) == 1
    assert pushed[0][1] == "WARNING"
    assert "兼容策略" in pushed[0][0]


def test_positions_outside_symbol_pool_are_ignored_by_default(monkeypatch):
    """不在 strategy 标的池中的账户持仓默认保持不受管理。"""
    import common.order_executor as order_executor_module
    import common.rebalancer as rebalancer_module

    managed = DummyData("TLT.ARCA")
    target = DummyData("XLE.ARCA")
    outside_pool = DummyData("SPY.ARCA")

    class PoolBroker(DummyBroker):
        def __init__(self):
            super().__init__(
                cash=600.0,
                rebalance_cash=600.0,
                datas=[managed, target],
            )
            self.positions = {
                managed: SimpleNamespace(size=4.0, price=100.0),
                target: SimpleNamespace(size=0.0, price=100.0),
                outside_pool: SimpleNamespace(size=7.0, price=100.0),
            }

        def getposition(self, data):
            return self.positions[data]

        def get_current_price(self, data):
            return 100.0

    captured = {}

    class RecordingExecutor:
        def __init__(self, broker):
            self.broker = broker

        def execute_plan(self, plan):
            captured["plan"] = plan

    real_calculate_plan = rebalancer_module.PortfolioRebalancer.calculate_plan
    monkeypatch.setattr(
        rebalancer_module.PortfolioRebalancer,
        "calculate_plan",
        staticmethod(lambda **kwargs: (captured.update(kwargs) or real_calculate_plan(**kwargs))),
    )
    monkeypatch.setattr(order_executor_module, "OrderExecutor", RecordingExecutor)

    broker = PoolBroker()
    strategy = DummyStrategy(broker=broker, params={})
    allocatable, current_positions = strategy.get_strategy_isolated_capital()

    assert allocatable == pytest.approx(1000.0)
    assert current_positions == {managed: pytest.approx(400.0)}

    strategy.execute_rebalance(
        target_symbols=[target],
        top_k=1,
        rebalance_threshold=0.0,
        rebalance_when="next",
    )

    assert outside_pool not in captured["current_positions"]
    assert outside_pool not in captured["plan"]["sell_clear"]
    assert captured["plan"]["sell_clear"] == [managed]


def test_execute_rebalance_does_not_alias_futu_market_prefix(monkeypatch):
    """HK.09988 不得被映射到池内第一只 HK 标的。"""
    import common.order_executor as order_executor_module
    import common.rebalancer as rebalancer_module

    calculate_calls = []
    pushed = []

    def fake_calculate_plan(**kwargs):
        calculate_calls.append(kwargs)
        return {"sell_clear": [], "reduce": [], "increase": [], "target_per_stock": 0.0}

    class DummyExecutor:
        def __init__(self, broker):
            self.broker = broker

        def execute_plan(self, plan):
            return None

    monkeypatch.setattr(rebalancer_module.PortfolioRebalancer, "calculate_plan", staticmethod(fake_calculate_plan))
    monkeypatch.setattr(order_executor_module, "OrderExecutor", DummyExecutor)
    monkeypatch.setattr(
        "strategies.base_strategy.runtime_notifications.push_text",
        lambda content, level="INFO": pushed.append((content, level)) or True,
    )

    held = DummyData("HK.00700")
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0, datas=[held])
    strategy = DummyStrategy(broker=broker, params={})

    strategy.execute_rebalance(
        target_symbols=[SimpleNamespace(_name="HK.09988")],
        top_k=1,
        rebalance_threshold=0.2,
        rebalance_when="next",
    )

    assert calculate_calls[0]["target_symbols"] == []
    assert any("unknown_targets" in content for content, _level in pushed)


def test_execute_rebalance_truncates_targets_to_top_k(monkeypatch):
    import common.order_executor as order_executor_module
    import common.rebalancer as rebalancer_module

    calculate_calls = []
    pushed = []

    def fake_calculate_plan(**kwargs):
        calculate_calls.append(kwargs)
        return {"sell_clear": [], "reduce": [], "increase": [], "target_per_stock": 0.0}

    class DummyExecutor:
        def __init__(self, broker):
            self.broker = broker

        def execute_plan(self, plan):
            return None

    monkeypatch.setattr(rebalancer_module.PortfolioRebalancer, "calculate_plan", staticmethod(fake_calculate_plan))
    monkeypatch.setattr(order_executor_module, "OrderExecutor", DummyExecutor)
    monkeypatch.setattr(
        "strategies.base_strategy.runtime_notifications.push_text",
        lambda content, level="INFO": pushed.append((content, level)) or True,
    )

    first = DummyData("AAPL.SMART")
    second = DummyData("MSFT.SMART")
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0, datas=[first, second])
    strategy = DummyStrategy(broker=broker, params={})

    strategy.execute_rebalance(
        target_symbols=[first, second],
        top_k=1,
        rebalance_threshold=0.2,
        rebalance_when="next",
    )

    assert calculate_calls[0]["target_symbols"] == [first]
    assert calculate_calls[0]["select_top_k"] == 1
    assert any("超过 top_k" in content for content, _level in pushed)


def test_strategy_isolated_capital_matches_venue_pending_bidirectionally():
    data = DummyData("QQQ")
    broker = DummyBroker(cash=1000.0, rebalance_cash=1000.0, datas=[data])
    broker.getposition = lambda _data: SimpleNamespace(size=0.0, price=0.0)
    broker.get_pending_orders = lambda: [
        {"id": "1", "symbol": "QQQ.ISLAND", "direction": "BUY", "size": 2.0},
    ]
    strategy = DummyStrategy(broker=broker, params={})

    _allocatable, positions = strategy.get_strategy_isolated_capital()
    assert positions[data] == pytest.approx(200.0)


def test_strategy_isolated_capital_does_not_mix_futu_market_prefix_pending():
    held = DummyData("HK.00700")
    other = DummyData("HK.09988")
    broker = DummyBroker(cash=0.0, rebalance_cash=0.0, datas=[held, other])
    broker.getposition = lambda _data: SimpleNamespace(size=0.0, price=0.0)
    broker.get_pending_orders = lambda: [
        {"id": "1", "symbol": "HK.00700", "direction": "BUY", "size": 1.0},
    ]
    strategy = DummyStrategy(broker=broker, params={})

    _allocatable, positions = strategy.get_strategy_isolated_capital()
    assert held in positions
    assert other not in positions
