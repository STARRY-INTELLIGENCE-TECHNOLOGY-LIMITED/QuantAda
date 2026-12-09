# 扩展契约

本文件覆盖 selector / risk / data provider / alarm / recorder 的当前扩展约定。

## 1. 选股器
1. 继承 `stock_selectors.base_selector.BaseSelector`
2. 核心方法: `run_selection()`
3. 返回值:
- `list[str]`
- 或以 symbol 为 index 的 `pandas.DataFrame`
4. 不在 selector 内部下单，不调用 broker 发单
5. 可使用 `self.data_manager.get_data(...)`
6. 实盘 `LiveTrader` 只在 init 与数据恢复时调用 `run_selection()`，结果是启动标的池，不是每根 K 重新选股。每日轮动应在策略 `next()` 中从 `self.broker.datas` 挑选子集。
7. `--selection` 支持使用 `+` 连接多个选股器（如 `selector_a+selector_b`）。运行时按书写顺序执行各选股器，将 list 或 DataFrame index 的结果合并为去重并集，并保留首次出现顺序；回测、训练和实盘使用同一语义。任一选股器失败或返回不支持的类型时，整次选股失败，不使用不完整结果。
8. 期权合约展开不是重新选股。selector 仍只输出标的/静态代码；声明了 `option_universe` 的策略由运行时在取数前展开历史链，实盘每个 slot 用当前链增补。`get_option_chain` 的历史回放必须带 `as_of`。滚动候选没有 K 线时丢弃该合约并继续；正股/指数或仍有持仓、在途的期权刷新失败仍跳过整轮。


## 2. 风控模块
1. 继承 `risk_controls.base_risk_control.BaseRiskControl`
2. 核心方法: `check(data) -> str`
3. 返回 `'SELL'` 表示把该 feed 的已确认仓位打回零。回测走 `close()`，实盘走 `order_target_percent(target=0)`：多头卖平，空头买平。其余返回视为不动作。
4. 风控锁禁止同一标的扩大敞口，包括股票加仓和期权 `BUY_TO_OPEN`/`SELL_TO_OPEN`。它不得拦住刚触发的空头买平或价差平仓。
5. 可选实现:
- `notify_order(order)`
- `notify_trade(trade)`
- 维护 `exit_triggered` 集合的风控，`BaseRiskControl.notify_order()` 默认在平仓方向订单被拒/撤时释放该标的，回测与实盘都会在后续 bar 重试退出；覆盖 `notify_order` 时应调用 `super()`。实盘引擎在退出单未提交、失败或已不在券商在途列表时也会释放该闩锁。
6. 当前引擎支持逗号分隔的多风控链式加载
7. `risk_params` 可为:
- 平铺 dict
- `{risk_name: {...}}` scoped dict
8. `sample_stop_loss_take_profit` 和 `sample_trend_protection` 按股票多头价格方向设计，不能当作期权亏损预算。期权价格下跌对空头是盈利。
   - `sample_trend_protection` 的 `method='trend_score'` 对最近 `period` 根收盘价取对数做线性回归，得分 = 年化收益(250 日) × R²，低于 `threshold` 返回 `SELL`。
9. `sample_max_drawdown_kill_switch` 看账户净值，股票和期权都能用。它回答账户还能亏多少，不识别期权结构。
10. 期权结构先定可承受亏损，再选结构。`sample_option_loss_budget` 把权利金差、数量和乘数折成现金亏损。`max_loss_pct` 只作用于已定义最大亏损：多头是已付权利金，等量纵向价差是宽度减净权利金，短 Put 是执行价减权利金。裸短 Call 没有定义上限，必须另给 `max_loss_cash`。备兑短 Call 不按期权单腿止损。成本、报价或乘数不足时不触发。

