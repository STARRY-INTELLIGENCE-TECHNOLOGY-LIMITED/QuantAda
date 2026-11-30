import asyncio
import copy
import concurrent.futures
import datetime
import inspect
import math
import re
import threading
import time
from decimal import Decimal, InvalidOperation
from typing import Dict, Optional

import pandas as pd
from common.live_runtime import dependency_install_hint

try:
    from ib_insync import IB, Stock, MarketOrder, Trade, Forex, Contract
    try:
        from ib_insync import Crypto
    except Exception:
        Crypto = None
    _IB_IMPORT_ERROR = None
except Exception as exc:
    IB = Stock = MarketOrder = Trade = Forex = Contract = Crypto = None
    _IB_IMPORT_ERROR = exc
    print(dependency_install_hint('ib_insync', exc))

from alarms.manager import AlarmManager
from alarms.live_alarm import LiveAlarmDeduper
from common.live_process_supervisor import (
    LiveWorkerFailureKind,
    is_live_worker_restart,
    report_live_worker_state,
)
from common.live_execution_budget import live_run_seconds_remaining, sleep_with_live_run_budget
from common.live_runtime import runtime_print
from common.live_schedule import LiveScheduleRunner
from common.log import coerce_dt
from common.order_quantity import positive_quantity, quantity_number
import config
from data_providers.csv_provider import CsvDataProvider
from data_providers.manager import DataManager, normalize_source_name
from ..data_bridge.data_warm import SchedulePlanner
from .base_broker import BaseLiveBroker, BaseOrderProxy


_IB_SDK_HEALTH_DEADLINE_SECONDS = 180.0
# 单次 IB 快照查询超时；必须明显短于本轮 live run 预算，跨机 Gateway 3 秒经常误杀开盘查询。
_IB_SYNC_QUERY_TIMEOUT_SECONDS = 15.0
# 超时后在当前 run 预算内继续重试；发单路径不得复用该次数。
_IB_SYNC_QUERY_MAX_ATTEMPTS = 20
_IB_SYNC_QUERY_RETRY_SLEEP_SECONDS = 1.0


def _require_ib_sdk():
    """在真正创建 IB 交易连接前给出可执行的依赖安装指引。"""
    if IB is None or Stock is None or MarketOrder is None:
        raise ImportError(dependency_install_hint('ib_insync', _IB_IMPORT_ERROR))


# IB 专属的合约解析和事件循环调度实现；Provider 通过本模块复用。
_US_PRIMARY_EXCHANGE_HINTS = {
    'SMART', 'ISLAND', 'NASDAQ', 'ARCA', 'NYSE', 'AMEX', 'BATS', 'PINK',
    'IEX', 'CBOE', 'MEMX', 'EDGX', 'EDGEA', 'BYX', 'BEX', 'NYSENAT',
}
_US_PREFIXES = {'US'}
_CN_PREFIXES = {'SHSE', 'SZSE'}
_HK_PREFIXES = {'SEHK', 'HK'}
_COMMON_CURRENCIES = {
    'USD', 'EUR', 'GBP', 'JPY', 'HKD', 'CNH', 'CNY',
    'AUD', 'CAD', 'CHF', 'NZD', 'SGD',
}
_EXCHANGE_CODE_RE = re.compile(r'^[A-Z]{2,10}$')
_IB_OPTION_CODE_RE = re.compile(
    r'^[A-Z0-9][A-Z0-9._-]*\d{6,8}[CP]\d{3,9}$'
)
_IB_UNSUPPORTED_PREFIXES = {'OPT', 'FOP', 'FUT', 'BAG'}
_CONTRACT_MULTIPLIER_GROUPS = (
    ('option_contract_multiplier', 'option_contract_size'),
    ('contract_multiplier', 'contract_size'),
    ('multiplier', 'mult'),
)


def _is_likely_exchange_token(token: str) -> bool:
    """判断字符串是否更可能是交易所代码，而不是货币代码。"""
    token = str(token or '').strip().upper()
    if not token or token in _COMMON_CURRENCIES:
        return False
    return token in _US_PRIMARY_EXCHANGE_HINTS or bool(_EXCHANGE_CODE_RE.fullmatch(token))


def resolve_ib_contract_spec(symbol: str) -> Dict[str, Optional[str]]:
    """把用户输入解析成 IB 合约规格。"""
    raw = str(symbol or '').strip()
    sym = raw.upper()
    default = {
        'kind': 'stock',
        'symbol': sym,
        'exchange': 'SMART',
        'currency': 'USD',
        'primary_exchange': None,
    }

    if not sym:
        return default

    parts = sym.split('.')

    # OCC/Futu 常见的 ``UNDERLYING+到期日+C/P+行权价`` 代码当前没有
    # 对应的 IB 合约构造参数；无论是否带市场、交易所或币种后缀，
    # 都必须先标记为未支持，不能静默落入 STK 默认分支。
    option_candidates = [sym]
    candidate_parts = list(parts)
    if candidate_parts and candidate_parts[-1] in _COMMON_CURRENCIES:
        candidate_parts.pop()
    if candidate_parts and candidate_parts[-1] in _US_PRIMARY_EXCHANGE_HINTS:
        candidate_parts.pop()
    if candidate_parts:
        option_candidates.append('.'.join(candidate_parts))
    if len(candidate_parts) >= 2 and (
        candidate_parts[0] in _US_PREFIXES
        or candidate_parts[0] in _US_PRIMARY_EXCHANGE_HINTS
    ):
        option_candidates.append('.'.join(candidate_parts[1:]))
    if any(_IB_OPTION_CODE_RE.fullmatch(candidate) for candidate in option_candidates):
        return {
            'kind': 'unsupported',
            'symbol': sym,
            'reason': 'option contract format is not supported by this adapter',
        }

    if parts[0] in _IB_UNSUPPORTED_PREFIXES:
        return {
            'kind': 'unsupported',
            'symbol': sym,
            'reason': f'unsupported IB contract prefix {parts[0]}',
        }
    if len(parts) >= 3 and parts[0] == 'STK':
        symbol_parts = parts[1:]
        currency = 'USD'
        if symbol_parts[-1] in _COMMON_CURRENCIES:
            currency = symbol_parts.pop()
        primary_exchange = None
        if len(symbol_parts) > 1 and symbol_parts[-1] in _US_PRIMARY_EXCHANGE_HINTS:
            primary_exchange = (
                None if symbol_parts[-1] == 'SMART' else symbol_parts.pop()
            )
        return {
            'kind': 'stock',
            'symbol': '.'.join(symbol_parts),
            'exchange': 'SMART',
            'currency': currency,
            'primary_exchange': primary_exchange,
        }

    if len(parts) == 3:
        sec_type, p1, p2 = parts
        if sec_type == 'CASH':
            return {'kind': 'forex', 'pair': f'{p1}{p2}'}
        if sec_type == 'CRYPTO':
            return {'kind': 'crypto', 'symbol': p1, 'exchange': 'PAXOS', 'currency': p2}

    # 支持 ``US.BRK.B`` 这类带点号股票代码，同时兼容末尾 venue 后缀。
    if len(parts) >= 2 and parts[0] in _US_PREFIXES:
        symbol_parts = parts[1:]
        currency = 'USD'
        if len(symbol_parts) > 1 and symbol_parts[-1] in _COMMON_CURRENCIES:
            currency = symbol_parts.pop()
        primary_exchange = None
        if len(symbol_parts) > 1 and symbol_parts[-1] in _US_PRIMARY_EXCHANGE_HINTS:
            primary_exchange = None if symbol_parts[-1] == 'SMART' else symbol_parts.pop()
        if _IB_OPTION_CODE_RE.fullmatch('.'.join(symbol_parts)):
            return {
                'kind': 'unsupported',
                'symbol': sym,
                'reason': 'option contract format is not supported by this adapter',
            }
        return {
            'kind': 'stock',
            'symbol': '.'.join(symbol_parts),
            'exchange': 'SMART',
            'currency': currency,
            'primary_exchange': primary_exchange,
        }

    if len(parts) == 2:
        p1, p2 = parts
        if p1 in _US_PREFIXES:
            return {
                'kind': 'stock',
                'symbol': p2,
                'exchange': 'SMART',
                'currency': 'USD',
                'primary_exchange': None,
            }
        if p1 in _CN_PREFIXES:
            return {
                'kind': 'stock',
                'symbol': p2,
                'exchange': 'SEHK',
                'currency': 'CNH',
                'primary_exchange': None,
            }
        if p1 in _HK_PREFIXES:
            hk_code = str(int(p2)) if p2.isdigit() else p2
            return {
                'kind': 'stock',
                'symbol': hk_code,
                'exchange': 'SEHK',
                'currency': 'HKD',
                'primary_exchange': None,
            }
        if p1 in _US_PRIMARY_EXCHANGE_HINTS:
            return {
                'kind': 'stock',
                'symbol': p2,
                'exchange': 'SMART',
                'currency': 'USD',
                'primary_exchange': None if p1 == 'SMART' else p1,
            }
        if p1 in _COMMON_CURRENCIES and p2 in _COMMON_CURRENCIES:
            return {'kind': 'forex', 'pair': f'{p1}{p2}'}
        if _is_likely_exchange_token(p2):
            return {
                'kind': 'stock',
                'symbol': p1,
                'exchange': 'SMART',
                'currency': 'USD',
                'primary_exchange': None if p2 == 'SMART' else p2,
            }

    if sym.isdigit() or (len(sym) == 5 and sym.startswith('0')):
        return {
            'kind': 'stock',
            'symbol': str(int(sym)),
            'exchange': 'SEHK',
            'currency': 'HKD',
            'primary_exchange': None,
        }

    return default


def _positive_float(value):
    """解析正的有限浮点数；无效值返回 None。"""
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) and parsed > 0 else None


def _extract_contract_multiplier(value) -> float:
    """读取 IB 合约或 DataFeed 声明的名义乘数，未知时回退为 1。"""
    if value is None:
        return 1.0

    sources = [value]
    contract = getattr(value, 'contract', None)
    if contract is not None:
        sources.append(contract)
    params = getattr(value, 'p', None)
    if params is not None:
        sources.append(params)
        dataname = getattr(params, 'dataname', None)
        if dataname is not None:
            sources.append(dataname)

    for names in _CONTRACT_MULTIPLIER_GROUPS:
        for source in sources:
            if isinstance(source, pd.DataFrame):
                attrs = getattr(source, 'attrs', {}) or {}
                for name in names:
                    parsed = _positive_float(attrs.get(name))
                    if parsed is not None:
                        return parsed
                for name in names:
                    if name not in source.columns:
                        continue
                    values = pd.to_numeric(source[name], errors='coerce').dropna()
                    for raw_value in reversed(values.tolist()):
                        parsed = _positive_float(raw_value)
                        if parsed is not None:
                            return parsed
                continue

            if isinstance(source, dict):
                for name in names:
                    parsed = _positive_float(source.get(name))
                    if parsed is not None:
                        return parsed
                continue

            for name in names:
                try:
                    raw_value = getattr(source, name)
                except Exception:
                    continue
                parsed = _positive_float(raw_value)
                if parsed is not None:
                    return parsed
    return 1.0


def _is_retryable_ib_query_error(exc):
    """判断 IB 快照查询异常是否可在当前 run 预算内重试。"""
    text = str(exc or '').lower()
    if 'budget exhausted' in text:
        return False
    if isinstance(exc, TimeoutError):
        return True
    asyncio_timeout = getattr(asyncio, 'TimeoutError', None)
    if (
        asyncio_timeout is not None
        and asyncio_timeout is not TimeoutError
        and isinstance(exc, asyncio_timeout)
    ):
        return True
    return 'timed out' in text or 'timeout' in text


def _call_on_owner_loop(
    method,
    method_label: str,
    event_loop,
    args=(),
    kwargs=None,
    timeout: float = _IB_SYNC_QUERY_TIMEOUT_SECONDS,
    await_result: bool = False,
):
    """在 IB 所属事件循环中调用一个同步或异步方法。"""
    if event_loop is None:
        raise RuntimeError(f'IB event loop is unavailable; cannot run {method_label}')
    if event_loop.is_closed():
        raise RuntimeError(f'IB event loop is closed; cannot run {method_label}')

    try:
        wait_timeout = max(0.01, float(timeout))
    except (TypeError, ValueError, OverflowError):
        wait_timeout = _IB_SYNC_QUERY_TIMEOUT_SECONDS

    result_future = concurrent.futures.Future()
    task_holder = {}
    call_kwargs = dict(kwargs or {})

    def _finish(task):
        if result_future.done():
            return
        try:
            result_future.set_result(task.result())
        except BaseException as exc:
            result_future.set_exception(exc)

    def _invoke():
        if result_future.cancelled():
            return
        try:
            awaitable = method(*args, **call_kwargs)
            if not await_result or not inspect.isawaitable(awaitable):
                if not result_future.done():
                    result_future.set_result(awaitable)
                return
            task = asyncio.ensure_future(awaitable, loop=event_loop)
            task_holder['task'] = task
            task.add_done_callback(_finish)
        except BaseException as exc:
            if not result_future.done():
                result_future.set_exception(exc)

    try:
        event_loop.call_soon_threadsafe(_invoke)
    except BaseException:
        result_future.cancel()
        raise

    try:
        return result_future.result(timeout=wait_timeout)
    except concurrent.futures.TimeoutError as exc:
        result_future.cancel()

        def _cancel_task():
            task = task_holder.get('task')
            if task is not None and not task.done():
                task.cancel()

        try:
            event_loop.call_soon_threadsafe(_cancel_task)
        except Exception:
            pass
        raise TimeoutError(f'{method_label} timed out after {wait_timeout:.2f}s') from exc


def call_async_on_owner_loop(
    ib,
    method_name: str,
    event_loop,
    args=(),
    kwargs=None,
    timeout: float = _IB_SYNC_QUERY_TIMEOUT_SECONDS,
):
    """在 IB 所属事件循环中调用异步接口，兼容协程和同步返回值。"""
    method_label = f'IB.{method_name}Async'
    method = getattr(ib, f'{method_name}Async', None)
    if not callable(method):
        raise RuntimeError(f'{method_label} is unavailable for cross-thread call')
    return _call_on_owner_loop(
        method,
        method_label,
        event_loop,
        args=args,
        kwargs=kwargs,
        timeout=timeout,
        await_result=True,
    )


def call_sync_on_owner_loop(
    ib,
    method_name: str,
    event_loop,
    args=(),
    kwargs=None,
    timeout: float = _IB_SYNC_QUERY_TIMEOUT_SECONDS,
):
    """在 IB 所属事件循环中调用没有 Async 变体的同步接口。"""
    method_label = f'IB.{method_name}'
    method = getattr(ib, method_name, None)
    if not callable(method):
        raise RuntimeError(f'{method_label} is unavailable for cross-thread call')
    return _call_on_owner_loop(
        method,
        method_label,
        event_loop,
        args=args,
        kwargs=kwargs,
        timeout=timeout,
        await_result=False,
    )


def _disable_ib_account_summary_auto_resubscribe(ib):
    """避免 ib_insync 在每个 1102 事件上累加账户摘要订阅。

    ib_insync 的默认 ``IB._onError`` 会在每次 connectivity-restored(1102) 回调中直接调用 ``reqAccountSummaryAsync``。该请求是持续订阅，
    IBKR 每个 API client 只允许少量并发订阅；多次 1102 后会返回 322，随后 Gateway 常直接重置 API socket。QuantAda 会在下一次账户健康探针中按需重新取快照，因此不需要这个无界自动重订阅。
    """
    error_event = getattr(ib, 'errorEvent', None)
    default_handler = getattr(ib, '_onError', None)
    if error_event is None or not callable(default_handler):
        return False
    try:
        error_event -= default_handler
        return True
    except Exception:
        return False


