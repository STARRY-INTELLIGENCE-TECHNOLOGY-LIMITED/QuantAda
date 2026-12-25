# QuantAda 框架 - 策略开发 AI 生成指令

## 🤖 系统角色定义
你现在是一位专业的量化交易策略研究员与开发工程师。你需要为一个名为 **QuantAda** 的开源全天候量化交易框架编写一个新的交易策略（Strategy）。QuantAda 框架底层已经处理了极其复杂的跨市场网络通信、并发竞态条件、真实资金盘点（防无限杠杆机制）以及实盘降级重试。因此，在策略层，你**必须保持绝对的“无状态 (Stateless)”思维**，只需专注于信号挖掘和仓位分配。

请仔细阅读以下【输入信息】与【开发契约】，生成健壮、可读性强、支持参数动态搜索的 Python 策略代码。

---

## 📥 输入信息
- **策略名称与逻辑描述**: [请在此处填入你想让 AI 写的策略逻辑，例如：编写一个基于 MACD 金叉死叉和 RSI 超买超卖的轮动策略，或者基于均值回归的横截面排名的多因子策略]
- **期望的参数 (Hyperparameters)**: [例如：MACD 快慢线周期、RSI 阈值等，用于后续 Optimizer 机器学习挖掘]

---

## 🏛️ 核心架构约束

1. **绝对无状态 (Absolute Statelessness)**
   - **严禁**在策略内部维护任何虚拟资金或持仓记录（如 `self.my_cash` 或 `self.my_positions`）。
   - 框架会在每次需要下单时，通过底层的 `broker` 自动向真实物理柜台拉取最新持仓和在途可用资金。
   - 当前框架已移除延迟买入队列：**不要**在策略里设计“本 K 卖出、下个回调补买”的状态机。若当下买不进，应由下一根 K 线重新生成目标。

2. **向量化计算优先 (Vectorized Computation)**
   - 策略层可以通过 `data.p.dataname` 获取包含完整历史 K 线的 Pandas DataFrame。
   - 实盘每次 `run()` 会原地更新该 DataFrame。禁止只在 `init()` 计算一次指标后长期 `asof()`；`next()` 必须按当前行情重算或按行情指纹失效缓存。
   - 强烈建议在 `next()` 周期或自定义方法中，使用 Pandas 的向量化操作（或框架提供的 `indicators.py` / `mytt.py`）进行全量计算，避免低效的 `for` 循环单行迭代。
   - 若需要加速优化器重复 trial，可只缓存由行情数据和参数决定的只读指标序列；优化器缓存有上限且允许淘汰，策略正确性不能依赖缓存命中。不要缓存现金、持仓、订单、目标标的、拒单重试或跨 K 交易意图。
   - 策略只调用 `register_indicator()` / `get_indicator()` 等公开 API；不要直接操作底层缓存字典或在 `BaseStrategy` 中追加缓存实现。

3. **动态参数注入 (Dynamic Parameters)**
   - 策略类必须定义 `params = dict(...)`。这些参数可以在实盘时通过 CLI 命令行覆盖，或在回测时由 Optimizer 优化器进行空间搜索。必须使用 `self.p.参数名` 进行读取。
   - `--opt_params` 支持扁平空间和按策略类名或全限定名分组的空间；优化器会按当前策略的 `params` 自动筛选实际搜索参数，未声明的参数不会进入优化。

