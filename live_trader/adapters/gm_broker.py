import datetime
import math
import os
import sys
import threading
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_UP
from types import SimpleNamespace

import pandas as pd

import config
from alarms.manager import AlarmManager
from common.live_execution_budget import resolve_live_run_budget_seconds
from common.live_process_supervisor import (
    LiveWorkerFailureKind,
    get_previous_live_worker_failure_kind,
    is_live_worker_process,
    is_live_worker_restart,
    report_live_worker_state,
    request_live_worker_restart,
)
from common.live_runtime import runtime_print
from common.log import coerce_dt
from common import runtime_notifications
from common.order_quantity import (
    align_quantity_down,
    normalize_quantity_step,
    positive_quantity,
    quantity_number,
)
from common.live_runtime import dependency_install_hint
from live_trader.engine import LiveTrader, on_order_status_callback
from ..data_bridge.data_warm import DAILY_SCHEDULE_HEALTH_LEAD_SECONDS, SchedulePlanner
from .base_broker import BaseLiveBroker, BaseOrderProxy


_GM_SDK_HEALTH_DEADLINE_SECONDS = 180.0
_GM_AGGRESSIVE_RETRY_SECONDS = 10.0
_GM_QUIET_PROBE_SECONDS = 10 * 60.0
_GM_CONNECTIVITY_LOG_INTERVAL_SECONDS = 10 * 60.0
_GM_TRADE_DISCONNECT_ALARM_DELAY_SECONDS = 5 * 60.0
_GM_API_IMPORT_ERROR = None
_GM_CSDK_IMPORT_ERROR = None


def _resolve_gm_connectivity_retry(
    now,
    parsed_schedule,
    prewarm_lead_seconds=0.0,
    active_after_seconds=600.0,
):
    """返回 GM 连接恢复所需的 ``(quiet, retry_delay, wake_at)``。"""

    if not parsed_schedule:
        return False, _GM_AGGRESSIVE_RETRY_SECONDS, None

    now_ts = pd.Timestamp(now)
    try:
        prewarm_lead = max(0.0, float(prewarm_lead_seconds or 0.0))
    except (TypeError, ValueError, OverflowError):
        prewarm_lead = 0.0
    if not math.isfinite(prewarm_lead):
        prewarm_lead = 0.0
    try:
        active_after = max(0.0, float(active_after_seconds or 0.0))
    except (TypeError, ValueError, OverflowError):
        active_after = 600.0
    if not math.isfinite(active_after):
        active_after = 600.0

    current_slot = SchedulePlanner.resolve_current_schedule_slot(now_ts, parsed_schedule)
    if parsed_schedule.get('kind') == 'daily':
        recovery_lead = max(
            float(DAILY_SCHEDULE_HEALTH_LEAD_SECONDS),
            prewarm_lead,
        )
        if current_slot is None:
            return False, _GM_AGGRESSIVE_RETRY_SECONDS, None
        current_slot = pd.Timestamp(current_slot)
        active_start = current_slot - pd.Timedelta(seconds=recovery_lead)
        active_end = current_slot + pd.Timedelta(seconds=active_after)
        if active_start <= now_ts <= active_end:
            return False, _GM_AGGRESSIVE_RETRY_SECONDS, None
        target_slot = (
            current_slot
            if now_ts < active_start
            else SchedulePlanner.advance_schedule_slot(current_slot, parsed_schedule)
        )
        wake_at = pd.Timestamp(target_slot) - pd.Timedelta(seconds=recovery_lead)
    else:
        interval_seconds = float(parsed_schedule.get('interval_seconds') or 0.0)
        if not math.isfinite(interval_seconds) or interval_seconds <= 0:
            return False, _GM_AGGRESSIVE_RETRY_SECONDS, None
        recovery_lead = max(
            prewarm_lead,
            max(0.0, interval_seconds - active_after),
        )
        if current_slot is not None:
            current_slot = pd.Timestamp(current_slot)
            if now_ts <= current_slot + pd.Timedelta(seconds=active_after):
                return False, _GM_AGGRESSIVE_RETRY_SECONDS, None

        next_slot = SchedulePlanner.resolve_next_schedule_slot(now_ts, parsed_schedule)
        if next_slot is None:
            return False, _GM_AGGRESSIVE_RETRY_SECONDS, None
        wake_at = pd.Timestamp(next_slot) - pd.Timedelta(seconds=recovery_lead)
        if now_ts >= wake_at:
            return False, _GM_AGGRESSIVE_RETRY_SECONDS, None

    seconds_to_wake = max(0.0, (wake_at - now_ts).total_seconds())
    if seconds_to_wake <= 0:
        return False, _GM_AGGRESSIVE_RETRY_SECONDS, None
    return True, min(_GM_QUIET_PROBE_SECONDS, seconds_to_wake), wake_at

try:
    from gm.api import order_target_percent, order_target_value, order_volume, current, get_cash, get_position as gm_get_position, subscribe, history, OrderType_Market, OrderType_Limit, MODE_LIVE, MODE_BACKTEST, \
        OrderStatus_New, OrderStatus_PartiallyFilled, OrderStatus_Filled, \
        OrderStatus_Canceled, OrderStatus_Rejected, OrderStatus_PendingNew, \
        OrderSide_Buy, OrderSide_Sell, PositionEffect_Open, PositionEffect_Close
    gm_api = sys.modules.get('gm.api')
    OrderStatus_PendingCancel = getattr(gm_api, 'OrderStatus_PendingCancel', object())
    OrderStatus_Expired = getattr(gm_api, 'OrderStatus_Expired', object())
except Exception as exc:
    _GM_API_IMPORT_ERROR = exc
    print(dependency_install_hint('gm', exc))
    order_target_percent = order_target_value = get_cash = gm_get_position = subscribe = history = OrderType_Market = OrderType_Limit = None
    MODE_LIVE = MODE_BACKTEST = None
    OrderStatus_New = OrderStatus_PartiallyFilled = OrderStatus_Filled = None
    OrderStatus_Canceled = OrderStatus_Rejected = OrderStatus_PendingNew = None
    OrderStatus_PendingCancel = OrderStatus_Expired = None
    OrderSide_Buy = OrderSide_Sell = None
    PositionEffect_Open = PositionEffect_Close = None

try:
    from gm.api import schedule
except Exception:
    schedule = None

try:
    from gm.api import set_serv_addr, set_token, ADJUST_PREV
except Exception:
    set_serv_addr = set_token = ADJUST_PREV = None

try:
    from gm.csdk.c_sdk import (
        py_gmi_set_strategy_id, gmi_set_mode, py_gmi_set_data_callback,
        py_gmi_set_backtest_config, py_gmi_run, gmi_init, gmi_poll,
        py_gmi_set_backtest_intraday
    )
except Exception as exc:
    _GM_CSDK_IMPORT_ERROR = exc
    if _GM_API_IMPORT_ERROR is None:
        print(dependency_install_hint('gm', exc))
    py_gmi_set_strategy_id = gmi_set_mode = py_gmi_set_data_callback = None
    py_gmi_set_backtest_config = py_gmi_run = gmi_init = gmi_poll = None
    py_gmi_set_backtest_intraday = None

try:
    from gm.model.storage import context  # 掘金全局上下文
except ImportError:
    context = None

try:
    from gm.callback import callback_controller  # 掘金回调控制器
except ImportError:
    callback_controller = None

try:
    from gm.api._errors import check_gm_status
except ImportError:
    check_gm_status = None


def _require_gm_api():
    """在使用 GM Broker 前检查 API，并给出 requirements.txt 安装指引。"""
    required = {
        'get_cash': get_cash,
        'get_position': gm_get_position,
        'order_target_percent': order_target_percent,
        'order_target_value': order_target_value,
    }
    missing = [name for name, value in required.items() if value is None]
    if missing:
        detail = _GM_API_IMPORT_ERROR or f"missing symbols: {', '.join(missing)}"
        raise ImportError(dependency_install_hint('gm', detail))


def _require_gm_runtime(mode=None):
    """按实盘或回测模式检查 GM 原生运行时 API，并给出安装指引。"""
    _require_gm_api()
    required = {
        'py_gmi_set_strategy_id': py_gmi_set_strategy_id,
        'gmi_set_mode': gmi_set_mode,
    }
    if mode == MODE_BACKTEST:
        required.update({
            'py_gmi_set_backtest_config': py_gmi_set_backtest_config,
            'py_gmi_run': py_gmi_run,
        })
    else:
        required.update({
            'gmi_init': gmi_init,
        })
    missing = [name for name, value in required.items() if value is None]
    if missing:
        detail = _GM_CSDK_IMPORT_ERROR or f"missing symbols: {', '.join(missing)}"
        raise ImportError(dependency_install_hint('gm', detail))


class GmOrderProxy(BaseOrderProxy):
    """掘金平台的订单代理具体实现"""

    @staticmethod
    def _field(order, name, default=None):
        """兼容 GM 的 DictLikeOrder、普通字典和属性对象。"""
        if isinstance(order, dict):
            return order.get(name, default)
        return getattr(order, name, default)

    def __init__(self, order, is_live, data=None):
        self.platform_order = order
        self.is_live = is_live
        self.data = data
        # 保留该单实际提交的数量，供基础券商进行批次记账和对账。
        # 不要从批次总量或后续成交快照反推该单数量。
        raw_volume = (
            order.get('volume') if isinstance(order, dict)
            else getattr(order, 'volume', None)
        )
        self.submitted_size = raw_volume
        self.requested_size = raw_volume

    @property
    def id(self):
        return self._field(self.platform_order, 'cl_ord_id', '')

    @property
    def status(self):
        return self._field(self.platform_order, 'status')

    @property
    def executed(self):
        """
        构造一个临时对象，模拟 Backtrader order.executed 的接口
        供策略层读取 size, price, value, comm
        """

        # 定义一个简单的类来承载数据
        class ExecutedStats:
            def __init__(self, gm_order):
                # 1. 成交数量
                self.size = GmOrderProxy._field(gm_order, 'filled_volume', 0)

                # 2. 成交均价 (filled_vwap 是掘金的成交均价字段)
                self.price = GmOrderProxy._field(gm_order, 'filled_vwap', 0.0)

                # 3. 成交金额 (Cost/Value)
                # 掘金通常有 filled_amount，如果没有则用 数量*均价 计算
                filled_amount = GmOrderProxy._field(gm_order, 'filled_amount', None)
                if filled_amount is not None:
                    self.value = filled_amount
                else:
                    self.value = self.size * self.price

                # 4. 手续费
                self.comm = GmOrderProxy._field(gm_order, 'commission', 0.0)
                self.dt = GmOrderProxy._extract_execution_dt(gm_order)

        return ExecutedStats(self.platform_order)

    @staticmethod
    def _extract_execution_dt(order):
        candidate_fields = (
            'filled_at',
            'filled_time',
            'updated_at',
            'updated_time',
            'transact_time',
            'transaction_time',
        )
        for field in candidate_fields:
            dt = coerce_dt(GmOrderProxy._field(order, field))
            if dt is not None:
                return dt
        return None

    # 根据模式动态判断
    def is_completed(self) -> bool:
        if self.is_live:
            # 实盘模式：必须是最终成交
            return self.status == OrderStatus_Filled
        else:
            # 回测模式：放行 PendingNew (兼容掘金回测)
            # 因为回测框架不负责实盘的回测，且掘金的下单是异步过程无法实时获取订单状态，因此修改is_completed检查的常量。
            # 在实盘环境下仅触发信号，因此暂且放行OrderStatus_PendingNew挂单状态
            return self.status == OrderStatus_Filled \
                or self.status == OrderStatus_PendingNew

    def is_canceled(self) -> bool: return self.status == OrderStatus_Canceled

    def is_rejected(self) -> bool: return self.status == OrderStatus_Rejected

    def is_pending(self) -> bool:
        status = self.status
        # 回测兼容：PendingNew 被上层视为 completed
        if not self.is_live and status == OrderStatus_PendingNew:
            return False
        active_states = {
            OrderStatus_New,
            OrderStatus_PartiallyFilled,
            OrderStatus_PendingNew,
            OrderStatus_PendingCancel,
        }
        return status in active_states

    def is_accepted(self) -> bool:
        status = self.status
        # 回测兼容：PendingNew 被上层视为 completed
        if not self.is_live and status == OrderStatus_PendingNew:
            return False
        active_states = {
            OrderStatus_New,
            OrderStatus_PartiallyFilled,
            OrderStatus_PendingNew,
            OrderStatus_PendingCancel,
        }
        return status in active_states

    def is_buy(self) -> bool:
        return self._field(self.platform_order, 'side') == OrderSide_Buy

    def is_sell(self) -> bool:
        return self._field(self.platform_order, 'side') == OrderSide_Sell