class IBOrderProxy(BaseOrderProxy):
    """IBKR 订单代理"""

    def __init__(self, trade: Trade, data=None):
        self.trade = trade
        self.data = data
        self.contract_multiplier = _extract_contract_multiplier(
            getattr(trade, 'contract', None)
        )
        if self.contract_multiplier == 1.0 and data is not None:
            self.contract_multiplier = _extract_contract_multiplier(data)

    @property
    def id(self):
        return str(self.trade.order.orderId)

    @property
    def status(self):
        return self.trade.orderStatus.status

    @property
    def executed(self):
        contract_multiplier = self.contract_multiplier

        class ExecutedStats:
            def __init__(self, trade):
                fill = trade.orderStatus
                self.size = fill.filled
                self.price = fill.avgFillPrice
                self.value = self.size * self.price * contract_multiplier
                # IBKR佣金信息在 commissionReport 对象中
                # 必须检查 commissionReport 是否存在，否则会报 AttributeError
                self.comm = 0.0
                if trade.fills:
                    try:
                        self.comm = sum(
                            (f.commissionReport.commission if f.commissionReport else 0.0)
                            for f in trade.fills
                        )
                    except AttributeError:
                        # 防御性编程：万一结构有变，默认为0不崩亏
                        self.comm = 0.0
                self.dt = IBOrderProxy._extract_execution_dt(trade)

        return ExecutedStats(self.trade)

    @staticmethod
    def _extract_execution_dt(trade):
        for fill in reversed(list(getattr(trade, 'fills', []) or [])):
            dt = coerce_dt(getattr(fill, 'time', None))
            if dt is not None:
                return dt

            execution = getattr(fill, 'execution', None)
            dt = coerce_dt(getattr(execution, 'time', None))
            if dt is not None:
                return dt

        return None

    def is_completed(self) -> bool:
        return self.trade.orderStatus.status == 'Filled'

    def is_canceled(self) -> bool:
        return self.trade.orderStatus.status in ['Cancelled', 'ApiCancelled']

    def is_rejected(self) -> bool:
        return self.trade.orderStatus.status in {'Inactive', 'Rejected'}

    def is_pending(self) -> bool:
        return self.trade.orderStatus.status in ['Submitted', 'PreSubmitted', 'PendingSubmit', 'ApiPending', 'PendingCancel']

    def is_accepted(self) -> bool:
        # PreSubmitted 意味着已经被 IB 系统接收
        return self.trade.orderStatus.status in ['PreSubmitted', 'Submitted', 'PendingSubmit', 'ApiPending', 'PendingCancel']

    def is_buy(self) -> bool:
        return self.trade.order.action == 'BUY'

    def is_sell(self) -> bool:
        return self.trade.order.action == 'SELL'