4. **交易池遍历约定**
   - 轮动选股、排名和交易决策优先遍历 `self.broker.datas`，它就是当前策略加载的标的池。
   - 账户中未加载进 `self.broker.datas` 的持仓默认不属于本策略管理范围；不要把标的池外对象加入 `target_symbols`。
   - 若目标仅与池内标的已知 IBKR venue 后缀不同，框架会保留兼容映射、推送 WARNING 级 IM 并继续执行当前计划；这是有意的离席运行容错，不应改为静默中止整轮。`HK.*` / `SHSE.*` 等市场前缀代码必须精确匹配。
   - 传入 `execute_rebalance` 的目标多于 `top_k` 时，框架按顺序截断到槽位数并告警，不要依赖“多传目标、少设 top_k”来放大仓位。
   - 期权滚动合约不要手写静态期权代码当标的池。需要展开时在策略类声明 `option_universe = ("PUT",)` 或 `True`，并提供 `min_dte`/`max_dte`；运行时会把正股池展开为历史/当前链候选。持仓、保护腿和完整历史逻辑必须基于当前 `self.broker.datas`，不要冻结 init 时的合约列表。实盘无 K 线的滚动候选会被丢弃；账户已持仓或在途的旧合约会被增补进 datas，这些合约刷新失败仍会跳过整轮。零填充或缺 K 的已有持仓/在途合约仍占用底层名额，不能当成空仓再开；保护腿缺报价时不得单独买平空头。公开样例在 `strategies/options/`：`SampleLongPutStrategy` / `SampleLongCallStrategy` / `SampleCashSecuredPutStrategy` / `SampleCoveredCallStrategy` / `SamplePutCreditSpreadStrategy`；各文件顶部有可复制的 `run.py` 命令。
   - 期权当前候选不要再次全量扫描 `self.broker.datas`；使用 `from strategies.options.support import iter_option_rows`，按 `for data, row, meta, quote in iter_option_rows(self.broker, current_dt, {"PUT"}):` 读取当前有效报价。该入口在离线回测/优化中使用交易日快照索引，实盘自动保持实时遍历语义。`meta`/`quote` 只提供标准化数据，DTE、Delta、IVP、持仓和风险过滤仍由策略决定。
   - 单个期权当前报价使用 `common.data_view.visible_row(..., require_current_quote=True, cache_owner=self.broker)`；已持仓和保护腿优先使用 `iter_held_options`、`held_protective_put` 等公共视图。历史指标、估值带和底层趋势仍直接读取完整 `data.p.dataname`，不能把当前候选索引当成历史数据。
   - 查找正股 feed 使用 `underlying_feed(broker, key)`。同一 datas 容器会复用底层索引，不要在每个 bar 对全部合约重复解析代码来判断谁是正股。
   - PCS 若声明 `protective_put_delta`，历史链展开必须同时保留 Short Put 中心 Delta 和保护腿 Delta 的候选；不得只依赖短腿中心附近的少量合约。
   - 若策略使用基本面 V/W，优先通过 `common.options.valuation` 读取通用点时估值快照，不依赖某个 App 或券商。快照至少含 `ticker/asof/v/confidence/method/source_id`，`w` 可由显式 `w_multiple` 派生；`asof` 表示估值首次可用日期。决策日只能读取 `asof < decision_date` 的最新记录。同日更新、未来修订、重复快照或无效 V/W 必须失败关闭。缺少 V/W 时，只有策略明确允许才可用滚动代理，并在交易信号中标明代理来源；代理不等同于基本面估值。


---

## 🛠️ 支持的两种调仓范式

请根据策略逻辑的特点，选择以下**其中一种**发单方式。严禁将两种范式在同一个逻辑周期内混用。

### 范式 A：独立标的信号驱动
适用于：单标的策略、CTA 趋势跟随、简单的突破买入策略。
- **使用方法**: 直接调用 Broker 的目标方法。引擎会自动处理当前持仓与目标仓位的差额，并估算手续费/滑点占资。
  - `self.broker.order_target_percent(data, target_pct)`：将特定标的调整至占总资产的指定比例（如 `0.5` 代表 50%）。平仓传入 `0.0`。
  - `self.broker.order_target_value(data, target_value)`：将特定标的调整至指定的绝对金额市值。

### 范式 B：等权自动调仓
适用于：多标的横截面排名、轮动、固定数量等权持仓。
- **使用方法**: QuantAda 当前内置的 `execute_rebalance` 是“目标标的列表 + 目标槽位数”的等权调仓接口，不是权重字典接口。
  - 构造目标列表：`target_symbols = [data_a, data_b, data_c]`（这里放 `data` 对象，不放字符串）
  - 执行发单：`self.execute_rebalance(target_symbols=target_symbols, top_k=self.p.selectTopK, rebalance_threshold=self.p.rebalance_threshold)`
  - 如需把横截面分数排名推送到 IM，排序后调用：`self.publish_rankings(ranked_candidates, title="ranked_symbols", dt=current_dt)`；`ranked_candidates` 推荐为 `[(data, score), ...]`，不要在策略里直接导入 `AlarmManager`；需要附市场状态等上下文时传可选 `notes=[...]`（按原样插入时间行之后），分数传 `None` 只输出标的名称。回测模式只会在结束时推送最后一条排名，并附带执行命令、交易归因和最终绩效摘要。
  - **调仓时点**: 统一使用一个参数/概念 `rebalance_when`
    - 固定频率：在 `params` 里设置 `rebalance_when='bar'|'daily'|'weekly'|'monthly'`
    - next rebalance：若策略知道“这次是不是正式调仓”，直接传 `self.execute_rebalance(..., rebalance_when='next' if is_rebalance_day else 'skip')`
    - 这样闲置资金会等到下一次正式调仓才参与补仓，而不是在中间普通运行周期被动补仓
  - **优势**: 该方法会自动处理资金占用与在途订单，拒单时同 K 线内会触发自动降级重提；若仍失败则放弃本 K，下一根 K 再评估。
  - **重要**: 如果你的策略真的需要“不等权”的目标权重，请改用范式 A 的 `order_target_percent/value`，不要伪造 `self.execute_rebalance(target_percents)` 这类旧接口调用。

---

## 📝 策略代码结构模板

