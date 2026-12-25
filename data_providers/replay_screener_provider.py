"""ReplayScreener 数据 Provider。

ReplayScreener 提供 point-in-time 的美股筛选与日线历史：筛选接口必须显式传 as_of，
服务只使用该日期之前已公开的财报、指数成分与价格。Provider 只做两件事：

1. ``get_data``：把 ``/api/prices/{ticker}`` 的日线转换成框架标准 OHLCV；
2. ``screen``：把 ``/api/screen`` 的历史筛选结果转换成 DataFrame。

地址与凭据来自 ``REPLAY_SCREENER_URL`` / ``REPLAY_SCREENER_KEY``，未配置 Key 时安全跳过，
让责任链回退到下一个数据源。受限响应（402/429）只打印结构化错误，不伪装成空数据。
"""

from __future__ import annotations

import time

import pandas as pd
import requests

import config
from .base_provider import BaseDataProvider, REQUEST_ATTEMPTS


_CONNECT_TIMEOUT_SECONDS = 5.0
# 文档说明冷查询可能需要 20-40 秒，客户端读取超时必须留足余量。
_READ_TIMEOUT_SECONDS = 90.0
_RETRY_BACKOFF_SECONDS = 0.5
_DEFAULT_URL = 'https://staging.replayscreener.com'

# QuantAda/Futu 的美股代码前后缀；转换后只保留纯 ticker。
_US_PREFIXES = ('US.', 'NASDAQ.', 'NYSE.', 'AMEX.', 'ARCA.', 'IEX.', 'SMART.', 'ISLAND.', 'BATS.')
_US_SUFFIXES = ('.SMART', '.NASDAQ', '.NYSE', '.AMEX', '.ARCA', '.IEX', '.USD', '.ARCA')


class ReplayScreenerRequestError(RuntimeError):
    """不携带 API Key 的请求错误。"""

    def __init__(self, status_code, code='', message=''):
        self.status_code = status_code
        self.code = str(code or '')
        safe_message = str(message or '').replace('\n', ' ').strip()[:200]
        # 连接层失败没有状态码，不能打印成 "HTTP None"。
        if status_code is None:
            text = f'{self.code}: {safe_message}' if safe_message else self.code
        else:
            text = f'HTTP {status_code}'
            if self.code:
                text += f' {self.code}'
            if safe_message:
                text += f': {safe_message}'
        super().__init__(text.strip())


def _retryable_status(status_code):
    """只有超时、限流和 5xx 才重试；4xx 属于请求本身的问题，立即失败。"""
    return status_code is None or status_code in {408, 425, 429} or (
        isinstance(status_code, int) and status_code >= 500
    )