class IBBrokerAdapter(BaseLiveBroker):
    """Interactive Brokers 适配器。"""
    _PENDING_STATUSES = {
        'PENDINGSUBMIT',
        'APIPENDING',
        'PENDINGCANCEL',
        'PRESUBMITTED',
        'SUBMITTED',
    }
    _TERMINAL_STATUSES = {
        'FILLED',
        'CANCELLED',
        'APICANCELLED',
        'INACTIVE',
    }

    def __init__(self, context, cash_override=None, commission_override=None, slippage_override=None):
        # 从 context 中获取由 launch 注入的 ib 实例
        self.ib: IB = getattr(context, 'ib_instance', None)
        if self.ib is None:
            _require_ib_sdk()
        # ``launch`` 在自身事件循环线程中驱动 ib_insync，调度 run 转移到工作线程执行；保存该事件循环以便把工作线程的阻塞快照请求投递回 SDK 线程。
        # 避免调用工作线程中不存在的 ``IB._run``。
        self._ib_event_loop = getattr(context, 'ib_event_loop', None)
        if self._ib_event_loop is None and self.ib is not None:
            self._ib_event_loop = getattr(self.ib, '_quantada_event_loop', None)
        self._ib_event_loop_thread_id = getattr(context, 'ib_event_loop_thread_id', None)
        if self._ib_event_loop_thread_id is None and self.ib is not None:
            self._ib_event_loop_thread_id = getattr(
                self.ib, '_quantada_event_loop_thread_id', None
            )
        if self._ib_event_loop_thread_id is None:
            # 对于单元测试 adapter 及直接构造 broker 的调用方，若 launch 未显式提供 SDK loop owner，则默认当前线程就是所属线程。
            self._ib_event_loop_thread_id = threading.get_ident()
        # 连接恢复阶段的账户探针不属于某一次策略 run，不能继承上轮已过期的执行 deadline。
        self._ib_connection_probe = False
        self._tickers = {}  # 缓存实时行情 snapshot
        self._fx_tickers = {}  # 缓存汇率行情
        self._contract_multipliers = {}  # 已从 IB 合约快照确认的名义乘数
        # 最后已知有效汇率缓存 (Last Known Good Rate)
        self._last_valid_fx_rates = {}
        # 汇率历史查询失败冷却，防止单次故障导致每次 get_cash 都阻塞。
        self._fx_rate_retry_not_before = {}
        # 跨 client 的 open orders 拉取节流，避免高频路径反复 reqAllOpenOrders。
        self._req_all_open_orders_last_ts = 0.0
        self._req_all_open_orders_interval_s = 2.0
        self._req_all_open_orders_cache = []
        self._req_all_open_orders_cache_valid = False
        self._last_open_trades_fetch_failed = False
        self._last_open_trades_fetch_error = None
        self._live_alarm = LiveAlarmDeduper()
        self._last_account_snapshot_debug = {}
        # 账户快照是实盘交易的安全前提。连接尚未建立或柜台未返回快照时，
        # 仅允许本轮失败关闭，不能把空结果当成真实的零现金/空仓。
        self._last_account_snapshot_fetch_failed = False
        self._last_account_snapshot_fetch_error = None
        self._last_position_snapshot_fetch_failed = False
        self._last_position_snapshot_fetch_error = None
        # 无实时价兜底与告警去重
        self._price_data_manager = None
        self._delayed_market_data_enabled = False
        super().__init__(context, cash_override, commission_override, slippage_override)

    @property
    def safety_multiplier(self):
        """IB 使用精确现金估算；超额买单交由同 bar 降级重试处理。"""
        return 1.0

    @staticmethod
    def _quote_currency(data) -> str:
        """根据统一合约规格返回报价币种。"""
        if data is None:
            return 'USD'
        try:
            spec = resolve_ib_contract_spec(getattr(data, '_name', ''))
        except Exception:
            return 'USD'
        if spec.get('kind') == 'forex':
            pair = str(spec.get('pair', '') or '').upper()
            return pair[-3:] if len(pair) >= 6 else 'USD'
        return str(spec.get('currency') or 'USD').upper()

    def _quote_currency_to_usd(self, currency: str) -> float:
        """将报价币种换算成 USD；无法验证汇率时返回 0。"""
        source = str(currency or 'USD').strip().upper()
        if source in {'USD', 'BASE'}:
            return 1.0
        if source == 'CNY':
            source = 'CNH'

        if source in {'EUR', 'GBP', 'AUD', 'NZD'}:
            pairs = (
                (f'{source}USD', False),
                (f'USD{source}', True),
            )
        else:
            pairs = (
                (f'USD{source}', True),
                (f'{source}USD', False),
            )
        for pair_symbol, inverse in pairs:
            parsed = _positive_float(self._load_fx_rate(pair_symbol))
            if parsed is not None:
                return 1.0 / parsed if inverse else parsed
        return 0.0

    def get_contract_multiplier(self, data) -> float:
        """读取 DataFeed 或 IB 合约声明的名义乘数。"""
        multiplier = _extract_contract_multiplier(data)
        if multiplier != 1.0:
            return multiplier
        symbol = str(getattr(data, '_name', '') or '').strip().upper()
        cached = _positive_float(self._contract_multipliers.get(symbol))
        return cached if cached is not None else 1.0

    def _order_unit_value(self, data, price) -> float:
        """按 IB 账户 USD 口径计算一单位数量的名义价值。"""
        multiplier = self._contract_multiplier(data)
        rate = self._quote_currency_to_usd(self._quote_currency(data))
        try:
            value = float(price) * multiplier * rate
        except (TypeError, ValueError, OverflowError):
            return 0.0
        return value if value > 0 and math.isfinite(value) else 0.0

    def get_position_market_value(self, data, size, price=None) -> float:
        """返回按账户 USD 口径换算后的持仓市值。"""
        value = super().get_position_market_value(data, size, price=price)
        try:
            positive_size = float(size) > 0
        except (TypeError, ValueError, OverflowError):
            positive_size = False
        if positive_size and (not math.isfinite(value) or value <= 0):
            raise RuntimeError(
                f'IB position valuation unavailable for {getattr(data, "_name", "UNKNOWN")}'
            )
        return value

    @staticmethod
    def _normalize_account(account_raw) -> str:
        return str(account_raw or '').strip()

    @classmethod
    def _extract_account_from_obj(cls, obj, fields=('account', 'acctNumber')) -> str:
        if obj is None:
            return ''
        for field in fields:
            val = cls._normalize_account(getattr(obj, field, ''))
            if val:
                return val
        return ''

    def _configured_order_account(self) -> str:
        return self._normalize_account(
            self._runtime_setting('IBKR_ORDER_ACCOUNT', getattr(config, 'IBKR_ORDER_ACCOUNT', ''))
        )

    @staticmethod
    def _is_aggregate_account_marker(account: str) -> bool:
        return str(account or '').strip().upper() in {'ALL', 'ALLACCOUNTS', 'ALL_ACCOUNTS'}

    def _filter_account_scoped_items(self, items, account_getter):
        scoped_account = self._configured_order_account()
        raw_items = list(items or [])
        if not scoped_account:
            return raw_items

        paired = []
        has_account_info = False
        for item in raw_items:
            account = self._normalize_account(account_getter(item))
            if account:
                has_account_info = True
            paired.append((item, account))

        # 较旧 IB 版本的指定账户摘要可能没有 account 字段；只有确认目标账户是唯一可见账户时才能兼容，否则无范围记录可能是其他账户的聚合现金。
        if not has_account_info:
            known_accounts = {
                account
                for account in self._collect_known_accounts()
                if not self._is_aggregate_account_marker(account)
            }
            if known_accounts == {scoped_account}:
                return raw_items
            raise RuntimeError(
                "IB unscoped account snapshot cannot be attributed to configured "
                f"IBKR_ORDER_ACCOUNT={scoped_account!r}; visible_accounts="
                f"{sorted(known_accounts)}"
            )

        filtered = [item for item, account in paired if account == scoped_account]
        if filtered:
            return filtered

        # accountSummary/accountValues 在部分 IB 会话下仅返回聚合账户标记（如 All）。
        # ``All`` 只能在已经确认当前会话恰好可见目标账户时用作兼容兜底；
        # 若同时可见多个账户（或账户可见性无法确认），它可能是聚合资金，
        # 绝不能归属给一个配置的子账户。
        non_empty_accounts = {account for _, account in paired if account}
        if non_empty_accounts and all(self._is_aggregate_account_marker(a) for a in non_empty_accounts):
            known_accounts = {
                account
                for account in self._collect_known_accounts()
                if not self._is_aggregate_account_marker(account)
            }
            if known_accounts == {scoped_account}:
                return raw_items
            raise RuntimeError(
                "IB aggregate account snapshot cannot be attributed to configured "
                f"IBKR_ORDER_ACCOUNT={scoped_account!r}; visible_accounts="
                f"{sorted(known_accounts)}"
            )

        return filtered

    @staticmethod
    def _empty_account_probe_debug(error_msg=None):
        return {
            'managed_accounts_raw': None,
            'managed_accounts_error': error_msg,
            'fallback_source': None,
        }

    @classmethod
    def _ingest_accounts_from_raw(cls, raw, target: set):
        if raw is None:
            return
        if isinstance(raw, str):
            candidates = raw.split(',')
        else:
            try:
                candidates = list(raw)
            except Exception:
                candidates = [raw]
        for c in candidates:
            acct = cls._normalize_account(c)
            if acct:
                target.add(acct)

    def _collect_known_accounts(self, with_debug=False):
        if not hasattr(self, 'ib') or not self.ib:
            debug = self._empty_account_probe_debug('ib instance missing')
            return (set(), debug) if with_debug else set()

        accounts = set()
        debug = self._empty_account_probe_debug(None)

        managed_accounts_getter = getattr(self.ib, 'managedAccounts', None)
        if callable(managed_accounts_getter):
            try:
                raw = managed_accounts_getter()
                debug['managed_accounts_raw'] = raw
                self._ingest_accounts_from_raw(raw, accounts)
            except Exception as e:
                debug['managed_accounts_error'] = repr(e)
        elif managed_accounts_getter is not None:
            debug['managed_accounts_raw'] = managed_accounts_getter
            self._ingest_accounts_from_raw(managed_accounts_getter, accounts)
        else:
            debug['managed_accounts_error'] = 'managedAccounts unavailable'

        # managedAccounts 为空时，回退到 accountSummary/accountValues 提取 account 字段。
        if not accounts:
            for getter_name in ('accountSummary', 'accountValues'):
                getter = getattr(self.ib, getter_name, None)
                if not callable(getter):
                    continue
                try:
                    if getter_name == 'accountSummary' and not self._in_async_task():
                        rows = self._bounded_sync_query(getter_name)
                    elif getter_name == 'accountSummary':
                        # order-status callback 在 ib_insync 活动 loop 中执行；调用 ``accountSummary()`` 会重入
                        # ``IB._run``。
                        # 该调用还会产生未 await 的协程。
                        # 因此改读 wrapper 缓存，下一次调度 worker 再执行有界新查询。
                        rows = self._cached_account_summary_rows()
                    else:
                        rows = getter()
                    for item in rows or []:
                        acct = self._extract_account_from_obj(item)
                        if acct:
                            accounts.add(acct)
                except Exception:
                    continue
                if accounts:
                    debug['fallback_source'] = getter_name
                    break

        return (accounts, debug) if with_debug else accounts

    def _cached_account_summary_rows(self, account: str = ''):
        """返回 ib_insync wrapper 缓存中已有的账户摘要记录。"""
        summary_cache = getattr(getattr(self.ib, 'wrapper', None), 'acctSummary', {})
        if isinstance(summary_cache, dict):
            rows = list(summary_cache.values())
        else:
            rows = list(summary_cache or [])
        target = self._normalize_account(account)
        if target:
            rows = [
                row for row in rows
                if self._extract_account_from_obj(row) == target
            ]
        return rows

    def _cached_account_value_rows(self, account: str = ''):
        """返回连接初始化时建立的账户更新缓存，避免重复创建 summary 订阅。"""
        values_cache = getattr(getattr(self.ib, 'wrapper', None), 'accountValues', {})
        if isinstance(values_cache, dict):
            rows = list(values_cache.values())
        else:
            rows = list(values_cache or [])
        target = self._normalize_account(account)
        if target:
            rows = [
                row for row in rows
                if self._extract_account_from_obj(row) == target
            ]
        return rows

    def _warn_missing_order_account_for_schedule_scope(self, known_accounts):
        alarm_key = self._live_alarm.schedule_key(
            'missing_order_account',
            schedule_rule=getattr(self._context, 'schedule_rule', ''),
            now=getattr(self, '_datetime', None) or getattr(self._context, 'now', None),
        )
        if self._live_alarm.seen(alarm_key):
            return

        accounts = sorted([a for a in (known_accounts or []) if a])
        msg = (
            "[IBBroker] Multiple accounts detected but IBKR_ORDER_ACCOUNT not set. "
            f"managedAccounts={accounts}. Orders are blocked to avoid wrong routing. "
            "Please set IBKR_ORDER_ACCOUNT to the intended account."
        )
        self._runtime_log(msg)
        try:
            AlarmManager().push_text(msg, level='ERROR')
        except Exception as e:
            self._runtime_log(f"[IBBroker Warning] failed to push missing account alarm: {e}")

    def _query_account_rows(self, method_name: str, configured_account: str, attempts_log: list, note: str = ''):
        method = getattr(self.ib, method_name, None)
        if not callable(method):
            attempts_log.append(f"{method_name} unavailable{note}")
            return []
        try:
            if configured_account:
                try:
                    if method_name == 'accountSummary':
                        if self._in_async_task():
                            rows = self._cached_account_summary_rows(configured_account)
                        else:
                            rows = self._bounded_sync_query(method_name, configured_account)
                    else:
                        rows = method(configured_account)
                    attempts_log.append(
                        f"{method_name}({configured_account}){note} -> {len(rows or [])}"
                    )
                    rows = list(rows or [])
                    # Gateway 在连接刚恢复、或 account updates 尚未完成时，
                    # 指定账户视图可能暂时为空。回退到全量视图后再由调用方
                    # 按账户精确过滤，避免把“尚未同步”误判成空账户。
                    if rows:
                        return rows
                    if method_name == 'accountSummary':
                        if self._in_async_task():
                            all_rows = self._cached_account_summary_rows()
                        else:
                            all_rows = self._bounded_sync_query(method_name)
                    else:
                        all_rows = method()
                    attempts_log.append(
                        f"{method_name}(){note} [fallback-empty-account] -> {len(all_rows or [])}"
                    )
                    return list(all_rows or [])
                except TypeError:
                    if method_name == 'accountSummary':
                        if self._in_async_task():
                            rows = self._cached_account_summary_rows()
                        else:
                            rows = self._bounded_sync_query(method_name)
                    else:
                        rows = method()
                    attempts_log.append(
                        f"{method_name}() [fallback]{note} -> {len(rows or [])}"
                    )
                    return list(rows or [])
            if method_name == 'accountSummary':
                if self._in_async_task():
                    rows = self._cached_account_summary_rows()
                else:
                    rows = self._bounded_sync_query(method_name)
            else:
                rows = method()
            attempts_log.append(f"{method_name}(){note} -> {len(rows or [])}")
            return list(rows or [])
        except Exception as e:
            attempts_log.append(f"{method_name} failed{note}: {repr(e)}")
            return []

    def is_account_snapshot_trusted(self) -> bool:
        """判断当前 live IB 会话是否暴露可用账户快照。

        socket 已连接并不充分：``IB.connect`` 成功时账户更新可能仍未完成，或配置账户在当前 Gateway 会话中不可见。engine 使用该短生命周期健康检查在本轮安全失败，并在下一次 schedule 重试。
        """
        if not self.ib:
            self._last_account_snapshot_fetch_failed = True
            self._last_account_snapshot_fetch_error = 'ib instance missing'
            return False
        try:
            if not self.ib.isConnected():
                self._last_account_snapshot_fetch_failed = True
                self._last_account_snapshot_fetch_error = 'ib not connected'
                return False
        except Exception as e:
            self._last_account_snapshot_fetch_failed = True
            self._last_account_snapshot_fetch_error = f'ib connection check failed: {e}'
            return False

        configured_account = self._configured_order_account()
        if configured_account:
            known_accounts = {
                account
                for account in self._collect_known_accounts()
                if not self._is_aggregate_account_marker(account)
            }
            if known_accounts and configured_account not in known_accounts:
                self._last_account_snapshot_fetch_failed = True
                self._last_account_snapshot_fetch_error = (
                    f"IBKR_ORDER_ACCOUNT={configured_account!r} is not visible; "
                    f"managed_accounts={sorted(known_accounts)}"
                )
                return False
        else:
            known_accounts = {
                account
                for account in self._collect_known_accounts()
                if not self._is_aggregate_account_marker(account)
            }
            if len(known_accounts) > 1:
                self._warn_missing_order_account_for_schedule_scope(known_accounts)
                self._last_account_snapshot_fetch_failed = True
                self._last_account_snapshot_fetch_error = (
                    "multiple IB accounts are visible but IBKR_ORDER_ACCOUNT is not set; "
                    f"managed_accounts={sorted(known_accounts)}"
                )
                return False

        snapshot = self._load_account_snapshot()
        account_values_valid = any(
            str(getattr(row, 'tag', '') or '')
            in {'AvailableFunds', 'TotalCashValue', 'NetLiquidation'}
            and self._is_finite_account_value(row)
            for row in snapshot
        )
        if account_values_valid:
            if self._in_async_task():
                # live schedule loop 在 IB event loop 外同步执行，此处 reqPositions 安全且必要。
                # order-status callback 也在该 loop 内执行。
                # 阻塞 IB._run 会重入 loop。
                # 已加载且校验过的账户快照足以完成临时探针，下一次 schedule 再查询最新持仓。
                self._last_account_snapshot_fetch_failed = False
                self._last_account_snapshot_fetch_error = None
                return True
            try:
                self._bounded_sync_query('reqPositions')
                self._last_position_snapshot_fetch_failed = False
                self._last_position_snapshot_fetch_error = None
                self._last_account_snapshot_fetch_failed = False
                self._last_account_snapshot_fetch_error = None
                return True
            except Exception as e:
                self._last_position_snapshot_fetch_failed = True
                self._last_position_snapshot_fetch_error = e
                self._last_account_snapshot_fetch_failed = True
                self._last_account_snapshot_fetch_error = f"IB position snapshot unavailable: {e}"
                return False

        debug = getattr(self, '_last_account_snapshot_debug', {}) or {}
        prior_error = (
            self._last_account_snapshot_fetch_error
            if self._last_account_snapshot_fetch_failed
            else None
        )
        detail = (
            f"configured_account={debug.get('configured_account')!r}, "
            f"summary_attempts={debug.get('summary_attempts', [])}, "
            f"values_attempts={debug.get('values_attempts', [])}, "
            f"raw_rows={debug.get('raw_rows', 0)}, filtered_rows={debug.get('filtered_rows', 0)}, "
            f"snapshot_tags={sorted({str(getattr(row, 'tag', '') or '') for row in snapshot})}"
        )
        if prior_error:
            detail = f"{prior_error}; {detail}"
        self._last_account_snapshot_fetch_failed = True
        self._last_account_snapshot_fetch_error = detail
        return False

    @staticmethod
    def _is_finite_account_value(row) -> bool:
        try:
            return math.isfinite(float(getattr(row, 'value', None)))
        except (TypeError, ValueError, OverflowError):
            return False

    def _is_configured_order_account_valid(self, configured_account: str) -> bool:
        account = self._normalize_account(configured_account)
        if not account:
            return True

        known_accounts = self._collect_known_accounts()
        if not known_accounts:
            self._runtime_log(
                f"[IBBroker] Skip order: unable to validate IBKR_ORDER_ACCOUNT='{account}' "
                f"(no managed/visible accounts from IB session)."
            )
            return False
        if account not in known_accounts:
            self._runtime_log(
                f"[IBBroker] Skip order: IBKR_ORDER_ACCOUNT='{account}' not in "
                f"managed/visible accounts={sorted(known_accounts)}."
            )
            return False
        return True

    def _invalidate_reconnect_snapshot(self):
        """清除 IB 断线前的 wrapper 快照，等待重连后的新事实。"""
        wrapper = getattr(self.ib, 'wrapper', None)
        if wrapper is not None:
            for name in (
                'accountValues',
                'acctSummary',
                'accounts',
                'positions',
                'portfolio',
                'trades',
                'fills',
                'tickers',
            ):
                value = getattr(wrapper, name, None)
                clear = getattr(value, 'clear', None)
                if callable(clear):
                    try:
                        clear()
                    except Exception as exc:
                        self._runtime_log(
                            f"[IBBroker Warning] 清理断线前 {name} 快照失败: {exc}"
                        )

        self._tickers = {}
        self._fx_tickers = {}
        for cache_name in ('_last_valid_fx_rates', '_fx_rate_retry_not_before'):
            cache = getattr(self, cache_name, None)
            if cache is not None:
                cache.clear()
        self._req_all_open_orders_cache = []
        self._req_all_open_orders_cache_valid = False
        self._req_all_open_orders_last_ts = 0.0
        self._last_open_trades_fetch_failed = False
        self._last_open_trades_fetch_error = None
        self._last_account_snapshot_fetch_failed = True
        self._last_account_snapshot_fetch_error = 'IB reconnect snapshot pending'
        self._last_position_snapshot_fetch_failed = True
        self._last_position_snapshot_fetch_error = 'IB reconnect snapshot pending'
        ledger_lock = getattr(self, '_ledger_lock', None)
        if ledger_lock is not None:
            with ledger_lock:
                self._active_buys.clear()
                self._pending_sells.clear()
                self._virtual_spent_cash = 0.0

    def _push_zero_cash_account_alarm_if_needed(self, cash_value: float, has_snapshot: bool):
        account = self._configured_order_account()
        if not account:
            return

        snapshot_debug = getattr(self, '_last_account_snapshot_debug', {}) or {}
        if snapshot_debug.get('ib_connected') is False:
            # 启动/重连窗口内 IB 尚未连接时，不推送“账号金额为0”告警，避免误报。
            return

        try:
            cash_num = float(cash_value)
        except Exception:
            cash_num = 0.0

        dedupe_key = f"zero_cash_account:{account}"
        if cash_num > 0 and math.isfinite(cash_num):
            self._live_alarm.forget(dedupe_key)
            return

        known_accounts, accounts_debug = self._collect_known_accounts(with_debug=True)
        # 账号已在当前会话 managedAccounts 中，说明账号ID本身大概率有效；
        # 避免继续推送“可能填写错误”的误导性告警。
        if known_accounts and account in known_accounts:
            return

        if self._live_alarm.seen(dedupe_key):
            return

        reason = (
            "账户快照为空（过滤后无匹配记录）"
            if not has_snapshot else
            "账户可用资金计算结果为 0"
        )
        if known_accounts:
            account_hint = (
                f"当前会话 managedAccounts={sorted(known_accounts)} 未包含该账号，"
                "账号ID很可能填写错误；也可能是当前会话未启用该账号可见性。"
            )
        else:
            account_hint = (
                "当前会话未返回 managedAccounts，暂无法直接校验账号ID；"
                "请核对 IBKR_ORDER_ACCOUNT 与 TWS/Gateway 登录账户。"
            )
        warn_msg = (
            f"[IBBroker Warning] 检测到 IBKR_ORDER_ACCOUNT='{account}' 的账户资金为 0。"
            f"原因: {reason}。"
            f"{account_hint}"
        )
        self._runtime_log(warn_msg)
        self._log_account_probe_debug_once(account, known_accounts, accounts_debug)
        try:
            AlarmManager().push_text(warn_msg, level='ERROR')
        except Exception as e:
            self._runtime_log(f"[IBBroker Warning] failed to push zero-cash alarm: {e}")

    def _log_account_probe_debug_once(self, account: str, known_accounts: set, accounts_debug: dict):
        acct = self._normalize_account(account)
        if not acct:
            return
        if self._live_alarm.seen(f"account_probe_debug:{acct}"):
            return

        snapshot_debug = getattr(self, '_last_account_snapshot_debug', {}) or {}
        managed_raw = accounts_debug.get('managed_accounts_raw')
        managed_error = accounts_debug.get('managed_accounts_error')
        fallback_source = accounts_debug.get('fallback_source')
        msg = (
            f"[IBBroker Debug] Account probe for '{acct}': "
            f"managedAccounts_raw={managed_raw!r}, "
            f"managedAccounts_error={managed_error!r}, "
            f"fallback_source={fallback_source!r}, "
            f"known_accounts={sorted(known_accounts)}, "
            f"snapshot_ib_connected={snapshot_debug.get('ib_connected')}, "
            f"snapshot_in_async={snapshot_debug.get('in_async_task')}, "
            f"snapshot_summary_attempts={snapshot_debug.get('summary_attempts', [])}, "
            f"snapshot_values_attempts={snapshot_debug.get('values_attempts', [])}, "
            f"snapshot_raw_accounts={snapshot_debug.get('raw_accounts', [])}, "
            f"snapshot_raw_rows={snapshot_debug.get('raw_rows', 0)}, "
            f"snapshot_filtered_rows={snapshot_debug.get('filtered_rows', 0)}."
        )
        self._runtime_log(msg)

    def _load_account_snapshot(self):
        """
        拉取账户摘要快照；优先 accountSummary，失败时回退 accountValues。
        在异步回调任务中避免阻塞式等待。
        """
        if not hasattr(self, 'ib') or not self.ib:
            self._last_account_snapshot_fetch_failed = True
            self._last_account_snapshot_fetch_error = 'ib instance missing'
            self._last_account_snapshot_debug = {
                'ib_connected': False,
                'in_async_task': False,
                'configured_account': self._configured_order_account(),
                'summary_attempts': ['ib instance missing'],
                'values_attempts': [],
                'raw_accounts': [],
                'raw_rows': 0,
                'filtered_rows': 0,
            }
            return []

        ib_connected = False
        try:
            ib_connected = bool(self.ib.isConnected())
        except Exception:
            ib_connected = False
        if not ib_connected:
            self._last_account_snapshot_fetch_failed = True
            self._last_account_snapshot_fetch_error = 'ib not connected'
            self._last_account_snapshot_debug = {
                'ib_connected': False,
                'in_async_task': self._in_async_task(),
                'configured_account': self._configured_order_account(),
                'summary_attempts': ['ib not connected'],
                'values_attempts': [],
                'raw_accounts': [],
                'raw_rows': 0,
                'filtered_rows': 0,
            }
            return []

        in_loop = self._in_async_task()
        source_data = []
        configured_account = self._configured_order_account()
        debug_info = {
            'ib_connected': True,
            'in_async_task': in_loop,
            'configured_account': configured_account,
            'summary_attempts': [],
            'values_attempts': [],
            'raw_accounts': [],
            'raw_rows': 0,
            'filtered_rows': 0,
        }

        # ``IB.connect`` 已经为配置账户或唯一账户建立账户更新订阅。优先使用该实时缓存，
        # 不再新建 ``accountSummaryAsync`` 订阅：IBKR 限制账户摘要订阅数量，ib_insync
        # 的 1102 自动重订阅还可能在多次连接恢复后累积订阅。
        if not in_loop:
            cached_values = self._cached_account_value_rows(configured_account)
            if cached_values:
                source_data = cached_values
                debug_info['values_attempts'].append(
                    f"wrapper.accountValues({configured_account}) -> {len(cached_values)}"
                )

        if not in_loop:
            if not source_data:
                source_data = self._query_account_rows(
                    'accountSummary', configured_account, debug_info['summary_attempts']
                )
            if not source_data and self._sleep_ib(0.5) > 0:
                source_data = self._query_account_rows(
                    'accountSummary', configured_account, debug_info['summary_attempts'], note=' [retry]'
                )

        if not source_data:
            source_data = self._query_account_rows(
                'accountValues', configured_account, debug_info['values_attempts']
            )

        raw_source = list(source_data or [])
        debug_info['raw_rows'] = len(raw_source)
        raw_accounts = {
            self._extract_account_from_obj(item)
            for item in raw_source
            if self._extract_account_from_obj(item)
        }
        debug_info['raw_accounts'] = sorted(raw_accounts)
        try:
            filtered = self._filter_account_scoped_items(
                raw_source,
                lambda item: self._extract_account_from_obj(item),
            )
        except Exception as e:
            debug_info['filter_error'] = str(e)
            self._last_account_snapshot_debug = debug_info
            self._last_account_snapshot_fetch_failed = True
            self._last_account_snapshot_fetch_error = str(e)
            return []
        debug_info['filtered_rows'] = len(filtered)
        self._last_account_snapshot_debug = debug_info
        if filtered:
            self._last_account_snapshot_fetch_failed = False
            self._last_account_snapshot_fetch_error = None
        else:
            self._last_account_snapshot_fetch_failed = True
            self._last_account_snapshot_fetch_error = (
                f"account snapshot empty after filtering: configured_account={configured_account!r}, "
                f"raw_rows={len(raw_source)}, raw_accounts={sorted(raw_accounts)}"
            )
        return filtered

    def _filter_execution_account_scoped_items(self, items, account_getter, source_name):
        """过滤订单/持仓事实，不接受未知账户范围。

        账户摘要请求可以通过参数指定范围，旧版 IB API 视图可能合法省略 account字段；但 open orders 和 positions 没有等价请求范围。因此配置
        ``IBKR_ORDER_ACCOUNT`` 时，缺少自身 account 字段的记录不能安全归属到目标账户。
        """
        scoped_account = self._configured_order_account()
        raw_items = list(items or [])
        if not scoped_account or not raw_items:
            return raw_items

        paired = [
            (item, self._normalize_account(account_getter(item)))
            for item in raw_items
        ]
        if not any(account for _, account in paired):
            raise RuntimeError(
                f"IB {source_name} snapshot has no account fields while "
                f"IBKR_ORDER_ACCOUNT={scoped_account!r} is configured"
            )
        # ``reqPositions`` 和 ``reqAllOpenOrders`` 都是全账户请求。配置目标账户后，只要批次中有一条记录缺少 account 字段，就不能安全拆分。
        # 该记录可能属于目标账户，静默丢弃会把非空持仓/订单伪装为空。
        # 因此拒绝整份快照，而不是返回部分事实。
        if any(not account for _, account in paired):
            raise RuntimeError(
                f"IB {source_name} snapshot contains records without account fields while "
                f"IBKR_ORDER_ACCOUNT={scoped_account!r} is configured"
            )
        return [item for item, account in paired if account == scoped_account]

    def _bounded_sync_query(self, method_name: str, *args, **kwargs):
        """在当前 run 预算内执行有界的阻塞式 ib_insync 快照请求；超时则重试。"""
        if self._in_async_task():
            raise RuntimeError(f"{method_name} is unavailable inside an active async task")

        method = getattr(self.ib, method_name, None)
        if not callable(method):
            raise RuntimeError(f"IB.{method_name} is unavailable")

        def _run_once(timeout):
            # IB 事件循环由 launcher 线程拥有，调度 strategy run 在 worker 线程执行；工作线程不可直接调用 ib_insync 同步方法。
            # 必须使用 owner loop 上的对应 async API。
            # 沿用当前 run 的有界预算等待结果。
            owner_thread_id = self._ib_event_loop_thread_id
            event_loop = self._ib_event_loop
            current_thread_id = threading.get_ident()
            if (
                owner_thread_id is not None
                and current_thread_id != owner_thread_id
                and event_loop is None
            ):
                raise RuntimeError(
                    f"IB event loop is unavailable; cannot run {method_name} from worker"
                )
            if (
                event_loop is not None
                and owner_thread_id is not None
                and current_thread_id != owner_thread_id
            ):
                if event_loop.is_closed():
                    raise RuntimeError(f"IB event loop is closed; cannot run {method_name}")

                return call_async_on_owner_loop(
                    self.ib,
                    method_name,
                    event_loop,
                    args=args,
                    kwargs=kwargs,
                    timeout=timeout,
                )

            had_timeout_attr = hasattr(self.ib, 'RequestTimeout')
            previous_timeout = getattr(self.ib, 'RequestTimeout', None)
            try:
                self.ib.RequestTimeout = timeout
                return method(*args, **kwargs)
            finally:
                if had_timeout_attr:
                    self.ib.RequestTimeout = previous_timeout
                else:
                    try:
                        delattr(self.ib, 'RequestTimeout')
                    except AttributeError:
                        pass

        last_error = None
        for attempt in range(1, _IB_SYNC_QUERY_MAX_ATTEMPTS + 1):
            remaining = (
                math.inf
                if getattr(self, '_ib_connection_probe', False)
                else live_run_seconds_remaining(self)
            )
            if remaining <= 0:
                if last_error is not None:
                    raise last_error
                raise TimeoutError("live run execution budget exhausted")
            timeout = min(_IB_SYNC_QUERY_TIMEOUT_SECONDS, remaining)
            try:
                return _run_once(timeout)
            except Exception as exc:
                if not _is_retryable_ib_query_error(exc):
                    raise
                last_error = exc
                remaining_after = (
                    math.inf
                    if getattr(self, '_ib_connection_probe', False)
                    else live_run_seconds_remaining(self)
                )
                if attempt >= _IB_SYNC_QUERY_MAX_ATTEMPTS or remaining_after <= 0:
                    raise
                runtime_print(
                    f"[IB] {method_name} timed out after {timeout:.2f}s; "
                    f"retry {attempt}/{_IB_SYNC_QUERY_MAX_ATTEMPTS}: {exc}"
                )
                if math.isfinite(remaining_after):
                    sleep_with_live_run_budget(self, _IB_SYNC_QUERY_RETRY_SLEEP_SECONDS)

        if last_error is not None:
            raise last_error
        raise TimeoutError("live run execution budget exhausted")

    def _call_ib_sync(self, method_name: str, *args, timeout=None, **kwargs):
        """调用 IB 同步接口；worker 线程统一把 socket 操作投递到 owner loop。"""
        method = getattr(self.ib, method_name, None)
        if not callable(method):
            raise RuntimeError(f"IB.{method_name} is unavailable")

        event_loop = getattr(self.ib, '_quantada_event_loop', None)
        if event_loop is None:
            event_loop = getattr(self, '_ib_event_loop', None)
        owner_thread_id = getattr(self.ib, '_quantada_event_loop_thread_id', None)
        if owner_thread_id is None:
            owner_thread_id = getattr(self, '_ib_event_loop_thread_id', None)

        if event_loop is not None and owner_thread_id is not None:
            if threading.get_ident() == owner_thread_id:
                return method(*args, **kwargs)
            if timeout is None:
                remaining = (
                    math.inf
                    if getattr(self, '_ib_connection_probe', False)
                    else live_run_seconds_remaining(self)
                )
                timeout = min(_IB_SYNC_QUERY_TIMEOUT_SECONDS, remaining)
            return call_sync_on_owner_loop(
                self.ib,
                method_name,
                event_loop,
                args=args,
                kwargs=kwargs,
                timeout=timeout,
            )

        # 没有 owner loop 元数据时，仅允许当前线程直接调用；真实 launcher
        # 始终注入该元数据，避免 worker 把 socket 写入错误线程。
        if owner_thread_id is not None and threading.get_ident() != owner_thread_id:
            raise RuntimeError(
                f"IB event loop is unavailable; cannot run {method_name} from worker"
            )
        return method(*args, **kwargs)

    @staticmethod
    def _extract_base_tag_value(source_data, tag):
        for v in source_data:
            if getattr(v, 'tag', None) != tag or getattr(v, 'currency', None) != 'BASE':
                continue
            try:
                return float(v.value)
            except Exception:
                continue
        return None

    def _fetch_order_available_cash(self) -> float:
        """
        下单可用现金口径（保守）：
        1) AvailableFunds BASE（IB 端已换汇口径）
        2) AvailableFunds FX 聚合（本地换汇口径）
        两者取更保守值；若无 AvailableFunds，则回退 TotalCashValue。
        """
        source_data = self._load_account_snapshot()
        if not source_data:
            self._push_zero_cash_account_alarm_if_needed(0.0, has_snapshot=False)
            return 0.0

        has_available_funds = any(
            getattr(v, 'tag', None) == 'AvailableFunds' for v in source_data
        )
        if has_available_funds:
            base_available = self._extract_base_tag_value(source_data, 'AvailableFunds')
            fx_available = self._fetch_smart_value(['AvailableFunds'], source_data=source_data)

            candidates = []
            if base_available is not None and math.isfinite(base_available):
                candidates.append(float(base_available))
            try:
                fx_available = float(fx_available)
                if math.isfinite(fx_available):
                    candidates.append(fx_available)
            except Exception:
                pass

            if candidates:
                result = min(candidates)
                self._push_zero_cash_account_alarm_if_needed(result, has_snapshot=True)
                return result

        result = self._fetch_smart_value(['TotalCashValue'], source_data=source_data)
        self._push_zero_cash_account_alarm_if_needed(result, has_snapshot=True)
        return result

    def _fetch_real_cash(self) -> float:
        """
        [必须实现] 基类要求的底层查钱接口
        用于初始化(_init_cash)和资金同步(sync_balance)
        """
        # 下单可用资金优先以 AvailableFunds 双口径取保守值。
        return self._fetch_order_available_cash()

    def getcash(self):
        """兼容 Backtrader 标准接口: 获取可用资金 (Buying Power)"""
        return self.get_cash()

    def get_rebalance_cash(self):
        """
        调仓计划资金口径（保守）:
        - get_cash: 可立即下单资金（AvailableFunds 语义）
        - TotalCashValue: 账户现金口径（不引入额外杠杆）
        计划层使用两者更保守者，避免“计划金额远大于可成交金额”。
        可用资金快照失败时直接抛错，由策略层 live 失败关闭守卫中止本轮调仓，不能按 0 现金触发减仓。
        """
        spendable_cash = self._spendable_cash_snapshot()
        total_cash_value = self._fetch_smart_value(['TotalCashValue'])
        try:
            spendable_cash = float(spendable_cash)
        except Exception:
            spendable_cash = 0.0
        try:
            total_cash_value = float(total_cash_value)
        except Exception:
            return spendable_cash

        if not math.isfinite(total_cash_value):
            return spendable_cash
        return min(spendable_cash, total_cash_value)

    def get_cash(self):
        """
        覆盖 BaseLiveBroker 的 get_cash，确保策略层调用的是真实的可用购买力。
        下单路径在快照失败时按 0 现金失败关闭（只会阻止买入）；调仓计划口径见 get_rebalance_cash。
        """
        try:
            return self._spendable_cash_snapshot()
        except Exception as e:
            self._runtime_log(f"[IBBroker] 可用资金快照不可信，下单口径按 0 处理: {e}")
            return 0.0

    def _spendable_cash_snapshot(self):
        """
        计算真实可用购买力；快照不可信时抛错。
        由于盈透的 TotalCashValue 在挂单阶段不会扣减，
        此处必须手动减去在途买单(Pending BUY)的预期消耗，防止产生无限杠杆幻觉。
        """
        # 1. 获取物理账面现金
        # 使用 AvailableFunds BASE/FX 双口径后的保守值，降低换汇边界导致的拒单。
        raw_cash = self._fetch_order_available_cash()

        # 2. 盘点所有在途买单，计算尚未物理扣款的“虚拟冻结资金”
        virtual_frozen_cash = 0.0
        covered_local_order_ids = set()
        try:
            pending_orders = self.get_pending_orders()
            if getattr(self, '_last_pending_orders_fetch_failed', False):
                detail = getattr(self, '_last_pending_orders_fetch_error', 'pending snapshot unavailable')
                raise RuntimeError(f"IB pending-order snapshot is untrusted: {detail}")
            for po in pending_orders:
                if po['direction'] == 'BUY':
                    poid = str(po.get('id', '')).strip()
                    symbol = po['symbol']
                    size = po['size']

                    price = 0.0
                    matched_data = None
                    # 方案 A：优先从框架维护的数据流 (datas) 中精准提取最新价
                    for d in self.datas:
                        # 兼容 'AAPL.SMART' 和 'AAPL' 的命名匹配
                        if symbol == d._name or symbol == d._name.split('.')[0]:
                            matched_data = d
                            price = self.get_current_price(d)
                            break

                    # 方案 B：如果 datas 未命中，从 IB 实时行情快照 _tickers 兜底获取
                    if price == 0.0 and symbol in self._tickers:
                        ticker = self._tickers[symbol]
                        p = ticker.marketPrice()
                        # 规避 NaN 或 0 等无效报价，启用非连续报价时段兜底
                        if not (p and p > 0):
                            p = ticker.close if (ticker.close and ticker.close > 0) else ticker.last
                        if p and p > 0:
                            price = p

                    # 无法取得在途买单价格时不能把该笔订单静默当作零占资；
                    # 账户现金快照不可信，本轮调仓必须失败关闭。
                    if price <= 0:
                        raise RuntimeError(
                            f"IB pending BUY price unavailable: id={poid!r}, symbol={symbol!r}"
                        )

                    pending_multiplier = _positive_float(
                        po.get('contract_multiplier', 1.0)
                    ) or 1.0
                    if matched_data is not None and pending_multiplier == 1.0:
                        unit_value = self._order_unit_value(matched_data, price)
                    else:
                        currency = po.get(
                            'currency',
                            self._quote_currency(matched_data),
                        )
                        unit_value = (
                            price
                            * pending_multiplier
                            * self._quote_currency_to_usd(currency)
                        )
                    if unit_value <= 0 or not math.isfinite(unit_value):
                        raise RuntimeError(
                            f"IB pending BUY value unavailable: id={poid!r}, symbol={symbol!r}"
                        )

                    virtual_frozen_cash += size * unit_value * self.safety_multiplier
                    if poid:
                        covered_local_order_ids.add(poid)

        except Exception as e:
            raise RuntimeError(f"IB pending BUY reserved-cash snapshot is untrusted: {e}") from e

        # 3. 与本地占资做去重合并:
        # - active_buys_total：基于 _active_buys 逐单估算的本地占资
        # - local_virtual_total：与 _virtual_spent_cash 取大，兼容异常恢复场景
        # - overlap_cost：已被 openTrades 成功估算覆盖的本地订单成本
        # 最终占资 = openTrades 冻结 + (本地占资 - 重叠部分)
        active_buys_total = 0.0
        overlap_cost = 0.0
        for oid, buy_info in getattr(self, '_active_buys', {}).items():
            try:
                cost = self._reserved_cash_for_buy_info(buy_info)
            except Exception:
                continue
            active_buys_total += cost
            if str(oid) in covered_local_order_ids:
                overlap_cost += cost

        local_virtual_total = max(getattr(self, '_virtual_spent_cash', 0.0), active_buys_total)
        local_virtual_extra = max(0.0, local_virtual_total - overlap_cost)

        reserved_cash = virtual_frozen_cash + local_virtual_extra
        real_available_cash = raw_cash - reserved_cash
        return max(0.0, real_available_cash)

    def getvalue(self):
        """
        兼容 Backtrader 标准接口: 获取账户总权益 (NetLiquidation)
        """
        # 明确获取净清算价值
        return self._fetch_smart_value(['NetLiquidation'])

    @staticmethod
    def _safe_order_id(trade) -> str:
        try:
            oid_raw = getattr(getattr(trade, 'order', None), 'orderId', '')
            oid = str(oid_raw or '').strip()
            if not oid:
                return ''
            try:
                # IB 绑定手工单时可能分配负数 orderId（clientId=0 场景），
                # 只应把 0 视为无效。
                if int(float(oid)) == 0:
                    return ''
            except Exception:
                pass
            return oid
        except Exception:
            return ''

    @staticmethod
    def _safe_perm_id(trade) -> str:
        try:
            order_perm = getattr(getattr(trade, 'order', None), 'permId', '')
            status_perm = getattr(getattr(trade, 'orderStatus', None), 'permId', '')
            perm_raw = order_perm if order_perm not in (None, '') else status_perm
            perm = str(perm_raw or '').strip()
            if not perm:
                return ''
            try:
                if int(float(perm)) <= 0:
                    return ''
            except Exception:
                pass
            return perm
        except Exception:
            return ''

    @staticmethod
    def _in_async_task() -> bool:
        try:
            loop = asyncio.get_running_loop()
            # ib_insync 会通过 loop.call_soon() 直接分发普通 Event callback；这些 callback 没有当前 Task。
            # 从其中调用同步 ``IB._run`` 仍会重入 loop。
            # 这些 callback 运行时 loop 已经处于活动状态。
            # 因此两种情况都视为不可阻塞上下文。
            return loop.is_running()
        except RuntimeError:
            return False
        except Exception:
            return False

    @staticmethod
    def _extract_price_from_ticker(ticker) -> float:
        if not ticker:
            return 0.0
        try:
            price = ticker.marketPrice()
            if price and price > 0 and price == price:
                return float(price)
        except Exception:
            pass
        for field in ('close', 'last'):
            try:
                val = getattr(ticker, field, None)
                if val and val > 0 and val == val:
                    return float(val)
            except Exception:
                continue
        return 0.0

    def _try_enable_delayed_market_data(self, reason: str = '') -> bool:
        if self._delayed_market_data_enabled:
            return True
        if not hasattr(self, 'ib') or not self.ib:
            return False
        if not callable(getattr(self.ib, 'reqMarketDataType', None)):
            return False
        try:
            self._call_ib_sync('reqMarketDataType', 3)  # 延迟行情
            self._delayed_market_data_enabled = True
            reason_msg = f" ({reason})" if reason else ""
            self._runtime_log(f"[IB Warning] Realtime quote unavailable, switched to delayed market data{reason_msg}.")
            return True
        except Exception as e:
            self._runtime_log(f"[IB Warning] Failed to switch to delayed market data: {e}")
            return False

    def _resubscribe_symbol_ticker(self, symbol: str):
        if not hasattr(self, 'ib') or not self.ib:
            return None
        try:
            contract = self.parse_contract(symbol)
            self._bounded_sync_query('qualifyContracts', contract)
            ticker = self._call_ib_sync('reqMktData', contract, '', False, False)
            self._tickers[symbol] = ticker
            return ticker
        except Exception:
            return self._tickers.get(symbol)

    def _try_get_delayed_quote(self, symbol: str):
        was_delayed_mode = bool(self._delayed_market_data_enabled)
        if not self._try_enable_delayed_market_data(reason=f"{symbol} no realtime quote"):
            return 0.0

        ticker = self._tickers.get(symbol)
        if ticker is None or not was_delayed_mode:
            ticker = self._resubscribe_symbol_ticker(symbol) or ticker
        for _ in range(20):
            price = self._extract_price_from_ticker(ticker)
            if price > 0:
                return price
            if self._sleep_ib(0.05) <= 0:
                break
        return self._extract_price_from_ticker(ticker)

    def _safe_pending_id(self, trade) -> str:
        oid = self._safe_order_id(trade)
        if oid:
            return oid
        perm = self._safe_perm_id(trade)
        if perm:
            return f"perm:{perm}"
        return ''

    def _match_pending_id(self, trade, pending_id: str) -> bool:
        target = str(pending_id or '').strip()
        if not target:
            return False

        oid = self._safe_order_id(trade)
        perm = self._safe_perm_id(trade)

        if target.lower().startswith('perm:'):
            return bool(perm and target.split(':', 1)[1] == perm)
        if oid and target == oid:
            return True
        if perm and target == perm:
            return True
        return False

    def _extract_trade_account(self, trade) -> str:
        for obj in (getattr(trade, 'order', None), getattr(trade, 'orderStatus', None), trade):
            acct = self._extract_account_from_obj(obj)
            if acct:
                return acct
        return ''

    def _find_data_for_contract(self, contract):
        target_symbol = str(getattr(contract, 'symbol', '') or '').strip().upper()
        target_local = str(getattr(contract, 'localSymbol', '') or '').strip().upper()
        target_sec_type = str(getattr(contract, 'secType', '') or '').strip().upper()
        target_currency = str(getattr(contract, 'currency', '') or '').strip().upper()
        if not target_symbol and not target_local:
            return None

        sec_type_by_kind = {'stock': 'STK', 'forex': 'CASH', 'crypto': 'CRYPTO'}
        for data in self.datas:
            data_name = str(getattr(data, '_name', '') or '').strip()
            if not data_name:
                continue
            try:
                spec = resolve_ib_contract_spec(data_name)
            except Exception:
                continue

            kind = spec.get('kind')
            expected_sec_type = sec_type_by_kind.get(kind, '')
            if target_sec_type and expected_sec_type and target_sec_type != expected_sec_type:
                continue

            if kind == 'forex':
                pair = str(spec.get('pair', '') or '').strip().upper()
                expected_symbol = pair[:-3] if len(pair) >= 6 else pair
                expected_currency = pair[-3:] if len(pair) >= 6 else ''
            else:
                expected_symbol = str(spec.get('symbol', '') or '').strip().upper()
                expected_currency = str(spec.get('currency', '') or '').strip().upper()

            if target_currency and expected_currency and target_currency != expected_currency:
                continue
            if expected_symbol in {target_symbol, target_local}:
                return data

        return None

    def _connected_client_id(self):
        try:
            return int(getattr(getattr(self.ib, 'client', None), 'clientId', -1))
        except Exception:
            return -1

    def _try_bind_manual_order_and_resolve(self, perm_id: str):
        """
        尝试将手工单绑定到当前 API 视角并获取可撤的有效 orderId。
        说明:
        - clientId=0 时，reqAutoOpenOrders/reqOpenOrders 可帮助绑定手工单。
        - 非 0 clientId 下通常无法绑定，调用后返回 None。
        """
        pid = str(perm_id or '').strip()
        if not pid:
            return None

        try:
            if hasattr(self.ib, 'reqOpenOrders'):
                if self._in_async_task():
                    raise RuntimeError("reqOpenOrders is unavailable inside an active async task")
                self._bounded_sync_query('reqOpenOrders')
        except Exception as e:
            self._runtime_log(f"[IBBroker] reqOpenOrders bind attempt failed: {e}")

        for t in self._collect_open_trades(force_refresh_all=True):
            if self._safe_perm_id(t) != pid:
                continue
            if self._safe_order_id(t):
                return t
        return None

    def _push_manual_bind_alarm_once(self, pending_id: str, perm_id: str, client_id: int, reason: str):
        key = f"manual_bind:{client_id}:{perm_id or pending_id}"
        if self._live_alarm.seen(key):
            return

        if client_id != 0:
            hint = "Manual TWS order cleanup may require IBKR_CLIENT_ID=0."
        else:
            hint = (
                "clientId is already 0. Please verify TWS API manual-order binding settings "
                "(for example, auto-bind/negative order-id mapping)."
            )

        warn_msg = (
            f"[IBBroker Warning] cancel_pending_order {reason} "
            f"(pending_id={pending_id}, permId={perm_id}, clientId={client_id}). "
            f"{hint}"
        )
        self._runtime_log(warn_msg)
        try:
            AlarmManager().push_text(warn_msg, level='ERROR')
        except Exception as e:
            self._runtime_log(f"[IBBroker Warning] failed to push manual-bind alarm: {e}")

    def _sleep_ib(self, seconds: float):
        wait_s = 0.0
        try:
            wait_s = max(0.0, float(seconds))
        except Exception:
            wait_s = 0.0
        if wait_s <= 0:
            return 0.0

        remaining = (
            math.inf
            if getattr(self, '_ib_connection_probe', False)
            else live_run_seconds_remaining(self)
        )
        wait_s = min(wait_s, remaining)
        if wait_s <= 0:
            return 0.0

        # ``IB.sleep`` 会先创建 asyncio 协程，再向 ib_insync 获取当前 loop；调度 worker 有意不创建 loop。
        # 从该线程调用会产生未 await 警告且等待无法完成。
        # 因此跨线程或无 loop 时使用普通 sleep，只有 SDK owner 线程才调用 ``IB.sleep``。
        current_thread_id = threading.get_ident()
        owner_thread_id = getattr(self, '_ib_event_loop_thread_id', None)
        on_owner_thread = owner_thread_id is None or current_thread_id == owner_thread_id
        if (
            on_owner_thread
            and hasattr(self, 'ib')
            and self.ib
            and hasattr(self.ib, 'sleep')
            and not self._in_async_task()
        ):
            sleep_loop = getattr(self, '_ib_event_loop', None)
            temporary_loop = False
            if sleep_loop is None:
                # 避免使用已弃用的 ``asyncio.get_event_loop()`` 回退路径（新版 Python 还可能创建无人拥有的 loop）。
                # 直接构造的 broker 仍可能合法地拥有当前线程，因此为同步兼容路径临时创建一个 loop。
                policy_local = getattr(asyncio.get_event_loop_policy(), '_local', None)
                sleep_loop = getattr(policy_local, '_loop', None)
                if sleep_loop is None or sleep_loop.is_closed():
                    sleep_loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(sleep_loop)
                    temporary_loop = True
            try:
                self.ib.sleep(wait_s)
                return wait_s
            except Exception:
                pass
            finally:
                if temporary_loop:
                    try:
                        asyncio.set_event_loop(None)
                    except Exception:
                        pass
                    sleep_loop.close()
        time.sleep(wait_s)
        return wait_s

    def _find_trade_by_pending_id(self, pending_id: str):
        for t in self._collect_open_trades(force_refresh_all=True, include_trade_cache=False):
            if self._match_pending_id(t, pending_id):
                return t
        return None

    def _is_trade_still_pending(self, trade) -> bool:
        status = getattr(trade, 'orderStatus', None)
        if not status:
            return False

        raw_status = str(getattr(status, 'status', '') or '').strip().upper()
        try:
            rem = float(getattr(status, 'remaining', 0) or 0)
        except Exception:
            rem = 0.0

        if raw_status in self._TERMINAL_STATUSES:
            return False
        if raw_status:
            if raw_status not in self._PENDING_STATUSES:
                return False
            return rem > 0
        return rem > 0

    def _confirm_cancel_effective(self, pending_id: str, max_checks=3, sleep_seconds=0.15) -> bool:
        try:
            checks = max(1, int(max_checks))
        except Exception:
            checks = 1
        for idx in range(checks):
            trade = self._find_trade_by_pending_id(pending_id)
            if trade is None:
                return True
            if not self._is_trade_still_pending(trade):
                return True
            if idx < checks - 1:
                slept = self._sleep_ib(sleep_seconds)
                if slept is not None and slept <= 0:
                    break
        return False

    def _collect_open_trades(self, force_refresh_all=False, include_trade_cache=False):
        """
        汇总当前可见的 open trades:
        - openTrades(): 当前客户端视角
        - reqAllOpenOrders(): 跨 client 快照（节流）
        - trades(): 本地缓存兜底（默认关闭，避免引入终态陈旧单）
        """
        if not hasattr(self, 'ib') or not self.ib or not self.ib.isConnected():
            self._last_open_trades_fetch_failed = True
            self._last_open_trades_fetch_error = 'ib not connected'
            return []

        collected = []
        seen = set()
        source_errors = []

        def _append(items):
            for t in items or []:
                oid = self._safe_order_id(t)
                key = oid if oid else str(id(t))
                if key in seen:
                    continue
                seen.add(key)
                collected.append(t)

        try:
            _append(self.ib.openTrades())
        except Exception as e:
            source_errors.append(f"openTrades: {e}")
            self._runtime_log(f"[IBBroker] openTrades 拉取失败: {e}")

        can_refresh_all = hasattr(self.ib, 'reqAllOpenOrders')
        if can_refresh_all:
            # ib_insync 在异步 callback 中直接调用 reqAllOpenOrders 可能触发 loop 已运行错误。
            # 此时退化为使用本地可见缓存。
            if self._in_async_task():
                can_refresh_all = False
                cache_age = time.monotonic() - self._req_all_open_orders_last_ts
                if (
                    self._req_all_open_orders_cache_valid
                    and cache_age < self._req_all_open_orders_interval_s
                ):
                    _append(self._req_all_open_orders_cache)
                else:
                    source_errors.append('reqAllOpenOrders unavailable in async task without fresh cache')
        if can_refresh_all:
            now_ts = time.monotonic()
            should_refresh = force_refresh_all or (
                now_ts - self._req_all_open_orders_last_ts >= self._req_all_open_orders_interval_s
            )
            if should_refresh:
                try:
                    refreshed_all = list(self._bounded_sync_query('reqAllOpenOrders') or [])
                    self._req_all_open_orders_last_ts = now_ts
                    self._req_all_open_orders_cache = refreshed_all
                    self._req_all_open_orders_cache_valid = True
                    _append(refreshed_all)
                except Exception as e:
                    source_errors.append(f"reqAllOpenOrders: {e}")
                    self._runtime_log(f"[IBBroker] reqAllOpenOrders 拉取失败: {e}")
            else:
                _append(self._req_all_open_orders_cache)

        if include_trade_cache and hasattr(self.ib, 'trades'):
            try:
                _append(self.ib.trades())
            except Exception as e:
                source_errors.append(f"trades: {e}")
                self._runtime_log(f"[IBBroker] trades 缓存读取失败: {e}")

        self._last_open_trades_fetch_failed = bool(source_errors)
        self._last_open_trades_fetch_error = "; ".join(source_errors) if self._last_open_trades_fetch_failed else None

        try:
            return self._filter_execution_account_scoped_items(
                collected,
                lambda trade: self._extract_trade_account(trade),
                'open-order',
            )
        except Exception as e:
            self._last_open_trades_fetch_failed = True
            detail = str(e)
            prior = str(self._last_open_trades_fetch_error or '').strip()
            self._last_open_trades_fetch_error = f"{prior}; {detail}" if prior else detail
            return []

    def get_pending_orders(self) -> list:
        """盈透：获取在途订单（含跨 client 兜底视角）"""
        if not hasattr(self, 'ib') or not self.ib or not self.ib.isConnected():
            self._last_pending_orders_fetch_failed = True
            self._last_pending_orders_fetch_error = 'ib not connected'
            return []

        res = []
        try:
            open_trades = self._collect_open_trades(force_refresh_all=False, include_trade_cache=False)
            open_trades_fetch_failed = bool(getattr(self, '_last_open_trades_fetch_failed', False))
            for t in open_trades:
                order = getattr(t, 'order', None)
                status = getattr(t, 'orderStatus', None)
                contract = getattr(t, 'contract', None)
                if not order or not status:
                    raise RuntimeError("IB pending trade is missing order or orderStatus")

                raw_status = str(getattr(status, 'status', '') or '').strip()
                norm_status = raw_status.upper()

                # 优先按 IB 状态机判定：
                # - 终态直接排除，避免“已撤单但 remaining 未及时归零”导致误判在途。
                # - 未知状态不能静默排除，否则可能漏掉真实在途单并重复下单。
                # - 无状态才回退到 remaining>0 规则。
                if norm_status in self._TERMINAL_STATUSES:
                    continue
                if norm_status:
                    if norm_status not in self._PENDING_STATUSES:
                        raise RuntimeError(
                            f"IB pending trade has unknown non-terminal status: {raw_status!r}"
                        )

                # 在允许省略非终态 ``remaining=0`` 记录前先校验订单身份和方向；IB 可能发送滞后的完成回调。
                # 数量看似完成的坏记录仍必须安全失败关闭，不能静默把潜在在途单变成空快照。
                matched_data = self._find_data_for_contract(contract)
                contract_sec_type = str(getattr(contract, 'secType', '') or '').strip().upper()
                if (
                    matched_data is None
                    and contract_sec_type
                    and contract_sec_type not in {'STK', 'CASH', 'CRYPTO'}
                ):
                    raise RuntimeError(
                        f"IB pending trade cannot match managed data for unsupported "
                        f"contract type: id={self._safe_pending_id(t)!r}, "
                        f"secType={contract_sec_type!r}"
                    )
                symbol = (
                    str(getattr(matched_data, '_name', '') or '').strip()
                    if matched_data is not None
                    else str(
                        getattr(contract, 'symbol', '')
                        or getattr(contract, 'localSymbol', '')
                        or ''
                    ).strip()
                )
                oid = self._safe_pending_id(t)
                action = str(getattr(order, 'action', '') or '').strip().upper()
                if not oid:
                    raise RuntimeError("IB pending trade is missing orderId and permId")
                if not symbol:
                    raise RuntimeError(f"IB pending trade is missing symbol: id={oid!r}")
                if action not in {'BUY', 'SELL'}:
                    raise RuntimeError(
                        f"IB pending trade has unknown action: id={oid!r}, action={action!r}"
                    )

                raw_remaining = getattr(status, 'remaining', None)
                try:
                    remaining = Decimal(str(raw_remaining))
                except (InvalidOperation, TypeError, ValueError) as e:
                    raise RuntimeError("IB pending trade has invalid remaining quantity") from e
                if not remaining.is_finite() or remaining < 0:
                    raise RuntimeError(
                        f"IB pending trade has invalid remaining quantity: {raw_remaining!r}"
                    )
                if remaining == 0:
                    # IB 可能短暂发布滞后的非终态（例如 ``Submitted``），此时 ``remaining`` 已经为零。
                    # 若 filled 与 requested 数量证明已完成，可以从 pending 快照中省略。
                    # 缺少证据的坏记录必须失败关闭，不能把真实在途单误判为不存在。
                    try:
                        filled = Decimal(str(getattr(status, 'filled', None)))
                        requested = Decimal(str(getattr(order, 'totalQuantity', None)))
                    except (InvalidOperation, TypeError, ValueError):
                        filled = requested = Decimal('NaN')
                    if (
                        filled.is_finite()
                        and requested.is_finite()
                        and requested > 0
                        and filled >= requested
                    ):
                        continue
                    if (
                        filled.is_finite()
                        and requested.is_finite()
                        and requested > 0
                        and 0 <= filled < requested
                    ):
                        # PendingSubmit 可能在首次状态更新前报告 remaining=0；使用 requested-filled 作为 pending 数量。
                        # 保持安全失败语义，不把订单当作不存在。
                        remaining = requested - filled
                    else:
                        raise RuntimeError(
                            f"IB pending trade has non-positive remaining quantity: {raw_remaining!r}"
                        )

                pending_item = {
                    'id': oid,
                    'symbol': symbol,
                    'direction': action,
                    'size': quantity_number(remaining),
                }
                contract_currency = str(
                    getattr(contract, 'currency', '') or ''
                ).strip().upper()
                if contract_currency and contract_currency != 'USD':
                    pending_item['currency'] = contract_currency
                contract_multiplier = _extract_contract_multiplier(contract)
                if contract_multiplier != 1.0:
                    pending_item['contract_multiplier'] = contract_multiplier
                    if matched_data is not None:
                        data_name = str(
                            getattr(matched_data, '_name', '') or ''
                        ).strip().upper()
                        if data_name:
                            self._contract_multipliers[data_name] = contract_multiplier
                res.append(pending_item)
            if open_trades_fetch_failed:
                self._last_pending_orders_fetch_failed = True
                self._last_pending_orders_fetch_error = getattr(
                    self, '_last_open_trades_fetch_error', 'open trades fetch failed'
                )
            else:
                self._last_pending_orders_fetch_failed = False
                self._last_pending_orders_fetch_error = None
        except Exception as e:
            self._last_pending_orders_fetch_failed = True
            self._last_pending_orders_fetch_error = e
            self._runtime_log(f"[IBBroker] 获取在途订单失败: {e}")
            return []
        return res

    def cancel_pending_order(self, order_id: str) -> bool:
        """盈透：按委托ID取消在途单"""
        if not hasattr(self, 'ib') or not self.ib or not self.ib.isConnected():
            return False

        oid = str(order_id or '').strip()
        if not oid:
            return False

        try:
            open_trades = self._collect_open_trades(
                force_refresh_all=True,
                include_trade_cache=False,
            )
            if getattr(self, '_last_open_trades_fetch_failed', False):
                detail = getattr(self, '_last_open_trades_fetch_error', 'open-order snapshot unavailable')
                self._runtime_log(
                    f"[IBBroker] cancel_pending_order skipped ({oid}): untrusted snapshot ({detail})."
                )
                return False
            for t in open_trades:
                if not self._match_pending_id(t, oid):
                    continue
                remaining = float(getattr(getattr(t, 'orderStatus', None), 'remaining', 0) or 0)
                if remaining <= 0:
                    return False
                raw_status = str(getattr(getattr(t, 'orderStatus', None), 'status', '') or '').strip().upper()
                if raw_status in self._TERMINAL_STATUSES:
                    return False
                if raw_status == 'PENDINGCANCEL':
                    return False
                order = getattr(t, 'order', None)
                if not order:
                    return False
                order_id = self._safe_order_id(t)
                if not order_id:
                    perm_id = self._safe_perm_id(t)
                    rebound = self._try_bind_manual_order_and_resolve(perm_id)
                    if rebound is None:
                        cid = self._connected_client_id()
                        self._runtime_log(
                            f"[IBBroker] cancel_pending_order skipped ({oid}): "
                            f"unresolved api orderId (permId={perm_id}, clientId={cid})."
                        )
                        self._push_manual_bind_alarm_once(
                            oid, perm_id, cid, reason='unresolved api orderId'
                        )
                        return False
                    t = rebound
                    order = getattr(t, 'order', None)
                    if not order or not self._safe_order_id(t):
                        cid = self._connected_client_id()
                        self._runtime_log(
                            f"[IBBroker] cancel_pending_order skipped ({oid}): "
                            f"bind retry still has invalid orderId (clientId={cid})."
                        )
                        self._push_manual_bind_alarm_once(
                            oid, perm_id, cid, reason='bind retry still has invalid orderId'
                        )
                        return False
                self._call_ib_sync('cancelOrder', order)
                if self._confirm_cancel_effective(oid, max_checks=3, sleep_seconds=0.15):
                    return True

                cid = self._connected_client_id()
                perm_id = self._safe_perm_id(t)
                self._runtime_log(
                    f"[IBBroker] cancel_pending_order failed ({oid}): "
                    f"cancel not confirmed (permId={perm_id}, clientId={cid})."
                )
                self._push_manual_bind_alarm_once(
                    oid, perm_id, cid, reason='cancel not confirmed by IB'
                )
                return False
            return False
        except Exception as e:
            self._runtime_log(f"[IBBroker] cancel_pending_order failed ({oid}): {e}")
            return False

    @staticmethod
    def is_live_mode(context) -> bool:
        # IB adapter 只要被调用，基本都是为了实盘（paper 或 live）。
        # 回测建议使用 Backtrader 原生接口或 CSV。
        return True

    @staticmethod
    def extract_run_config(context) -> dict:
        return {}

    @staticmethod
    def parse_contract(symbol: str) -> Contract:
        """
        合约解析器
        支持格式:
        1. "QQQ.ISLAND" -> 美股指定主交易所 (PrimaryExchange)
        2. "SHSE.600000" -> A股 (保持兼容)
        3. "00700" -> 港股 (保持兼容)
        4. "AAPL" -> 默认 SMART/USD
        """
        spec = resolve_ib_contract_spec(symbol)

        if spec.get('kind') == 'unsupported':
            raise ValueError(
                f"Unsupported IB contract format: {symbol!r}; "
                "options/futures require an explicit adapter implementation."
            )

        if spec['kind'] == 'forex':
            return Forex(spec['pair'])

        if spec['kind'] == 'crypto':
            if Crypto is not None:
                return Crypto(spec['symbol'], spec['exchange'], spec['currency'])
            return Contract(
                symbol=spec['symbol'],
                secType='CRYPTO',
                exchange=spec['exchange'],
                currency=spec['currency'],
            )

        if spec['primary_exchange']:
            return Stock(
                spec['symbol'],
                spec['exchange'],
                spec['currency'],
                primaryExchange=spec['primary_exchange']
            )

        return Stock(spec['symbol'], spec['exchange'], spec['currency'])

    # 1. 查钱 (重构为通用方法，支持指定 Tag)
    def _fetch_smart_value(self, target_tags=None, source_data=None) -> float:
        """
        获取账户特定价值（如现金或净值），支持多币种自动加总并统一转换为 USD。
        修复了因单一币种（如USD）为负债时，忽略其他币种正资产的问题。
        """
        if not hasattr(self, 'ib') or not self.ib: return 0.0

        tags_priority = target_tags if target_tags else ['NetLiquidation', 'TotalCashValue', 'AvailableFunds']

        # 尝试获取账户数据源
        if source_data is None:
            source_data = self._load_account_snapshot()
        if not source_data:
            return 0.0

        for tag in tags_priority:
            base_value = None
            for v in source_data:
                if v.tag == tag and v.currency == 'BASE':
                    try:
                        candidate = float(v.value)
                        if math.isfinite(candidate):
                            base_value = candidate
                            break
                    except Exception:
                        continue

            # 提取该 tag 下所有的币种记录 (排除 BASE，由我们自己精准换算 USD)
            items = [v for v in source_data if v.tag == tag and v.currency and v.currency != 'BASE']
            if not items:
                if base_value is not None:
                    return base_value
                continue

            total_usd = 0.0
            found_valid = False
            missing_fx = False

            for item in items:
                try:
                    val = float(item.value)
                    if not math.isfinite(val):
                        continue
                    # 忽略为0的货币项 (除非是查净值)
                    if val == 0 and tag != 'NetLiquidation':
                        continue

                    exchange_rate = self._quote_currency_to_usd(item.currency)
                    if exchange_rate > 0:
                        total_usd += val * exchange_rate
                        found_valid = True
                    elif val != 0:
                        missing_fx = True
                        self._runtime_log(
                            f"[IB Warning] 无法获取 {item.currency} 汇率, 金额 {val} 未计入。"
                        )
                except Exception:
                    continue

            # 若多币种中存在无法换汇项，且券商提供 BASE 汇总，优先回退 BASE，避免低估可用资金。
            if missing_fx and base_value is not None:
                self._runtime_log(f"[IB Warning] {tag} 存在汇率缺口，回退使用 BASE 汇总口径。")
                return base_value

            # 只要在这个 tag 下成功计算了哪怕一个有效条目（即便加总是负数），都直接返回
            if found_valid:
                return total_usd

            if base_value is not None:
                return base_value

        return 0.0

    def _extract_rate_from_ticker(self, ticker):
        """辅助方法：从 ticker 中提取有效汇率，含 Close/Last 兜底"""
        rate = ticker.marketPrice()
        if not (rate and rate > 0 and rate == rate):
            if ticker.close and ticker.close > 0:
                return ticker.close
            elif ticker.last and ticker.last > 0:
                return ticker.last
            # 尝试 midPoint (Forex 有时用这个)
            elif ticker.bid and ticker.ask and ticker.bid > 0 and ticker.ask > 0:
                return (ticker.bid + ticker.ask) / 2
        return rate

    def _get_or_request_fx_ticker(self, pair_symbol: str, in_loop: bool = None):
        if in_loop is None:
            in_loop = self._in_async_task()
        ticker = self._fx_tickers.get(pair_symbol)
        if ticker:
            return ticker

        contract = Forex(pair_symbol)
        if not in_loop:
            self._bounded_sync_query('qualifyContracts', contract)
        ticker = self._call_ib_sync('reqMktData', contract, '', False, False)
        self._fx_tickers[pair_symbol] = ticker
        if not in_loop:
            start_wait = datetime.datetime.now()
            while (datetime.datetime.now() - start_wait).total_seconds() < 1.0:
                if self._sleep_ib(0.1) <= 0:
                    break
                if self._extract_rate_from_ticker(ticker) > 0:
                    break
        return ticker

    def _load_fx_rate(self, pair_symbol: str, in_loop: bool = None) -> float:
        if not hasattr(self, 'ib') or not self.ib:
            return 0.0
        if in_loop is None:
            in_loop = self._in_async_task()

        exchange_rate = 0.0
        try:
            ticker = self._get_or_request_fx_ticker(pair_symbol, in_loop=in_loop)
            exchange_rate = self._extract_rate_from_ticker(ticker)
        except Exception:
            exchange_rate = 0.0

        if not (exchange_rate > 0):
            if pair_symbol in self._last_valid_fx_rates:
                exchange_rate = self._last_valid_fx_rates[pair_symbol]
            elif not in_loop:
                now_utc = datetime.datetime.now(datetime.timezone.utc)
                retry_not_before = self._fx_rate_retry_not_before.get(pair_symbol)
                if not retry_not_before or now_utc >= retry_not_before:
                    try:
                        bars = self._bounded_sync_query(
                            'reqHistoricalData',
                            Forex(pair_symbol), endDateTime='', durationStr='2 D',
                            barSizeSetting='1 day', whatToShow='MIDPOINT', useRTH=False,
                            timeout=3.0
                        )
                        if bars:
                            exchange_rate = bars[-1].close
                            self._fx_rate_retry_not_before.pop(pair_symbol, None)
                        else:
                            self._fx_rate_retry_not_before[pair_symbol] = (
                                now_utc + datetime.timedelta(minutes=5)
                            )
                    except Exception:
                        self._fx_rate_retry_not_before[pair_symbol] = (
                            now_utc + datetime.timedelta(minutes=5)
                        )

        if exchange_rate > 0:
            self._last_valid_fx_rates[pair_symbol] = exchange_rate
            return float(exchange_rate)
        return 0.0

    def prewarm_additional_connections(self, now=None):
        warmed = []
        if self._load_fx_rate('USDHKD', in_loop=False) > 0:
            warmed.append('USDHKD')
        return warmed

    # 2. 查持仓
    def get_position(self, data):
        class Pos:
            def __init__(self):
                self.size = 0
                self.price = 0.0
                self.sellable = 0

        symbol = str(getattr(data, '_name', '')).strip()
        if not symbol:
            return Pos()

        if not self.ib:
            self._last_position_snapshot_fetch_failed = True
            self._last_position_snapshot_fetch_error = 'ib instance missing'
            raise RuntimeError("IB live position query failed: ib instance missing")

        try:
            if not self.ib.isConnected():
                raise RuntimeError("ib not connected")
            # positions() 只暴露 ib_insync wrapper 缓存；同步 SELL 结算循环中该缓存可能滞后于成交，因此对账前显式请求最新柜台快照。
            positions = list(self._bounded_sync_query('reqPositions') or [])
            self._last_position_snapshot_fetch_failed = False
            self._last_position_snapshot_fetch_error = None
        except Exception as e:
            self._last_position_snapshot_fetch_failed = True
            self._last_position_snapshot_fetch_error = e
            raise RuntimeError(f"IB live position query failed: {e}") from e

        # 遍历柜台刷新结果；兼容 QQQ.ISLAND / QQQ.SMART 与 QQQ 的双向匹配
        raw_positions = list(positions or [])
        if not self._configured_order_account():
            visible_accounts = {
                account
                for account in (
                    self._extract_account_from_obj(position)
                    for position in raw_positions
                )
                if account
            }
            if len(visible_accounts) > 1:
                error = (
                    "IB position snapshot contains multiple accounts but "
                    "IBKR_ORDER_ACCOUNT is not set: "
                    f"accounts={sorted(visible_accounts)}"
                )
                self._last_position_snapshot_fetch_failed = True
                self._last_position_snapshot_fetch_error = error
                raise RuntimeError(f"IB live position query failed: {error}")
        try:
            positions = self._filter_execution_account_scoped_items(
                raw_positions,
                lambda p: self._extract_account_from_obj(p),
                'position',
            )
        except Exception as e:
            self._last_position_snapshot_fetch_failed = True
            self._last_position_snapshot_fetch_error = e
            raise RuntimeError(f"IB live position query failed: {e}") from e

        expected_symbols = {symbol.upper(), symbol.split('.')[0].upper()}
        expected_sec_type = None
        expected_currency = ''
        expected_pair = ''
        target_contract = None
        try:
            parsed_spec = resolve_ib_contract_spec(symbol)
            if parsed_spec.get('kind') == 'unsupported':
                raise ValueError(parsed_spec.get('reason') or 'unsupported contract')
            target_contract = self.parse_contract(symbol)
            target_symbol = str(getattr(target_contract, 'symbol', '')).strip().upper()
            if target_symbol:
                expected_symbols.add(target_symbol)
                expected_symbols.add(target_symbol.split('.')[0])
            expected_sec_type = str(getattr(target_contract, 'secType', '')).strip().upper() or None
            expected_currency = str(
                getattr(target_contract, 'currency', '')
                or parsed_spec.get('currency', '')
            ).strip().upper()
            if parsed_spec.get('kind') == 'forex':
                expected_pair = str(parsed_spec.get('pair', '') or '').strip().upper()
            elif expected_sec_type == 'CRYPTO':
                expected_pair = f'{target_symbol}{expected_currency}'
            valid_sec_types = {'STK', 'CASH', 'CRYPTO', 'FUT', 'OPT', 'FOP', 'CFD', 'BOND', 'CMDTY', 'IND', 'WAR'}
            if expected_sec_type not in valid_sec_types:
                expected_sec_type = None
        except Exception as exc:
            self._last_position_snapshot_fetch_failed = True
            self._last_position_snapshot_fetch_error = exc
            raise RuntimeError(f"IB live position query failed: unsupported contract {symbol!r}: {exc}") from exc

        for p in positions:
            pos_contract = getattr(p, 'contract', None)
            if not pos_contract:
                continue

            pos_sec_type = str(getattr(pos_contract, 'secType', '')).strip().upper()
            if expected_sec_type and pos_sec_type and pos_sec_type != expected_sec_type:
                continue

            raw_symbol = str(getattr(pos_contract, 'symbol', '')).strip().upper()
            local_symbol = str(getattr(pos_contract, 'localSymbol', '')).strip().upper()
            pos_currency = str(getattr(pos_contract, 'currency', '') or '').strip().upper()
            if expected_currency and pos_currency and pos_currency != expected_currency:
                continue

            if expected_sec_type == 'CASH':
                compact_local = re.sub(r'[^A-Z0-9]', '', local_symbol)
                position_pair = f'{raw_symbol}{pos_currency}'
                if expected_pair and expected_pair not in {position_pair, compact_local}:
                    continue
            elif expected_sec_type == 'CRYPTO' and expected_pair:
                compact_local = re.sub(r'[^A-Z0-9]', '', local_symbol)
                position_pair = f'{raw_symbol}{pos_currency}'
                if expected_pair not in {position_pair, compact_local}:
                    continue

            position_symbols = set()
            for s in (raw_symbol, local_symbol):
                if s:
                    position_symbols.add(s)
                    position_symbols.add(s.split('.')[0])

            if position_symbols & expected_symbols:
                o = Pos()
                o.size = p.position
                o.price = p.avgCost
                o.sellable = positive_quantity(p.position)
                multiplier = _extract_contract_multiplier(pos_contract)
                if multiplier != 1.0:
                    self._contract_multipliers[symbol.upper()] = multiplier
                return o
        return Pos()

    # 3. 查价
    def get_current_price(self, data):
        """
        获取标的当前价格。
        增强版：支持休市期间使用 Close/Last 价格兜底，防止无法计算下单数量。
        """
        try:
            if not hasattr(self, 'ib') or not self.ib or not self.ib.isConnected():
                return 0.0

            symbol = data._name
            ticker = self._tickers.get(symbol)

            # 1. 如果缓存里没有 ticker（防御性逻辑，防止动态添加的标的没订阅）
            if not ticker:
                contract = self.parse_contract(symbol)
                self._bounded_sync_query('qualifyContracts', contract)
                # snapshot=False 建立流式订阅
                ticker = self._call_ib_sync('reqMktData', contract, '', False, False)
                self._tickers[symbol] = ticker

                import time
                start_time = time.time()
                while time.time() - start_time < 1.0:
                    if self._sleep_ib(0.01) <= 0:
                        break
                    candidate = self._extract_price_from_ticker(ticker)
                    if candidate > 0:
                        break

            # 2. 获取价格（优先 marketPrice）
            try:
                price = ticker.marketPrice()
            except Exception:
                price = 0.0

            # 如果 marketPrice 无效（NaN/0/-1），先尝试切换 delayed 行情并重取。
            if not (price and 0 < price == price):
                delayed_price = self._try_get_delayed_quote(symbol)
                ticker = self._tickers.get(symbol, ticker)
                if delayed_price > 0:
                    self._runtime_log(
                        f"[IB Warning] {symbol} realtime quote invalid. "
                        f"Using DELAYED price: {delayed_price}"
                    )
                    price = delayed_price

            # 如果仍无效，尝试使用 close 或 last；这常见于盘前盘后、休市或停牌。
            if not (price and 0 < price == price):
                close = getattr(ticker, 'close', 0.0) or 0.0
                last = getattr(ticker, 'last', 0.0) or 0.0
                if close and close > 0:
                    self._runtime_log(
                        f"[IB Debug] {symbol} marketPrice invalid ({price}). "
                        f"Using CLOSE price for execution: {close}"
                    )
                    price = close
                elif last and last > 0:
                    self._runtime_log(
                        f"[IB Debug] {symbol} marketPrice invalid. Using LAST price: {last}"
                    )
                    price = last
                else:
                    # 无实时价时，从非 CSV 数据源按优先级兜底获取。
                    fallback_price, tried_sources = self._fallback_price_from_sources(symbol)
                    if fallback_price > 0:
                        self._runtime_log(
                            f"[IB Warning] No valid price (Market/Close/Last) for {symbol}. "
                            f"Using provider price: {fallback_price}"
                        )
                        price = fallback_price
                    else:
                        # 不可用时继续持仓估值，避免整轮调仓被 0 价打断。
                        feed_price = self._price_from_rebased_bar(data)
                        if feed_price > 0:
                            self._runtime_log(
                                f"[IB Warning] No valid price (Market/Close/Last) for {symbol}. "
                                f"Using rebased bar close: {feed_price}"
                            )
                            price = feed_price
                        else:
                            self._alarm_no_price(symbol, tried_sources)
                            price = 0.0

            try:
                price = float(price)
            except (TypeError, ValueError, OverflowError):
                return 0.0
            return price if math.isfinite(price) and price > 0 else 0.0
        except Exception as e:
            self._runtime_log(f"[IB 警告] 获取 {getattr(data, '_name', 'UNKNOWN')} 当前价格失败：{e}")
            return 0.0

    def _resolve_runtime_config(self) -> dict:
        try:
            ctx = getattr(self, '_context', None)
            trader = getattr(ctx, 'strategy_instance', None)
            if trader and hasattr(trader, 'config'):
                return trader.config or {}
        except Exception:
            pass
        return {}

    @staticmethod
    def _price_from_rebased_bar(data) -> float:
        """读取当前 DataFeed 已 rebase 的最新收盘价，供无盘口时继续估值。"""
        close = getattr(data, 'close', None)
        if close is None:
            return 0.0
        try:
            raw = close[0]
        except (TypeError, IndexError, KeyError):
            raw = close
        try:
            price = float(raw)
        except (TypeError, ValueError, OverflowError):
            return 0.0
        return price if math.isfinite(price) and price > 0 else 0.0

    @staticmethod
    def _extract_last_price(df: pd.DataFrame) -> float:
        if df is None or df.empty:
            return 0.0
        for col in ('close', 'Close', 'adjClose', 'Adj Close', 'last', 'Last'):
            if col in df.columns:
                try:
                    val = df[col].iloc[-1]
                    if val and val == val and val > 0:
                        return float(val)
                except Exception:
                    continue
        return 0.0

    def _collect_price_providers(self, data_source: str = None):
        # 优先复用 LiveTrader 已拥有的 DataManager；重新创建 manager 会实例化另一个 IbkrDataProvider/IB client。
        # 尤其在 delayed price 预热期间，可能因相同 clientId 触发 IB error 326。
        strategy_instance = getattr(getattr(self, '_context', None), 'strategy_instance', None)
        runtime_manager = getattr(strategy_instance, '_data_manager', None)
        if runtime_manager is not None:
            self._price_data_manager = runtime_manager
        elif self._price_data_manager is None:
            self._price_data_manager = DataManager()

        # 直接构造的 broker 仍可能需要创建 manager；此时将其中的 IBKR provider 绑定到 adapter 的共享会话。
        # 避免 fallback 打开第二个 socket/clientId。
        shared_ib = getattr(self, 'ib', None)
        for provider in getattr(self._price_data_manager, 'providers', ()) or ():
            if provider.__class__.__name__ == 'IbkrDataProvider' and shared_ib is not None:
                provider.ib = shared_ib

        providers = list(self._price_data_manager.providers or [])
        allowed = None
        if data_source:
            # 与 DataManager 使用同一套平台别名规范化，避免 data_source=ib
            # 时遗漏实际名为 ibkr 的 Provider。
            raw_sources = str(data_source).strip().lower()
            allowed = {
                normalize_source_name(source)
                for source in re.split(r"[,\s]+", raw_sources)
                if source
            }

        selected = []
        for provider in providers:
            if isinstance(provider, CsvDataProvider):
                continue
            provider_name = provider.__class__.__name__.replace('DataProvider', '').lower()
            if allowed and provider_name not in allowed:
                continue
            selected.append((provider_name, provider))

        if not allowed:
            # 未指定 data_source 时，优先使用 IBKR 数据源
            selected.sort(key=lambda item: 0 if item[0] in {'ibkr', 'ib'} else 1)

        return selected

    def _build_price_window(self, now_ts: pd.Timestamp, timeframe: str, compression: int):
        if timeframe in {'Minutes', 'Seconds'}:
            if timeframe == 'Minutes':
                start_ts = now_ts - pd.Timedelta(minutes=max(1, int(compression or 1)) * 3)
            else:
                start_ts = now_ts - pd.Timedelta(seconds=max(1, int(compression or 1)) * 3)
            return (
                start_ts.strftime('%Y-%m-%d %H:%M:%S'),
                now_ts.strftime('%Y-%m-%d %H:%M:%S'),
            )
        start_ts = now_ts - pd.Timedelta(days=7)
        return (start_ts.strftime('%Y-%m-%d'), now_ts.strftime('%Y-%m-%d'))

    def _fallback_price_from_sources(self, symbol: str):
        cfg = self._resolve_runtime_config()
        timeframe = cfg.get('timeframe', 'Days')
        try:
            compression = int(cfg.get('compression', 1) or 1)
        except Exception:
            compression = 1
        data_source = cfg.get('data_source')

        now_ts = pd.Timestamp(
            getattr(self, '_datetime', None)
            or getattr(self._context, 'now', None)
            or datetime.datetime.now()
        )
        start_date, end_date = self._build_price_window(now_ts, timeframe, compression)

        providers = self._collect_price_providers(data_source=data_source)
        tried = []

        for provider_name, provider in providers:
            tried.append(provider_name)
            try:
                df = provider.get_data(
                    symbol,
                    start_date=start_date,
                    end_date=end_date,
                    timeframe=timeframe,
                    compression=compression,
                )
                price = self._extract_last_price(df)
                if price > 0:
                    return price, tried
            except Exception:
                continue

        return 0.0, tried

    def _alarm_no_price(self, symbol: str, tried_sources: list):
        now = (
            getattr(self, '_datetime', None)
            or getattr(self._context, 'now', None)
            or datetime.datetime.now()
        )
        try:
            now = pd.Timestamp(now)
        except Exception:
            now = pd.Timestamp(datetime.datetime.now())
        if pd.isna(now):
            now = pd.Timestamp(datetime.datetime.now())
        day_key = now.strftime('%Y-%m-%d')
        alarm_key = f"no_price:{symbol}:{day_key}"
        if self._live_alarm.seen(alarm_key):
            return

        tried_str = ",".join(tried_sources) if tried_sources else "N/A"
        msg = (
            f"[IBBroker] No valid price for {symbol}. "
            f"Tried providers: {tried_str}. Orders will be blocked."
        )
        self._runtime_log(f"[IB Warning] {msg}")
        try:
            AlarmManager().push_text(msg, level='ERROR')
        except Exception:
            pass

    @staticmethod
    def _augment_live_data_source(data_source: str) -> str:
        """规范化显式数据源，不向用户指定的链路追加 IBKR。

        ``--data_source`` 是策略行情的显式合同。用户指定 ``futu`` 时，
        实盘策略必须只使用 Futu；指定 ``theta+futu`` 时，必须保留该混合
        Provider。未指定数据源时，IBKR 仍由本适配器的默认价格路径负责。
        """
        source_names = DataManager._split_source_names(data_source)
        if not source_names:
            return data_source
        return ",".join(source_names)

    # 4. 发单
    def _submit_order(self, data, volume, side, price):
        if not self.ib: return None

        try:
            contract = self.parse_contract(data._name)
        except Exception as exc:
            self._last_order_target_skip_reason = 'unsupported_contract'
            self._runtime_log(
                f"[IB Warning] Unsupported contract {getattr(data, '_name', '')!r}; "
                f"order skipped: {exc}"
            )
            return None
        contract_multiplier = _extract_contract_multiplier(contract)
        if contract_multiplier != 1.0:
            self._contract_multipliers[
                str(getattr(data, '_name', '') or '').strip().upper()
            ] = contract_multiplier
        action = 'BUY' if side == 'BUY' else 'SELL'

        raw_volume = positive_quantity(volume)

        # 默认禁用 API 小数股卖单，避免在不支持分数股的 IB 账户触发 10243 拒单。
        # 如账户已确认支持，可显式在 config 中开启 IBKR_ALLOW_FRACTIONAL_SELL=True。
        allow_fractional_sell = bool(
            self._runtime_setting(
                'IBKR_ALLOW_FRACTIONAL_SELL',
                getattr(config, 'IBKR_ALLOW_FRACTIONAL_SELL', False),
            )
        )
        contract_type = str(getattr(contract, 'secType', '') or '').upper()
        should_use_fractional = (
            raw_volume > 0
            and not float(raw_volume).is_integer()
            and (
                contract_type == 'CRYPTO'
                or (side == 'SELL' and allow_fractional_sell)
            )
        )
        if should_use_fractional:
            volume_final = raw_volume
        else:
            volume_final = int(raw_volume)

        # 防止零股交易
        if volume_final <= 0:
            self._runtime_log(f"[IB Warning] Order size <= 0 (raw: {volume}), skipped.")
            return None

        configured_account = self._configured_order_account()
        known_accounts = None
        if configured_account:
            if not self._is_configured_order_account_valid(configured_account):
                return None
        else:
            known_accounts = self._collect_known_accounts()
            if known_accounts and all(self._is_aggregate_account_marker(a) for a in known_accounts):
                known_accounts = set()
            if len(known_accounts) > 1:
                self._warn_missing_order_account_for_schedule_scope(known_accounts)
                return None

        # IB 调仓统一使用市价单。price 只用于框架的数量/资金估算，
        # 不会作为限价字段发送给 IB，避免把普通调仓意外变成挂单。
        order = MarketOrder(action, volume_final)
        if contract_type == 'STK':
            # TWS order preset 可能把空 TIF 隐式改为 DAY 后拒绝 API 订单（IB error 10349）。
            # 在 adapter 边界显式设置普通交易时段 stock 策略。
            order.tif = 'DAY'
        if contract_type == 'CRYPTO':
            # PAXOS crypto order 即使传入小数币数量也要求 cashQty（IB error 10289）。
            # cash 数量订单不能同时携带非零 totalQuantity（IB error 10293）。
            # cashQty 必须按美分对齐（IB error 10317），并显式设置 IOC TIF，否则空默认值会触发 error 10052。
            order.tif = 'IOC'
            try:
                cash_quantity = round(float(raw_volume) * float(price), 2)
            except (TypeError, ValueError, OverflowError):
                cash_quantity = 0.0
            if not math.isfinite(cash_quantity) or cash_quantity <= 0:
                self._last_order_target_skip_reason = 'crypto_cash_quantity_below_minimum'
                self._runtime_log(
                    f"[IB Warning] {data._name} crypto cash quantity is below the "
                    "USD 0.01 minimum; order skipped."
                )
                return None
            order.cashQty = cash_quantity
            order.totalQuantity = 0
        if configured_account:
            # 透传 IB 订单 account 字段；留空时由 IB 默认使用主账户路由。
            order.account = configured_account

        try:
            trade = self._call_ib_sync('placeOrder', contract, order)
        except TimeoutError as exc:
            # 超时时委托可能已送达 IB；不能当作未提交而在本轮降级重试同一标的，
            # 只标记结果未知并返回 None，让其它标的继续执行，下一轮以券商在途单/持仓为准。
            self._last_order_target_skip_reason = 'submit_outcome_unknown'
            msg = (
                f"[IB Error] {side} {data._name} placeOrder timed out; the order may be live at IB. "
                f"Same-symbol retries are skipped this run and broker reality is reconciled next run: {exc}"
            )
            self._runtime_log(msg)
            AlarmManager().push_text(msg, level='ERROR')
            return None
        except Exception as exc:
            self._runtime_log(f"[IB Error] {side} {data._name} placeOrder failed: {exc}")
            return None
        proxy = IBOrderProxy(trade, data=data)
        if contract_type == 'CRYPTO':
            # wire order 有意将 totalQuantity 设为 0，但 base layer 仍需要 requested asset quantity。
            # 该数量用于本次调用的现金记账和拆单记录。
            proxy.submitted_size = raw_volume
        return proxy

    @staticmethod
    def _should_trigger_daily_schedule(now: datetime.datetime, target_h: int, target_m: int, target_s: int,
                                       last_schedule_run_date: str):
        """
        每日调度触发判定:
        - 仅在目标时间后的短容忍窗口内触发（不做补跑）
        - 同一自然日只允许运行一次
        """
        target_dt = now.replace(hour=target_h, minute=target_m, second=target_s, microsecond=0)
        delta = (now - target_dt).total_seconds()
        current_date_str = now.strftime('%Y-%m-%d')

        if last_schedule_run_date == current_date_str:
            return False, delta, current_date_str
        tolerance_window = 5.0
        if delta < 0 or delta > tolerance_window:
            return False, delta, current_date_str
        return True, delta, current_date_str

    # 5. 将券商的原始订单对象（raw_order）转换为框架标准的 BaseOrderProxy
    def convert_order_proxy(self, raw_trade_or_order) -> 'BaseOrderProxy':
        """
        注意：IB 的回调有时候传回 Trade 对象，有时候是 Order 对象，需要这里做判断处理
        """
        # 假设 raw_trade_or_order 是 ib_insync 的 Trade 对象
        # 如果 Engine 里的回调传的是 order，这里需要适配一下

        trade = raw_trade_or_order
        # 如果传入的只是 Order 对象（没有 Trade 包装），可能需要特殊处理或者在 IB 回调入口处统一封装

        contract = getattr(trade, 'contract', None)
        if contract is None and hasattr(trade, 'symbol'):
            contract = trade
        matched_data = self._find_data_for_contract(contract) if contract is not None else None

        return IBOrderProxy(trade, data=matched_data)

    # 5. IB 特有的启动协议
    @classmethod
    def launch(cls, conn_cfg: dict, strategy_path: str, params: dict, **kwargs):
        """
        IBKR 全天候启动入口
        """
        import config
        import time
        import asyncio
        import pytz
        _require_ib_sdk()
        _runtime_print = runtime_print

        host = conn_cfg.get('host', getattr(config, 'IBKR_HOST', '127.0.0.1'))
        try:
            port = int(conn_cfg.get('port', getattr(config, 'IBKR_PORT', 7497)))
        except (TypeError, ValueError, OverflowError):
            port = int(getattr(config, 'IBKR_PORT', 7497))
        try:
            client_id = int(
                conn_cfg.get('client_id', getattr(config, 'IBKR_CLIENT_ID', 0))
            )
        except (TypeError, ValueError, OverflowError):
            client_id = int(getattr(config, 'IBKR_CLIENT_ID', 0))
        order_account = str(
            conn_cfg.get(
                'order_account',
                conn_cfg.get('account', getattr(config, 'IBKR_ORDER_ACCOUNT', '')),
            )
            or ''
        ).strip()
        # Provider 的独立重连路径读取模块级 IBKR_* 默认值；启动环境生效后
        # 同步写回，避免共享会话断线重建时退回旧 Gateway 路由。
        config.IBKR_HOST = host
        config.IBKR_PORT = port
        config.IBKR_CLIENT_ID = client_id
        config.IBKR_ORDER_ACCOUNT = order_account

        # 默认为空，表示使用服务器本地时间
        timezone_str = conn_cfg.get('timezone')
        target_tz = pytz.timezone(timezone_str) if timezone_str else None

        # 1. 获取调度配置 (格式示例: "1d:14:50:00")
        schedule_rule = conn_cfg.get('schedule')
        if not schedule_rule:
            # 尝试从 kwargs 获取 (兼容命令行传参)
            schedule_rule = kwargs.get('schedule')

        symbols = kwargs.get('symbols', [])
        selection_name = kwargs.get('selection')
        risk_name = kwargs.get('risk')
        risk_params = kwargs.get('risk_params')

        _runtime_print(f">>> 🛡️ Launching IBKR Phoenix Mode (Host: {host}:{port}) <<<")
        runtime_marker = getattr(config, 'RUNTIME_MARKER', 'ib-live-2026-02-27-riskfix-v1')
        _runtime_print(f">>> 🧬 Runtime Marker: {runtime_marker}")
        if schedule_rule:
            tz_info = timezone_str if timezone_str else "Server Local Time"
            _runtime_print(f">>> ⏰ Schedule Active: {schedule_rule} (Zone: {tz_info})")
        else:
            _runtime_print(">>> ⚠️ No Schedule Found: Strategy will NOT run automatically. (Heartbeat Only)")

        parsed_schedule = None
        if schedule_rule:
            try:
                parsed_schedule = SchedulePlanner.parse_schedule_rule(schedule_rule)
                SchedulePlanner.assert_repeating_live_schedule(parsed_schedule, schedule_rule)
                if parsed_schedule is None:
                    _runtime_print(
                        f">>> ⚠️ Unsupported schedule format for IB adapter: {schedule_rule}. "
                        "Expected: Nd|Nw|Nm|Nh[:HH:MM[:SS]]"
                    )
            except ValueError as e:
                _runtime_print(f">>> ❌ Invalid schedule config: {schedule_rule}. Error: {e}")
                raise
        event_loop_poll_seconds = 1.0
        if parsed_schedule:
            event_loop_poll_seconds = min(
                1.0,
                max(0.05, float(parsed_schedule.get('interval_seconds') or 1.0) / 5.0),
            )

        try:
            prewarm_lead_seconds = SchedulePlanner.parse_schedule_prewarm_lead(
                getattr(config, 'LIVE_SCHEDULE_PREWARM_LEAD', 0)
            )
        except Exception as e:
            _runtime_print(f">>> ⚠️ Invalid LIVE_SCHEDULE_PREWARM_LEAD: {e}. Prewarm disabled.")
            prewarm_lead_seconds = 0.0
        if parsed_schedule and prewarm_lead_seconds > 0:
            interval_seconds = float(parsed_schedule.get('interval_seconds') or 0.0)
            if interval_seconds <= 0 or prewarm_lead_seconds >= interval_seconds:
                _runtime_print(
                    f">>> ⚠️ LIVE_SCHEDULE_PREWARM_LEAD={prewarm_lead_seconds:.0f}s is not smaller than "
                    f"schedule interval {interval_seconds:.0f}s. Prewarm disabled."
                )
                prewarm_lead_seconds = 0.0
        if parsed_schedule and prewarm_lead_seconds > 0:
            _runtime_print(f">>> 🔥 Prewarm enabled: trigger {prewarm_lead_seconds:.0f}s before schedule")
        # 1. 创建全局唯一的 IB 实例
        ib = IB()
        _disable_ib_account_summary_auto_resubscribe(ib)
        # ib_insync 会把同步 ``IB._run`` 调用绑定到 SDK 连接线程的 asyncio loop；调度 run 在独立 worker 中执行。
        # 显式发布 owner loop，以安全转发跨线程快照请求。
        try:
            ib_event_loop = asyncio.get_running_loop()
        except RuntimeError:
            policy_local = getattr(asyncio.get_event_loop_policy(), '_local', None)
            ib_event_loop = getattr(policy_local, '_loop', None)
            if ib_event_loop is None or ib_event_loop.is_closed():
                ib_event_loop = None
        if ib_event_loop is None:
            ib_event_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(ib_event_loop)
        ib_event_loop_thread_id = threading.get_ident()
        try:
            ib._quantada_event_loop = ib_event_loop
            ib._quantada_event_loop_thread_id = ib_event_loop_thread_id
        except Exception:
            pass

        # 2. 预初始化 Engine Context
        context_ib_event_loop = ib_event_loop
        context_ib_event_loop_thread_id = ib_event_loop_thread_id
        class Context:
            now = None
            ib_instance = ib
            ib_event_loop = context_ib_event_loop
            ib_event_loop_thread_id = context_ib_event_loop_thread_id
            strategy_instance = None

        ctx = Context()
        ctx.schedule_rule = schedule_rule
        init_now = datetime.datetime.now(target_tz) if target_tz else datetime.datetime.now()
        ctx.now = pd.Timestamp(init_now)

        if parsed_schedule:
            try:
                tz_info = timezone_str if timezone_str else "Server Local Time"
                SchedulePlanner.print_schedule_preview(
                    now=init_now,
                    parsed_schedule=parsed_schedule,
                    prewarm_lead_seconds=prewarm_lead_seconds,
                    tz_info=tz_info,
                    count=3,
                    prefix=">>>",
                )
            except Exception as e:
                _runtime_print(f">>> ⚠️ Failed to compute next schedule time: {e}")

        # 初始化 Engine (只做一次)
        from live_trader.engine import LiveTrader, on_order_status_callback
        engine_config = config.__dict__.copy()
        # 将连接环境的 IB 路由写入本轮配置快照，保证 Broker 后续对账与下单
        # 使用和启动连接相同的 Gateway、clientId 与目标账户。
        engine_config.update({
            'IBKR_HOST': host,
            'IBKR_PORT': port,
            'IBKR_CLIENT_ID': client_id,
            'IBKR_ORDER_ACCOUNT': order_account,
        })
        engine_config['strategy_name'] = strategy_path
        engine_config['params'] = params
        engine_config['platform'] = 'ib'
        engine_config['symbols'] = symbols
        engine_config['_suppress_start_alarm'] = is_live_worker_restart()
        if kwargs.get('timeframe') is not None:
            engine_config['timeframe'] = kwargs.get('timeframe')
        if kwargs.get('compression') is not None:
            engine_config['compression'] = kwargs.get('compression')
        if kwargs.get('execution_price') is not None:
            engine_config['execution_price'] = kwargs.get('execution_price')
        if kwargs.get('data_source'):
            raw_data_source = kwargs.get('data_source')
            data_source = cls._augment_live_data_source(raw_data_source)
            if data_source != raw_data_source:
                _runtime_print(
                    f"[IBBroker] Live data source normalized: "
                    f"{raw_data_source} -> {data_source}"
                )
            engine_config['data_source'] = data_source
        if selection_name:
            engine_config['selection_name'] = selection_name
        if risk_name:
            engine_config['risk'] = risk_name
        if risk_params is not None:
            engine_config['risk_params'] = risk_params

        trader = LiveTrader(engine_config)
        trader.init(ctx)
        ctx.strategy_instance = trader

        # 确定标的列表
        target_symbols = []
        if hasattr(trader.broker, 'datas'):
            target_symbols = [d._name for d in trader.broker.datas]
        else:
            target_symbols = symbols

        # 注册回调
        def on_trade_update(trade):
            # Broker state 必须立即观察终态更新；SELL 后现金传递由 OrderExecutor 统一有界处理。
            on_order_status_callback(ctx, trade)

        ib.orderStatusEvent += on_trade_update

        is_first_connect = True

        def _run_scheduled_slot(now_snapshot, slot_key):
            """在 IB 事件循环之外执行调仓，避免阻塞订单回调。"""
            _runtime_print(
                f">>> ⏰ Schedule Triggered: {schedule_rule or 'unknown'} "
                f"(slot={slot_key or 'unknown'}) <<<"
            )
            run_context = copy.copy(ctx)
            run_context.now = now_snapshot
            run_context.strategy_instance = trader
            run_context.use_schedule = True
            trader.run(run_context)
            next_run = SchedulePlanner.resolve_next_schedule_slot(
                now_snapshot + datetime.timedelta(seconds=1),
                parsed_schedule,
            ) if parsed_schedule else None
            next_run_text = (
                next_run.strftime('%Y-%m-%d %H:%M:%S')
                if next_run is not None else '无后续调度槽位'
            )
            _runtime_print(f">>> Run Finished. Next run: {next_run_text}")

        def _run_schedule_prewarm(now_snapshot, slot_key):
            """执行单个 IB schedule 槽位的数据预热。"""
            timeframe = trader.config.get('timeframe', 'Days')
            compression = trader.config.get('compression', 1)
            _runtime_print(
                f">>> 🔥 Prewarm Triggered: {schedule_rule or 'unknown'} "
                f"(slot={slot_key or 'unknown'}) <<<"
            )
            summary = trader.broker.run_schedule_prewarm(
                schedule_rule=schedule_rule,
                data_provider=trader.data_provider,
                symbols=target_symbols,
                timeframe=timeframe,
                compression=compression,
                now=now_snapshot,
            )
            _runtime_print(
                ">>> Prewarm Finished. "
                f"source={summary.get('source')}, "
                f"symbol={summary.get('symbol')}, "
                f"extras={summary.get('extras')}, "
                f"errors={summary.get('errors')}"
            )
            return summary

        def _on_schedule_error(error, slot_key):
            _runtime_print(
                f"[Schedule Error] 调度 slot {slot_key or '未知'} 执行失败: {error}"
            )
            try:
                AlarmManager().push_exception("IBBroker 调度运行", error)
            except Exception as alarm_error:
                _runtime_print(f"[IBBroker Warning] 调度运行告警发送失败: {alarm_error}")

        def _on_prewarm_error(error, slot_key):
            _runtime_print(
                f"[Prewarm Error] slot {slot_key or '未知'} 检查失败: {error}"
            )

        # 公共运行器集中负责 slot/prewarm 去重、重叠保护和失败后释放槽位；
        # IB 这里只提供事件循环之外的策略回调和券商专属告警。
        schedule_runner = LiveScheduleRunner(
            parsed_schedule=parsed_schedule,
            on_slot=_run_scheduled_slot,
            on_prewarm=_run_schedule_prewarm,
            on_slot_error=_on_schedule_error,
            on_prewarm_error=_on_prewarm_error,
            prewarm_lead_seconds=prewarm_lead_seconds,
            runtime_log=_runtime_print,
            force_once=bool(kwargs.get('force_schedule')),
        )

        # --- 3. 进入“不死鸟”主循环 ---
        while True:
            try:
                # --- A. 连接阶段 ---
                if not ib.isConnected():
                    invalidate_snapshot = getattr(
                        trader.broker, '_invalidate_reconnect_snapshot', None
                    )
                    if callable(invalidate_snapshot):
                        invalidate_snapshot()
                    _runtime_print(f"[System] Connecting to IB Gateway ({host}:{port}) with clientId={client_id}...")
                    try:
                        report_live_worker_state(
                            "ib_connecting",
                            unhealthy_after_seconds=_IB_SDK_HEALTH_DEADLINE_SECONDS,
                            detail="IB connect has not completed",
                            failure_kind=LiveWorkerFailureKind.CONNECTIVITY,
                        )
                        # 多账户 Gateway 会话必须在连接时传入配置账户，否则 ib_insync 可能只初始化默认/第一个账户订阅。
                        # 对不支持 ``account`` 关键字的旧 SDK 或测试桩保留 TypeError 回退。
                        try:
                            if order_account:
                                ib.connect(host, port, clientId=client_id, account=order_account)
                            else:
                                ib.connect(host, port, clientId=client_id)
                        except TypeError:
                            ib.connect(host, port, clientId=client_id)
                        report_live_worker_state(
                            "ib_running",
                            unhealthy_after_seconds=_IB_SDK_HEALTH_DEADLINE_SECONDS,
                            detail="IB connected; waiting for event-loop progress",
                            refresh_deadline=True,
                        )
                        _runtime_print("[System] ✅ Connected successfully.")
                        # 连接恢复后先复位行情模式标记，后续若实时不可用可再次自动降级 delayed。
                        try:
                            if hasattr(trader, 'broker') and trader.broker:
                                trader.broker._delayed_market_data_enabled = False
                        except Exception:
                            pass
                        try:
                            if client_id == 0 and hasattr(ib, 'reqAutoOpenOrders'):
                                ib.reqAutoOpenOrders(True)
                                if hasattr(ib, 'reqOpenOrders'):
                                    ib.reqOpenOrders()
                                _runtime_print("[System] 🔗 Manual order binding enabled (clientId=0).")
                            elif client_id != 0:
                                _runtime_print(
                                    "[System] ℹ️ clientId != 0: manual TWS orders may keep orderId=0 "
                                    "and cannot be canceled individually."
                                )
                        except Exception as bind_err:
                            _runtime_print(f"[System Warning] manual-order bind setup failed: {bind_err}")
                        # 不要让首次 schedule 将账户同步间隙当成真实零现金账户；下一轮 loop/run 会重试 broker 快照，不持久化交易意图。
                        try:
                            if (
                                hasattr(trader.broker, 'is_account_snapshot_trusted')
                                and not IBBrokerAdapter._in_async_task()
                            ):
                                previous_probe_state = getattr(
                                    trader.broker, '_ib_connection_probe', False
                                )
                                trader.broker._ib_connection_probe = True
                                try:
                                    trusted = trader.broker.is_account_snapshot_trusted()
                                finally:
                                    trader.broker._ib_connection_probe = previous_probe_state
                                if not trusted:
                                    detail = getattr(
                                        trader.broker,
                                        '_last_account_snapshot_fetch_error',
                                        'account snapshot unavailable',
                                    )
                                    _runtime_print(
                                        f"[System Warning] IB account snapshot unavailable after connect: {detail}"
                                    )
                        except Exception as account_probe_error:
                            _runtime_print(
                                f"[System Warning] IB account snapshot probe failed: {account_probe_error}"
                            )
                    except Exception as e:
                        # 🔴 关键修复：使用 repr(e) 捕获空字面量异常
                        err_msg = repr(e)
                        _runtime_print(f"[System] ⏳ Connection failed: {err_msg}")
                        AlarmManager().push_schedule_api_unavailable(
                            "IBBroker",
                            f"IB Gateway/TWS connect failed: {err_msg}",
                        )

                        # 幽灵占用与超时自愈逻辑
                        if "already in use" in err_msg or "326" in err_msg:
                            _runtime_print(f"[System] 🔄 发现幽灵占用，坚持使用 client_id={client_id} 每 5 秒尝试抢占 Session...")
                            time.sleep(5)
                            continue

                        # 其他真网络错误保持较长的冷却
                        _runtime_print("[System] ⏳ Retrying in 10s...")
                        time.sleep(10)
                        continue

                # --- B. 状态恢复 (Re-Subscribe) ---
                if is_first_connect or not ib.tickers():  # 如果没有 tickers 说明订阅丢了
                    _runtime_print(f"[System] 📡 (Re)Subscribing market data for {len(target_symbols)} symbols...")
                    active_tickers = {}
                    for sym in target_symbols:
                        try:
                            contract = cls.parse_contract(sym)
                            ib.qualifyContracts(contract)
                            # snapshot=False 建立流式订阅
                            ticker = ib.reqMktData(contract, '', False, False)
                            active_tickers[sym] = ticker
                        except Exception as e:
                            _runtime_print(f"[Warning] Failed to subscribe {sym}: {e}")

                    # 更新 Broker 的引用
                    trader.broker._tickers = active_tickers

                    if not is_first_connect:
                        _runtime_print("[System] 🔄 Re-connection logic triggered (Data Stream Restored).")

                is_first_connect = False

                # --- C. 运行阶段 (Event Loop) ---
                _runtime_print("[System] Entering Event Loop...")

                while ib.isConnected():
                    # 1. 驱动 IB 事件
                    # 如果断线，ib.sleep 会抛出 OSError 或 ConnectionResetError
                    report_live_worker_state(
                        "ib_running",
                        unhealthy_after_seconds=_IB_SDK_HEALTH_DEADLINE_SECONDS,
                        detail="IB event-loop progress deadline",
                        refresh_deadline=True,
                    )
                    ib.sleep(event_loop_poll_seconds)

                    # 基于时区的时间计算
                    if target_tz:
                        # 如果配置了时区，获取带时区的当前时间
                        now = datetime.datetime.now(target_tz)
                    else:
                        # 否则使用本地时间
                        now = datetime.datetime.now()

                    # 2. 执行策略
                    ctx.now = pd.Timestamp(now)

                    # 公共运行器负责 prewarm/slot 去重与单 worker 派发；
                    # 此处仍在 IB 所属事件循环中轮询，但完整策略运行不会阻塞该循环。
                    if parsed_schedule:
                        schedule_runner.poll_once(now)
                        # 让刚启动的工作线程先获得一次执行机会；不等待其完成，
                        # 保持 IB 事件循环可继续处理订单回调。
                        time.sleep(0.01)

                if not ib.isConnected():
                    _runtime_print("[System] IB connection ended. Re-entering recovery mode.")
                    is_first_connect = True

            # --- D. 异常处理 ---
            except (ConnectionRefusedError, ConnectionResetError, BrokenPipeError, TimeoutError, ConnectionError,
                    asyncio.TimeoutError) as e:
                # 捕获这些明确的网络层异常
                _runtime_print(f"[⚠️ Disconnect] Network Error: {e}")
                _runtime_print("[System] Entering Recovery Mode. Waiting for TWS/Gateway...")
                AlarmManager().push_schedule_api_unavailable(
                    "IBBroker",
                    f"IB Gateway/TWS network error: {e}",
                )

                try:
                    ib.disconnect()
                except Exception:
                    pass

                is_first_connect = True
                time.sleep(10)  # 稍微长一点的冷却
                continue

            except SystemExit as e:
                _runtime_print(
                    f"[Phoenix] IBKR SDK/event loop requested process exit ({e}). "
                    "Restarting session instead..."
                )
                try:
                    AlarmManager().push_exception(
                        "IBKR SDK SystemExit",
                        f"IBKR event loop raised SystemExit({e}). Restarting session.",
                    )
                except Exception:
                    pass
                try:
                    ib.disconnect()
                except Exception:
                    pass
                is_first_connect = True
                time.sleep(10)
                continue

            except Exception as e:
                # 捕获其他未知的崩溃 (如数据解析错误)
                _runtime_print(f"[CRITICAL] Unexpected crash in Main Loop: {e}")
                import traceback
                traceback.print_exc()

                # 防止死循环刷屏
                time.sleep(5)
                # 尝试重启
                try:
                    ib.disconnect()
                except Exception:
                    pass
                is_first_connect = True
                continue

            except KeyboardInterrupt:
                _runtime_print("[Stop] User interrupted. Exiting.")
                ib.disconnect()
                break