## 3. 数据源
1. 继承 `data_providers.base_provider.BaseDataProvider`
2. 核心方法: `get_data(symbol, start_date, end_date, timeframe, compression)`
3. 必须提供 `PRIORITY`
4. 返回 DataFrame 要求:
- 包含 `open/high/low/close/volume`
- 时间索引为 `DatetimeIndex`
- 升序、去重；日线 `Days/1` 按交易日归一化为每个交易日一根 K 线
- 回测/优化保留历史交易日的完整日线，并在窗口末日保留最新可见行；实盘保留同日最新可验证快照。相同交易日只保留一行，不同标的的日线时间键必须对齐
- 失败时返回 `None`
5. DataManager 支持单个或多个 `data_source` 名称，多个 provider 可按逗号或空格分隔
6. 日内 provider 必须同时按能力支持 `timeframe='Minutes'|'Seconds'` 与 `compression`；日期参数在日内模式应保留到秒，增量窗口不得擅自扩成整年高频明细。日内 K 线索引统一为 K 线结束时刻（GM `eob`、Futu 原生；IBKR 返回开始时刻，由 Provider 加上一个周期改为结束时刻）；日内请求的纯日期结束边界表示该日整天。只支持部分周期的 Provider 遇到不支持的 `timeframe/compression` 必须返回 `None` 让责任链回退，不得用日线冒充分钟/周线等周期：Tushare、SXSC Tushare、Tiingo 只支持 `Days/1`，AkShare 只支持原生日/周/月（`compression=1`）与指定分钟周期，ETF 路径只支持日线。
6a. `timeframe='Day:HH:MM[:SS]'`（大小写与 `Days:` 别名均可）表示将分钟 K 线按交易日聚合到该时刻，包含 cutoff K 线；默认 `Days` 仍请求完整日线。DataManager 负责把请求转换为 `Minutes/1`，cutoff 为整 5 分钟时可使用原生 `Minutes/5`、按本地交易日计算 OHLCV 并缓存独立的 cutoff 文件，Provider 不得把 cutoff 之后的 K 线带入结果。没有可见分钟 K 的交易日不补造空 K 线；返回行情起止偏差超过 3 个自然日时必须拒绝，避免把一周缺口当成完整历史。截止日线缓存必须覆盖请求起点和终点，不能用较晚开始的缓存冒充完整窗口。
6b. AkShare 分钟行情必须使用 `stock_zh_a_hist_min_em`/`fund_etf_hist_min_em`，接口返回窗口不足时不得静默当作完整历史；`Day:14:45:00` 可用 5 分钟原生 K 聚合。
7. SDK/网络调用必须使用有限超时；秒级请求的单次超时应明显短于数据周期。瞬时失败默认总尝试 5 次，作为模块常量而非配置项。24x7 数据源不得强制应用常规交易时段过滤。
8. `CACHE_DATA=True` 时，DataManager 对单一显式在线 `data_source`（含回测/优化的 `hybrid`/`theta+futu`）优先读取 `DATA_PATH/market_cache/` 下覆盖完整请求窗口的本地 CSV；包含 `sec`、`earnings`、`rates` 或 `occ` 辅助源的组合自动使用 `DATA_PATH/sources/<展开后的来源组合>/market_cache/` 子目录，用户只配置一个 DATA_PATH 根目录；未选择估值/基本面源时读取旧缓存后剥离对应残留列；运行配置缺少或留空 `DATA_PATH` 时默认使用 `.data`，数据根目录或其子目录不存在时自动创建。期权合约按到期日裁剪该窗口，不要求 CSV 覆盖到期后的空白区间；请求起点早于实际上市日时，只要缓存覆盖请求结束日即视为完整，不要求覆盖到期日前 364 天。缓存缺口或 `refresh=True` 时才访问在线 Provider，并按价格口径写回。缓存行带 `_price_basis` 列，值为 Provider 名加可声明的复权口径（如 `gm:1`、`gm:0`、`hybrid:NONE`、`ibkr`；GM 取 `GM_PRICE_ADJUSTMENT`，组合源取 `UNDERLYING_PRICE_ADJUSTMENT`）；完整缓存只有口径与本次单一行情源一致时才命中，其它来源或其它复权口径的缓存不得复用。缺少该列的旧缓存视为口径未知，必然重取并被整份替换（升级后首次运行会重拉已有缓存）。写回时仅当旧缓存口径相同、与本次数据有重叠、且重叠行（不含旧缓存最后一行，避免盘中快照误判）收盘价一致时才合并；口径不同、两段不相交或前复权基准已变化时用本次数据整份替换，不拼接不同复权基准，也不留下无法被首尾检查识别的中间缺口。`data_source=csv` 读取时剥离 `_price_basis` 列，仅在 `attrs['price_basis']` 保留口径。LiveTrader 已标记 live mode 时必须跳过该完整缓存并重新读取在线事实。多 Provider 链保持原有顺序，默认未指定数据源的责任链不自动改用 CSV。批量取数时 DataManager 不逐标的打印命中/写入/过滤日志，进度由调用方 `[Auto-Fetch]` 输出。回测入口 `run.py` 保持短进度行，只附加 ETA，不在入口累计来源。优化器取数进度行在标的后标明本次是 cache、fetch、fetch-incomplete 或 skip，并带累计 cache/fetch/incomplete/skip 和 ETA，序号上升不代表全量重拉。ETA 与训练共用剩余时间格式化，按最近约 10 分钟完成速度估计，短时缓存或慢请求不把剩余时间打跳；窗口不足时退回已有样本；样本不足 1 秒显示 ETA unavailable，完成时显示 finishing，并行未凑满一轮 worker 时显示 warming up。带 `_theta_enrichment_incomplete` 的缓存，或带 Theta 期权签名（`contract_multiplier` 与 `iv_percentile`）但缺少 `open_interest` 且没有 `_theta_enrichment_checked` 的缓存，不得视为完整。期权历史在同一到期日未缓存合约多于按月切分的请求数时，才用 strike='*' 批量拉取 EOD、Greeks 和持仓量，并按官方 EOD 建议切成 31 天；仍只保持 1 个 Theta session 在途请求，不超过 VALUE 账户 2 个账号级并发。超时、空结果或请求过少都回退逐合约。每个成功合约立即写入对应来源子目录的 `market_cache` CSV，中断后续拉只补未落盘合约。未强指定时，相对或默认 `DATA_PATH` 固定解析到 `run.py` 同级目录，不随工作目录改变，也不再混读上一级或其他已存在副本。绝对路径才是强指定，只使用该目录。创建数据根、`market_cache`、日志目录和自定义 `DATA_PATH` 时尽量把目录设为 `0o777`，新写入文件设为 `0o666`，以便其他用户读写；权限调用失败时忽略。不同 DTE/Delta 过滤不会复用旧断点，但同一目录内重叠 OCC CSV 仍可复用。
9. Futu Provider 直接读取 `configs/futu.py` 的 `FUTU_HOST`、`FUTU_PORT` 和可选 `FUTU_RSA_KEY_PATH` 连接 OpenD；这些同名公开键由 `config.py` 导入，因此可使用标准 `--config` 覆盖。RSA 路径为空时关闭协议加密。股票、ETF 和普通期权历史统一通过官方 `request_history_kline` 标准化，使用 `max_count` 与 `page_req_key` 分页；普通期权不得回退 `request_history_event_contract_kline`，后者仅适用于预测/事件合约。期权历史只允许 Days、1/5/15/60 Minutes 原生周期。实盘当前时刻的期权快照行可补充同一快照确认的盘口、Greeks、到期日、执行价和乘数；缺失字段仍不得伪造 IVP 或其他风险事实。期权链使用显式的 `get_option_chain` 查询；期权乘数由行情元数据提供给交易 adapter，元数据不可用时不得自行猜测乘数。行情与交易的代码归一化统一使用 `live_trader.adapters.futu_symbols`，不得在两个模块重复维护映射。需要统一模型时使用 `get_option_chain_normalized()`，字段固定为 `timestamp`、`underlying`、`spot`、`option_symbol`、`option_type`、`strike`、`expiry`、`bid`、`ask`、`last`、`volume`、`open_interest`、`iv`、`delta`、`gamma`、`theta`、`vega`、`rho`、`contract_multiplier`、`currency`；重复、过期、缺少关键字段或乘数的链必须失败关闭。
10. Provider-specific SDK 缺失时必须允许其他 Provider 继续加载，并给出解除 `requirements.txt` 对应注释、重新执行 `python -m pip install -r requirements.txt` 的明确指引。
   CBOE 日频指数 Provider 按固定白名单解析 `US.<CODE>`（也兼容裸代码与 `CODE.US`），代码、文件、字段类型和使用边界见 `docs/specs/contracts/cboe_provider.md`。它不能替代期权链或实时盘口；需要股票走 Futu、期权走 Theta 时应使用 `theta+futu,cboe`，其中 CBOE 负责补充 VIX 等指数。
