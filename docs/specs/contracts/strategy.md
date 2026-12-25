# 策略契约

本文件覆盖 `strategies/base_strategy.py` 及当前策略层约定。

## 1. 基础契约
1. 策略必须继承 `BaseStrategy`
2. 参数通过类属性 `params = {...}` 暴露
3. 运行时通过 `self.p.xxx` 读取参数
4. 生命周期核心方法:
- `init()`
- `next()`

## 2. 无状态约束
1. 不在策略内部维护虚拟现金、虚拟仓位、跨 K 买入意图队列。
2. 不设计“本 bar 卖出、下个回调强制补买”的 replay 状态机。
3. 若本 bar 买不进，交给下一根 K 重新生成目标。

## 3. 交易池契约
1. `self.broker.datas` 是本策略加载的标的池，策略选股、排名和发单应优先遍历它。
2. `execute_rebalance()` 只会解析 `broker.datas` 中的目标；无法解析的标的池外标的会被跳过并记录 warning，不会对其发单。若目标与池内标的仅已知 IBKR venue 后缀不同（如 `AAPL.ARCA` 与 `AAPL.SMART`），则保留兼容映射，推送 WARNING 级 IM 后继续执行本轮计划。`HK.00700`、`SHSE.600519` 这类市场前缀代码必须精确匹配，不得把 `HK` / `SHSE` 当成共享别名。
3. 账户中未出现在 `broker.datas` 标的池的持仓默认不属于本策略管理范围，不参与资金盘点，也不会因轮动目标变化被清仓；无需在 `config.py` 增加忽略列表。

## 4. 指标缓存契约
1. 框架可在回测/优化器中复用纯只读指标序列，主要用于重复 trial 的计算加速。
2. 策略作者只需正常调用 `register_indicator()`；不得直接依赖底层缓存字典来保证策略正确性。
3. 只允许缓存由行情数据和参数决定的指标结果，例如 MA、ROC、趋势分、布尔信号序列。
4. 不允许缓存现金、持仓、订单、目标标的、拒单重试、跨 K 买入意图或任何 broker 现实状态。
5. 实盘不得依赖该缓存维持正确性；缺少缓存时策略行为必须保持一致。
6. 优化器指标缓存是有界缓存，允许按 LRU 淘汰旧序列；策略正确性不得依赖缓存命中。`register_indicator()` 的快速查询字典按序列内容指纹作键，命中后还要核对缓存中保留的序列内容，不得用可被 GC 复用的 `id()` 作为身份。`get_cached_indicator_series()` 键中的 `id(dataframe)` 只作分桶，缓存项附带源 DataFrame 弱引用，仅当弱引用仍指向当前对象时命中，且不强持有整表。
7. 缓存实现细节属于 `common/indicator_cache.py`；`BaseStrategy` 只保留 `register_indicator()`、`get_indicator()` 等稳定策略 API 入口。
8. 实盘引擎会原地替换 `data.p.dataname`。只在 `init()` 预计算的指标序列会在后续 live refresh 后过期；必须在 `next()` 按当前 DataFrame 重算，或按行情内容失效缓存。

## 5. 支持的交易范式
1. Arbitrary target / signal-driven:
- `self.broker.order_target_percent(data, target_pct)`
- `self.broker.order_target_value(data, target_value)`
2. Equal-weight rebalance:
- `self.execute_rebalance(target_symbols, top_k, rebalance_threshold)`
3. 目标仓位金额按 `price × contract_multiplier` 解释；普通股票乘数为 1，衍生品 adapter 可通过 `get_contract_multiplier(data)` 提供真实名义乘数。

## 6. 当前调仓语义
1. `execute_rebalance()` 当前是等权接口，不是权重字典接口。
2. `target_symbols` 传 `data` 对象列表，不传 symbol 字符串。
3. `top_k` 代表目标持仓槽位数。若解析后的目标多于 `top_k`，按传入顺序截断并告警，避免按 `capital/top_k` 给额外标的超配。
4. 需要不等权目标时，应改用 `order_target_percent/value`。
5. 回测 `order_target_percent/value` 把同一根 K 线内预计卖出回笼的现金按 `(1-滑点)(1-佣金)` 折算后再用于买单定量，买入侧另按 `(1+滑点)(1+佣金)` 预留成本；回笼现金若按毛额计入，满仓换仓的买单会被 Margin 拒绝并整体推迟一根 K 线，系统性低估高换手参数。

