# AGENTS Hard Rules for QuantAda

## 0) Scope
This file defines non-negotiable engineering rules for all coding agents working in this repo.
If a proposed change conflicts with these rules, reject or redesign it.

## 0.5) Documentation Hierarchy
1. `docs/specs/*` is the formalized repository spec layer for agent-facing development.
2. `agent_prompts/*` is the code-generation template layer; it is not the primary contract source.
3. Source code + tests remain the final reality check.
4. If docs/specs, prompts, and code diverge:
- align behavior to current code/tests first
- then update `docs/specs/*` and `agent_prompts/*` in the same change

## 0.6) 公开仓库信息边界（硬性）
本仓库推送到公开 GitHub（`github.com/SUTFutureCoder/QuantAda`），**一切被 git 跟踪的文件都是公开面**。
框架代码可以公开，研究结论不可以。

1. 禁止写入任何被跟踪文件的内容：
- 回测研究结论、因子有效性、参数搜索的胜负结果、样本内/样本外收益与回撤数字；
- 实盘或私有策略的参数组、信号公式、选股池规则、买卖阈值、择时规则；
- 客户/私有项目的数据、标的清单、成交额与容量测算、失败方向的复盘细节。
2. 允许写入的内容：框架契约、接口定义、模块职责、工作流机制、评分公式的通用说明。
描述机制时不得附带具体策略的调优数值或实测收益。
3. 研究结论的唯一落盘位置是 `.data/research/`（已 gitignore）或私有策略仓库；
写给后续 agent 看的研究备忘放 `.data/research/notes/`，不要放 `docs/specs/`。
4. 提交前自查（任一为"是"就不能提交）：
- 这份内容会不会告诉别人该买什么、什么时候买、买多少？
- 里面的数字能不能反推出一个可交易的参数组？
- 它是不是「我跑了 X 得出 Y 有效/无效」的叙述，而不是「X 接口如何工作」的说明？
5. 已有违规要就地清理：把内容从被跟踪文件移到 `.data/research/notes/` 并删除原文件；
若已进入 git 历史，需在提交说明中报告，由人决定是否重写历史。

## 1) Core Principles (Non-Negotiable)
1. High Self-Healing First
- Prefer recovery over perfection: reconnect, retry, reconcile, alarm.
- Runtime failures must degrade safely and continue when possible.

2. Stateless First
- Broker reality is source of truth.
- Live correctness must come from broker reality plus short-lived reconciliation/health flags only; do not persist trade intent as state.
- Do NOT introduce cross-K intent memory queues for buy retry or deferred execution.
- Do NOT reintroduce old deferred/buffered mechanisms.

3. Minimal Change First
- Implement the smallest effective fix.
- Avoid adding new switches/knobs unless required by clear operational need.
- Prefer local, targeted edits over broad refactors.
- Configuration boundary: do not add module-local, broker-specific, one-off, or compatibility settings merely to create another configuration namespace. Keep defaults in the responsible module and list each responsibility module explicitly in `config.py`; the facade may use one-line `import *` exports to keep the user-facing surface compact. `run.py --config` should accept all uppercase keys currently flattened by that facade without a second restrictive allowlist; unknown names still warn and are ignored. New settings must update the specs and tests together. Local exceptions are acceptable for personal or small-scope use when their scope and rationale are documented; do not add abstractions for theoretical uniformity without practical benefit.

4. File Responsibility / Cohesion First
- Keep each file centered on its primary runtime responsibility.
- Large orchestration modules must not absorb cross-cutting utilities such as terminal tee, log path persistence, command formatting, or file IO helpers when a focused module can own them.
- Optimizer code should own search orchestration, objective evaluation, study lifecycle, and training/reporting flow; runtime logging utilities belong in dedicated modules.
- Base classes should expose contracts and stable public entrypoints only; implementation mechanics such as caches, terminal tee, command construction, or report formatting belong in focused common/runtime modules.
- If a base class needs a thin public method for strategy/broker authors, keep the method as an API adapter and move the mechanical implementation behind that API into the focused module.
- When a change adds non-core behavior to an already broad file, first look for a small focused extraction instead of adding more incidental logic.