11. ThetaData Provider 使用可选 `thetadata` SDK，令牌优先从环境变量 `THETADATA_API_KEY` 读取，其次读取 `configs/providers.py` 经 `config.py` 平铺的 `THETADATA_TOKEN`，也可由构造函数运行时注入；占位值会安全跳过。ThetaData SDK 当前不返回合约乘数，Provider 只对未调整的标准美股期权使用显式 `standard_market_assumption` 标记的 100 倍乘数；调整后合约不得静默按该值估值。股票与单一期权分别调用历史 EOD/分钟 OHLC 接口；单一合约历史的“今天”按 America/New_York 日历裁剪，未来日期只返回已存在历史并在 attrs 标记。历史展开把窗口右端钳到美东日历前一天，周末仍跳过；显式 as_of=当日失败关闭，不得把昨日链标成当日，不得回退当前快照。标准订阅不提供专业 Greeks 时，期权链可回退一阶 Greeks 与 OHLC/OI 快照，并在 attrs 标记不完整字段；当前快照不得冒充历史链；`as_of` 必须请求当日 `option_history_greeks_eod`/`option_history_eod`，缺少源 timestamp 时必须失败关闭。自动发现历史链按 `min_dte`/`max_dte` 过滤到期日，优先周五到期日，并限制 ATM 附近 `strike_range`，避免把全部行权价和日频到期日打满超时；支持 `expiration='*'` 时，已完成交易日的历史链应优先一次批量拉取并在本地按到期日筛选，只有批量接口失败才回退逐到期日请求；未完成当日不得使用 wildcard。客户端初始化与超时/瞬时错误均有界重试，总尝试次数为 5；若上一构造线程仍未结束，不得并发创建第二个 session。历史 as_of 与合约拉取必须串行复用同一个 session，禁止并发请求和多进程/多客户端重新认证。超时后继续等待原请求，不得另开请求，也不得因超时关闭或重认证 session；下一个请求必须等这条调用结束后再开始。`UNAUTHENTICATED/Invalid session ID` 只在该调用已经返回且没有其它请求在途时关闭自建客户端再继续重试。返回的瞬时错误仍串行重试直到用尽 5 次。每次继续重试都打印 `[ThetaData] <method> retry <n>/5 after <reason>`，最终失败只打印一条。多年单合约 EOD 失败时按块重试；首轮结束后最多再补偿 5 轮并打印 `compensation retry`。其它请求仍在途时，补偿只追加一轮，其余窗口标记不完整并留给本轮末尾或下次执行，避免无法重认证时空转。历史链 No data found 不逐条刷屏且不重试；失败 as_of 扫完后补偿一轮。OptionUniverse 进度行汇总 empty 与 fail。Provider 若覆盖 `close()`，优化器在历史数据阶段结束及报告补拉完成后释放该连接；无连接 Provider 继承基类空实现，批次释放仅调用实际覆盖的 `close()`。
   历史日线期权报价由 `ThetaDataProvider.get_option_history_quote()` 使用 `option_history_quote` 的 1 分钟接口采集美东 15:59--16:00 窄窗口，并按交易日保留最后一笔 Bid/Ask、报价量和源时间戳。相同到期日批量报价按最多 31 天分块，逐合约回退也只请求该窗口。超时/瞬时错误会留下 quote-incomplete 标记；确认空报价或无权限则写 quote-checked 标记，但候选策略仍因缺少可执行双边盘口失败关闭。实盘跳过历史报价请求，使用实时 Provider 的当前快照。