## 7. 调仓时点门控
1. `execute_rebalance()` 使用统一的调仓时点入口 `rebalance_when`。
2. 若未配置 `params['rebalance_when']`，则保持旧行为: 每个策略周期都可执行。
3. `rebalance_when` 支持两类值:
- 固定频率字符串: `bar` / `daily` / `weekly` / `monthly`
- 显式调仓字符串: `next` / `skip`
4. 当 `rebalance_when='next'` 时，表示“本次就是 next rebalance”，允许把闲置资金纳入正式补仓。
5. 当 `rebalance_when='skip'` 时，表示“本次只是普通运行”，不执行正式调仓。
6. 该门控必须保持无状态:
- 不记录“上次调仓日期”
- 不维护跨 K 调仓意图
- 仅基于当前 bar 与上一 bar 的日/周/月边界判断是否到达正式调仓时点
7. 该门控用于解耦“策略运行频率”和“正式调仓频率”。

## 8. 独立资金语义
1. 策略调仓使用真实持仓 + 在途订单做 bottom-up 盘点。
2. 若 broker 提供 `get_rebalance_cash()`，策略计划口径优先使用该值。
3. 若 broker 提供 `get_rebalance_position_value(data, signed_size, price, market_value)`，
   策略使用其结果参与资金盘点；该入口用于适配期权担保/保证金口径，BaseStrategy 不识别具体策略名称或券商规则。

## 9. 策略排名通知
1. 横截面排名/轮动策略需要推送分数排名时，使用 `self.publish_rankings(ranked_candidates, title="ranked_symbols", dt=current_dt)`。
2. `ranked_candidates` 推荐传 `[(data, score), ...]`，其中 `data` 是当前 broker 管理的数据对象。
3. 策略不得直接导入 `AlarmManager` 推送排名；通知分发通过 `common.runtime_notifications` 边界完成。
4. `PRINT_PLAN=True` 时，live 模式即时推送排名；backtest 模式只保留最后一条排名快照并在回测结束时统一推送，回测结束时还会附带执行命令、交易归因和最终绩效摘要。
5. `publish_rankings` 支持可选 `notes` 参数：字符串列表，按原样插入在时间行之后、排名行之前，用于推送市场状态说明（例如均线位置与距离）；需要极简分数行时可把候选分数传 `None`，只输出标的名称。

## 10. 期权标的池展开
1. 股票/ETF 仍使用静态 `--symbols` 或 selector 一次输出的代码列表。
2. 期权策略若要把标的池展开为滚动合约，应在策略类上声明 `option_universe`，例如 `option_universe = ("PUT",)` 或 `True`。
3. 未声明时，运行时不得自动把正股代码展开成期权链，避免股票策略误拉全链。
4. 展开过滤读取策略 `params` 的 `min_dte`/`max_dte`，以及 `min_delta`/`max_delta`/`protective_put_delta` 的并集；缺少 DTE 窗口时失败关闭。策略也可用 `option_universe` 字典声明固定的候选池覆盖边界，支持 `min_dte`/`max_dte`/`min_delta`/`max_delta`/`protective_put_delta`/`min_open_interest`；这适用于训练空间宽于基准参数的情况，实际每个 Trial 仍按策略参数过滤。
5. 回测/优化在取数前按 as_of 抽样历史链并求并集，必须使用 ThetaData 或 `theta+futu` 的历史链，禁止用 Futu 当前链回放。并集应按时间均匀封顶，不得只收下窗口开头的合约，否则 Optuna 训练集/测试集会没有可交易期权。展开和合约历史拉取应周期性打印进度（当前 as_of、成功数、空结果数、失败数、合约数、已用时间）。Theta 的 No data found 不逐条打印、不重试；超时与瞬时错误有界重试 5 次，失败 as_of 与漏拉合约在本轮扫完后补偿一轮。`CACHE_DATA=True` 时按 as_of 断点续拉；窗口平移在步长内复用断点时，只能使用不晚于目标 as_of 的最近历史快照，不能用未来链回答更早决策日；`--refresh` 忽略断点并全量重拉。实盘不写该断点。同一到期日未缓存合约足够多时，按 31 天 wildcard 拉取并立即按合约落盘；失败或请求数不划算则回退逐合约。中断后已落盘 CSV 不再重拉。option_universe 断点只读写解析后的同一个 DATA_PATH，不并入其它目录的同名断点。
   若策略声明 `option_universe_exclude_underlyings`，或声明 `option_universe_exclude_param` 指向一个参数（如反向 ETF Beta 对冲标的），这些正股保留在股票池但不展开期权链，避免对冲标的被轮动逻辑当成卖 Put/Call 的底层。
