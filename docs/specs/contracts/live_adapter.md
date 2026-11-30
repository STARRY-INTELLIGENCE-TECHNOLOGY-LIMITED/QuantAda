# 实盘适配器契约

本文件覆盖 `live_trader/adapters/*_broker.py` 的当前契约。

配置边界：框架核心默认值保留在 `config.py`；根入口显式列出责任域模块，并用 `import *` 平铺其配置键。该入口不扫描目录，新增责任域需人工增加导入行。`configs/manager.py` 只合并 Broker 环境并提供报警状态函数。现有 `import config` 和 `run.py --config` 不变；凡已由责任域模块平铺到入口的大写键均可直接覆盖。

## 1. 模块发现契约
1. 每个 live adapter 模块只需暴露一个 `BaseLiveBroker` 子类。
2. `LiveTrader` 只通过反射查找 Broker，adapter 不承担 Provider 装载职责，因此 Broker 不再强依赖某个 Provider。
3. 历史行情和其他市场数据由 `data_providers` 包中的 `DataManager` 按 `data_source` 或平台默认值选择，并通过引擎现有的数据桥接接口提供给策略。
4. Broker 可以提供实时行情兜底或调用可选的预热数据，但不得定义或复制 `BaseDataProvider` 桥。Provider 的实现和凭据处理必须保留在 `data_providers`。
5. `theta+futu` 混合数据源由 `data_providers.HybridDataProvider` 负责；其 Futu 当前快照只在 LiveTrader 实盘模式启用，回测/优化不得触发实时 Futu 请求。
6. 用户显式传入的 `data_source` 是策略行情链路的唯一合同。Broker 不得因自身交易平台自动追加另一个 Provider；未显式指定时才使用平台默认数据源。
7. 实盘未显式指定 `data_source` 时，`LiveTrader` 应按交易平台解析并尝试其原生实时 Provider（IB/IBKR 使用 `ibkr`，Futu 使用 `futu`）；该默认选择不得扩散到回测/优化的实时请求路径。
8. `execution_price=next_open` 支持完整日线和 `Day:HH:MM[:SS]` 截止日线的股票/ETF；分钟、周线、月线和期权策略必须显式失败关闭，避免未完成周期、报价日和物理交割日错位。

## 2. 券商最小契约
1. 必须遵守 `live_trader/adapters/base_broker.py`
2. 关键方法:
- `getvalue()`
- `_fetch_real_cash()`
- `get_position(data)`
- `get_current_price(data)`
- `get_pending_orders()`
- `_submit_order(data, volume, side, price)`
- `convert_order_proxy(raw_order)`
- `is_live_mode(context)`
3. `_submit_order()` 返回的代理若已是 Rejected/Canceled/Expired 等不会继续成交的终态，基础层会按未接受处理；BUY Rejected 会立即走统一降级重试。适配器必须准确映射这些状态，不能把同步废单伪装成 accepted/pending。
4. `_submit_order()` 返回 accepted/pending/completed 代理时必须提供非空 `id`；缺失 `id` 的代理会被基础层按未提交处理，避免留下不可跟踪的在途单或虚拟占资。
   - `_submit_order()` 不得把 SDK/网络异常抛给基础层或执行器：记录日志并返回 `None`，单个标的失败不能中断同一调仓计划中其它标的。若失败时委托可能已抵达券商（如发单超时），必须设置 `_last_order_target_skip_reason='submit_outcome_unknown'` 并推送 ERROR；基础层本轮不再对同一标的做 BUY/SELL 降级重试，执行器不再滚动重试该标的，下一轮以券商在途单/持仓为准，不保存该意图。
