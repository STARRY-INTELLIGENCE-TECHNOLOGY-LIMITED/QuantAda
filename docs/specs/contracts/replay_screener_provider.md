# ReplayScreener Provider 契约

`data_providers.replay_screener_provider.ReplayScreenerDataProvider` 是美股 point-in-time 日线与历史筛选的数据源。

## 数据能力

- 输入接受 `SPY.ARCA`、`US.AAPL`、`STK.NVDA.SMART` 与裸 ticker；统一转换为纯 `TICKER` 后请求。非美股代码（如 `SHSE.510300`）与非点分形式返回 `None`，让责任链回退。
- 只支持 `Days/1`。分钟、秒与大于 1 的压缩周期返回 `None`，不伪装成支持。
- `get_data` 结果只保留 `open/high/low/close/volume`，索引为无时区 `DatetimeIndex`，升序、去重、裁剪到请求窗口。
- `close` 使用服务端的 `adjusted_close`（含分红的总回报口径），`open/high/low` 按 `adjusted_close / close` 同比例缩放；`attrs['price_adjustment']` 标记为 `dividend_adjusted`。期权行权价口径请改用不调整的源。
- `screen(filters, as_of, universe, order_by, descending, limit, offset, columns)` 返回 `DataFrame`，`attrs` 带 `as_of`、`total` 与 `data_epoch`。筛选语法为服务端 Finviz 风格：`key:value`、`key:o10`（大于）、`key:u10`（小于）、`key:5-20`（区间），条件之间用空格分隔。
- `as_of` 必须显式传入才具备 point-in-time 语义；不传时服务端按最新数据返回，不能用于回测。

## 认证与网络

- 地址读取 `REPLAY_SCREENER_URL`，默认 `https://staging.replayscreener.com`；Key 读取 `REPLAY_SCREENER_KEY`，以 `Authorization: Bearer <key>` 发送。
- 未配置 Key 时 Provider 打印一次警告并安全跳过：`get_data` 返回 `None`，`screen` 返回空表，不阻塞其它 Provider 加载。
- 连接/读取超时分别为 5/90 秒。文档说明冷查询可能需要 20–40 秒，读取超时必须留足余量。
- 408/425/429 与 5xx 最多尝试 5 次；其余 4xx 立即失败。
- 受限响应（HTTP 402 `upgrade_required` / `history_limit` / `row_limit`，HTTP 429 `quota_exceeded`）只打印 `code` 与 `detail`，不伪装成空数据。
- 响应头 `X-QSG-Data-Epoch` 是数据指纹，只在数据新增或修订时变化；写入行情 `attrs['data_epoch']`，供回测日志记录以判断可复现性。
- 日志不得输出完整请求 URL 或 API Key。

## 配置

`configs/providers.py` 提供两个键：

```powershell
$env:REPLAY_SCREENER_URL = 'https://staging.replayscreener.com'
$env:REPLAY_SCREENER_KEY = '<从密钥管理器注入>'
```

也可通过 `run.py --config "{'REPLAY_SCREENER_URL': '...', 'REPLAY_SCREENER_KEY': '...'}"` 覆盖。

## 验证命令

```powershell
python run.py sample_macd_cross_strategy --symbols=US.AAPL --data_source=replayscreener --start_date=20240101 --end_date=20241231 --no_plot
```

## 选股器接入

Provider 自动注册为 `data_manager.provider_map['replayscreener']`，选股器可以直接调用：

```python
class MySelector(BaseSelector):
    def run_selection(self):
        provider = self.data_manager.provider_map.get('replayscreener')
        if provider is None:
            return []
        frame = provider.screen(filters='idx:sp500 ta_sma200:pa', as_of='2024-06-28', limit=500)
        return [f"{ticker}.SMART" for ticker in frame['ticker'].tolist()]
```

`screen` 失败返回空表而不是抛异常；选股器应把空结果当作"没有候选"，不要当作"全部候选"。