历史链候选若声明 `protective_put_delta`，每个 as_of 必须同时覆盖 Short Put 的中心 Delta 和保护腿 Delta；断点缓存身份必须包含 Delta 锚点，不能复用只围绕短腿中心生成的旧缓存。
6. 实盘每个 schedule slot 用当前链增补合约；账户已有持仓或在途的旧合约必须保留，即使它们还不在当前 datas。pending 快照不可信，或持仓查询异常时，不得把现有期权 feed 当作空仓丢弃。
7. 策略仍只交易 `self.broker.datas` 中的对象，并在 `next()` 按当前 DTE/Delta 再过滤；不要缓存 init 时的合约列表。已有持仓或在途期权即使当前 K 线被零填充、没有可交易报价，也必须占用底层名额；保护腿缺报价时不得把它当成已移除后单独买平空头。
8. 框架内置期权样例位于 `strategies/options/`，覆盖买开 Put/Call、现金担保短 Put、Covered Call 和原子 Put Credit Spread。运行使用全限定类名；各样例文件顶部有可复制的 `run.py` 命令。裸卖、Call 价差和未实现多腿组合必须失败关闭，不要在样例里顺序拆腿。
9. 可承受亏损不要只写在策略里。股票风控样例的价格百分比不能直接用于期权。账户级回撤拔网线仍可用；结构级亏损使用 `risk_controls.sample_option_loss_budget`。它按权利金、乘数和已定义最大亏损退出，`SELL` 会平掉多头或空头。

## 11. 期权当前行情读取
1. 期权策略按当前交易日筛选候选时，使用 `strategies.options.support.iter_option_rows()`：
```python
from strategies.options.support import iter_option_rows

for data, row, meta, quote in iter_option_rows(self.broker, current_dt, {"PUT"}):
    # meta/quote 只提供标准化行情；DTE、Delta、IVP、持仓和风控仍由策略决定。
    ...
```
2. `iter_option_rows()` 会在离线回测/优化中使用按交易日建立的有效报价索引，实盘自动回退为实时数据遍历；策略不应自行复制一套全量 `broker.datas` 扫描。
3. `meta` 包含标准期权类型、执行价、到期日、底层代码和合约代码；`quote` 包含 bid/ask/last、Delta、IVP、历史波动率、持仓量和价差。候选过滤仍属于策略语义，不由该入口替代。
4. 需要读取单个合约当前行时，使用 `common.data_view.visible_row(data, current_dt, require_current_quote=True, cache_owner=self.broker)`；持仓和保护腿优先使用 `iter_held_options()`、`held_protective_put()` 等专用视图。
5. 历史指标、估值带和底层趋势需要完整 DataFrame 时，继续读取 `data.p.dataname` 并使用向量化计算；不得把当前报价索引当作历史数据集。
6. 自定义期权 feed 至少应满足：代码可由 `parse_option_symbol()` 解析，或提供 `option_type/right/cp/put_call` 与 `strike/expiry` 等标准元数据列。否则候选索引会失败关闭，不能静默交易。
7. 按底层代码查找正股/ETF feed 使用 `underlying_feed(broker, key)`。同一 `broker.datas` 容器在身份、长度和首尾 feed 不变时复用索引，替换列表或追加 feed 后自动重建。策略不要在每个 bar 里对全部合约重复解析代码来判断谁是正股。

## 11.5 点时估值快照
1. 需要使用基本面 V/W 的策略优先通过 `common.options.valuation` 读取标准化估值锚；该模块只处理通用表格和纯计算，不绑定 App、券商或估值供应商。
2. CSV/Parquet 快照必需字段为 `ticker`、`asof`、`v`、`confidence`、`method`、`source_id`；`w` 可缺省，但只有调用方显式提供 `w_multiple` 时才能由 V 派生。`asof` 表示该估值快照首次可供策略使用的日期，不是财报所属期。
3. 点时查询仅接受 `asof < decision_date` 的最新记录；同一 ticker/asof 重复、V/W 非正、估值来源身份缺失或其它必需字段缺失时失败关闭。不得用同日更新或未来修订值回放历史。
4. `resolve_valuation_anchor()` 可读取行情 DataFrame 中的历史 V/W 列，也可读取 `data.p.dataname.attrs['valuation_snapshots']` 中按 ticker 提供的标准快照表。回退到滞后滚动中位数必须由策略显式启用，并把来源标成 `lagged_median_proxy`；该代理不等同于基本面估值。
5. 策略应在交易信号中保留实际使用的 `asof`、`method`、`confidence`、`source_id` 和来源类型，便于审计及对照不同估值模型。