5. 建议按市场覆盖 `get_sellable_position(data)`。
6. 数量字段 `volume`、持仓 `.size`、pending `size`、`executed.size` 允许整数或小数。`LOT_SIZE` 和 `BROKER_LOT_LIMITS` 均为十进制正数语义；adapter 不得无条件转为 `int`，只可在目标券商/合约明确要求整数时做最终转换。
7. 基础层拆单是第一道边界；适配器的最终 `_submit_order()` 入口也必须按本轮有效配置再次拒绝超出 `BROKER_LOT_LIMITS` 的请求，不能让超限数量抵达券商 API。有效配置应优先读取实盘运行的配置快照，避免长进程重连时模块级默认值覆盖命令行覆盖值。
8. GM 适配器只服务中国市场，实盘调仓的 BUY/SELL 均使用 `OrderType_Market`。BUY 的 `price` 应至少覆盖实时最优卖价并按最小价位向上取整；无卖一时即使滑点为 0 也至少高于最新价 1 个最小价位。SELL 的 `price` 应不高于实时最优买价并向下按滑点和最小价位取整；无买一时即使滑点为 0 也至少低于最新价 1 个最小价位，不能把最新价原样当作卖出保护下限。取整后无效时，有买一则退回买一所在档，无买一则退回 1 个最小价位。该字段是市价保护价，不会把订单变回限价单。BUY 资金预检查、虚拟占资和拒单退款均按保护价名义金额加手续费估算；已核实 GM 模拟盘买单最低佣金为每笔 5 元，单笔成本为 `名义金额 + max(名义金额 × 佣金率, 5)`，拆单后的每笔子单分别计费。GM `get_cash` 与买单资金预检查不得重复扣减柜台已体现的本地占资：本地占资为 0 时记录柜台 `available` 作为基准，占资期间只扣 `max(0, 占资 - max(0, 基准 - 当前 available))`，同时覆盖挂单冻结和成交回调尚未处理的已成交买单（掘金在调度回调内不处理成交回调，2026-11-11 模拟盘实测）；基准随占资归零自动重取、不持久化；缺基准时回退为扣除 `order_frozen` 后的占资，快照缺该字段时完整扣减。回测仍使用同步市价语义。
9. IBKR `CRYPTO`（PAXOS）合约的历史数据使用 `AGGTRADES`；市价委托必须使用合约要求的现金数量精度（USD 分）并设置明确的有效期（当前为 `IOC`），不得同时发送非零 `totalQuantity`。订单代理应通过 `submitted_size` 保留基础层所需的币数量，不能因柜台现金数量委托的 wire 数量为零而误判未受理。
10. Broker 专属的 SDK 导入在模块导入阶段必须保持可选。若选择的 Broker 未安装对应 SDK，适配器必须抛出异常或安全失败，并给出可执行提示：取消 `requirements.txt` 中对应行的注释，然后运行 `python -m pip install -r requirements.txt`。

## 3. 在途委托契约
1. `get_pending_orders()` 返回项必须包含:
- `id`
- `symbol`
- `direction`
- `size`（可为正整数或正小数，必须保留券商返回精度）
2. `id` 必须可用于后续撤单。
   - 可选 `created_at`：券商提供的委托创建时间（建议带时区的 `pd.Timestamp`），供隔夜清理区分当日单；无法可靠获得时不输出该字段（视为隔夜单）。GM 读取 `created_at`（无时区按 `Asia/Shanghai`），Futu 读取 `create_time`（按代码市场时区）；IB 的 `trade.log` 时间是本地接收时间而非创建时间，不输出。
3. `cancel_pending_order(order_id)` 失败时返回 `False`，不要把撤单失败变成致命异常。
4. 若原生 `orderId` 不稳定或缺失，必须提供可区分、可回查的兜底标识。
5. 若实时在途查询失败、断连或快照不完整，adapter 可安全返回 `[]`，但必须设置 `_last_pending_orders_fetch_failed=True` 与 `_last_pending_orders_fetch_error`；成功查询必须清零，避免 engine/executor 将“查不到”误判为“无在途”。
6. 上述失败标记仅用于 live runtime 判断快照可信度；它不是订单意图、不是重试队列，也不得被用于回测路径。回测 broker 应保持同步成交语义，不依赖 live pending-order 状态。
7. 实盘引擎每轮策略执行前、策略资金/仓位盘点时，以及基础层 `order_target_percent()` / `order_target_value()` 发单边界都会检查该快照；异常或失败标记为真时必须失败关闭并跳过当轮调仓，不得将其解释为空在途。可信在途数量必须计入目标仓位差额，允许继续执行可确认的剩余计划。回测路径不得查询该快照。
8. GM 在途记录 `volume>0` 且已成交量等于委托量（剩余恰为零）视为终态回报滞后，直接跳过；已成交量大于委托量（剩余为负）是非法记录，必须使整份快照不可信。若券商原始在途记录缺失/空 `id`、缺失 `symbol`、方向未知、剩余数量为负或非数值，或剩余数量为零但缺少可验证证据，adapter 必须将整份 pending 快照标记为不可信；不得静默跳过坏记录或把未知方向默认解释为 SELL。已知非终态但短暂报告 `remaining=0` 时，只有同时提供正的 `totalQuantity` 与 `filled` 才可判断：`filled >= totalQuantity` 安全排除，`filled < totalQuantity` 按 `totalQuantity-filled` 保守计入在途；缺少该证据仍必须失败关闭。

