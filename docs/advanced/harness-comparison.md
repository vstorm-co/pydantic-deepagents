# Harness comparison: Todo, Summarization and Shields

pydantic-deep builds three features on Vstorm libraries. [Pydantic AI Harness](https://pydantic.dev/docs/ai/harness/) and Pydantic AI core now offer counterparts to each:

| pydantic-deep feature | Library today | Harness / core counterpart |
|---|---|---|
| Task list (`include_todo`) | [`pydantic-ai-todo`](https://github.com/vstorm-co/pydantic-ai-todo) | Harness `Planning` |
| Context manager (`context_manager`) | [`summarization-pydantic-ai`](https://github.com/vstorm-co/summarization-pydantic-ai) | Harness `compaction` and core `CompactionThreshold` / `NativeCompaction` |
| Cost tracking (`cost_tracking`) and guard exceptions | [`pydantic-ai-shields`](https://github.com/vstorm-co/pydantic-ai-shields) | Harness `guardrails` and `SpendLimits` |

This page maps behavior on both sides and the code in pydantic-deep and its apps that depends on the current libraries. It ends with the smallest migration candidates. It reports on the current state and doesn't migrate anything.

The comparison covers these versions:

- pydantic-deep 0.4.2
- pydantic-ai-todo 0.2.7
- summarization-pydantic-ai 0.1.11
- pydantic-ai-shields 0.3.4
- Pydantic AI Harness 0.81 and Pydantic AI 2.81. Harness 0.81 pins Pydantic AI 2.81.

## Todo vs Planning

The Planning README says it incorporates `pydantic-ai-todo`'s task-list features and supersedes it, and it lists a tool-rename table for migrating.

| | `pydantic-ai-todo` | Harness `Planning` |
|---|---|---|
| Item | `Todo`: `id`, `content`, `active_form` (required), `parent_id`, `depends_on` | `PlanItem`: same fields, `active_form` optional |
| Statuses | `pending`, `in_progress`, `completed`, `blocked` | adds `cancelled`; `blocked` only with subtasks on |
| Hierarchy | subtasks and dependencies with `enable_subtasks=True`; cycle detection | same, and a step stays blocked until its prerequisites are done |
| Persistence | sync `TodoStorageProtocol` (a `todos` property); async memory / Postgres / Redis storages; `create_storage(backend=...)` from a connection string | async `PlanStore`: memory, SQLite, Postgres, Redis (you pass the pool or client); `store_resolver` per run; journaled under durable execution |
| Default lifetime | whatever the storage holds; pydantic-deep keeps it on `DeepAgentDeps.todos` | a fresh in-memory plan per run unless a store is given |
| Events | `TodoEventEmitter` callbacks with a timestamp, emitted only by the async storages | typed `PlanCreated` / `Updated` / `StatusChanged` / `Completed` / `Deleted` run events through `agent.on_event`, no timestamp |
| Tools | `write_todos`, `read_todos`, `add_todo`, `update_todo_status(es)`, `remove_todo`, `add_subtask`, `set_dependency`, `get_available_tasks` | `write_plan`, `read_plan`, `add_task`, `update_task_status(es)`, `remove_task`; the subtask tools keep their names |
| Context | static instructions, or the live list with `include_current_todos=True` | each change returns the plan in a `<plan_reminder>`; the plan is re-added after compaction when the model can no longer see it |
| Sharing | none built in | a shared store or `store_resolver`; `SubAgents.shared_capabilities` |

pydantic-deep uses the sync storage only, through `_DepsTodoProxy`, so it emits no todo events today. With `share_todos=True` a subagent's writes don't reach the parent ([#273](https://github.com/vstorm-co/pydantic-deepagents/issues/273)).

### What depends on `pydantic-ai-todo`

- **Wiring.** `_DepsTodoProxy` and `_TodoProxyBinder` in `pydantic_deep/agent.py` bind the toolset to each run's `deps.todos`. Tool search keeps the toolset id `deep-todo` loaded.
- **Public API.** The `Todo` and `TodoToolset` exports, `DeepAgentDeps.todos: list[Todo]` and `DeepAgentDeps.get_todo_prompt()`.
- **Prompts.** `TODO_SYSTEM_PROMPT` and the todo tool names written into the subagent and base prompts.
- **CLI.** The tool-call widget hides the todo tool names by string, and the todo panel knows three statuses. The panel is never filled today ([#274](https://github.com/vstorm-co/pydantic-deepagents/issues/274)).
- **DeepResearch.**
  - The server parses the `write_todos`, `add_todo`, `update_todo_status` and `remove_todo` arguments, and reads the new id from the `add_todo` result text with a regex.
  - The frontend hides the same tool names.
  - Its prompts use the old tool names and `t1`-style ids.
- **Teams.** `SharedTodoList` (claiming, assignment, `blocked_by`) is pydantic-deep's own code. Planning has no claim or assignment, so teams don't move.

## Summarization vs compaction

| | `summarization-pydantic-ai` | Harness `compaction` / core |
|---|---|---|
| Summary | free-form prompt over a flattened `User:` / `Assistant:` transcript, tool returns cut to 500 characters | sectioned prompt (intent, decisions, artifacts, state, next steps, open questions) over an escaped XML transcript |
| Long histories | only the last ~16,000 characters reach the summarizer ([summarization-pydantic-ai#47](https://github.com/vstorm-co/summarization-pydantic-ai/issues/47)) | summarized in chunks |
| Rolling summaries | the previous summary is a user message that gets summarized again | `incremental=True` passes the previous summary back to update it |
| Trimming without an LLM | `SlidingWindowProcessor` / `SlidingWindowCapability` | `SlidingWindowCompaction`, which leaves a "left out N messages" note |
| Summarizer model | a fixed model; pydantic-deep passes `summarization_model` or the main model | `model=None` uses the model the request goes to, with the run's data-handling settings |
| Provider compaction | none | core `NativeCompaction` (OpenAI and Anthropic server-side compaction) |
| Trigger | messages, tokens or a fraction; `ContextManagerCapability` fires at 0.9 | core `CompactionThreshold` (fraction or tokens, default 0.85); compact-and-retry on a context-overflow error |
| Context window | detected from genai-prices, falling back to 200K. Detection never succeeds today ([summarization-pydantic-ai#48](https://github.com/vstorm-co/summarization-pydantic-ai/issues/48)) | `Model.context_window`, then genai-prices, then 200K |
| Token count | characters / 4 | provider-reported usage, plus an estimate for newer messages |
| Retention record | none | `CompactionRecord` on `result.compactions`, with what was replaced or summarized |
| Events | sync callbacks: `on_usage_update(pct, current, max)`, `on_before_compress`, `on_after_compress` (whose returned string is injected after compression) | `CompactionStartEvent` (cancellable), `CompactionEndEvent`; `ContextUsageMeasuredEvent` from `ReportContextUsage` |
| Manual compaction | `compact_conversation(focus)` tool and `compact()` | `CompactOnRequest` (`compact_context(focus)`) and `compact_now()` |
| More strategies | none | `TieredCompaction`, `FallbackCompaction`, `ClearToolResults`, `PruneToolResults`, pinning |

Only the summarization library has three things here:

- message-count triggers,
- the string returned from `on_after_compress`, which is injected after compression,
- plain synchronous callbacks.

### What depends on `summarization-pydantic-ai`

- **Wiring.** `_build_context_capabilities` in `pydantic_deep/agent.py`. It reads the private `ContextManagerCapability._resolved_max_tokens` once, when it builds the limit warner.
- **Types and exports.** `DeepAgentDeps.context_middleware: ContextManagerCapability`, plus the public `create_summarization_processor`, `create_sliding_window_processor` and the processor classes.
- **CLI.**
  - `/compact` finds the capability by class name and calls `.compact()`.
  - The TUI turns `on_context_update(pct, current, max)` into its context gauge and the 90% warning.
  - `/context` assumes 200K.
- **History archive.** The search tool reads a `messages.json`. Its docstring credits the context middleware with writing it, but only the CLI's session persistence does.

## Shields vs guardrails and spend limits

pydantic-deep uses only `CostTracking`, `CostInfo` and the exception classes from shields. None of the guard capabilities (`PromptInjection`, `PiiDetector`, `SecretRedaction`, `BlockedKeywords`, `NoRefusals`, `ToolGuard`) is wired into `create_deep_agent`. They are only re-exported for users.

| | `pydantic-ai-shields` | Harness `guardrails` / `SpendLimits` |
|---|---|---|
| Input guard | `before_run`, on the prompt | first model request, innermost in `wrap_model_request` |
| Output guard | `after_run`, on `str(result.output)` | `after_output_process`, outermost |
| Tool guard | hides tools; approval callback before a tool runs | checks arguments before and results after a tool runs |
| Order | order of the capability list; each guard is separate | chained in order: `replace` hands the new value on, `block` or `retry` ends the chain; stacked tool guards check arguments first-to-last and results last-to-first |
| Parallel | `AsyncGuardrail(concurrent)` waits for the whole run, then raises | `parallel=True` cancels the model request on block |
| Streaming | not screened | `StreamGuardrail` holds each streamed part until decided |
| On block | raises `InputBlocked`, `OutputBlocked` or `ToolBlocked`, and the run ends | input: the refusal becomes the response; output: `OutputBlocked` or a retry; tool: the refusal becomes the tool result and the run continues |
| Pricing | genai-prices on the run's summed tokens, no cache tokens | cache-aware cost per response (`ModelResponse.cost()`), optional price override; failed fallback attempts are charged |
| Totals | per instance, adding up over runs; `on_cost_update(CostInfo)` with run and cumulative numbers | budgets by window (`run`, `conversation`, `day`, `month`, `total`) and scope; memory, Redis or Postgres stores; `SpendRecordedEvent` |
| Budget check | before and after a run; `BudgetExceededError` | before every request; `SpendLimitExceeded`, a `UsageLimitExceeded` |
| Related | none | `UsageLimits.cost_limit` (core), `ToolBudgets`, `WrapUpAtLimits`, `ReportRemainingBudget`, `DetectLoops`, `Permissions` |

The Harness guardrail exceptions use the same names and hierarchy as the shields ones: `GuardrailError`, `InputBlocked`, `OutputBlocked`, `ToolBlocked`.

### What depends on `pydantic-ai-shields`

- **Forking.** Live branches are the tightest coupling.
  - `_PerBranchCostTracking` subclasses `CostTracking` and overrides `for_run` to give each branch its own totals.
  - The parent's tracker is found with `isinstance` among the agent's capabilities.
  - `BudgetWatcher` and `AggregateBudgetWatcher` are `on_cost_update` callbacks that read `CostInfo.total_cost_usd` and cancel branches.
  - The coordinator reads `.total_cost`. Branch budgets add up across a branch's turns.
- **Public API.** The `CostTracking`, `CostInfo`, `BudgetExceededError`, `InputBlocked`, `OutputBlocked` and `ToolBlocked` re-exports, the `cost_tracking` and `cost_budget_usd` parameters, and the matching agent-spec fields.
- **CLI.** The TUI reads `run_cost_usd`, `total_cost_usd`, `total_request_tokens` and `total_response_tokens` from `CostInfo`, and `/cost` uses `cost_known`.

Nothing in pydantic-deep or its apps catches a shields exception.

## Migration candidates, smallest first

Each step can ship on its own.

1. **Guard exceptions.**
   - **Change:** re-export Harness `GuardrailError`, `InputBlocked`, `OutputBlocked` and `ToolBlocked`.
   - **Why it's small:** nothing in pydantic-deep raises or catches them.
   - **Watch out for:** `ToolBlocked.reason` defaults to `None` in Harness and to `""` in shields.
2. **Cost tracking for agents without forking.**
   - **Change:** replace `CostTracking(budget_usd=...)` with `SpendLimits(budgets=[Budget(usd=..., window="conversation")])`.
   - **Work needed:** an adapter from `SpendRecordedEvent` to the TUI's `CostInfo` fields and to the `on_cost_update` callback.
   - **Behavior change:** budgets are then checked before each request instead of before and after a run.
3. **Context manager.**
   - **Change:** replace `ContextManagerCapability` and `LimitWarnerCapability` with core `CompactionThreshold` plus Harness `SummarizingCompaction(model=summarization_model)`, `CompactOnRequest`, `WarnNearLimits` and `ReportContextUsage`. This also fixes [summarization-pydantic-ai#47](https://github.com/vstorm-co/summarization-pydantic-ai/issues/47) and [#48](https://github.com/vstorm-co/summarization-pydantic-ai/issues/48).
   - **Work needed:**
     - adapters from `on_context_update` and the two compress callbacks to the compaction and context-usage events,
     - `/compact` rewritten on `compact_now()`,
     - a new type for `DeepAgentDeps.context_middleware`,
     - a decision on keeping the summarization exports.
   - **Requires:** Pydantic AI 2.81, because Harness 0.81 pins it.
4. **Todo to Planning, last.**
   - **Breaking changes:** the public `Todo` type, `DeepAgentDeps.todos`, `TodoToolset` and the tool names.
   - **Work needed:**
     - a `PlanStore` adapter over `deps.todos` that updates the list in place, which would also fix [#273](https://github.com/vstorm-co/pydantic-deepagents/issues/273),
     - prompt changes,
     - CLI changes,
     - a rewrite of DeepResearch's todo mirroring on `Plan*Event`.

## Behaviors and consumers that need the existing libraries

These have no counterpart in Harness or core today, so they keep the current library until one exists or pydantic-deep reimplements them:

- **Per-branch budgets in Live Run Forking.** They depend on `CostTracking.for_run`, cumulative per-instance totals and `CostInfo.total_cost_usd` in the watchers. `SpendLimits` with `window="run"` would reset a branch's budget at every turn.
- **Team task lists.** `SharedTodoList` claiming and assignment.
- **Message-count compression triggers** and the string returned from `on_after_compress`, if callers rely on them.
- **Synchronous callbacks.** Callers that pass `on_context_update` or `on_cost_update`, CLI and agent spec included, get those numbers from callbacks rather than run events.
- **The shields guard capabilities exported to users.** Regex `PromptInjection` and `NoRefusals`, and `PiiDetector` in log-only mode, have no direct Harness equivalent. Harness `PromptInjectionDefender` instead screens tool results with a classifier.
- **The todo-tool and DeepResearch contracts.** Tool names, the `Todo` type and the `add_todo` result text.