12. 期权/期货等衍生品回测必须在 DataFrame 的 `option_contract_multiplier`、`option_contract_size`、`contract_multiplier` 或 `contract_size` 列，或 `DataFrame.attrs` 中提供正的现金名义乘数；Backtester 会将目标数量、资金、持仓估值和比例手续费统一按该乘数处理，期权专属字段优先于通用默认字段。 窗口外的空期权 feed 必须跳过；窗口内短命合约要对齐正股交易日时钟，不能让最早到期日结束整个回测。对齐后的报价列在缺 K 与到期后仍补 0，供策略识别当日无报价；Broker 估值读取 `_quantada_mark` 列：存续期内成交价优先、否则有效买卖中价、再沿用上一有效价，到期后按到期日正股收盘的内在价值，避免无成交日净值跳变和未交割空头按 0 元记满权利金。未声明物理交割时，Broker 在到期按同一内在价值现金平仓（见 strategy.md §12），标记只在缺标的价格无法结算时继续承担估值。
13. 期权生命周期、保证金与 Greeks 工具必须保持纯计算和确定性：支持 OTM 到期归零、ITM Put 指派、ITM Call 行权、现金/实物结算及最小换月；默认现金担保 Put、Covered Call 之外的裸卖和含未定义空头风险的多腿组合失败关闭。显式 Portfolio Margin 模型可对短 Put 使用有限压力参数，但不得把未知风险字段补成安全值；纯多头多腿可用于静态损益/权利金风险分析。Greeks 缺失 IV 时才可回退 HV，非有限值按安全边界处理。动态链刷新必须有界，过期/缺失链不得交易；盘中对冲必须受最大数量、最大换手和盘口状态约束。
14. 通用期权解析、估值、链模型、订单效果、现金义务、Greeks 和生命周期工具统一放在 `common/options/`，不得使用券商前缀或直接导入具体 adapter/Provider/SDK；策略私有目录不得复制同一套通用期权实现。
15. 通用期权到期损益分析统一使用 `common/options/payoff.py`；策略通过 `BaseStrategy.publish_option_payoff()` 推送 Plan。实盘即时推送，回测按计划 key 延迟推送；分析不得直接导入具体 IM 或券商模块。期权成交 `push_trade` 可附带由 `format_payoff_fill_summary()` 生成的短附录，映射逻辑留在实盘引擎侧。
16. 通用期权损益腿必须显式提供正的合约乘数；Greeks 的波动率、利率和股息率默认使用小数形式，百分数输入必须显式声明单位。到期前换月必须使用旧合约实际平仓价，不得伪装成到期指派；股息只有在调用方提供已按除息日筛选的事件时才可入账。
17. 实盘期权风险 Watchdog 只能读取券商事实快照，风险快照不可用或非有限时必须阻断新开仓；可信快照恢复后仅清除 Watchdog 自身来源的阻断，不得永久锁死或清除清算/人工来源；不得由后台线程直接发单。`BaseLiveBroker.submit_option_spread()` 不支持时必须 fail-closed，策略不得先卖裸 Put 再补保护腿。
18. `OptionRiskLeg` 可携带历史波动率、价格/波动率压力元数据；`compute_option_margin(..., portfolio_margin=True)` 是 QuantAda 的自定义有限压力模型，并非券商 Portfolio Margin 复制品。它计算短 Put，并对有可验证保护腿的 Put Spread 按定义风险上限计量，回测仍保持同步、无网络、无等待。价差成交后，回测未承诺现金对同标的同到期的多头 Put 保护腿配对，空头 Put 只扣执行价宽度，未配对部分仍按 CSP 全额指派。
19. 清算/提前指派对账必须以券商快照为事实源；快照不可信时跳过当轮开仓，不得把未知状态解释为空仓。行情和指标缓存不得写入 NaN/Infinity。
20. `BaseLiveBroker.get_option_risk_snapshot()` 仅定义适配器契约，基类不得从历史 DataFrame 或本地缓存推导实盘 Greeks/保证金；没有适配器实现时 Watchdog 不启动。期权清算能力缺失只在账户存在期权风险时阻断新开仓；无期权持仓时不得因缺少事件接口阻断首次开仓。
21. 期权开仓阻断按来源独立维护（Watchdog、清算、人工等）；清除一个来源只能解除该来源，必须保留其它来源的阻断状态。
22. Futu 期权风险快照必须验证期权及底层报价时间戳；缺失或超过 `OPTION_RISK_MAX_QUOTE_AGE_SECONDS` 的报价不得标记为可信。
23. 清算对账返回的 `position_adjustments` 在引擎中优先交给 Broker 的可选 `apply_option_settlement_adjustments()`，策略仍可通过 `reconcile_settlement()` 处理业务归因；不得持久化交易意图。
24. `EODHDDataProvider` 提供 US 股票/ETF 的 EOD 日、周、月 OHLCV 和带 declarationDate 的历史分红，不提供期权链、Greeks、NBBO 或实时快照。`US.TICKER` 映射为 `TICKER.US`，share class 点号映射为连字符；必须用原始 `close` 与期权行权价对齐，不使用 `adjusted_close`。仅支持 Days/Weeks/Months compression=1。`EODHD_API_TOKEN` 从环境变量或 `configs/providers.py` 读取；`eodhd` SDK 按可选依赖导入，网络超时有界，瞬时错误最多重试 5 次，HTTP 错误日志不得泄漏 token。历史分红只有完整返回 ex-date、declarationDate、每股金额和币种时才宣称 point-in-time。与 ThetaData 一起显式使用时，EODHD 负责正股/分红历史、ThetaData 负责期权历史。
24. 回测组合订单必须先完成全部腿的静态校验；任一腿提交失败时撤销已创建订单，并对测试/同步 Broker 已产生的成交执行反向回滚，禁止留下裸腿。
25. `data_source=theta+futu`（或 `hybrid`）使用 `HybridDataProvider`：正股/ETF 历史走 Futu、期权合约历史与 `as_of` 链走 ThetaData；混合源的正股历史明确使用 Futu `NONE` 原始价格，与 ThetaData 未复权的期权价格保持同一行权价基准。独立 `futu` 源仍保留默认 QFQ。`futu_price_adjustment_type` 列记录逐行价格口径；当前快照行标为 `NONE`。Hybrid 的旧 QFQ 或缺少口径标记的正股缓存不完整，必须重取。实盘当前快照仍走 Futu，live mode 不得用缓存短路当前行情。混合层不得用 ThetaData 历史价格作为实盘成交价。期权当前快照缺失、过期或字段不完整时必须失败关闭；正股快照过期时保留 Futu 历史，不得改走 Theta。
26. Provider 组合由 `config.DATA_PROVIDER_COMPOSITIONS` 显式声明 `historical`、`realtime`、`factory` 和可选 `factory_kwargs`/`factory_options`；核心 alias `theta_futu_sec` 只展开 `thetadata+futu,sec`，`theta_futu_research` 才追加 `earnings,rates`，CBOE、OCC 和全天 NBBO 使用显式研究接口。辅助源只能通过各自能力接口参与事件、利率和合约元数据，不进入 OHLCV 回退链。alias 可嵌套，但循环必须报错；DataManager 在所有数据源入口统一展开 alias。命令工作台展示配置的别名，并按目标 Provider 显示凭据变量。`data_providers.overlay_provider.OverlayDataProvider` 只负责无券商/无 Provider 绑定的组合流程，代码映射、字段归一化和新鲜度策略必须由注入的组合适配器负责。组合定义按名称惰性构造，不得改变未指定组合的 Provider 回退链。
27. `DataManager.get_option_chain()` 不走 CSV 缓存。回测/优化的历史展开可把每个成功 as_of 的候选合约写入 `DATA_PATH/market_cache/option_universe/`，供断点续拉；`--refresh` 或 `CACHE_DATA=False` 时不读该断点。实盘展开不写断点。展开只能使用声明 `HISTORICAL_OPTION_CHAIN` 的 Provider（ThetaData 或 Hybrid 的历史侧）；Futu 当前链不得作为历史 as_of。实盘当前链由 Hybrid 在 live_mode 下转给 Futu，缺失时失败关闭，不回退 Theta 末行。断点文件名不含取数窗口日期；自然日平移后只合并同一目录内的旧窗口文件，并在 as_of 步长内只复用不晚于目标日期的最近历史快照；不读取其它数据根。
28. 财报事件使用 `DataManager.get_earnings_calendar()`，策略不得直接导入 Futu/Theta SDK。Provider 可选实现 `get_earnings_calendar(symbols, start_date, end_date, as_of)`；不支持时返回 `None`。`EarningsDataProvider` 读取 Nasdaq 日历每日归档，并保留 `visible_from/snapshot_date`；只有带归档可见日期时才标记 `as_of_supported=True`，当前在线抓取不宣称历史点时能力。`SecDataProvider` 另提供已提交 filing 日期事件，事件标记为 `event_role=filing`，只能从 filing 日之后用于决策，不能用来构造 filing 日前的预期财报禁开窗口。回测、优化和实盘启动会把统一后的事件快照附加到行情 DataFrame.attrs，同时写入 `earnings_calendar_available`，用于区分“已确认空日历”与“Provider 快照缺失”。策略只读取该快照，并在 `visible_from` 之前忽略未来事件。当前 Futu `get_earnings_calendar` 不提供历史 as_of 快照；历史回测不得把非点时日历的未来预期日期用于公告日前置禁开仓窗口。需要历史前置窗口时，必须提供当时可见的预告快照或采用本地逐日归档数据。
29. ThetaData 分块历史请求首轮结束后，对超时或瞬时失败的日期块最多补偿 5 轮并打印 retry；其它请求仍在途时只追加一轮，剩余窗口标记不完整。已经返回的部分数据必须保留。OI、Greeks 因超时或瞬时错误缺失时，保留 OHLC，并标记 `theta_enrichment_incomplete` 与 `_theta_enrichment_incomplete`，不得写入后当作完整缓存。优化器和回测取数在本轮末尾把失败和不完整标的串行重拉，最多 5 轮；仍失败则保留已有数据。再次执行时完整缓存继续复用，只有缺口、不完整标记或价格分块未恢复的缓存才重拉并合并。价格分块补偿后仍有未恢复窗口时，同样标记不完整，避免只看首尾日期把中间缺口当成完整。`No data found` 不重试、不标记不完整。带有 Theta 期权签名但缺少 `open_interest` 且没有确认标记的旧缓存，同样视为未完成并重拉。优化开始前，若请求标的中没有可用行情的比例超过 5%，或任一标的至少 20 个合约里缺失超过 10%，或请求的正股本身没有行情，必须拒绝开始训练和基线回测，不能把明显空洞的宇宙写入快照后开跑。已有快照若已是这种空洞，恢复时同样拒绝，不继续训练。低于该线的少量无历史合约仍可继续。
30. `configs/gm.py` 中的 `GM_TOKEN` 可从同名环境变量读取，支持 `token|host:port`；环境变量未设置时使用脱敏占位默认值。环境注入必须在 `config.py` 导入前完成。
31. `GM_PRICE_ADJUSTMENT` 控制 GM 历史 OHLCV 复权口径：`1` 保持旧的前复权默认，`0` 使用原始价格，`2` 使用后复权。原始账户成交对账必须使用 `0`。其它取值（含非数字）视为配置错误，`get_data` 在宽泛异常捕获之外抛 `ProviderConfigError`，DataManager 责任链不会回退到下一个源。复权口径写入缓存的 `_price_basis`（`gm:0/1/2`），切换口径后 DataManager 自动判定旧缓存不命中并整份替换，无需另设 `DATA_PATH`。