## 4. 无状态约束
1. 不维护长期本地 fake cash / fake position 作为事实来源。
2. 不在 adapter 内部自建跨回调拒单重试队列。
3. 状态查询优先实时向柜台或 SDK 拉取。若 adapter 的 schedule/on_bar 与订单回调由同一个 SDK 事件线程串行处理，当前 run 内的 SELL 等待不得以事件缓存持仓作为实时对账依据；应使用同步柜台持仓查询，查询失败时抛出或标记快照不可信，禁止返回静默空仓。基类持仓/可卖仓位查询也不得把 adapter 异常吞成真实的零仓。实盘信号日志不得使用固定的调度 `context.now` 作为默认时间。
4. 若 SDK/TCP 已连接但账户摘要或持仓订阅尚未同步，adapter 必须将其暴露为当前会话的短生命周期健康失败，不能把空结果静默解释为真实的零现金/空仓；实盘运行应有界重试后跳过当轮。该健康标记不得进入回测/优化路径，也不得保存交易意图。
5. 多账户 adapter 必须让现金、持仓、pending 与下单使用同一明确账户范围。GM adapter 当前只支持券商会话绑定的单一账户，使用 SDK 默认单账户语义，不增加账户选择配置；IB 等多账户 adapter 仍须按其连接配置明确筛选目标账户。已明确筛选目标账户后，其他账户有仓而目标账户为空是合法的零仓，不得误报为快照故障。
6. 卖单完成后的现金快照等待由 `common.order_executor` 统一处理；adapter 不应自行实现固定 sleep、轮询补买或卖后现金等待状态机。
7. 为支持通用卖后现金等待，adapter 只需保证:
- `get_rebalance_cash()` 或 `get_cash()` 返回当前真实可用于调仓的现金口径；现金/在途占资快照不可信时 `get_rebalance_cash()` 必须抛错（由策略层 live 守卫中止本轮调仓），不能返回 0 让计划误判为需要减仓；下单口径 `get_cash()` 可按 0 失败关闭以阻止买入。富途账户字段按优先级取第一个数值字段，`available_funds=0`/负数等有效数值必须采用（负数按 0），只有缺失或非数值才回退下一字段。如期权担保/保证金会改变持仓市值盘点，可提供 `get_rebalance_position_value(data, signed_size, price, market_value)`，由 Broker 自己解释其风险口径。
- `get_current_price(data)` 能返回当前估算价格
- 卖单返回的 OrderProxy 可被执行器推断单笔委托数量，优先暴露 `submitted_size` / `requested_size`，或让原始对象保留在 `platform_order.volume` / `raw_order.volume` / `trade.order.totalQuantity`
- `submitted_size` / `requested_size` 只能表示该代理对应的单笔委托数量；基础层拆单批次总量使用 `batch_submitted_size`

## 4.1 可用现金与本地占资（跨券商规则）
适配器的 `get_cash()` 与买单资金预检查，必须避免把同一笔钱扣两次。以下规则已由 GM 模拟盘实测确认，新增或修改 adapter 时直接遵守，不必重新论证。

