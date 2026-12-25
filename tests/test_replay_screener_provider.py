"""ReplayScreener Provider 的契约测试：符号归一化、日线转换、受限响应与筛选参数。"""

import pandas as pd
import pytest

import data_providers.replay_screener_provider as rsp


class FakeResponse:
    def __init__(self, status_code, payload, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def _price_payload(rows):
    return {'ticker': 'AAPL', 'rows': rows}


def _row(date, close, adjusted=None, volume=1000.0):
    return {
        'ticker': 'AAPL',
        'trading_date': date,
        'open': close - 1,
        'high': close + 1,
        'low': close - 2,
        'close': close,
        'adjusted_close': close if adjusted is None else adjusted,
        'volume': volume,
        'source': 'nasdaq_api',
    }


def _provider(monkeypatch, key='test-key', url='https://screener.invalid'):
    monkeypatch.setattr(rsp.config, 'REPLAY_SCREENER_KEY', key)
    monkeypatch.setattr(rsp.config, 'REPLAY_SCREENER_URL', url)
    return rsp.ReplayScreenerDataProvider()


def test_provider_reads_config_at_construction_and_skips_without_key(monkeypatch, capsys):
    provider = _provider(monkeypatch, key='')
    assert provider.api_key == ''
    assert provider.get_data('AAPL') is None
    assert 'not configured' in capsys.readouterr().out

    provider = _provider(monkeypatch, key='k', url='https://example.invalid/')
    assert provider.api_key == 'k'
    assert provider.base_url == 'https://example.invalid'


def test_symbol_normalization_handles_futu_and_bare_forms():
    assert rsp.ReplayScreenerDataProvider.to_ticker('SPY.ARCA') == 'SPY'
    assert rsp.ReplayScreenerDataProvider.to_ticker('US.AAPL') == 'AAPL'
    assert rsp.ReplayScreenerDataProvider.to_ticker('AAPL') == 'AAPL'
    assert rsp.ReplayScreenerDataProvider.to_ticker('STK.NVDA.SMART') == 'NVDA'
    assert rsp.ReplayScreenerDataProvider.to_ticker('SHSE.510300') == ''
    assert rsp.ReplayScreenerDataProvider.to_ticker('') == ''


def test_get_data_converts_rows_to_standard_ohlcv(monkeypatch):
    provider = _provider(monkeypatch)
    captured = {}

    def fake_get(url, params=None, headers=None, timeout=None):
        captured['url'] = url
        captured['params'] = params
        captured['headers'] = headers
        return FakeResponse(200, _price_payload([
            _row('2024-06-03', 100.0, adjusted=50.0),
            _row('2024-06-04', 102.0, adjusted=51.0),
        ]), {'X-QSG-Data-Epoch': 'epoch-1'})

    monkeypatch.setattr(rsp.requests, 'get', fake_get)

    frame = provider.get_data('AAPL.SMART', start_date='20240101', end_date='20241231')

    assert captured['url'] == 'https://screener.invalid/api/prices/AAPL'
    assert captured['params'] == {'start': '2024-01-01', 'end': '2024-12-31'}
    assert captured['headers']['Authorization'] == 'Bearer test-key'
    assert list(frame.columns) == ['open', 'high', 'low', 'close', 'volume']
    assert isinstance(frame.index, pd.DatetimeIndex)
    assert frame.index.name == 'datetime'
    # 分红调整后 close 取 adjusted_close，OHLC 按同一比例缩放
    assert frame['close'].tolist() == [50.0, 51.0]
    assert frame['open'].tolist() == [49.5, 50.5]
    assert frame.attrs['data_epoch'] == 'epoch-1'
    assert frame.attrs['price_adjustment'] == 'dividend_adjusted'


def test_get_data_rejects_non_daily_timeframes(monkeypatch):
    provider = _provider(monkeypatch)
    monkeypatch.setattr(rsp.requests, 'get', lambda *a, **k: pytest.fail('should not call the API'))

    assert provider.get_data('AAPL', timeframe='Minutes') is None
    assert provider.get_data('AAPL', timeframe='Days', compression=5) is None


def test_get_data_returns_none_for_empty_rows(monkeypatch, capsys):
    provider = _provider(monkeypatch)
    monkeypatch.setattr(
        rsp.requests, 'get', lambda *a, **k: FakeResponse(200, _price_payload([]), {})
    )

    assert provider.get_data('AAPL') is None
    assert 'no price rows' in capsys.readouterr().out


def test_restricted_response_is_logged_not_disguised_as_empty(monkeypatch, capsys):
    provider = _provider(monkeypatch)
    calls = []

    def fake_get(*args, **kwargs):
        calls.append(1)
        return FakeResponse(402, {'detail': 'plan too low', 'code': 'upgrade_required', 'required_tier': 'pro'}, {})

    monkeypatch.setattr(rsp.requests, 'get', fake_get)

    assert provider.get_data('AAPL') is None
    out = capsys.readouterr().out
    assert 'upgrade_required' in out
    # 402 不可重试，只请求一次
    assert len(calls) == 1


def test_retryable_status_is_retried_then_succeeds(monkeypatch):
    provider = _provider(monkeypatch)
    monkeypatch.setattr(rsp.time, 'sleep', lambda _s: None)
    responses = [
        FakeResponse(503, {'detail': 'busy'}, {}),
        FakeResponse(200, _price_payload([_row('2024-06-03', 100.0)]), {}),
    ]
    monkeypatch.setattr(rsp.requests, 'get', lambda *a, **k: responses.pop(0))

    frame = provider.get_data('AAPL')

    assert frame is not None
    assert len(frame) == 1


def test_connection_error_returns_none_after_retries(monkeypatch, capsys):
    provider = _provider(monkeypatch)
    monkeypatch.setattr(rsp.time, 'sleep', lambda _s: None)
    calls = []

    def boom(*args, **kwargs):
        calls.append(1)
        raise rsp.requests.RequestException('boom')

    monkeypatch.setattr(rsp.requests, 'get', boom)

    assert provider.get_data('AAPL') is None
    assert len(calls) == rsp.REQUEST_ATTEMPTS
    assert 'RequestException' in capsys.readouterr().out


def test_screen_builds_query_and_returns_frame(monkeypatch):
    provider = _provider(monkeypatch)
    captured = {}

    def fake_get(url, params=None, headers=None, timeout=None):
        captured['url'] = url
        captured['params'] = params
        return FakeResponse(200, {
            'as_of': '2024-06-28',
            'total': 2,
            'results': [{'ticker': 'AAPL', 'market_cap': 3.1e12}, {'ticker': 'MSFT', 'market_cap': 3.0e12}],
        }, {'X-QSG-Data-Epoch': 'epoch-9'})

    monkeypatch.setattr(rsp.requests, 'get', fake_get)

    frame = provider.screen(
        filters='idx:sp500 ta_sma200:pa', as_of='2024-06-28',
        order_by='market_cap', descending=True, limit=2, columns=['ticker', 'market_cap'],
    )

    assert captured['url'] == 'https://screener.invalid/api/screen'
    assert captured['params'] == {
        'filters': 'idx:sp500 ta_sma200:pa',
        'as_of': '2024-06-28',
        'order_by': 'market_cap',
        'desc': 'true',
        'limit': 2,
        'columns': 'ticker,market_cap',
    }
    assert frame['ticker'].tolist() == ['AAPL', 'MSFT']
    assert frame.attrs['total'] == 2
    assert frame.attrs['data_epoch'] == 'epoch-9'


def test_screen_failure_returns_empty_frame(monkeypatch, capsys):
    provider = _provider(monkeypatch)
    monkeypatch.setattr(
        rsp.requests, 'get',
        lambda *a, **k: FakeResponse(429, {'detail': 'quota', 'code': 'quota_exceeded', 'limit': 50}, {}),
    )

    frame = provider.screen(filters='idx:sp500')

    assert frame.empty
    assert 'quota_exceeded' in capsys.readouterr().out


def test_screen_without_key_returns_empty_frame(monkeypatch):
    provider = _provider(monkeypatch, key='')
    assert provider.screen(filters='idx:sp500').empty