## 4. 报警通道
1. 继承 `alarms.base_alarm.BaseAlarm`
2. 关键方法:
- `push_text`
- `push_exception`
- `push_trade`
- `push_status`
3. 失败不得抛出未捕获异常，避免影响交易主流程
4. 调仓、执行器、策略基类、broker 基类等核心/基础层不得直接导入具体 IM manager；需要运行期通知时通过 `common.runtime_notifications` 发出通知意图，由 `alarms` 包负责具体通道。
5. `PRINT_PLAN=True` 时，live 运行可即时推送每次计划及策略排名快照；backtest 运行必须只在回测结束时按快照 key 推送最后一条计划/排名，并在报警通道启用时附带本次执行命令、交易归因和最终绩效摘要，本地日志可继续打印每次计划，避免历史区间触发 IM 限流。
6. `ALARMS_ENABLED=None` 为自动模式: 有任一 webhook 时启用报警通道，无 webhook 时不启用；显式 `False` 用于强制禁用。
7. `LOG` 只控制本地详细日志，不作为 IM 推送总开关。
8. 期权成交 `push_trade` 可读取可选 `payoff_summary`：现货参考价、最大盈利/亏损（可无限）和盈亏平衡点。该附录只覆盖同一标的、同一到期日的当前持仓，并在快照滞后时叠加本次成交；组合成交叠加开仓腿且至少两腿才生成附录。混合到期、乘数缺失、已平仓或构建失败时省略附录，且不得影响成交推送。不要附加腿表格或保证金压力，也不为此增加开关。