GM 实盘 BUY 的单笔成本估算按保护价名义金额加手续费计算，并以已核实的 GM 模拟盘账户规则为准：每笔最低佣金 5 元，成本为「名义金额 + max(名义金额 × 佣金率, 5 元)」。拆单后每笔子单分别计入最低佣金；该成本同时用于适配器资金预检查、虚拟占资和拒单退款，回测口径不变。

1. **背景。** 基类 `get_cash()` 等于 `_fetch_real_cash() - _virtual_spent_cash`。本地占资 `_virtual_spent_cash` 在买单提交时增加，要等该订单的成交/撤单/拒单回调 `on_order_status` 才释放。如果券商的可用资金字段在挂单冻结或成交时已经实扣，回调释放之前这笔钱就被扣了两次，同一轮调仓里排在后面的标的会被少买或跳过。
2. **判定条件。** 一个 adapter 可能重复扣减，当且仅当：(a) 券商可用资金字段在挂单或成交后立即下降，并且 (b) 成交/撤单回调在本轮调仓期间还没处理。必须同时检查这两点，不要只看其中一个。
3. **规则。** 柜台已经体现的本地占资不得再扣。推荐做法是「基准法」：本地占资为 0 时记录柜台可用资金作为基准，占资期间只扣 `max(0, 占资 - max(0, 基准 - 当前可用资金))`。基准随占资归零自动重取，不跨轮、不持久化，符合无状态原则。卖出回款会让「已体现」偏小，结果只会更保守，不会多给。 「占资为 0」必须带浮点容差判断（GM 用 1e-6）：多笔预留与退款按不同顺序加减常残留约 1e-12 的正数，若按严格的 `<= 0` 判断，基准永不重取，后续轮次会把旧现金差额当成「已体现」而少扣占资。预留金额与退款金额必须是同一个数（基础层退款读取提交时记录的 `reserved_cash`），否则残差会一直累积；GM 实盘买单预留含单笔最低佣金 5 元。
4. **新增券商的验证办法。** 在模拟盘下一笔小额、可立即成交或可挂单的买单，立刻读取：柜台可用资金字段、本地占资、`get_cash()`。对比下单前后的变化，确认字段语义，并把结论补到下面的核查表。不要只凭字段名判断，字段名在不同券商含义不同。
5. **核查表（截至 2026-11-11）。**

| 券商 | 可用资金字段 | 成交回调是否在调仓期间被挡住 | 状态 |
| --- | --- | --- | --- |
| GM | `available`：挂单冻结与成交都会实扣；`order_frozen` 只覆盖挂单冻结；`frozen` 是持仓成本，不能当挂单冻结 | 被挡住：schedule 回调与成交回调同在 SDK 线程，整轮调仓都处理不了 | 已修复（`GmBrokerAdapter._spendable_cash`，基准法），模拟盘实测，有测试 |
| Futu | `available_funds` 优先，其次 `cash`；挂单时是否下降未验证 | 不被挡住：推送在 SDK 自己的线程，只持有提交单笔订单的 `_ledger_lock` | 未验证，窗口小，方向偏保守（只会少买） |
| IBKR | `AvailableFunds`（BASE 与 FX 取小）；是否已含在途买单占用未验证。代码另外按 `openTrades` 估算在途买单并与本地占资去重 | 不被挡住：调仓在事件循环之外执行，回调不被阻塞 | 未验证，可能有同类重复扣减，需模拟盘实测 |

6. **未验证项的处理。** Futu 和 IBKR 在有真实数据之前不改代码，不要为了统一而把基准法提升进基类（见 AGENTS.md 反抽象规则：至少两个实现都有实测需求再提升）。拿到实测数据后：两家字段确实实扣则各自套用基准法；两家以上落地同一做法时，再评估是否上移到基类。
7. **已知局限。** 外部委托（人工在柜台下单）压低可用资金时，基准法可能少扣；柜台拒单后仍走原有降档路径，不会超买。快照滞后一笔成交时会多扣一点，方向保守。