class ReplayScreenerDataProvider(BaseDataProvider):
    """从 ReplayScreener 读取美股日线与历史筛选结果。"""

    # 排在现有行情源之后：作为显式研究数据源或回退源，不抢默认数据链路。
    PRIORITY = 88

    def __init__(self, base_url: str = None, api_key: str = None):
        # 与 Tushare Provider 一致：在实例化时解析配置，避免 import 时冻结旧值。
        if base_url is None:
            base_url = getattr(config, 'REPLAY_SCREENER_URL', _DEFAULT_URL)
        if api_key is None:
            api_key = getattr(config, 'REPLAY_SCREENER_KEY', '')
        self.base_url = str(base_url or '').strip().rstrip('/') or _DEFAULT_URL
        self.api_key = str(api_key or '').strip()
        if not self.api_key:
            print('Warning: ReplayScreener API key is not configured. ReplayScreener provider will be skipped.')

    # -- 基础工具 ---------------------------------------------------------

    @staticmethod
    def to_ticker(symbol: str) -> str:
        """把 QuantAda/Futu 风格的美股代码转换成纯 ticker；非美股返回空串。"""
        value = str(symbol or '').strip().upper()
        if not value:
            return ''
        if value.startswith('STK.'):
            value = value[4:]
        for prefix in _US_PREFIXES:
            if value.startswith(prefix):
                value = value[len(prefix):]
                break
        for suffix in _US_SUFFIXES:
            if value.endswith(suffix) and len(value) > len(suffix):
                value = value[:-len(suffix)]
                break
        if '.' in value:
            # 剩余的市场前缀形式（例如 US.AAPL）只保留后段
            head, tail = value.split('.', 1)
            if head in {'US', 'NASDAQ', 'NYSE', 'AMEX', 'ARCA', 'IEX', 'SMART', 'ISLAND', 'BATS'}:
                value = tail
            else:
                return ''
        if not value or any(char.isspace() for char in value):
            return ''
        return value

    @staticmethod
    def _date_text(value):
        """兼容 YYYYMMDD 与标准日期字符串；非法值返回 None。"""
        if value is None or not str(value).strip():
            return ''
        try:
            stamp = pd.Timestamp(str(value))
        except (TypeError, ValueError, OverflowError):
            return None
        if pd.isna(stamp):
            return None
        return stamp.strftime('%Y-%m-%d')

    def _headers(self):
        return {'Authorization': f'Bearer {self.api_key}', 'Accept': 'application/json'}

    def _request(self, path: str, params: dict = None):
        """发起 GET 请求并返回解析后的 JSON；失败抛出带错误码的异常。"""
        url = f'{self.base_url}{path}'
        last_error = None
        for attempt in range(1, REQUEST_ATTEMPTS + 1):
            try:
                response = requests.get(
                    url,
                    params=params or {},
                    headers=self._headers(),
                    timeout=(_CONNECT_TIMEOUT_SECONDS, _READ_TIMEOUT_SECONDS),
                )
            except requests.RequestException as exc:
                last_error = ReplayScreenerRequestError(None, type(exc).__name__)
                if attempt >= REQUEST_ATTEMPTS:
                    raise last_error from None
                time.sleep(min(_RETRY_BACKOFF_SECONDS * attempt, 2.0))
                continue

            if response.status_code >= 400:
                code, message = '', ''
                try:
                    payload = response.json()
                except ValueError:
                    payload = None
                if isinstance(payload, dict):
                    code = payload.get('code') or payload.get('error') or ''
                    message = payload.get('detail') or payload.get('message') or ''
                last_error = ReplayScreenerRequestError(response.status_code, code, message)
                if not _retryable_status(response.status_code) or attempt >= REQUEST_ATTEMPTS:
                    raise last_error
                time.sleep(min(_RETRY_BACKOFF_SECONDS * attempt, 2.0))
                continue

            try:
                payload = response.json()
            except ValueError as exc:
                raise ReplayScreenerRequestError(
                    response.status_code, 'invalid_json', type(exc).__name__
                ) from None
            payload_headers = {
                'data_epoch': response.headers.get('X-QSG-Data-Epoch', ''),
                'result_sha256': response.headers.get('X-QSG-Result-SHA256', ''),
            }
            return payload, payload_headers
        raise last_error

    # -- 日线 -------------------------------------------------------------

    def get_data(self, symbol: str, start_date: str = None, end_date: str = None,
                 timeframe: str = 'Days', compression: int = 1) -> pd.DataFrame:
        """读取美股日线；只支持 Days/1，其余周期返回 None 让责任链回退。"""
        if not self.api_key:
            return None
        if str(timeframe or '').strip().lower() not in {'days', 'day', 'd'}:
            return None
        try:
            step = int(compression or 1)
        except (TypeError, ValueError, OverflowError):
            return None
        if step != 1:
            return None
        ticker = self.to_ticker(symbol)
        if not ticker:
            return None
        start = self._date_text(start_date)
        end = self._date_text(end_date)
        if start is None or end is None:
            return None
        if start and end and pd.Timestamp(end) < pd.Timestamp(start):
            return None

        params = {}
        if start:
            params['start'] = start
        if end:
            params['end'] = end
        try:
            payload, headers = self._request(f'/api/prices/{ticker}', params)
        except ReplayScreenerRequestError as exc:
            print(f'[ReplayScreener] {ticker} prices failed: {exc}')
            return None

        rows = payload.get('rows') if isinstance(payload, dict) else None
        if not rows:
            print(f'[ReplayScreener] {ticker} has no price rows in the requested window.')
            return None

        frame = pd.DataFrame(rows)
        if 'trading_date' not in frame.columns:
            print(f'[ReplayScreener] {ticker} price payload is missing trading_date.')
            return None
        frame.index = pd.to_datetime(frame.pop('trading_date'), errors='coerce')
        frame.index.name = 'datetime'
        frame.columns = [str(column).strip().lower() for column in frame.columns]
        required = ['open', 'high', 'low', 'close']
        if any(column not in frame.columns for column in required):
            print(f'[ReplayScreener] {ticker} price payload is missing OHLC columns.')
            return None
        for column in required + ['volume', 'adjusted_close']:
            if column in frame.columns:
                frame[column] = pd.to_numeric(frame[column], errors='coerce')
        if 'volume' not in frame.columns:
            frame['volume'] = float('nan')

        # 服务端的 close 已按最新公司行动做拆股调整；带分红的总回报口径用 adjusted_close。
        if 'adjusted_close' in frame.columns and frame['adjusted_close'].notna().any():
            ratio = frame['adjusted_close'] / frame['close'].replace(0, pd.NA)
            for column in ('open', 'high', 'low'):
                frame[column] = frame[column] * ratio
            frame['close'] = frame['adjusted_close']
        frame = frame.loc[:, ['open', 'high', 'low', 'close', 'volume']]
        frame = frame.loc[frame.index.notna()]
        frame = frame[~frame.index.duplicated(keep='last')].sort_index()
        frame = frame.dropna(subset=['close'])
        if frame.empty:
            return None
        frame.attrs['replay_screener_ticker'] = ticker
        frame.attrs['price_adjustment'] = 'dividend_adjusted'
        frame.attrs['data_epoch'] = headers.get('data_epoch', '')
        return frame

    # -- 历史筛选 ---------------------------------------------------------

    def screen(self, filters: str = '', as_of: str = None, universe: str = None,
               order_by: str = None, descending: bool = None, limit: int = None,
               offset: int = None, columns=None) -> pd.DataFrame:
        """按 as_of 做点对点筛选，返回结果表；失败返回空表而不是抛异常。

        ``filters`` 使用服务端的 Finviz 风格语法：``idx:sp500 geo:usa cap:largeover``。
        ``as_of`` 显式传入时，服务只使用该日期之前已公开的信息。
        """
        if not self.api_key:
            return pd.DataFrame()
        params = {}
        if filters:
            params['filters'] = filters
        if as_of:
            date_text = self._date_text(as_of)
            if not date_text:
                return pd.DataFrame()
            params['as_of'] = date_text
        if universe:
            params['universe'] = universe
        if order_by:
            params['order_by'] = order_by
        if descending is not None:
            params['desc'] = 'true' if descending else 'false'
        if limit is not None:
            params['limit'] = int(limit)
        if offset is not None:
            params['offset'] = int(offset)
        if columns:
            params['columns'] = ','.join(str(item) for item in columns)

        try:
            payload, headers = self._request('/api/screen', params)
        except ReplayScreenerRequestError as exc:
            print(f'[ReplayScreener] screen failed: {exc}')
            return pd.DataFrame()

        rows = payload.get('results') if isinstance(payload, dict) else None
        if not rows:
            return pd.DataFrame()
        frame = pd.DataFrame(rows)
        frame.attrs['as_of'] = payload.get('as_of')
        frame.attrs['total'] = payload.get('total')
        frame.attrs['data_epoch'] = headers.get('data_epoch', '')
        return frame