## 5. 记录器
1. 继承 `recorders.base_recorder.BaseRecorder`
2. 关键方法:
- `log_trade(...)`
- `finish_execution(...)`
3. 单个 recorder 失败不应中断主流程

## 6. 回测绘图范围
1. `plot_scope` 是回测图表展示范围的统一入口。
2. 可用范围包括 `full`、`portfolio`、`portfolio_equity`、`portfolio_drawdown`、`monthly_heatmap`。
3. `full` 不能与其他范围混用；其余范围可用逗号组合，并复用同一次回测结果打开多个窗口。
4. 新增图表范围不得改变策略决策、撮合、优化目标或实盘路径。

## 7. 分组交叉验证
1. 可选约定：选股器模块可提供 `validation_groups() -> dict[str, list[str]]`，返回若干与训练池无关的独立标的池。
   模块级函数或实例方法都可用；框架不自动发现该函数，调用方取到字典后自行传入判定入口。
   它不是 `BaseSelector` 抽象方法，未实现的选股器不受任何影响。
2. 池子归属选股器，判定归属框架，两者都不进入 optimizer：搜索空间、Study 身份、trial 目标函数均不受影响。
3. 判定入口是 `common/pool_validation.run_group_validation(groups, runner, candidate_params, baseline_params, thresholds=None, logger=None)`。
   `runner(symbols, params) -> dict` 由调用方注入，模块本身不导入 `Backtester`、不依赖券商，因此任意策略与回测引擎都能复用。