## 12. 双向期权池与期权到期结算回测
1. 双向轮动声明 `option_universe = ("PUT", "CALL")`，参数使用 `put_min_delta/put_max_delta/call_min_delta/call_max_delta`。方向参数必须完整且符号合法；发现时两侧各保留中心 Delta 锚点，边界和锚点进入缓存身份。当前优化器仅按固定参数展开池，不能假定搜索自动加载固定边界以外的合约。
2. 策略声明 `option_settlement = "physical"` 才启用日线物理交割。未声明时，只要回测含期权 feed，Broker 默认在到期时按内在价值现金结算期权腿（不交割正股），使到期盈亏进入已平仓交易与期权尾部统计；纯股票回测不启用。实盘不执行历史交割/结算模拟。
3. 机械记账集中在 `backtest/option_settlement.py`，策略不保存现金、虚拟仓位或等待指派队列。
4. 仅支持完整 `Days`/compression=1；截止日线 `Day:HH:MM[:SS]` 不是正式收盘价，必须拒绝与物理交割组合。到期日正股收盘价决定价内价外。同一根 K 到期的全部腿先按净额校验担保（ITM Put Spread 的指派与保护腿行权相互抵消，不得逐腿误判担保不足），再统一记账：期权按内在价值平仓、正股按结算价净额交割，现金与按执行价交割一致，指派/行权盈亏归属期权交易（成交记录带 `settlement_event`），供期权尾部统计使用。缺到期日价格、标的或足额担保时明确失败，不用次日价格代替。
5. 交割通过引擎原生成交通知更新持仓、归因和净值，避免重复入账，回测结束日在到期日时也结算。默认现金结算复用同一路径与时点（`settle_expired_options`）：事件为 `ASSIGNED_CASH`/`EXERCISED_CASH`/`EXPIRED_OTM` 且带 `settlement="cash"`；结算价取到期日及之前最后一个有效正股收盘，与 `_quantada_mark` 估值同口径（该标记只供 Broker 估值：数据流 close 线读标记，因此回测 `order_target_percent/value` 在期权数据流当日没有可执行原始报价时必须拒单并给出 `invalid_price`，不得按沿用的旧标记价成交；显式 `submit_option_order` 仍以调用方传入的有效报价为准）；日线（含截止日线）在到期 K 结算，日内周期在到期日后首根 K 结算；不做现金或正股担保校验（现金结算不动正股，原有空头正股不阻断结算），缺标的 feed 或价格时跳过并保留标记估值，不中断回测。物理交割的正股担保只拒绝交割本身造成的新增空头：交割后股数低于 min(交割前股数, 0) 才失败。交割转移不加交易佣金/滑点；普通订单仍走原有成本路径。
6. 该模型不模拟提前指派、放弃行权、盘后价格、分红现金流、行权费用或拆股调整合约；不能当成完整美式期权结算模型。支持 `dividend_calendar` 的 Wheel 策略可用已公告分红在除息前最后一个正股交易日比较每股分红与 Call 时间价值，阻止新开或买平高指派风险短 Call；这只是风险缓解，不等于指派仿真或清算对账。
7. 轮动按券商股票/期权持仓重新判阶段，不能推断股票来源；所有在途与缺报价持仓占用底层名额，已有股票卖 Call 不占第二个名额。卖 Call 必须足额股票覆盖，退出不受开仓 Delta/IVP/OI 过滤。
8. 卖方候选开仓必须有未交叉的实际 Bid/Ask；多头买入可使用有效 Ask 单边盘口，但不能把 Last 填为 Ask。`quote_snapshot()` 保留 Last 作为成交参考，但不得填充缺失盘口。若 Provider 提供报价量且对应可执行一侧为零，该盘口不可执行。ThetaData 日线期权通过历史 Quote 接口取收盘前快照；缺 quote 时不应用 EOD OHLC 伪造 Bid/Ask。
9. 日线期权的 EOD OHLC 可能为零或无成交；策略通过 `submit_option_order(..., price=...)` 传入 `option_limit_price()` 从当前可执行 Bid/Ask 得到的报价，回测 Broker 按该报价同步撮合并另加配置滑点，不能用零 `close` 覆盖它。`SELL_TO_OPEN` 缺少正的显式执行报价时失败关闭；实盘仍由券商适配器按自身限价语义提交。