## 5. 共享执行截止时间契约
1. Adapter 不得创建独立于当前 `run()` 的等待或重试预算；基础层会将 pending 查询、撤单、拆单和拒单降级限制在同一个 monotonic deadline 内。
2. 到达 deadline 后，adapter/base broker 必须停止发起新子单或重试，但不得撤销、遗忘或伪造已经受理的部分结果；剩余交易意图不持久化。
3. 异步拒单重试必须沿用原订单提交时捕获的 deadline，不能使用后续 schedule run 的新 deadline。 GM 已于 2026-11-12 模拟盘实测：资金不足的买单先返回待报（status=10），本轮结束约 20 秒后才回报拒单（status=8）；`on_order_status` 在原 deadline 内退回占资、降档并按真实现金缩量重提，重提单成交。因此 GM 的「同 bar 降档」实际发生在本轮结束后的回调中，属预期行为，无需再测。
4. `_submit_order()`、`get_pending_orders()`、`cancel_pending_order()`、资产/持仓同步及 DataProvider 网络调用必须使用有限的 SDK/网络超时。框架 deadline 无法抢占已经阻塞的原生调用，因此单次超时必须明显短于默认 600 秒和实际 schedule 间隔预算。
5. 回测/优化 adapter 不得安装或依赖 live deadline，保持同步快速路径。

## 6. OrderProxy 运行时契约
1. 必须实现 `BaseOrderProxy` 全部抽象方法，包括 `is_accepted()`
2. 当前运行时还要求代理对象暴露:
- `id`
- `status`
- `data`
- `executed`
3. `executed` 至少应提供:
- `size`
- `price`
- `value`
- `comm`
4. 最好同时提供 `executed.dt`，便于日志与成交通知使用。
5. `is_pending()` / `is_accepted()` 只能对真实在途态返回 `True`。过期、挂起/无效、撤单、拒单等不会继续成交的状态必须离开 pending，避免 `_pending_sells` 或 `_active_buys` 永久残留。
6. 框架层的成交、撤单、拒单、在途判断必须通过 `BaseOrderProxy.is_*()` 契约完成；`status` 只作为日志/告警文本，不得在 engine/base broker 中解释具体券商枚举。
7. `BaseLiveBroker` 拆分 SELL 时会在返回的首笔代理上附加 `batch_order_ids`、`batch_submitted_size` 和 `batch_submit_failed`，分别表示已受理子单 ID、已受理总数量和批次是否中途提交失败。adapter 不得重复拆单或自行写入这组基础层批次元数据。

## 7. 数据匹配契约
1. `convert_order_proxy()` 在匹配 `data` 时，禁止使用 `in` 做模糊匹配。
2. 必须用明确、可解释的精确匹配逻辑。

## 8. 券商专属启动语义
1. `launch(cls, conn_cfg, strategy_path, params, **kwargs)` 为 broker-specific 启动协议。
2. 不要假设所有 broker 对 `start_date`、schedule、回放模式的解释一致。
3. 若某 adapter 支持 live + replay/backtest 复合模式，应在该 adapter 文档或实现中明确说明。
4. 若 adapter 使用实盘 schedule 回调，应在运行 context 上设置 `schedule_rule` 或 `use_schedule`，避免基础 broker 将正常的 30m/1h 调度间隔误判为日内长中断。
5. schedule 兼容 `Nd|Nw|Nm|Nh[:HH:MM[:SS]]`；`N` 为正整数，`Nw` 以本机时间周一为周锚点，省略时刻时默认 `00:00:00`。`1d/1w/Nd/Nw` 按本地日历日/周计数后再组合墙钟时刻并本地化，夏令时切换当日及前后都保持配置的本地时刻；春季跳过的时刻顺延到第一个有效时刻，秋季重复的时刻取第一次出现。配置 `Ns` 必须明确报错并引导使用长连接事件回调与 `timeframe='Seconds'`，不得静默降级为不运行策略。分钟级 SDK 轮询和单次调用超时应随实际周期缩短，避免跨入下一周期。
6. 若 schedule 回调与订单状态回调共享单线程 SDK 事件循环（包括 GM schedule、IB `ib.sleep()` 主循环），不能在回调线程同步执行包含 SELL 等待、现金同步和最终 BUY 的完整实盘运行；必须将 slot 调度到单个短生命周期工作线程，并让 SDK 回调线程立即返回。重叠 slot 只记录并跳过；worker 失败时必须释放该 slot 的去重键，允许后续同槽位重试；回测/优化不得创建该工作线程。
7. 对 24x7 市场使用 `KEEP_OVERNIGHT_ORDERS=True` 时，跨自然日及正常长周期 bar 间隔必须同时保留柜台订单及本地 `_active_buys`、`_pending_sells`、虚拟占资跟踪；仍以实时柜台快照和终态回调为事实来源。
8. `common.live_schedule.LiveScheduleRunner` 是通用的 schedule 运行器：无原生 schedule 回调的 Broker 可调用 `run_forever()` 保活并轮询；共享 SDK 事件循环的 Broker 应在事件回调中调用 `poll_once()`。它集中处理 slot/prewarm 去重、重叠运行保护和短生命周期工作线程，Broker 只提供连接与 `LiveTrader.run()` 上下文。
9. `run.py --force_schedule` 只对当前实盘进程生效。`LiveScheduleRunner` 在首次 `poll_once()` 立即派发一次，GM 原生 schedule 则在 init 后主动派发同等交易逻辑；强制键不得占用下一个正式槽位。当前已到期槽位跳过，之后继续等待下一个正式周期。失败必须暴露且不自动重试这次强制执行。回测/优化不得创建该工作线程。