4. 指标键按候选顺序自动识别：收益取 `annual_return_pct`/`total_return_pct`/`annual_return`/`total_return`，
   回撤取 `max_drawdown_pct`/`mdd`/`max_drawdown`/`drawdown`；小数口径自动折算为百分点，回撤统一取绝对值。
5. 判定看同一分组内候选相对基线的增量，不跨池比较绝对值：收益下滑超过 `max_return_drop_pct`（默认 5pp）
   或回撤扩大超过 `max_drawdown_worsen_pct`（默认 5pp）记为退化。`require_majority=True` 时多数分组不退化即通过，
   为 `False` 时要求全部分组不退化。
6. 任一分组回测抛异常、缺少收益或回撤指标、或基线参数为空，该分组记为无法评估；只要存在无法评估的分组，
   整体结论一律为不通过，不允许把测不出来的情况当成通过。
7. 单组失败不影响其他分组继续跑；传入的参数字典在每次调用前做浅拷贝，调用方参数不会被污染。

## 8. 重训触发判定
1. `common/retrain_trigger.py` 只做判定与文本生成，不接 optimizer、不注册定时任务、不自行发送消息。
   每日推送由使用者自行接入，模块不出现第二套调度。
2. 入口 `evaluate_retrain_need(monthly_returns, months_since_last_train, thresholds=None) -> RetrainDecision`。

   `monthly_returns_from_equity(equity_series)` 可从带 DatetimeIndex 的净值序列切出月度收益列表；
   进度按月对齐，非月频序列不适用。
3. 触发是三重与门：长窗恶化（12 个月滚动卡玛低于 `calmar_floor` 或最大回撤高于 `drawdown_ceiling`）、
   短窗亏损（最近 6 个月复合收益为负）、冷却期已过（距上次训练不少于 `cooldown_months`）。三者同时满足才建议重训。
4. 只有长窗恶化、近期仍在赚钱时不触发：这种情况重训等于追涨杀跌。历史不足 `min_history_months` 时不触发。
   零回撤时卡玛记为 99.0，视为正常，不因除零判成恶化。
5. `format_message(decision, strategy_name=None)` 生成中文文本，首行是 `【建议重新训练】` 或 `【暂不需要重训】`，
   需要时逐条列出触发判据与当前指标，可直接拼进日常推送。
6. `push_retrain_advice(decision, ...)` 仅在调用方显式传入 alarm 时发送，发送失败返回 `False` 而不抛异常；
   测试模式不发送任何外部通知。