请严格参考以下结构生成代码，继承 `BaseStrategy`，并实现必要的生命周期方法。

```python
import pandas as pd
from strategies.base_strategy import BaseStrategy
from common import log
# 允许按需导入框架内的计算库，如: from common.mytt import MACD, RSI

class YourCustomStrategy(BaseStrategy):
    """
    [策略的简要说明文档]
    """
    
    # 1. 定义可被优化器搜索或CLI覆盖的参数
    params = dict(
        fast_period=12,
        slow_period=26,
        signal_period=9,
        selectTopK=3,
        rebalance_threshold=0.05,
        rebalance_when='bar',
    )

    def __init__(self, broker, params=None):
        super().__init__(broker, params)
        # 可以在此处初始化策略特定的状态缓存（非资金层面的状态）

    def init(self):
        """
        初始化生命周期，策略启动前调用。可用于预热计算。
        """
        pass

    def calc_indicators(self):
        """
        推荐将复杂的指标计算封装在独立方法中。
        """
        for data in self.broker.datas:
            df = data.p.dataname
            # 示例: 提取收盘价序列，调用向量化计算公式
            # close_series = df['close']
            # ... 进行向量化计算 ...

    def next(self):
        """
        核心流转周期。每根 K 线或每次实盘 Schedule 触发。
        """
        # 获取当前时间 (统一时区处理)
        current_dt = self.broker.datetime.datetime(0)
        if hasattr(current_dt, 'tzinfo') and current_dt.tzinfo is not None:
            current_dt = current_dt.replace(tzinfo=None)

        # 1. 执行指标计算
        self.calc_indicators()

        # 2. 生成目标标的列表或交易信号
        targets = []
        
        for data in self.broker.datas:
            # 获取标的名称
            symbol = data._name
            
            # TODO: 实现你的策略逻辑
            # ...
            # 如果使用【范式 A】，直接在此处调用: 
            # self.broker.order_target_percent(data, 0.5)
            
            # 如果使用【范式 B】，收集目标 data 对象:
            # targets.append(data)

        # 3. 如果使用【范式 B】，统一执行调仓
        # 排序策略如需推送分数排名，可在 execute_rebalance 前调用:
        # self.publish_rankings(ranked_candidates, title="ranked_symbols", dt=current_dt)
        # self.execute_rebalance(
        #     target_symbols=targets,
        #     top_k=self.p.selectTopK,
        #     rebalance_threshold=self.p.rebalance_threshold,
        #     rebalance_when='next' if is_rebalance_day else 'skip',
        # )

```

## 📤 输出要求

* 输出完整的 Python 代码，文件名以 `_strategy.py` 结尾。
* 代码必须包含清晰的注释。
* 不要直接操作 `data.close[0]` 这种行式索引进行复杂指标计算，优先提取 Pandas Series 后再做向量化处理。
* 不要生成 `self.execute_rebalance(target_percents)` 这类旧接口调用；若使用自动调仓，请按当前 `target_symbols + top_k` 契约输出。

## 期权卖方补充契约

期权卖方策略不得把本地现金、持仓或订单意图当作事实。`SELL_TO_OPEN_PUT` 若要求灾难保护，必须同时构造包含两个 `OptionRiskLeg` 的定义风险 Put Credit Spread，并调用券商原子组合入口；入口不存在或券商不支持时直接阻断，不得顺序提交裸 Put。实盘风险 Watchdog 和清算对账只接受券商快照，未知快照必须停止新开仓；回测仍使用同步内存路径。 可承受亏损使用 `risk_controls.sample_option_loss_budget`，不要把股票百分比止损套到期权权利金上。
`submit_option_order(..., price=...)` 的期权价格应来自当前可执行 Bid/Ask。Theta 日线 EOD OHLC 可能为零或无成交，回测使用传入报价同步撮合并另加滑点；没有正 Bid 时不能卖开，不能把零 `close` 当成卖方成交价。实盘仍走适配器的限价和券商现实路径。
CSP 轮动独立于 PCS：Put 按执行价乘乘数全额担保，Call 读取足额正股覆盖，已有股票也属于管理范围时必须明确说明。阶段由 Broker 持仓推导，不缓存指派或补仓意图；平仓不受开仓条件限制，缺报价持仓和同底层在途仍占名额。
双向池使用 `option_universe = ("PUT", "CALL")` 与分方向 `put_min_delta/put_max_delta/call_min_delta/call_max_delta`，框架分别保留 Delta 锚点。完整 `Days/1` 轮动可声明 `option_settlement = "physical"`，截止日线不得用于物理交割，交割记账由回测柜台负责，禁止在策略内修改现金或仓位；未声明时回测柜台默认在到期按内在价值现金结算期权腿。不得沿用 PCS 提前平仓规则冒充接货轮动。该回测仅模拟到期日交割，不代表真实美式提前指派或含分红总回报。