5. Execution Discipline
- Keep behavior deterministic and auditable.
- Standard `run.py` may map same-named environment variables to flattened configuration keys, but tests must set `QUANTADA_TEST_MODE=1`; test mode must not inherit live Broker endpoints, trading credentials, Webhooks, or external notification settings.
- No agent may start live trading, submit orders, enable real Broker connections, or send external IM notifications during tests or diagnostics unless the user explicitly authorizes that exact action in the current task.
- Follow existing execution semantics consistently (sellability guard, immediate downgrade retry, daily cleanup policy).
- Live-only execution guards such as pending-order waits, rolling buys, cash settlement waits, broker sync, and realtime pending-order queries must not run in backtests. Backtests must assume planned orders execute synchronously and remain fast.
- Any new execution-path logic must preserve this split at the call boundary: live may poll, reconcile, or wait only within a bounded current-run scope; backtests and optimizations must remain in-memory, synchronous, and non-blocking.

6. Anti-Abstraction Discipline
- Do not introduce a new helper method, wrapper, mixin, bridge, or base-class API unless it clearly pays rent now.
- If logic has only one call site, prefer keeping it local unless extraction materially improves correctness, testability, or readability.
- Do not add thin pass-through wrappers that merely rename or forward a single call without reducing real complexity.
- Do not move strategy-specific or broker-specific behavior into `base_*` classes unless at least two concrete implementations already need the same stable contract.
- Prefer deleting obsolete compatibility layers over keeping two ways to do the same thing.
- When touching a bloated base class, prefer shrinking or localizing logic instead of adding one more abstraction on top.

7. 通用包与券商边界
- `common/` 及其子包只能放置与具体券商、SDK、账户路由和市场协议无关的通用框架能力。
- 禁止在 `common/` 下新增 `futu_*`、`ib_*`、`gm_*` 等券商绑定模块，也禁止通用工具直接导入券商 adapter、Provider 或 SDK。
- 期权链、Greeks、现金义务、生命周期和订单效果等跨券商纯计算工具统一放在 `common/options/`，通过参数、协议或可注入函数适配数据源；Futu/IBKR 特有代码留在对应 `data_providers/` 或 `live_trader/adapters/`。
- 若某个工具只服务一个券商，必须放在该券商责任模块或其聚焦子包，不得借 `common/` 建立隐藏的第二配置或状态边界。

## 2) Architecture Contracts (Must Follow)
1. Respect base interfaces and contracts:
- `live_trader/adapters/base_broker.py`
- `strategies/base_strategy.py`
- `stock_selectors/base_selector.py`
- `risk_controls/base_risk_control.py`
- When touching related module types, also respect:
  - `data_providers/base_provider.py`
  - `alarms/base_alarm.py`
  - `recorders/base_recorder.py`

2. Live adapter module contract:
- Each `live_trader/adapters/*_broker.py` loaded by `LiveTrader` must expose a `BaseLiveBroker` subclass.
- `LiveTrader` selects historical data through `data_providers.DataManager`; adapter modules must not define or duplicate a `BaseDataProvider` bridge.
- Order proxy runtime contract must satisfy not only `BaseOrderProxy` abstract methods, but also current engine expectations such as `status`, `executed`, `data`, and `is_accepted()`.

3. Strategy-side execution contract:
- Current equal-weight rebalance API is `BaseStrategy.execute_rebalance(target_symbols, top_k, rebalance_threshold)`.
- `target_symbols` should be a list of data objects, not weight dicts or raw symbol strings.
- Prefer iterating `self.broker.datas` directly in trading loops unless a strategy explicitly needs a narrower local list.

4. Broker-side hard constraints:
- Pending orders contract includes `id` in `get_pending_orders`.
- Implement `cancel_pending_order(order_id)` with safe failure behavior (False instead of crash).
- No local fake cash/position as long-lived source of truth.
- If a live adapter cannot trust the current pending-order snapshot, it must expose that as a transient health flag rather than returning a silent empty truth. Backtest adapters must not rely on live pending-order state.

5. Order-state semantics:
- Rejected BUY: immediate same-bar downgrade retry path is preferred.
- Multi-symbol retries must be independent.
- A-share/T+1 markets must use sellable semantics, not total position only.

6. Live self-healing baseline:
- Do not regress multi-risk chaining, live-refresh completeness gate, empty-data recovery, stale `strategy.order` auto-clear, or schedule prewarm paths without explicit failure evidence and tests.

7. Overnight pending order policy:
- Live run performs overnight cleanup before refresh unless `KEEP_OVERNIGHT_ORDERS=True`.
- Cleanup may retry; failures must be logged and alarmed.