class GmBrokerAdapter(BaseLiveBroker):
    """掘金平台交易执行器（GM session 绑定单一账户）。"""
    _DEFAULT_LIVE_SLIPPAGE = 0.0001
    # 实盘买单按单笔最低佣金预留资金；模拟盘实测每笔至少收 5 元，偏保守只会少买不会超买。
    _MIN_LIVE_BUY_COMMISSION = 5.0
    # 占资多笔加减后会留下约 1e-12 的浮点残差；低于该值视为已归零，否则现金基准永远不会重取。
    _CASH_BASELINE_EPSILON = 1e-6

    def __init__(self, context, cash_override=None, commission_override=None, slippage_override=None):
        _require_gm_api()
        if slippage_override is None:
            slippage_override = self._DEFAULT_LIVE_SLIPPAGE
        super().__init__(context, cash_override, commission_override, slippage_override)
        self.is_live = self.is_live_mode(context)  # 保存当前是否为实盘

    @staticmethod
    def _to_nonnegative_int(value, default=0):
        try:
            return max(0, int(float(value)))
        except Exception:
            return default

    def get_order_lot_size(self, data) -> float:
        """返回 GM 标的的数量步长；沪深股票买入至少按 100 股整手。"""
        configured = normalize_quantity_step(
            self._runtime_setting('LOT_SIZE', getattr(config, 'LOT_SIZE', 1))
        )
        symbol = str(getattr(data, '_name', '') or '').strip().upper()
        market = symbol.split('.', 1)[0]
        if market in {'SHSE', 'SZSE', 'SH', 'SZ'}:
            return max(configured, 100.0)
        return configured

    def _find_position(self, symbol):
        if self.is_live:
            try:
                # GM schedule callback 和 QuantAda 的有界结算等待都运行在 SDK poll 线程上。
                # 等待期间 context 账户缓存无法消费成交 callback。
                # 使用 SDK 同步柜台查询作为 live 事实来源。
                positions = self._query_live_positions()
                self._last_position_snapshot_fetch_failed = False
                self._last_position_snapshot_fetch_error = None
            except Exception as e:
                self._last_position_snapshot_fetch_failed = True
                self._last_position_snapshot_fetch_error = e
                raise RuntimeError(f"GM live position query failed: {e}") from e
        else:
            if not hasattr(self._context, 'account'):
                return None
            try:
                positions = self._context.account().positions()
            except Exception:
                return None

        for p in positions:
            position_symbol = p.get('symbol') if isinstance(p, dict) else getattr(p, 'symbol', None)
            if position_symbol == symbol:
                return p
        return None

    @staticmethod
    def _object_field(value, field, default=None):
        if isinstance(value, dict):
            return value.get(field, default)
        return getattr(value, field, default)

    @staticmethod
    def _cn_live_price_tick(symbol):
        """国内股票最小价位 0.01，基金/ETF 为 0.001。按代码前缀区分股票与基金/ETF；可转债等未单独处理。"""
        code = str(symbol or '').split('.')[-1]
        if code.startswith(('5', '15', '16', '18')):
            return Decimal('0.001')
        return Decimal('0.01')

    @staticmethod
    def _align_price_to_tick(price, tick, rounding):
        """按最小价位对齐保护价；rounding 为 ROUND_DOWN 或 ROUND_UP。"""
        try:
            value = Decimal(str(price))
            step = Decimal(str(tick))
        except (InvalidOperation, TypeError, ValueError):
            return 0.0
        if value <= 0 or step <= 0:
            return 0.0
        aligned = (value / step).to_integral_value(rounding=rounding) * step
        return float(aligned)

    @staticmethod
    def _floor_price_to_tick(price, tick):
        """将保护价向下对齐到最小价位，避免四舍五入又回到最新价。"""
        return GmBrokerAdapter._align_price_to_tick(price, tick, ROUND_DOWN)

    @staticmethod
    def _ceil_price_to_tick(price, tick):
        """将保护价向上对齐到最小价位，避免四舍五入后仍落在最新价档。"""
        return GmBrokerAdapter._align_price_to_tick(price, tick, ROUND_UP)

    @staticmethod
    def _offset_price_by_ticks(price, tick, steps):
        """按最小价位平移档位；steps 为负则向下。结果<=0 时返回 0。"""
        aligned = GmBrokerAdapter._floor_price_to_tick(price, tick)
        if aligned <= 0:
            return 0.0
        try:
            step = Decimal(str(tick))
            value = Decimal(str(aligned)) + (step * Decimal(int(steps)))
        except (InvalidOperation, TypeError, ValueError):
            return 0.0
        if value <= 0:
            return 0.0
        return float(value)

    def _best_quote_price(self, symbol, field):
        """读取当前盘口第一档买一/卖一；没有有效报价时返回 0。"""
        ticks = current(symbols=symbol) or []
        tick = ticks[0] if ticks else None
        quotes = self._object_field(tick, 'quotes', []) if tick is not None else []
        if isinstance(quotes, dict):
            quotes = [quotes]
        for quote in quotes or []:
            raw = self._object_field(quote, field, 0.0)
            try:
                value = float(raw)
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(value) and value > 0:
                return value
        return 0.0

    def _ensure_single_live_account(self):
        """GM 会话意外暴露多个账户时安全失败。"""
        if not self.is_live or context is None or not hasattr(context, 'accounts'):
            return
        try:
            accounts = list((context.accounts or {}).values())
        except Exception as e:
            raise RuntimeError(f"GM account registry query failed: {e}") from e
        if len(accounts) != 1:
            raise RuntimeError(
                "GM session must expose exactly one account; "
                f"visible_accounts={len(accounts)}"
            )
        if not str(self._object_field(accounts[0], 'id', '') or '').strip():
            raise RuntimeError("GM account registry contains an account without id")

    def _fetch_cash_snapshot(self):
        self._ensure_single_live_account()
        try:
            return get_cash()
        except Exception as e:
            raise RuntimeError(f"GM cash query failed: {e}") from e

    def _query_live_positions(self):
        self._ensure_single_live_account()
        try:
            positions = gm_get_position()
        except Exception as e:
            raise RuntimeError(f"GM position query failed: {e}") from e
        if positions is None:
            raise RuntimeError("GM position snapshot is unavailable")
        return positions

    def _resolve_sellable_volume(self, p, total_size):
        """
        官方字段优先级:
        1) available_now (实盘当前可用仓位)
        2) available (非挂单冻结仓位)
        3) volume - volume_today (available_now 在回测不可用时的兜底)
        """
        raw_available_now = self._object_field(p, 'available_now')
        if raw_available_now is not None:
            return min(total_size, self._to_nonnegative_int(raw_available_now, default=0))

        raw_available = self._object_field(p, 'available')
        if raw_available is not None:
            return min(total_size, self._to_nonnegative_int(raw_available, default=0))

        raw_volume_today = self._object_field(p, 'volume_today')
        if raw_volume_today is not None:
            volume_today = self._to_nonnegative_int(raw_volume_today, default=0)
            return max(0, min(total_size, total_size - volume_today))

        return total_size

    def getcash(self):
        """ 获取可用资金 (Backtrader 命名风格)"""
        return self._fetch_real_cash()

    def getvalue(self):
        """获取账户总资产 (NAV)"""
        # get_cash() 返回的是 AccountCash 对象，.nav 即为总资产
        cash = self._fetch_cash_snapshot()
        nav = cash.get('nav') if isinstance(cash, dict) else getattr(cash, 'nav', None)
        if nav is None:
            raise RuntimeError("GM account cash snapshot has no nav field")
        return nav

    def get_pending_orders(self) -> list:
        """掘金：获取在途订单"""
        if not self.is_live:
            self._last_pending_orders_fetch_failed = False
            self._last_pending_orders_fetch_error = None
            return []  # 回测模式下引擎自带瞬间成交，无视在途

        res = []
        try:
            _require_gm_api()
            get_unfinished_orders = getattr(sys.modules.get('gm.api'), 'get_unfinished_orders', None)
            if not callable(get_unfinished_orders):
                raise ImportError(dependency_install_hint('gm', 'gm.api.get_unfinished_orders is unavailable'))
            orders = self._query_unfinished_orders_single_account(get_unfinished_orders)
            if orders is None:
                # 轻量 SDK/测试桩可能不暴露 native 的逐账户查询 primitive，真实 GM session 会暴露。
                orders = get_unfinished_orders()
            for o in orders:
                order_id = str(self._object_field(o, 'cl_ord_id', '') or '').strip()
                symbol = str(self._object_field(o, 'symbol', '') or '').strip()
                side = self._object_field(o, 'side')
                if side == OrderSide_Buy:
                    direction = 'BUY'
                elif side == OrderSide_Sell:
                    direction = 'SELL'
                else:
                    raise RuntimeError(
                        f"GM pending order has unknown side: id={order_id!r}, side={side!r}"
                    )

                raw_volume = self._object_field(o, 'volume', 0)
                raw_filled_volume = self._object_field(o, 'filled_volume', 0)
                try:
                    volume = Decimal(str(raw_volume if raw_volume not in (None, '') else 0))
                    filled_volume = Decimal(
                        str(raw_filled_volume if raw_filled_volume not in (None, '') else 0)
                    )
                except (InvalidOperation, TypeError, ValueError) as e:
                    raise RuntimeError(
                        f"GM pending order has invalid quantity: id={order_id!r}"
                    ) from e
                if (
                    not volume.is_finite()
                    or not filled_volume.is_finite()
                    or volume < 0
                    or filled_volume < 0
                ):
                    raise RuntimeError(f"GM pending order has invalid quantity: id={order_id!r}")
                remaining = volume - filled_volume
                if not order_id:
                    raise RuntimeError("GM pending order is missing cl_ord_id")
                if not symbol:
                    raise RuntimeError(f"GM pending order is missing symbol: id={order_id!r}")
                if remaining == 0 and volume > 0:
                    # 终态回报滞后时 GM 仍可能把已全部成交的委托列为未完成；已成交量证明无剩余，
                    # 与 Futu/IB 一致直接跳过，不能让单笔滞后记录把整份在途快照标记为不可信。
                    # 已成交量大于委托量（剩余为负）是非法记录，必须落到下面的校验使快照不可信。
                    continue
                if not remaining.is_finite() or remaining <= 0:
                    raise RuntimeError(
                        f"GM pending order has non-positive remaining size: "
                        f"id={order_id!r}, volume={volume!r}, filled_volume={filled_volume!r}"
                    )
                # 委托创建时间供隔夜清理区分当日单；无法解析时不输出该字段，按未知（隔夜）处理。
                try:
                    created_at = pd.to_datetime(self._object_field(o, 'created_at'), errors='coerce')
                except (TypeError, ValueError, OverflowError):
                    created_at = None
                if created_at is None or pd.isna(created_at):
                    created_at = None
                elif created_at.tzinfo is None:
                    created_at = created_at.tz_localize('Asia/Shanghai')
                pending_item = {
                    'id': order_id,
                    'symbol': symbol,
                    'direction': direction,
                    # 未成交数量 = 委托总数 - 已成交数
                    'size': quantity_number(remaining),
                    # GM 官方撤单接口要求订单自身的 account_id；这是 SDK
                    # 返回的订单元数据，不是可配置的账户路由。
                    'account_id': self._object_field(o, 'account_id', ''),
                }
                if created_at is not None:
                    pending_item['created_at'] = created_at
                res.append(pending_item)
            self._last_pending_orders_fetch_failed = False
            self._last_pending_orders_fetch_error = None
        except Exception as e:
            # 部分收集的列表不安全：调用方可能把缺少 BUY/SELL 解释为可以提交或清理另一笔订单。
            # health flag 是权威失败信号，返回空列表可阻止直接消费者误用部分 broker 事实。
            res = []
            self._last_pending_orders_fetch_failed = True
            self._last_pending_orders_fetch_error = e
            self._runtime_log(f"[GmBroker] 获取在途订单失败: {e}")
        return res

    def _query_unfinished_orders_single_account(self, public_query):
        """读取唯一 GM 账户，不继承 SDK 的静默跳过行为。

        ``gm.api.get_unfinished_orders`` 会遍历账户，某个 native 请求失败时仍
        继续执行。GM adapter 只有单账户，因此 SDK 暴露对应 primitive 时直接
        查询该账户，让 pending health flag 区分空订单簿和请求失败；``None``
        只保留给精简测试桩。
        """
        if context is None or not self.is_live:
            return None
        try:
            account_values = list((context.accounts or {}).values())
        except Exception as e:
            raise RuntimeError(f"GM account registry query failed: {e}") from e
        if len(account_values) != 1:
            raise RuntimeError(
                "GM session must expose exactly one account for pending queries; "
                f"visible_accounts={len(account_values)}"
            )
        account_id = str(self._object_field(account_values[0], 'id', '') or '').strip()
        if not account_id:
            raise RuntimeError("GM account registry contains an account without id")

        sdk_globals = getattr(public_query, '__globals__', None)
        if not isinstance(sdk_globals, dict):
            raise RuntimeError("GM SDK pending-order query primitives are unavailable")
        request_cls = sdk_globals.get('GetUnfinishedOrdersReq')
        query = sdk_globals.get('py_gmi_get_unfinished_orders')
        status_failed = sdk_globals.get('c_status_fail')
        orders_cls = sdk_globals.get('Orders')
        to_dict = sdk_globals.get('protobuf_to_dict')
        dict_like_order = sdk_globals.get('DictLikeOrder')
        if not all(callable(item) for item in (request_cls, query, status_failed, orders_cls, to_dict, dict_like_order)):
            raise RuntimeError("GM SDK pending-order query primitives are unavailable")

        request = request_cls()
        request.account_id = account_id
        status, raw_result = query(request.SerializeToString())
        if status_failed(status, 'py_gmi_get_unfinished_orders'):
            raise RuntimeError(
                f"GM pending-order query failed for the sole account={account_id!r}, status={status!r}"
            )
        if not raw_result:
            return []

        parsed = orders_cls()
        parsed.ParseFromString(raw_result)
        result_orders = []
        for raw_order in parsed.data:
            try:
                order = to_dict(
                    raw_order,
                    including_default_value_fields=True,
                    dcls=dict_like_order,
                )
            except TypeError:
                order = to_dict(raw_order, including_default_value_fields=True)
            if isinstance(order, dict) and not order.get('account_id'):
                order['account_id'] = account_id
            result_orders.append(order)
        return result_orders

    def cancel_pending_order(self, order_id: str) -> bool:
        """掘金：按委托ID取消在途单（最小兼容实现）"""
        if not self.is_live:
            return False
        oid = str(order_id or '').strip()
        if not oid:
            return False

        try:
            _require_gm_api()
            gm_api = sys.modules.get('gm.api')
            if gm_api is None:
                raise ImportError(dependency_install_hint('gm', 'gm.api is unavailable'))
            pending_orders = self.get_pending_orders()
            if getattr(self, '_last_pending_orders_fetch_failed', False):
                detail = getattr(self, '_last_pending_orders_fetch_error', None)
                self._runtime_log(
                    f"[GmBroker] cancel_pending_order skipped ({oid}): untrusted snapshot ({detail})."
                )
                return False

            target = next(
                (po for po in pending_orders if str(po.get('id', '') or '') == oid),
                None,
            )
            if target is None:
                return False

            cancel_payload = {
                'cl_ord_id': oid,
                'account_id': str(target.get('account_id', '') or ''),
            }
            cancel_funcs = [
                getattr(gm_api, 'order_cancel', None),
                getattr(gm_api, 'cancel_order', None),
            ]
            for fn in cancel_funcs:
                if not callable(fn):
                    continue
                for arg in (cancel_payload, oid):
                    try:
                        fn(arg)
                        return True
                    except TypeError:
                        continue
                    except Exception:
                        continue

            self._runtime_log(f"[GmBroker] No compatible cancel API found for order {oid}.")
            return False
        except Exception as e:
            self._runtime_log(f"[GmBroker] cancel_pending_order failed ({oid}): {e}")
            return False

    # 实盘引擎调用此方法设置当前时间时，我们将其转换为无时区的北京时间
    # 这样 engine.py 中对比 df.index (无时区) 和 current_dt (无时区) 就不会报错了
    def set_datetime(self, dt):
        if dt is not None:
            # 1. 掘金传回来的是 python datetime，先转为 pandas Timestamp
            #    这样才能使用 .tz_convert 方法
            dt = pd.Timestamp(dt)

            if dt.tzinfo is not None:
                # 2. 先转为北京时间 (确保数值是 +8 区的)
                # 3. 再剥离时区 (变成 Naive，适配 Backtrader)
                dt = dt.tz_convert('Asia/Shanghai').tz_localize(None)

        super().set_datetime(dt)

    @staticmethod
    def is_live_mode(context) -> bool:
        """掘金平台实盘模式的具体判断逻辑"""
        if MODE_LIVE is None: return False
        return hasattr(context, 'mode') and context.mode == MODE_LIVE

    @staticmethod
    def extract_run_config(context) -> dict:
        """从掘金的context中提取回测参数，并转换为框架的标准配置格式"""
        if MODE_BACKTEST is not None and hasattr(context, 'mode') and context.mode == MODE_BACKTEST:
            print("[GmAdapter] Backtest mode detected. Extracting parameters from context.")
            config = {
                'start_date': context.backtest_start_time,
                'end_date': context.backtest_end_time,
                'cash': context.account().cash.available,
            }
            return config
        return {}

    # 1. 查钱
    def _init_cash(self):
        """构造 live GM session 时避免查询账户。

        live engine 在 SDK session 初始化后执行显式且有界的账户健康探针；回测保留 base 的同步初始化路径。
        """
        if self.is_live_mode(self._context):
            return 0.0
        return super()._init_cash()

    def _fetch_real_cash(self):
        cash = self._fetch_cash_snapshot()
        available = cash.get('available') if isinstance(cash, dict) else getattr(cash, 'available', None)
        if available is None:
            raise RuntimeError("GM account cash snapshot has no available field")
        return available

    def _spendable_cash(self):
        """GM available 已扣除挂单冻结与已成交买单；本地虚拟占资只扣除柜台尚未体现的部分，避免双重扣减。

        掘金在调度回调内不处理成交回调，本地占资要到下一次回调才释放，而柜台 available 在冻结或成交时已实扣；
        模拟盘实测两笔买单成交后，旧口径会把同一笔钱再扣一次，排在后面的标的被少买或跳过。
        本地占资为 0 时记录柜台 available 作为基准；占资期间柜台已体现的部分 = max(0, 基准 - 当前 available)，
        只扣 max(0, 占资 - 已体现)。基准随占资归零自动重取，不跨越占资生命周期，不持久化。
        卖出回款会抬高 available、让已体现部分偏小，结果只会更保守；外部委托压低 available 时可能偏宽，
        柜台拒单后走原有降档路径。缺基准时回退为 order_frozen 口径，快照也缺该字段时完整扣减。
        """
        available = float(self._fetch_real_cash())
        virtual_spent = float(getattr(self, '_virtual_spent_cash', 0.0) or 0.0)
        if virtual_spent <= self._CASH_BASELINE_EPSILON:
            self._gm_cash_baseline = available
            return max(0.0, available)
        baseline = getattr(self, '_gm_cash_baseline', None)
        if baseline is not None and math.isfinite(baseline):
            reflected = max(0.0, baseline - available)
            virtual_spent = max(0.0, virtual_spent - reflected)
        else:
            cash = self._fetch_cash_snapshot()
            raw_frozen = cash.get('order_frozen') if isinstance(cash, dict) else getattr(cash, 'order_frozen', None)
            try:
                order_frozen = float(raw_frozen)
            except (TypeError, ValueError):
                order_frozen = None
            if order_frozen is not None and math.isfinite(order_frozen) and order_frozen > 0:
                virtual_spent = max(0.0, virtual_spent - order_frozen)
        return max(0.0, available - virtual_spent)

    def get_cash(self):
        """覆盖基类: 使用 _spendable_cash，避免 available 与本地虚拟占资双重扣减挂单资金。"""
        with self._ledger_lock:
            cash = self._spendable_cash()
        if self._cash_override is not None:
            return min(cash, self._cash_override)
        return cash

    def is_account_snapshot_trusted(self) -> bool:
        """校验 live GM session 是否暴露当前账户数据。

        SDK 已连接时，在 terminal 恢复阶段仍可能没有账户快照；engine 必须让本轮安全失败，不能把缺失现金/持仓当成合法零账户。
        """
        if not self.is_live:
            return True
        try:
            cash = self._fetch_cash_snapshot()
            available = (
                cash.get('available') if isinstance(cash, dict)
                else getattr(cash, 'available', None)
            )
            if available is None:
                raise RuntimeError('GM account cash snapshot has no available field')
            try:
                available = float(available)
            except (TypeError, ValueError, OverflowError) as e:
                raise RuntimeError('GM account available cash is not numeric') from e
            if not math.isfinite(available):
                raise RuntimeError('GM account available cash is not finite')
            # 空列表是合法空仓；None 表示根本没有返回快照，不能解释为空仓持有。
            self._query_live_positions()
            self._last_account_snapshot_fetch_failed = False
            self._last_account_snapshot_fetch_error = None
            return True
        except Exception as e:
            self._last_account_snapshot_fetch_failed = True
            self._last_account_snapshot_fetch_error = e
            return False

    # 2. 查持仓
    def get_position(self, data):
        class Pos:
            size = 0; price = 0.0; sellable = 0

        p = self._find_position(data._name)
        if p is not None:
            o = Pos()
            o.size = self._to_nonnegative_int(self._object_field(p, 'volume', 0), default=0)
            o.price = self._object_field(p, 'vwap', 0.0) or 0.0
            o.sellable = self._resolve_sellable_volume(p, o.size)
            return o
        return Pos()

    def get_sellable_position(self, data):
        p = self._find_position(data._name)
        if p is not None:
            total_size = self._to_nonnegative_int(self._object_field(p, 'volume', 0), default=0)
            return self._resolve_sellable_volume(p, total_size)
        return 0

    # 3. 查价
    def get_current_price(self, data):
        try:
            ticks = current(symbols=data._name) or []
            if not ticks:
                return 0.0
            tick = ticks[0]
            price = self._object_field(tick, 'price', 0.0)
            price = float(price or 0.0)
            return price if math.isfinite(price) and price > 0 else 0.0
        except Exception as e:
            self._runtime_log(f"[GmBroker 警告] 获取 {data._name} 当前价格失败：{e}")
            return 0.0

    # 4. 发单
    def _submit_order(self, data, volume, side, price):
        gm_side = OrderSide_Buy if side == 'BUY' else OrderSide_Sell

        # BaseLiveBroker 通常会在进入适配器前拆分买卖数量。这里保留适配器
        # 最终熔断边界：无论是过期调用方、自定义策略还是重连期间的配置竞争，
        # 都不能把 GM 柜台必然拒绝的超限数量发送出去。
        if self.is_live:
            configured_limit = positive_quantity(
                self._runtime_setting('BROKER_LOT_LIMITS', 0)
            )
            if configured_limit > 0:
                lot_size = self.get_order_lot_size(data)
                effective_limit = align_quantity_down(configured_limit, lot_size)
                requested_volume = positive_quantity(volume)
                if effective_limit <= 0 or requested_volume > effective_limit:
                    self._last_order_target_skip_reason = 'broker_lot_limit_exceeded'
                    message = (
                        f"[GmBroker 错误] {side} {data._name} 已在本地拦截："
                        f"请求数量={requested_volume}，单笔上限={effective_limit}，"
                        f"LOT_SIZE={lot_size}。未向 GM 发送超限委托。"
                    )
                    self._runtime_log(message)
                    runtime_notifications.push_text(message, level='ERROR')
                    return None

        # === 核心分歧逻辑 ===
        # 回测 (Backtest): 使用 市价单 (Market)。
        #   尽可能和backtester回测结果对齐，券商回测的唯一作用是：测试代码有没有 Bug（会不会报错）。 至于它跑出来的收益率是 59% 还是 86%，已经不重要。
        #   理由: 掘金回测引擎的市价单能以 Open 价成交，还原真实低开红利。限价单在回测中可能以 Limit 价成交，导致低开时买贵。
        # 实盘 BUY/SELL 均使用市价单：调仓的目标是尽快完成换仓，不把最新成交价
        # 微调后伪装成限价单，避免买一/卖一偏离最新价时订单长时间留在柜台。
        # GM 的 order_volume() 中，国内市场市价单的 price 是保护价，不会把订单
        # 变回限价单；该保护价同时也是柜台可能冻结资金的上限估算。
        # 实盘 SELL 的保护价是成交下限：必须不高于买一并向下按滑点/最小价位取整。
        # 若把最新价原样传入，买一更低时会像限价单一样挂住，挤占本轮终态窗口。

        if self.is_live:
            slippage = self._slippage_override if self._slippage_override is not None else self._DEFAULT_LIVE_SLIPPAGE
            try:
                slippage = max(0.0, float(slippage))
            except (TypeError, ValueError, OverflowError):
                slippage = self._DEFAULT_LIVE_SLIPPAGE

            commission = self._commission_override if self._commission_override is not None else 0.0003
            try:
                commission = max(0.0, float(commission))
            except (TypeError, ValueError, OverflowError):
                commission = 0.0003

            if side == 'BUY':
                # --- 实盘买入逻辑（市价 + 保护价）---
                try:
                    base_price = float(price)
                except (TypeError, ValueError, OverflowError):
                    base_price = 0.0
                if not math.isfinite(base_price) or base_price <= 0:
                    self._last_order_target_skip_reason = 'invalid_buy_price'
                    self._runtime_log(
                        f"[GmBroker 警告] BUY {data._name} 缺少有效价格：price={price!r}，跳过发单。"
                    )
                    return None

                # 国内市场市价 BUY 的 price 是保护价，至少覆盖当前最优卖价，
                # 并按最小价位向上取整。仅使用最新成交价上浮极小滑点仍可能低于卖一，
                # 或被柜台按档位收到最新价。行情查询失败时退回带滑点的最新价再对齐，
                # 不因一次盘口短暂缺失而放弃本次已通过价格检查的买单。
                tick = self._cn_live_price_tick(getattr(data, '_name', ''))
                protection_price = base_price * (1.0 + slippage)
                ask_price = 0.0
                try:
                    ask_price = self._best_quote_price(data._name, 'ask_p')
                    if ask_price > 0:
                        protection_price = max(
                            protection_price,
                            ask_price * (1.0 + slippage),
                        )
                except Exception:
                    # get_current_price 已经成功提供了基准价；盘口快照失败时
                    # 使用该基准价保护，不把可恢复的报价问题升级为拒绝下单。
                    pass

                freeze_price = self._ceil_price_to_tick(protection_price, tick)
                if ask_price <= 0:
                    last_on_tick = self._floor_price_to_tick(base_price, tick)
                    if last_on_tick > 0 and freeze_price <= last_on_tick:
                        # 无卖一时即使滑点为 0，也不能把最新价原样当作买入保护上限。
                        freeze_price = self._offset_price_by_ticks(last_on_tick, tick, 1)
                if freeze_price <= 0:
                    self._last_order_target_skip_reason = 'invalid_buy_price'
                    self._runtime_log(
                        f"[GmBroker 警告] BUY {data._name} 保护价上调后无效："
                        f"price={price!r}，跳过发单。"
                    )
                    return None
                actual_price = freeze_price
                order_type = OrderType_Market
            else:
                # --- 实盘卖出逻辑（市价 + 买一保护下限）---
                # GM 市价 SELL 的 price 是保护下限，不是限价。必须覆盖买一并向下
                # 留出滑点/最小价位；最新价高于买一时，原样传入会把市价单卡在盘口。
                try:
                    base_price = float(price)
                except (TypeError, ValueError, OverflowError):
                    base_price = 0.0
                if not math.isfinite(base_price) or base_price <= 0:
                    self._last_order_target_skip_reason = 'invalid_sell_price'
                    self._runtime_log(
                        f"[GmBroker 警告] 国内市价 SELL 缺少有效保护价："
                        f"{data._name} price={price!r}，跳过发单。"
                    )
                    return None

                protection_price = base_price * (1.0 - slippage)
                bid_price = 0.0
                try:
                    bid_price = self._best_quote_price(data._name, 'bid_p')
                    if bid_price > 0:
                        protection_price = min(
                            protection_price,
                            bid_price * (1.0 - slippage),
                        )
                except Exception:
                    # 基准价已通过检查；盘口缺失时用最新价向下缓冲，仍提交市价单。
                    pass

                tick = self._cn_live_price_tick(getattr(data, '_name', ''))
                actual_price = self._floor_price_to_tick(protection_price, tick)
                if bid_price <= 0:
                    last_on_tick = self._floor_price_to_tick(base_price, tick)
                    if last_on_tick > 0 and actual_price >= last_on_tick:
                        # 无买一时即使滑点为 0，也不能把最新价原样当作卖出保护下限。
                        actual_price = self._offset_price_by_ticks(last_on_tick, tick, -1)
                if actual_price <= 0:
                    # 价格靠近 1 个最小价位时，滑点向下取整会落到 0。
                    # 有买一则退回买一档，无买一则退回 1 个最小价位，避免拒发可卖委托。
                    if bid_price > 0:
                        actual_price = self._floor_price_to_tick(bid_price, tick)
                    elif tick > 0:
                        actual_price = float(tick)
                if actual_price <= 0:
                    self._last_order_target_skip_reason = 'invalid_sell_price'
                    self._runtime_log(
                        f"[GmBroker 警告] 国内市价 SELL 保护价取整后无效："
                        f"{data._name} price={price!r} protection={protection_price!r}，跳过发单。"
                    )
                    return None
                freeze_price = 0
                order_type = OrderType_Market

        else:
            # --- 回测逻辑 (Market) ---
            # 即使是 Market 单，我们也需要预估冻结资金来做 Auto-Downsize
            # A股通常冻结涨停价，回测中我们保守估算 1.1 倍 (10%涨停) 作为冻结基准
            freeze_buffer = 1.1
            if side == 'BUY':
                freeze_price = price * freeze_buffer
            else:
                freeze_price = 0  # 卖出不查钱

            # 回测中市价单不需要指定 price (或者传0)，引擎按 Open 撮合
            actual_price = 0
            order_type = OrderType_Market

        # 2. 资金预检查与自动降级 (仅买入)
        if side == 'BUY':
            # 拆单批次已经持有一次性可用预算，避免首笔被柜台冻结后又重复扣减
            # 本地虚拟占资。普通单仍沿用实时现金 + 虚拟账本的保守口径。
            batch_cash_budget = getattr(self, '_buy_batch_cash_budget', None)
            if batch_cash_budget is None:
                available_cash = self._spendable_cash()
            else:
                available_cash = float(batch_cash_budget)
            if available_cash < 0:
                available_cash = 0.0

            # 实盘下 freeze_price 已含滑点，此处仅补手续费，避免重复计入滑点。
            if self.is_live:
                cost_multiplier = 1.0 + commission
            else:
                cost_multiplier = self.safety_multiplier

            if freeze_price <= 0:
                self._runtime_log(
                    f"[GmBroker Warning] 无法获取 {data._name} 的有效价格 (price={price})，拒绝计算并跳过发单。"
                )
                return None

            def _estimate_buy_cost(order_volume):
                notional = order_volume * freeze_price
                if self.is_live:
                    return notional + max(
                        notional * commission,
                        self._MIN_LIVE_BUY_COMMISSION,
                    )
                return notional * cost_multiplier

            estimated_cost = _estimate_buy_cost(volume)

            if estimated_cost > available_cash:
                old_volume = volume
                lot_size = self.get_order_lot_size(data)
                if self.is_live:
                    percentage_fee_limit = available_cash / (freeze_price * cost_multiplier)
                    minimum_fee_limit = max(
                        0.0,
                        available_cash - self._MIN_LIVE_BUY_COMMISSION,
                    ) / freeze_price
                    volume = align_quantity_down(
                        min(percentage_fee_limit, minimum_fee_limit),
                        lot_size,
                    )
                    while volume >= lot_size and _estimate_buy_cost(volume) > available_cash:
                        volume = align_quantity_down(volume - lot_size, lot_size)
                else:
                    volume = align_quantity_down(
                        available_cash / (freeze_price * cost_multiplier),
                        lot_size,
                    )
                min_volume = lot_size
                if volume < min_volume:
                    self._last_order_target_skip_reason = 'insufficient_cash_for_min_lot'
                    self._runtime_log(
                        f"[GmBroker Warning] Buy {data._name} skipped. "
                        f"Cash ({available_cash:.2f}) insufficient for minimum lot {min_volume} "
                        f"after cash-fit downsize."
                    )
                    return None

                # 仅在发生实质性降仓时打印
                if old_volume != volume:
                    self._runtime_log(
                        f"[GmBroker] Auto-Downsize {data._name}: {old_volume} -> {volume} "
                        f"(Reason: Cash Fit, Mode: {'Live' if self.is_live else 'Backtest'})"
                    )

        if volume <= 0: return None

        try:
            self._ensure_single_live_account()
            effect = PositionEffect_Open if side == 'BUY' else PositionEffect_Close

            ords = order_volume(
                symbol=data._name, volume=volume, side=gm_side,
                order_type=order_type,
                position_effect=effect,
                price=actual_price,
            )
            if not ords:
                return None

            proxy = GmOrderProxy(ords[-1], self.is_live, data=data)
            # 市价保护价可能高于策略查到的最新成交价。把实际冻结估算传给
            # 基类，确保虚拟占资、拆单预算和拒单退款使用同一口径。
            submitted_volume = positive_quantity(getattr(proxy, 'submitted_size', None))
            if submitted_volume <= 0:
                submitted_volume = positive_quantity(volume)
            if side == 'BUY':
                proxy.reserved_cash = _estimate_buy_cost(submitted_volume)
                proxy.cash_price = freeze_price
                proxy.cash_cost_multiplier = cost_multiplier
            return proxy
        except Exception as e:
            self._runtime_log(f"[GM Error] {e}")
            return None

    # 5. 将券商的原始订单对象（raw_order）转换为框架标准的 BaseOrderProxy
    def convert_order_proxy(self, raw_order) -> 'BaseOrderProxy':
        """
        掘金专用实现：找到对应的 DataFeed 并包装成 GmOrderProxy
        """
        target_symbol = raw_order.symbol
        matched_data = None

        # 在 Broker 内部查找 data 对象
        for d in self.datas:
            if d._name == target_symbol:
                matched_data = d
                break

        # 返回包装好的对象
        return GmOrderProxy(raw_order, self.is_live, data=matched_data)

    # --- 实现 BaseLiveBroker 的启动协议 ---
    @classmethod
    def launch(cls, conn_cfg: dict, strategy_path: str, params: dict, **kwargs):
        """
        实现掘金启动逻辑：手动注册回调，绕过 SDK 的 filename 加载机制
        """
        import time
        import traceback

        _runtime_print = runtime_print

        _runtime_print(f">>> Launching {cls.__name__} (Phoenix Mode) <<<")

        token = conn_cfg.get('token')
        serv_addr = conn_cfg.get('serv_addr')
        strategy_id = conn_cfg.get('strategy_id')
        schedule_rule = conn_cfg.get('schedule')

        # 提取选股器和标的
        selection_name = kwargs.get('selection')
        symbols = kwargs.get('symbols')
        timeframe = kwargs.get('timeframe')
        compression = kwargs.get('compression')
        risk_name = kwargs.get('risk')
        risk_params = kwargs.get('risk_params')
        parsed_schedule = None
        if schedule_rule:
            try:
                parsed_schedule = SchedulePlanner.parse_schedule_rule(schedule_rule)
                SchedulePlanner.assert_repeating_live_schedule(parsed_schedule, schedule_rule)
            except ValueError as e:
                _runtime_print(f"[GmBroker Error] Invalid schedule config: {schedule_rule}. Error: {e}")
                raise
        try:
            prewarm_lead_seconds = SchedulePlanner.parse_schedule_prewarm_lead(
                getattr(config, 'LIVE_SCHEDULE_PREWARM_LEAD', 0)
            )
        except Exception as e:
            _runtime_print(f"[GmBroker Warning] Invalid LIVE_SCHEDULE_PREWARM_LEAD: {e}. Prewarm disabled.")
            prewarm_lead_seconds = 0.0
        prewarm_time_rule = None
        if schedule_rule and prewarm_lead_seconds > 0:
            if parsed_schedule is None:
                _runtime_print(
                    "[GmBroker Warning] Prewarm currently supports schedule format "
                    "Nd|Nw|Nm|Nh[:HH:MM[:SS]]. Prewarm disabled."
                )
            elif prewarm_lead_seconds >= float(parsed_schedule.get('interval_seconds') or 0.0):
                _runtime_print(
                    f"[GmBroker Warning] LIVE_SCHEDULE_PREWARM_LEAD={prewarm_lead_seconds:.0f}s is not smaller than "
                    f"schedule interval {float(parsed_schedule.get('interval_seconds') or 0.0):.0f}s. "
                    "Prewarm disabled."
                )
            else:
                prewarm_time_rule = SchedulePlanner.build_schedule_prewarm_time_rule(
                    schedule_rule,
                    prewarm_lead_seconds,
                )
                if prewarm_time_rule:
                    prewarm_rule_type = f"{parsed_schedule['freq_n']}{parsed_schedule['freq_unit']}"
                    _runtime_print(
                        f"[GmBroker] Prewarm enabled: trigger {prewarm_lead_seconds:.0f}s before schedule "
                        f"({prewarm_rule_type} @ {prewarm_time_rule})"
                    )

        def _pick_probe_symbol(raw_symbols):
            if isinstance(raw_symbols, (list, tuple)):
                for s in raw_symbols:
                    if isinstance(s, str) and s.strip():
                        return s.strip()
            elif isinstance(raw_symbols, str) and raw_symbols.strip():
                return raw_symbols.strip()
            return None

        def _clip_backtest_end_by_history(dt_end_value):
            probe_symbol = _pick_probe_symbol(symbols)
            if not probe_symbol or history is None:
                return dt_end_value

            try:
                probe_start = (dt_end_value - pd.Timedelta(days=180)).strftime('%Y-%m-%d 00:00:00')
                probe_end = dt_end_value.strftime('%Y-%m-%d 23:59:59')
                probe_df = history(
                    symbol=probe_symbol,
                    frequency='1d',
                    start_time=probe_start,
                    end_time=probe_end,
                    fields='eob',
                    adjust=ADJUST_PREV,
                    df=True,
                )

                if probe_df is None or probe_df.empty:
                    return dt_end_value

                latest_eob = pd.Timestamp(probe_df['eob'].iloc[-1])
                if latest_eob.tzinfo is not None:
                    latest_eob = latest_eob.tz_convert('Asia/Shanghai').tz_localize(None)
                latest_close = latest_eob.to_pydatetime().replace(hour=16, minute=0, second=0, microsecond=0)

                if dt_end_value > latest_close:
                    _runtime_print(
                        "[GmBroker] Backtest end clipped to latest GM history: "
                        f"{latest_close.strftime('%Y-%m-%d 16:00:00')} (requested: {dt_end_value.strftime('%Y-%m-%d 16:00:00')})"
                    )
                    return latest_close
            except Exception as e:
                _runtime_print(f"[GmBroker Warning] Failed to probe latest GM history date: {e}")

            return dt_end_value

        # --- 1. 处理回测参数与模式判断 ---
        start_date = kwargs.get('start_date')
        end_date = kwargs.get('end_date')
        mode = MODE_LIVE
        gm_start_time = ''
        gm_end_time = ''
        dt_start = None
        dt_end = None

        if start_date:
            mode = MODE_BACKTEST
            print(f"  Mode: BACKTEST")
            try:
                dt_start = pd.to_datetime(str(start_date)).to_pydatetime()
                if end_date:
                    dt_end = pd.to_datetime(str(end_date)).to_pydatetime()
                else:
                    dt_end = datetime.datetime.now()
                dt_end = dt_end.replace(hour=16, minute=0, second=0, microsecond=0)
            except Exception as e:
                print(f"[Error] Date format error: {e}")
                return
        else:
            print(f"  Mode: LIVE")

        # 先完成调度和模式校验，再检查对应 SDK；配置错误应优先明确反馈。
        _require_gm_runtime(mode=mode)

        # 资金与费率
        initial_cash = float(kwargs.get('cash')) if kwargs.get('cash') is not None else 100000.0
        commission = float(kwargs.get('commission')) if kwargs.get('commission') is not None else 0.0003
        slippage = float(kwargs.get('slippage')) if kwargs.get('slippage') is not None else 0.0001

        def _apply_gm_connection_config():
            """
            在每次 SDK 初始化前重新应用 GM 全局连接配置。

            GM SDK 的部分连接状态属于进程全局。如果首次初始化时终端或券商
            不可用，每次 Phoenix 会话重新绑定 token/server，后续重试才能
            保持与全新进程启动等价。
            """
            if serv_addr and set_serv_addr:
                set_serv_addr(serv_addr)
            if token and set_token:
                set_token(token)

        def _soft_reset_gm_sdk(reason, status=None, log_result=True):
            """
            初始化或 poll 失败后尽力清理 GM SDK 的进程全局状态。

            不同 GM 版本暴露的函数名可能不同，因此同时动态探测模块全局和
            ``gm.csdk.c_sdk``。
            """
            reset_names = (
                'gmi_close', 'gmi_stop', 'gmi_uninit', 'gmi_exit',
                'py_gmi_close', 'py_gmi_stop', 'py_gmi_uninit', 'py_gmi_exit',
            )
            sources = [globals()]
            try:
                import gm.csdk.c_sdk as c_sdk
                sources.append(vars(c_sdk))
            except Exception:
                pass

            called = []
            for source in sources:
                for name in reset_names:
                    fn = source.get(name) if isinstance(source, dict) else None
                    if not callable(fn) or name in called:
                        continue
                    try:
                        fn()
                        called.append(name)
                    except TypeError:
                        # 某些版本可能暴露要求参数的函数，不能在这里猜测参数。
                        continue
                    except SystemExit:
                        raise
                    except Exception as e:
                        _runtime_print(f"[GmBroker Warning] GM SDK reset hook {name} failed: {e}")

            try:
                setattr(context, '_quantada_gm_shutdown_requested', False)
            except Exception:
                pass

            if log_result:
                status_text = f" status={status}" if status is not None else ""
                hook_text = ", ".join(called) if called else "none"
                _runtime_print(
                    f"[Phoenix] GM SDK soft reset after {reason}.{status_text} hooks={hook_text}"
                )

        def _hard_reexec_current_process(reason):
            """
            最后的自愈手段：用全新进程替换当前 Python 进程。

            这与手工 kill 后重新运行的恢复路径一致，同时保留 nohup 文件描述符。
            """
            _runtime_print(f"[Phoenix] {reason}. Re-exec current Python process to clear GM SDK state...")

            if is_live_worker_process():
                request_live_worker_restart(
                    reason,
                    failure_kind=LiveWorkerFailureKind.CONNECTIVITY,
                )

            argv = [sys.executable, '-u'] + list(sys.argv)
            try:
                os.execv(sys.executable, argv)
            except Exception as e:
                _runtime_print(f"[Phoenix] GM self re-exec failed: {e}. Continue Phoenix retry loop.")

        # 设置全局配置
        _apply_gm_connection_config()

        if mode == MODE_BACKTEST:
            dt_end = _clip_backtest_end_by_history(dt_end)
            if dt_end <= dt_start:
                print("[Error] Invalid backtest period: start_date must be earlier than end_date.")
                print(
                    f"        start_date={dt_start.strftime('%Y-%m-%d 08:00:00')}, "
                    f"end_date={dt_end.strftime('%Y-%m-%d %H:%M:%S')}"
                )
                return
            gm_start_time = dt_start.strftime('%Y-%m-%d 08:00:00')
            gm_end_time = dt_end.strftime('%Y-%m-%d %H:%M:%S')

        launch_state = {
            'start_alarm_sent': bool(mode == MODE_LIVE and is_live_worker_restart()),
            'connectivity_alarm_sent': bool(
                mode == MODE_LIVE
                and get_previous_live_worker_failure_kind()
                is LiveWorkerFailureKind.CONNECTIVITY
            ),
            'consecutive_init_failures': 0,
            'connectivity_log': None,
            'connectivity_failure_seen': False,
            # GM 在处理订单状态事件的同一线程中调用 schedule 回调。实盘运行
            # 可能进行数分钟的有界 SELL 对账，因此必须把调仓派发到工作线程，
            # 并保证同一时间只有一个调度槽位在执行。
            'scheduled_run_lock': threading.Lock(),
            'scheduled_run_thread': None,
        }

        effective_prewarm_lead_seconds = (
            prewarm_lead_seconds if prewarm_time_rule else 0.0
        )
        connectivity_active_after_seconds = resolve_live_run_budget_seconds({
            'schedule_rule': schedule_rule,
            'timeframe': timeframe,
            'compression': compression,
        })

        def _connectivity_retry_plan(now=None):
            return _resolve_gm_connectivity_retry(
                now=now or datetime.datetime.now(),
                parsed_schedule=parsed_schedule,
                prewarm_lead_seconds=effective_prewarm_lead_seconds,
                active_after_seconds=connectivity_active_after_seconds,
            )

        def _log_connectivity_failure(kind, message, quiet):
            now_monotonic = time.monotonic()
            phase = 'quiet' if quiet else 'active'
            key = (str(kind), str(message), phase)
            previous = launch_state.get('connectivity_log')
            if quiet:
                # maintenance 探测期间只保留短生命周期抑制记录；schedule 进入活动窗口或会话恢复时才输出第一条可见恢复日志。
                if previous and previous.get('key') == key:
                    previous['suppressed'] = int(previous.get('suppressed', 0) or 0) + 1
                    previous['last_at'] = now_monotonic
                    launch_state['connectivity_failure_seen'] = True
                    return False
                launch_state['connectivity_log'] = {
                    'key': key,
                    'last_at': now_monotonic,
                    'suppressed': 0,
                }
                launch_state['connectivity_failure_seen'] = True
                return False

            if previous and previous.get('key') == key:
                elapsed = now_monotonic - float(previous.get('last_at') or 0.0)
                if elapsed < _GM_CONNECTIVITY_LOG_INTERVAL_SECONDS:
                    previous['suppressed'] = int(previous.get('suppressed', 0) or 0) + 1
                    launch_state['connectivity_failure_seen'] = True
                    return False

            suppressed = int(previous.get('suppressed', 0) or 0) if previous else 0
            suffix = f" (suppressed {suppressed} repeated reports)" if suppressed else ""
            _runtime_print(f"{message}{suffix}")
            launch_state['connectivity_log'] = {
                'key': key,
                'last_at': now_monotonic,
                'suppressed': 0,
            }
            launch_state['connectivity_failure_seen'] = True
            return True

        def _log_connectivity_recovered(detail):
            pending = launch_state.get('trade_disconnect_alarm')
            if isinstance(pending, dict):
                launch_state['trade_disconnect_alarm'] = None
                if not pending.get('sent'):
                    _runtime_print(f"[GM Warning] trade service recovered before IM alarm: {detail}")
            launch_state['connectivity_alarm_sent'] = False
            if not launch_state.get('connectivity_failure_seen'):
                return
            previous = launch_state.get('connectivity_log') or {}
            suppressed = int(previous.get('suppressed', 0) or 0)
            suffix = f"; suppressed {suppressed} repeated reports" if suppressed else ""
            _runtime_print(f"[Phoenix] GM connectivity recovered: {detail}{suffix}.")
            launch_state['connectivity_log'] = None
            launch_state['connectivity_failure_seen'] = False

        # --- 2. 核心运行逻辑 ---
        def run_session():
            launch_state['retry_quiet'] = False
            launch_state['retry_delay_seconds'] = _GM_AGGRESSIVE_RETRY_SECONDS
            launch_state['retry_wake_at'] = None
            launch_state['connectivity_init_failed'] = False
            launch_state['process_restart_delay_seconds'] = None
            session_state = {'shutdown_requested': False}
            last_market_data_error_log_at = None
            last_poll_status_log_at = None
            market_data_error_log_interval_seconds = 600.0

            def _log_temporary_market_data_error(code, info):
                nonlocal last_market_data_error_log_at
                info_text = str(info or "").strip()
                try:
                    code_int = int(code)
                except Exception:
                    code_int = next(
                        (candidate for candidate in (1200, 1201) if str(candidate) in info_text),
                        None,
                    )
                is_market_data_failure = (
                    "实时行情服务连接失败" in info_text
                    or "行情服务连接失败" in info_text
                    or "实时行情服务连接断开" in info_text
                    or "行情服务连接断开" in info_text
                )
                if code_int not in {1200, 1201} or (info_text and not is_market_data_failure):
                    return False

                quiet, _, _ = _connectivity_retry_plan(datetime.datetime.now())
                if quiet:
                    return True

                now_ts = time.time()
                if (
                    last_market_data_error_log_at is None
                    or now_ts - last_market_data_error_log_at >= market_data_error_log_interval_seconds
                ):
                    info_text = info_text or "实时行情服务连接失败"
                    _runtime_print(f"[GM Warning] Code: {code}, Msg: {info_text}")
                    last_market_data_error_log_at = now_ts
                return True

            # 每次启动前重置 context 身份
            _apply_gm_connection_config()
            # GM SDK 重连时会重新填充 inside_accounts，但不会保证移除已失效账户；
            # 先清掉上一会话快照，避免短断线期间读取过期资金/持仓。
            try:
                account_cache = getattr(context, 'inside_accounts', None)
                clear_accounts = getattr(account_cache, 'clear', None)
                if callable(clear_accounts):
                    clear_accounts()
            except Exception as exc:
                _runtime_print(f"[GmBroker Warning] Failed to clear stale account snapshot: {exc}")
            py_gmi_set_strategy_id(strategy_id)
            gmi_set_mode(mode)
            context.mode = mode
            context.strategy_id = strategy_id


            def init(ctx):
                if session_state.get('init_completed') and getattr(ctx, 'strategy_instance', None) is not None:
                    _runtime_print("[GmBroker] Duplicate init callback ignored for current GM session.")
                    return

                if mode == MODE_LIVE:
                    report_live_worker_state(
                        "gm_sdk_running",
                        detail="GM init callback received",
                    )

                _runtime_print(f"[Phoenix] Initializing Strategy '{strategy_path}'...")
                engine_config = config.__dict__.copy()
                engine_config['strategy_name'] = strategy_path
                engine_config['params'] = params
                engine_config['platform'] = 'gm'
                engine_config['_suppress_start_alarm'] = launch_state.get('start_alarm_sent', False)
                if schedule_rule:
                    engine_config['schedule_rule'] = schedule_rule
                ctx.use_schedule = False

                # 将资金和费率头传到 LiveTrader 引擎
                if kwargs.get('cash') is not None: engine_config['cash'] = initial_cash
                if kwargs.get('commission') is not None: engine_config['commission'] = commission
                if kwargs.get('slippage') is not None: engine_config['slippage'] = slippage
                if timeframe is not None: engine_config['timeframe'] = timeframe
                if compression is not None: engine_config['compression'] = compression
                if kwargs.get('execution_price') is not None: engine_config['execution_price'] = kwargs.get('execution_price')
                if kwargs.get('data_source'): engine_config['data_source'] = kwargs.get('data_source')

                # 注入选股器或标的
                if selection_name:
                    engine_config['selection_name'] = selection_name
                if symbols:
                    engine_config['symbols'] = symbols
                if risk_name:
                    engine_config['risk'] = risk_name
                if risk_params is not None:
                    engine_config['risk_params'] = risk_params

                if mode == MODE_BACKTEST:
                    engine_config['start_date'] = start_date

                # 实例化引擎
                trader = LiveTrader(engine_config)
                trader.init(ctx)
                launch_state['start_alarm_sent'] = True
                ctx.strategy_instance = trader
                session_state['init_completed'] = True

                # 订阅行情
                current_symbols = [d._name for d in ctx.strategy_instance.broker.datas]
                if not current_symbols:
                    current_symbols = ctx.strategy_instance._determine_symbols()
                if current_symbols:
                    sub_tf = ctx.strategy_instance.config.get('timeframe', 'Days')
                    sub_cp = int(ctx.strategy_instance.config.get('compression', 1) or 1)
                    if sub_tf == 'Minutes':
                        sub_freq = f"{sub_cp * 60}s"
                    elif sub_tf == 'Seconds':
                        sub_freq = f"{sub_cp}s"
                    else:
                        sub_freq = '1d'
                    _runtime_print(f"[GmBroker] Subscribing to {len(current_symbols)} symbols...")
                    try:
                        subscribe(symbols=current_symbols, frequency=sub_freq, count=1, wait_group=True)
                    except Exception as e:
                        err_code = getattr(e, 'code', None)
                        if _log_temporary_market_data_error(err_code, str(e)):
                            _runtime_print(
                                "[GmBroker Warning] Realtime market subscription unavailable; "
                                "schedule registration will continue."
                            )
                        else:
                            raise

                # 实盘定时任务配置
                if mode == MODE_LIVE and schedule_rule:
                    try:
                        if not callable(schedule):
                            raise ImportError(dependency_install_hint('gm', 'gm.api.schedule is unavailable'))
                        if parsed_schedule:
                            try:
                                SchedulePlanner.print_schedule_preview(
                                    now=datetime.datetime.now(),
                                    parsed_schedule=parsed_schedule,
                                    prewarm_lead_seconds=prewarm_lead_seconds,
                                    tz_info="Server Local Time",
                                    count=3,
                                    prefix="[GmBroker]",
                                )
                            except Exception as e:
                                _runtime_print(f"[GmBroker Warning] Failed to compute schedule preview: {e}")
                        # 解析格式 "1d:14:50:00" -> freq="1d", time="14:50:00"
                        if ':' in schedule_rule:
                            rule_type, rule_time = schedule_rule.split(':', 1)
                            _runtime_print(f"[GmBroker] Schedule enabled (from config): {rule_type} @ {rule_time}")
                            _runtime_print("            策略将在指定时间主动运行，忽略 on_bar 事件。")

                            if prewarm_time_rule:
                                def _run_prewarm(schedule_ctx):
                                    if parsed_schedule:
                                        now_value = getattr(schedule_ctx, 'now', None) or datetime.datetime.now()
                                        try:
                                            should_prewarm, seconds_to_schedule, prewarm_slot_key = (
                                                SchedulePlanner.should_trigger_schedule_prewarm_for_rule(
                                                    now=pd.Timestamp(now_value),
                                                    parsed_schedule=parsed_schedule,
                                                    lead_seconds=prewarm_lead_seconds,
                                                    last_prewarm_run_key=launch_state.get('last_prewarm_run_key'),
                                                    last_schedule_run_key=launch_state.get('last_schedule_run_key'),
                                                )
                                            )
                                        except Exception as e:
                                            should_prewarm = True
                                            seconds_to_schedule = None
                                            prewarm_slot_key = None
                                            _runtime_print(f"[GmBroker Warning] Failed to evaluate prewarm slot: {e}")

                                        if not should_prewarm:
                                            skip_key = prewarm_slot_key or 'unknown'
                                            if launch_state.get('last_prewarm_skip_log_key') != skip_key:
                                                delta_text = (
                                                    f"{float(seconds_to_schedule):.1f}s"
                                                    if seconds_to_schedule is not None else "N/A"
                                                )
                                                _runtime_print(
                                                    "[GmBroker] Duplicate/early prewarm callback ignored "
                                                    f"for slot {skip_key}. seconds_to_schedule={delta_text}"
                                                )
                                                launch_state['last_prewarm_skip_log_key'] = skip_key
                                            return

                                    strategy = getattr(schedule_ctx, 'strategy_instance', None)
                                    if strategy is None:
                                        skip_key = prewarm_slot_key or 'unknown'
                                        if launch_state.get('last_prewarm_unavailable_log_key') != skip_key:
                                            _runtime_print("[GmBroker Warning] Prewarm skipped: strategy instance unavailable.")
                                            launch_state['last_prewarm_unavailable_log_key'] = skip_key
                                        return
                                    prewarm_symbols = [d._name for d in getattr(strategy.broker, 'datas', [])]
                                    if not prewarm_symbols:
                                        prewarm_symbols = current_symbols or symbols
                                    summary = strategy.broker.run_schedule_prewarm(
                                        schedule_rule=schedule_rule,
                                        data_provider=strategy.data_provider,
                                        symbols=prewarm_symbols,
                                        timeframe=strategy.config.get('timeframe', 'Days'),
                                        compression=strategy.config.get('compression', 1),
                                        now=getattr(schedule_ctx, 'now', None),
                                    )
                                    if isinstance(summary, dict) and summary.get('errors'):
                                        _runtime_print(
                                            f"[GmBroker Warning] Prewarm returned errors for slot "
                                            f"{prewarm_slot_key or 'unknown'}; slot remains retryable."
                                        )
                                        return
                                    if prewarm_slot_key:
                                        launch_state['last_prewarm_run_key'] = prewarm_slot_key
                                    _runtime_print(
                                        "[GmBroker] Prewarm Finished. "
                                        f"source={summary.get('source')}, "
                                        f"symbol={summary.get('symbol')}, "
                                        f"extras={summary.get('extras')}, "
                                        f"errors={summary.get('errors')}"
                                    )

                                schedule(schedule_func=_run_prewarm, date_rule=rule_type, time_rule=prewarm_time_rule)

                            def _run_scheduled_worker(now_snapshot, slot_key):
                                """在 GM 回调线程之外执行一个实盘调度槽位。

                                ``LiveTrader.run`` 等待 SELL 结算时，SDK 事件循环
                                仍必须持续处理订单状态回调。回调启动工作线程前
                                会复制触发时间，避免 GM 随事件循环推进而修改共享
                                context 导致本轮时间漂移。
                                """
                                succeeded = False
                                run_context = SimpleNamespace(
                                    now=now_snapshot,
                                    strategy_instance=trader,
                                    use_schedule=True,
                                )
                                try:
                                    trader.run(run_context)
                                    succeeded = True
                                except Exception as e:
                                    _runtime_print(
                                        f"[GmBroker 错误] 调度 slot {slot_key} 执行失败：{e}"
                                    )
                                    try:
                                        AlarmManager().push_exception(
                                            "GmBroker 调度运行",
                                            e,
                                        )
                                    except Exception as alarm_error:
                                        _runtime_print(
                                            f"[GmBroker 警告] 调度运行告警发送失败：{alarm_error}"
                                        )
                                finally:
                                    with launch_state['scheduled_run_lock']:
                                        if (
                                            not succeeded
                                            and launch_state.get('last_schedule_run_key') == slot_key
                                        ):
                                            # 调度执行失败不能消耗槽位，否则同一槽位后续永远不会重试。
                                            launch_state['last_schedule_run_key'] = None
                                        current_thread = launch_state.get('scheduled_run_thread')
                                        if current_thread is threading.current_thread():
                                            launch_state['scheduled_run_thread'] = None

                            def _run_scheduled(schedule_ctx):
                                slot_key = None
                                now_snapshot = (
                                    getattr(schedule_ctx, 'now', None)
                                    or datetime.datetime.now()
                                )
                                if parsed_schedule:
                                    now_ts = pd.Timestamp(now_snapshot)
                                    slot_dt = SchedulePlanner.resolve_current_schedule_slot(now_ts, parsed_schedule)
                                    if slot_dt is not None:
                                        slot_ts = pd.Timestamp(slot_dt)
                                        delta = (now_ts - slot_ts).total_seconds()
                                        slot_key = SchedulePlanner.format_schedule_slot_key(slot_ts)
                                        if delta < 0:
                                            return
                                        skip_before = launch_state.get('force_skip_before')
                                        if (
                                            skip_before is not None
                                            and slot_ts < pd.Timestamp(skip_before)
                                        ):
                                            skip_log_key = f"force-skip:{slot_key}"
                                            if launch_state.get('last_schedule_skip_log_key') != skip_log_key:
                                                _runtime_print(
                                                    "[GmBroker] --force_schedule 已执行，"
                                                    f"跳过当前正式槽位 {slot_key}，"
                                                    "等待 "
                                                    f"{pd.Timestamp(skip_before).strftime('%Y-%m-%d %H:%M:%S')}。"
                                                )
                                                launch_state['last_schedule_skip_log_key'] = skip_log_key
                                            return
                                        if launch_state.get('last_schedule_run_key') == slot_key:
                                            if launch_state.get('last_schedule_skip_log_key') != slot_key:
                                                _runtime_print(f"[GmBroker] Duplicate schedule callback ignored for slot {slot_key}.")
                                                launch_state['last_schedule_skip_log_key'] = slot_key
                                            return
                                        launch_state['last_schedule_run_key'] = slot_key

                                # 只有 GM 实盘会话使用该回调路径；回测和轻量
                                # 测试替身继续保持同步语义。
                                if getattr(getattr(trader, 'broker', None), 'is_live', False) is True:
                                    with launch_state['scheduled_run_lock']:
                                        previous_thread = launch_state.get('scheduled_run_thread')
                                        if previous_thread is not None and previous_thread.is_alive():
                                            _runtime_print(
                                                "[GmBroker 警告] 上一个调度运行仍在执行，"
                                                f"已跳过 slot {slot_key or '未知'}。"
                                            )
                                            return
                                        worker = threading.Thread(
                                            target=_run_scheduled_worker,
                                            args=(now_snapshot, slot_key),
                                            name=f"quantada-gm-run-{slot_key or 'unknown'}",
                                            daemon=True,
                                        )
                                        launch_state['scheduled_run_thread'] = worker
                                    worker.start()
                                    return

                                trader.run(schedule_ctx)

                            schedule(schedule_func=_run_scheduled, date_rule=rule_type, time_rule=rule_time)
                            ctx.use_schedule = True
                            if (
                                kwargs.get('force_schedule')
                                and getattr(getattr(trader, 'broker', None), 'is_live', False) is True
                            ):
                                now_snapshot = datetime.datetime.now()
                                next_slot = SchedulePlanner.resolve_next_schedule_slot(
                                    pd.Timestamp(now_snapshot) + pd.Timedelta(seconds=1),
                                    parsed_schedule,
                                ) if parsed_schedule else None
                                launch_state['force_skip_before'] = next_slot
                                force_key = (
                                    "force:"
                                    + pd.Timestamp(now_snapshot).strftime('%Y-%m-%d %H:%M:%S')
                                )
                                next_text = (
                                    pd.Timestamp(next_slot).strftime('%Y-%m-%d %H:%M:%S')
                                    if next_slot is not None else "无后续调度槽位"
                                )
                                _runtime_print(
                                    "[GmBroker] --force_schedule 立即执行一次策略逻辑，"
                                    f"随后等待下一个正式槽位 {next_text}。"
                                )
                                with launch_state['scheduled_run_lock']:
                                    previous_thread = launch_state.get('scheduled_run_thread')
                                    if previous_thread is not None and previous_thread.is_alive():
                                        _runtime_print(
                                            "[GmBroker 警告] 已有调度运行，跳过本次 --force_schedule。"
                                        )
                                        launch_state['force_schedule_dispatched'] = True
                                    else:
                                        worker = threading.Thread(
                                            target=_run_scheduled_worker,
                                            args=(now_snapshot, force_key),
                                            name=f"quantada-gm-run-{force_key}",
                                            daemon=True,
                                        )
                                        launch_state['scheduled_run_thread'] = worker
                                        launch_state['force_schedule_dispatched'] = True
                                        worker.start()
                        else:
                            _runtime_print(f"[GmBroker Warning] 定时配置格式错误 (应为 freq:time): {schedule_rule}")
                        if (
                            kwargs.get('force_schedule')
                            and not launch_state.get('force_schedule_dispatched')
                        ):
                            _runtime_print(
                                "[GmBroker] --force_schedule 已忽略："
                                "仅已注册的实盘重复 schedule 会立即执行一次。"
                            )

                    except Exception as e:
                        _runtime_print(f"[GmBroker Error] 定时任务注册失败: {e}")

            def on_bar(ctx, bars):
                if getattr(ctx, 'use_schedule', False):
                    return
                if hasattr(ctx, 'strategy_instance'):
                    ctx.strategy_instance.run(ctx)

            def on_order_status(ctx, order):
                on_order_status_callback(ctx, order)

            def _trade_service_available():
                if not callable(get_cash):
                    return False
                try:
                    return get_cash() is not None
                except Exception:
                    return False

            def _defer_trade_disconnect_alarm(msg):
                now_mono = time.monotonic()
                report_live_worker_state(
                    "gm_trade_service_unavailable",
                    detail=msg,
                    failure_kind=LiveWorkerFailureKind.CONNECTIVITY,
                )
                pending = launch_state.get('trade_disconnect_alarm')
                if isinstance(pending, dict):
                    pending['msg'] = msg
                    return
                launch_state['trade_disconnect_alarm'] = {
                    'msg': msg,
                    'due': now_mono + _GM_TRADE_DISCONNECT_ALARM_DELAY_SECONDS,
                    'sent': False,
                }
                _runtime_print(
                    f"[GM Warning] {msg}; deferring IM alarm for "
                    f"{int(_GM_TRADE_DISCONNECT_ALARM_DELAY_SECONDS)}s"
                )

            def _flush_deferred_trade_disconnect_alarm():
                pending = launch_state.get('trade_disconnect_alarm')
                if not isinstance(pending, dict):
                    return
                now_mono = time.monotonic()
                if pending.get('sent'):
                    if now_mono < float(pending.get('next_probe') or 0.0):
                        return
                    pending['next_probe'] = now_mono + _GM_TRADE_DISCONNECT_ALARM_DELAY_SECONDS
                    if _trade_service_available():
                        launch_state['trade_disconnect_alarm'] = None
                        launch_state['connectivity_alarm_sent'] = False
                        report_live_worker_state(
                            "gm_sdk_running",
                            detail="GM trade service recovered",
                        )
                        _runtime_print(
                            "[GM Warning] trade service recovered after IM alarm: "
                            f"{pending.get('msg')}"
                        )
                    return
                if now_mono < float(pending.get('due') or 0.0):
                    return
                if _trade_service_available():
                    launch_state['trade_disconnect_alarm'] = None
                    launch_state['connectivity_alarm_sent'] = False
                    report_live_worker_state(
                        "gm_sdk_running",
                        detail="GM trade service recovered",
                    )
                    _runtime_print(
                        f"[GM Warning] trade service recovered before IM alarm: {pending.get('msg')}"
                    )
                    return
                pending['sent'] = True
                pending['next_probe'] = now_mono + _GM_TRADE_DISCONNECT_ALARM_DELAY_SECONDS
                if launch_state.get('connectivity_alarm_sent'):
                    _runtime_print("[GM Warning] Repeated trade disconnect alarm suppressed.")
                else:
                    AlarmManager().push_exception("GM Kernel Error", pending.get('msg'))
                    launch_state['connectivity_alarm_sent'] = True

            def on_error(ctx, code, info):
                msg = f"Code: {code}, Msg: {info}"
                if _log_temporary_market_data_error(code, info):
                    return

                try:
                    code_int = int(code)
                except (TypeError, ValueError):
                    code_int = None
                if mode == MODE_LIVE and (
                    code_int == 1101 or "交易消息服务断开" in str(info or "")
                ):
                    # 掘金终端定时重启会短暂断开交易服务。5 分钟后仍失败才推 IM。
                    _defer_trade_disconnect_alarm(msg)
                    return

                if mode == MODE_LIVE and code_int == 1100:
                    now_value = datetime.datetime.now()
                    quiet, _, wake_at = _connectivity_retry_plan(now_value)
                    if quiet and wake_at is not None:
                        seconds_to_wake = max(
                            0.1,
                            (pd.Timestamp(wake_at) - pd.Timestamp(now_value)).total_seconds(),
                        )
                        report_live_worker_state(
                            "gm_connectivity_quiet_wait",
                            unhealthy_after_seconds=seconds_to_wake,
                            detail=(
                                f"GM trade service unavailable; aggressive recovery at "
                                f"{pd.Timestamp(wake_at).strftime('%Y-%m-%d %H:%M:%S')}"
                            ),
                            failure_kind=LiveWorkerFailureKind.CONNECTIVITY,
                            refresh_deadline=True,
                        )
                    else:
                        report_live_worker_state(
                            "gm_trade_service_unavailable",
                            unhealthy_after_seconds=_GM_SDK_HEALTH_DEADLINE_SECONDS,
                            detail=msg,
                            failure_kind=LiveWorkerFailureKind.CONNECTIVITY,
                        )
                    if _log_connectivity_failure(
                        "gm_trade_service_unavailable",
                        f"[GM Warning] {msg}",
                        quiet,
                    ) and not quiet and not launch_state.get('connectivity_alarm_sent'):
                        AlarmManager().push_schedule_api_unavailable("GmBroker", msg)
                        launch_state['connectivity_alarm_sent'] = True
                    return

                _runtime_print(f"[GM Error] {msg}")

                # 【报警接入】异常推送
                # 过滤掉一些非致命的错误码 (视情况而定)
                AlarmManager().push_exception("GM Kernel Error", msg)

            def on_shutdown(ctx):
                session_state['shutdown_requested'] = True
                try:
                    setattr(ctx, '_quantada_gm_shutdown_requested', True)
                except Exception:
                    pass
                _runtime_print("[System] Strategy Shutdown")

                # 【报警接入】停止推送
                if mode == MODE_LIVE and not is_live_worker_process():
                    AlarmManager().push_status("INFO", "GM Session Shutdown (Preparing to Restart)")

            def on_backtest_finished(ctx, indicator):
                print("\n" + "=" * 50)
                print("[System] Backtest Finished Report")
                print("=" * 50)

                # 直接展示原生指标，不画蛇添足
                pnl_ratio = indicator.get('pnl_ratio', 0)
                pnl_ratio_annual = indicator.get('pnl_ratio_annual', 0)
                sharpe_ratio = indicator.get('sharpe_ratio', 0)
                max_drawdown = indicator.get('max_drawdown', 0)
                win_ratio = indicator.get('win_ratio', 0)
                open_count = indicator.get('open_count', 0)

                print(f"  Total Return:                 {pnl_ratio:>.2%}")
                print(f"  Annual Return:                {pnl_ratio_annual:>.2%}")
                print(f"  Max Drawdown:                 {max_drawdown:>.2%}")
                print(f"  Win Rate:                     {win_ratio:>.2%}")
                print(f"  Trade Count:                  {int(open_count)}")

                print("-" * 50)
                print("  注意: 详细的回测报告（包含资金曲线、Alpha等）请登录掘金终端后查看。")
                print("=" * 50 + "\n")

            # --- 3. 绑定回调 ---
            context.init_fun = init
            context.on_bar_fun = on_bar
            context.on_order_status_fun = on_order_status
            context.on_error_fun = on_error
            context.on_shutdown_fun = on_shutdown
            context.on_backtest_finished_fun = on_backtest_finished

            py_gmi_set_data_callback(callback_controller)

            # --- 4. 启动运行 ---
            if mode == MODE_BACKTEST:
                print(f"  Period: {gm_start_time} -> {gm_end_time}")
                print(f"  Cash: {initial_cash}")

                py_gmi_set_backtest_config(
                    start_time=gm_start_time,
                    end_time=gm_end_time,
                    initial_cash=initial_cash,
                    transaction_ratio=1,
                    commission_ratio=commission,
                    commission_unit=0,
                    slippage_ratio=slippage,
                    option_float_margin_ratio1=0.2,  # 补全参数防止报错
                    option_float_margin_ratio2=0.4,
                    adjust=ADJUST_PREV,
                    check_cache=1,
                    match_mode=0
                )
                status = py_gmi_run()
                try:
                    check_gm_status(status)
                except Exception as e:
                    msg = str(e)
                    if status == 1027 and "开始时间要在结束时间之前" in msg:
                        print("[GmBroker Warning] Backtest reached GM data boundary. Exiting gracefully.")
                        return False
                    raise
                return False

            else:  # 实盘模式
                _runtime_print("  Status: Connecting to GM terminal...")
                report_live_worker_state(
                    "gm_sdk_initializing",
                    unhealthy_after_seconds=_GM_SDK_HEALTH_DEADLINE_SECONDS,
                    detail="gmi_init has not completed",
                    failure_kind=LiveWorkerFailureKind.CONNECTIVITY,
                )
                status = gmi_init()
                if status != 0:
                    launch_state['consecutive_init_failures'] = int(
                        launch_state.get('consecutive_init_failures', 0) or 0
                    ) + 1
                    now_value = datetime.datetime.now()
                    quiet, retry_delay, wake_at = _connectivity_retry_plan(now_value)
                    launch_state['retry_quiet'] = quiet
                    launch_state['retry_delay_seconds'] = retry_delay
                    launch_state['retry_wake_at'] = wake_at
                    launch_state['connectivity_init_failed'] = True
                    launch_state['process_restart_delay_seconds'] = (
                        min(_GM_QUIET_PROBE_SECONDS, max(0.0, float(retry_delay)))
                        if quiet and wake_at is not None
                        else _GM_QUIET_PROBE_SECONDS
                    )
                    if quiet and wake_at is not None:
                        seconds_to_wake = max(
                            0.1,
                            (pd.Timestamp(wake_at) - pd.Timestamp(now_value)).total_seconds(),
                        )
                        retry_detail = (
                            f"quiet probe in {retry_delay:.0f}s; aggressive recovery at "
                            f"{pd.Timestamp(wake_at).strftime('%Y-%m-%d %H:%M:%S')}"
                        )
                        report_live_worker_state(
                            "gm_connectivity_quiet_wait",
                            unhealthy_after_seconds=seconds_to_wake,
                            detail=retry_detail,
                            failure_kind=LiveWorkerFailureKind.CONNECTIVITY,
                            refresh_deadline=True,
                        )
                    else:
                        retry_detail = f"retrying in {retry_delay:.0f}s"
                    message = f"[Phoenix] Init failed (Code: {status}); {retry_detail}."
                    emitted = _log_connectivity_failure(
                        "gm_init_failed",
                        message,
                        quiet,
                    )
                    if emitted and not launch_state.get('connectivity_alarm_sent'):
                        AlarmManager().push_schedule_api_unavailable(
                            "GmBroker",
                            f"GM terminal init failed (Code: {status})",
                        )
                        launch_state['connectivity_alarm_sent'] = True
                    _soft_reset_gm_sdk(
                        "init failure",
                        status=status,
                        log_result=emitted,
                    )
                    return True  # 初始化失败，要求重试

                check_gm_status(status)
                launch_state['consecutive_init_failures'] = 0
                _log_connectivity_recovered("gmi_init succeeded")
                report_live_worker_state(
                    "gm_sdk_running",
                    detail="gmi_init completed",
                )

                _runtime_print("[Phoenix] Entering Event Loop (Ctrl+C to stop)...")

                try:
                    # GM 官方 run() loop 有意忽略 gmi_poll 返回值，会话生命周期由 callback 报告。
                    while True:
                        try:
                            poll_status = gmi_poll()
                            _flush_deferred_trade_disconnect_alarm()
                        except SystemExit as e:
                            restart_reason = (
                                "shutdown callback"
                                if session_state.get('shutdown_requested') or getattr(
                                    context, '_quantada_gm_shutdown_requested', False
                                )
                                else "unmarked SDK SystemExit"
                            )
                            _runtime_print(
                                f"[Phoenix] GM SDK requested process exit ({e}; {restart_reason}). "
                                "Restarting session instead..."
                            )
                            if session_state.get('shutdown_requested') or getattr(
                                context, '_quantada_gm_shutdown_requested', False
                            ):
                                try:
                                    setattr(context, '_quantada_gm_shutdown_requested', False)
                                except Exception:
                                    pass
                            else:
                                try:
                                    AlarmManager().push_exception(
                                        "GM SDK SystemExit",
                                        f"gmi_poll raised SystemExit({e}) without shutdown callback. Restarting session.",
                                    )
                                except Exception:
                                    pass
                            return True

                        if session_state.get('shutdown_requested') or getattr(
                            context, '_quantada_gm_shutdown_requested', False
                        ):
                            _runtime_print("[Phoenix] GM shutdown callback received. Restarting session...")
                            try:
                                setattr(context, '_quantada_gm_shutdown_requested', False)
                            except Exception:
                                pass
                            return True

                        if poll_status not in (None, 0):
                            if _log_temporary_market_data_error(poll_status, ""):
                                time.sleep(1)
                                continue

                            quiet, _, _ = _connectivity_retry_plan(datetime.datetime.now())
                            if not quiet:
                                now_ts = time.time()
                                if (
                                    last_poll_status_log_at is None
                                    or now_ts - last_poll_status_log_at
                                    >= market_data_error_log_interval_seconds
                                ):
                                    _runtime_print(
                                        f"[GM Warning] gmi_poll returned transient status {poll_status}; "
                                        "continuing the SDK event loop."
                                    )
                                    last_poll_status_log_at = now_ts
                            # 某些 SDK 版本空闲时会立即返回，需避免 CPU 空转。
                            # 显式 shutdown/SystemExit 和有界连接健康 callback 仍会触发重启。
                            time.sleep(0.05)
                            continue

                        # 稍微休眠，释放 CPU，同时检测外部中断
                        time.sleep(1)

                except Exception as e:
                    _runtime_print(f"[Phoenix] Event Loop Crashed: {e}")
                    raise e  # 抛出异常给外层处理


        # --- 3. 守护进程主循环 (The Phoenix Loop) ---
        # 只要不是回测或手动停止，这里会永远运行
        while True:
            try:
                should_retry = run_session()
                if not should_retry:
                    _runtime_print(">>> GM Broker Exited Normally.")
                    break  # 回测结束或正常退出

                init_failures = int(launch_state.get('consecutive_init_failures', 0) or 0)
                if (
                    mode == MODE_LIVE
                    and is_live_worker_process()
                    and launch_state.get('connectivity_init_failed')
                ):
                    restart_delay = float(
                        launch_state.get('process_restart_delay_seconds')
                        or _GM_QUIET_PROBE_SECONDS
                    )
                    _runtime_print(
                        f"[Phoenix] GM init failed; clean worker restart in {restart_delay:.0f}s."
                    )
                    time.sleep(restart_delay)
                    request_live_worker_restart(
                        "GM terminal init failed; supervisor will retry in a clean worker",
                        failure_kind=LiveWorkerFailureKind.CONNECTIVITY,
                    )

                if mode == MODE_LIVE and init_failures >= 12:
                    _hard_reexec_current_process(
                        f"GM init failed {init_failures} consecutive times; SDK may be stuck after terminal startup"
                    )
                    launch_state['consecutive_init_failures'] = 0

                quiet_retry = bool(launch_state.get('retry_quiet'))
                if mode == MODE_LIVE and is_live_worker_process() and not quiet_retry:
                    request_live_worker_restart(
                        "GM SDK session ended; supervisor will start a clean worker process",
                        failure_kind=LiveWorkerFailureKind.CONNECTIVITY,
                    )

                # 如果 run_session 返回 True，说明是异常退出或断线，需要冷却后重启
                retry_delay = float(
                    launch_state.get('retry_delay_seconds') or _GM_AGGRESSIVE_RETRY_SECONDS
                )
                if not quiet_retry:
                    _runtime_print(f"[Phoenix] Waiting {retry_delay:.0f}s before restart...")
                time.sleep(retry_delay)
                if not quiet_retry:
                    _runtime_print("[Phoenix] Restarting now...")

            except KeyboardInterrupt:
                _runtime_print("[Stop] User interrupted (Ctrl+C). Exiting Phoenix Loop.")
                if mode == MODE_LIVE and not is_live_worker_process():
                    AlarmManager().push_status("STOPPED", "User Manually Stopped")
                break

            except Exception as e:
                _runtime_print(f"[CRITICAL] Unexpected Crash: {e}")
                traceback.print_exc()

                # 严重错误推送
                if mode == MODE_LIVE:
                    try:
                        AlarmManager().push_exception("Phoenix Crash", str(e))
                    except Exception:
                        pass

                _runtime_print("[Phoenix] Critical error. Restarting in 15s...")
                time.sleep(15)
                continue