## 9. Futu 官方交易适配器

混合资产账户中，`get_position(data)` 必须按目标标的精确查询和匹配；无关股票、期权或其他衍生品不得改变目标标的的仓位结果。`get_cash()` 与 `getvalue()` 是同一账户、同一计价币种下的账户级事实，多个标的共享现金是预期语义；目标订单的在途仓位只计入同一标的，虚拟占资则按账户级买入并发统一扣减。`order_target_*` 只调整传入标的；`execute_rebalance()` 仍是组合级接口，目标列表外的已管理标的会按既有契约清仓。

1. Futu 适配器使用 `OpenSecTradeContext`，连接参数、账户路由、交易环境和订单默认值以 `FUTU_HOST`、`FUTU_PORT`、`FUTU_RSA_KEY_PATH` 等同名公开键维护在 `configs/futu.py`，并由 `config.py` 导入以支持标准 `--config` 覆盖。`FUTU_TRADE_ENV` 默认必须为 `SIMULATE`，只有显式选择实盘环境时才使用 `REAL`；RSA 路径为空时必须关闭协议加密。常规配置中的实盘交易解锁只通过 `FUTU_TRADE_PASSWORD_ENV` 或 `FUTU_TRADE_PASSWORD_MD5_ENV` 指向外部环境变量，且两者最多配置一项；私有命令工作台可将明文凭据保存在 Git 忽略的本机私有方案中，内网执行与预览按原样展示。
2. 交易上下文构造和同步查询必须设置有限超时，不能让 OpenD 不可用时阻塞 worker 退出；适配器只负责交易，历史行情仍由 `data_providers` 包独立选择。
3. 账户、持仓、订单、撤单和下单必须使用同一 `trd_env`、`acc_id`、`acc_index` 范围；A 股持仓的卖出数量必须优先使用 `can_sell_qty`。
4. 期权 adapter 必须按 `price × contract_multiplier` 计算 NAV、目标仓位、买入资金和 `executed.value`，订单数量仍遵循券商的合约张数语义。Futu 已实现显式 Cash-Secured Put/Covered Call 校验、有限 Portfolio Margin 预检和原子 Put Credit Spread；这些是 QuantAda 的受限模型，不代表券商完整保证金复制品。
5. Futu 的账户摘要和持仓查询必须使用配置的账户计价币种；跨币种估值通过可验证的 FX 报价换算，账户摘要、汇率或行情不可用时必须失败关闭，不能用旧 K 线或局部本地估值继续下单。
6. Futu schedule 的正式槽位必须先通过 `get_market_state()` 确认所有受管标的处于可交易状态；行情上下文 CLOSED/CLOSING 或查询失败时跳过当前槽位，保留后续重试机会。
7. Futu 事件模式使用 `CurKlineHandlerBase`/其他 SDK handler 的订阅回调；回调线程只做事件去重和单 worker 派发，策略仍通过 `LiveTrader.run()` 执行完整刷新、风控和订单流程。事件模式不得同时配置 schedule，秒级 K 线订阅必须明确拒绝。
8. 期权订单效果必须显式区分 `BUY_TO_OPEN`、`SELL_TO_CLOSE`、`SELL_TO_OPEN`、`BUY_TO_CLOSE`。Futu 的单腿 `SELL_TO_OPEN` 需要明确的担保风险腿，Put Credit Spread 必须通过券商原子组合接口；裸卖和不支持的组合仍 fail-closed，普通 `SELL` 不得伪装成卖开。通用目标调仓不得在一个 BUY 中跨过零点。成交后的 signed position 变化必须按订单效果计算，不能依赖本地长期虚拟仓位。
9. Futu 实时期权链、组合保证金和对冲只允许使用有界、当前可信的快照；动态链缺失或过期时禁止换月/对冲。`get_option_risk_snapshot()` 必须直接查询 Futu 实时报价、Greeks、乘数和账户保证金字段，任一关键事实缺失即标记不可信。若 SDK/交易环境拒绝 `comboorder_tradinginfo_query` 或 `place_combo_order`，必须拒绝组合而不能拆成裸腿；当前仿真环境若返回“不支持组合期权”，属于预期安全失败。组合持仓记录按目标代码聚合数量、成本和可卖量，并保留 `combo_id` 供审计。OpenD 未提供明确提前指派事件字段时，账户已有期权风险的 `get_clearing_state()` 返回 `supported=False`；无期权风险时可返回无事件的可信支持状态，不能猜测指派原因。引擎不得仅因清算 `supported=False` 永久阻断期权开仓；只有 `trusted=False` 的清算快照才阻断新开仓。
10. Futu 的 ``place_combo_order`` 只能在券商/交易环境明确支持组合期权时启用；`comboorder_tradinginfo_query` 失败即不发起任何腿。仿真环境的“不支持组合期权”不是可通过改单或顺序下单绕过的错误。
11. Futu 同连接 `modify_order(CANCEL)` 成功后，OpenD 可能不推送 `CANCELLED`。适配器必须基于已确认的在途快照补一条 `CANCELLED_ALL` 给引擎订单回调，供撤单 IM 使用；后续真实推送由引擎按 `(order_id, status)` 去重。