## 3) Forbidden Patterns
- Reintroducing `_deferred_orders`, `_buffered_rejected_retries`, or similar queue replay design.
- Persisting stale intent to force next-day replay of prior-day buy decisions.
- Expanding state machines without explicit failure evidence and tests.
- Do not add a second configuration namespace for a single caller, temporary workaround, or compatibility alias. When a runtime setting belongs in a responsibility module, keep its safe default there and expose it through the existing explicit `config.py` import group; `run.py` must not add a duplicate per-key allowlist.
- Adding base-class methods, config knobs, or compatibility shims for a single current caller or one-off scenario.
- Extracting one-use local logic into named helpers or wrapper classes without a concrete second use case.

## 4) Fast-Generation Workflow (Mandatory)
When user asks for rapid code generation or new module scaffolding, agents must follow this order:
1. Read relevant `docs/specs/*` first.
2. Then read relevant `agent_prompts/*` (broker/strategy/debug_fix/etc.).
3. Then read corresponding base class interface(s) and loader/runtime contracts.
4. Generate code strictly against spec + prompt + base/runtime contracts.
5. If spec/prompt and code diverge, align to current code/tests, then update `docs/specs/*` and `agent_prompts/*` in same change.

## 5) Testing and Verification Discipline
1. Every behavioral change must include focused tests or updated assertions.
2. Changes touching execution, pending orders, cash/position reconciliation, or scheduling must include both live-path assertions and backtest/optimization fast-path assertions when feasible.
3. Always run targeted tests first, then run broader regression when feasible.
4. Report what was validated and what was not validated.

## 5.5) Python 版本兼容（硬性要求）
生产服务器可能运行 Python 3.9 等低版本；开发机和 CI 可以更高，但仓库内全部代码（含 tests）必须能在 3.9 上导入和运行。高版本写法在开发机上不会报错，只会在服务器启动时崩溃（例如 `def f() -> time | None` 让 run.py 导入即抛 TypeError）。
1. 注解中使用 `X | Y` / `X | None` 的文件，必须在文件开头（模块 docstring 之后）写 `from __future__ import annotations`；否则改用 `Optional[X]` / `Union[X, Y]`。
2. 运行时求值的位置不得使用 `X | Y`：`isinstance`/`issubclass` 用元组，类型别名赋值、`cast`、`typing.get_type_hints` 依赖的注解用 `Union`/`Optional`。
3. 禁止 3.10+ 语法：`match`/`case`、带括号的多重 `with (...)`。
4. 禁止 3.10+ 标准库：`zip(strict=)`、`@dataclass(slots=/kw_only=)`、`itertools.pairwise`、`int.bit_count()`、`typing` 中的 `ParamSpec`/`TypeAlias`/`Concatenate`/`TypeGuard`/`Self`/`Never`/`LiteralString`/`Required`/`NotRequired`/`Unpack`、`datetime.UTC`、`tomllib`、`ExceptionGroup`/`except*`、`asyncio.TaskGroup`/`asyncio.timeout`。需要时用 `typing_extensions` 或手写等价实现。
5. 3.9 已支持、可以使用：内置泛型注解（`list[str]`、`dict[str, int]`）、`zoneinfo`、`str.removeprefix/removesuffix`、`dict` 合并运算 `|`。
6. `tests/test_python39_compat.py` 用 AST 扫描强制执行上述规则；新增违规会让 CI 失败。若需要新的 3.10+ 依赖或写法，必须先由人确认服务器升级，再同时修改本节与该测试。

## 6) Communication Style for Agents
- Be concise, direct, and pragmatic.
- Prioritize actionable outcomes over long theory.
- Challenge complexity creep politely; default to simpler robust design.

## 6.5) Code Comment Rules
- 代码注释和 Docstring 统一使用中文；第三方 API/协议名称、类名、方法名和标准错误文本可保留英文。
- 注释和 Docstring 的每一行最多 200 个字符，按 Unicode 字符逐个计数。中文一个字算一个字符，不按字节数或显示宽度换算。
- 该限制只约束注释和 Docstring，不限制代码行。

## 7) Decision Ownership
- AI can propose and rank with high weight.
- Final GO/HOLD/KILL decisions remain human-owned.

## 8) Training Command Defaults
- When generating `run.py` optimize or training commands, always include `--n_jobs -1` unless the user explicitly requests another value.
- Do not emit `--n_jobs 1` as a cautious default. `run.py` already defaults `--n_jobs` to `-1`; generated commands must still write `--n_jobs -1` explicitly so the command is self-contained.
- `--n_jobs -1` is the framework full-speed setting: workers = cores - max(2, ceil(0.15 * cores)). It is not permission to occupy every logical core.
- Use `--n_jobs 1` only when the user asks for single-process, or after that same run has already failed with Windows `WinError 1314` and Developer Mode is still unavailable.