## 10. IBKR 混合资产交易

1. IBKR 当前统一解析器覆盖股票（`STK`）、外汇（`CASH`）和 PAXOS 加密资产（`CRYPTO`）；期权、期货或其他未被解析器精确识别的合约不得按同名股票处理，无法匹配管理标的的非基础合约在途快照必须安全失败。
2. `get_position(data)` 必须先按配置的 `IBKR_ORDER_ACCOUNT` 过滤账户，再按合约类型、代码、币种精确匹配；同一底层代码的股票与其他合约不得互相充当仓位。
3. `get_cash()`、`getvalue()` 和 `get_rebalance_cash()` 使用同一账户的 USD/BASE 口径。报价币种为 HKD、CNH、EUR 等时，目标金额、持仓市值和在途 BUY 占资必须经过可验证的实时汇率换算；汇率或在途 BUY 价格无法确认时，本轮应失败关闭。
4. 合约乘数可由 IB 合约或 DataFeed 元数据提供，并统一用于目标数量、占资、持仓估值和 `executed.value`；普通股票、外汇和未声明乘数的资产乘数为 1。
5. `order_target_percent()` / `order_target_value()` 只调整传入标的；账户级可用现金由所有标的共同分享，但在途仓位差额只计入同一标的，混合资产不会因单一标的调仓而改写其他标的仓位。
6. IB 账户/持仓/在途等同步快照查询单次超时必须明显短于本轮预算；超时后在剩余预算内有界重试，不得一次超时就结束当轮。发单不得套用该查询重试，避免重复委托。
7. `get_current_price()` 在 IB 实时/delayed 与显式 `data_source` 快照都不可用时，使用当前 DataFeed 已 rebase 的最新收盘价继续持仓估值和调仓；Feed 也没有有效收盘价时才返回 0 并报警阻断。
