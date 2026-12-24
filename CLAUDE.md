# Trading Engine

A strategy-agnostic execution framework. It takes an arbitrary strategy, runs it identically over historical and live data, sizes it, gates it against risk limits, executes it, and reports honestly how it performed.

**Success is defined as: the system executes a strategy correctly and reports honestly whether that strategy has an edge.** Success is not defined as making money. Profitability is a property of the strategy, not the framework.

---

## Read these first, in this order

| File | What it is | When to read |
|---|---|---|
| `docs/state.md` | Current phase, recent decisions, what is blocked | Every session, first |
| `docs/trading-engine-architecture.md` | Full specification. The source of truth for what to build | Before writing any code |
| `docs/project-alignment.md` | Rationale and decision record. What was decided, what was rejected, and why | Before proposing a change to the design |
| `docs/operator-context.md` | Who is building this and how to pitch explanations | Every session |
| `docs/week-one-setup.md` | Historical record of environment setup. Not needed for ongoing work | Only if the environment breaks |

If a proposal conflicts with the architecture spec, the spec wins unless the operator explicitly changes it. Do not quietly relax a documented decision.

---

## Non-negotiables

These are design principles from the spec, restated here because they are the ones most easily violated by accident.

- **One engine, two wirings.** Backtest and live share the same orchestrator, differing only in feed, broker and clock. There is no separate backtester and no duplicated signal logic. If a change to the middle of the wiring is needed for live trading, the architecture has been violated.
- **Causality by construction.** Features are computed incrementally as bars arrive, from a bounded rolling window. Never vectorise over a complete dataframe. A component must be physically unable to see future data.
- **Strategy is a plugin behind a contract.** The engine imports no strategy module. It has no knowledge of indicators, regimes, levels or setups.
- **Risk has veto, not advice.** The risk gate can reduce or reject an order. It can never originate one. Its limits are configuration, not model outputs.
- **Determinism.** Same data, config and seed produces bit-identical output. Every run writes a manifest with commit hash, config hash, data range and seed.
- **Costs are a model, not a constant.** Spread, slippage, commission and financing come from a pluggable `CostModel`.
- **No LLM anywhere in the signal path.** Ever. Non-determinism destroys backtestability, reproducibility and falsifiability. The advisory layer in spec §13 observes and reports; it never sizes, enters, exits or changes a parameter.
- **TradingView never emits a live signal.** Research tool only. No webhooks in the trade path.
- **All datetimes are timezone-aware and UTC internally.** Never construct a naive datetime. The operator is UTC+4, the broker server is UTC+2/+3 with DST, and internal storage is UTC — three time bases, two of which shift twice a year.
- **External account constraints are configuration, never code.** The venue is a proprietary firm with externally imposed loss limits. No firm's rules — percentages, reset times, floor modes — may appear in a Python file. See spec §6.5. Changing firm must be a config edit.
- **The engine's own limits fire before the firm's.** A limit that never fires because someone else's fires first is not a limit. See §6.5.4 and Appendix C.3.
- **Never commit credentials.** This repository is public. Credentials live in `.env`, which is gitignored.

---

## Current state

**Phase: 3 — COMPLETE 2026-11-25. 3a (spread, commission) complete 2026-10-01; 3b (overnight financing) complete 2026-10-02. FTMO swap config updated to the 2026-11-17 readings (proposal (c), applied 2026-11-19). 3c.0 (bar spread is the minimum) and 3c.1 (slippage) complete 2026-11-19. 3c.2 (spread correction) complete 2026-11-23: hand figures matched, all six breaks exact. XAGUSD's earliest table and backtest is about mid-2024 (option (a), 2026-11-23; see `docs/state.md`). 3c.3 (sizer) complete 2026-11-23. 3c.4 (phase 3 exit) complete 2026-11-25: all 14 hand figures matched, all six breaks exact. Position conventions: PC.0-PC.2 complete 2026-11-25; PC.3 (stop execution, risk distance, stop-out rules) complete 2026-12-22: the operator's four stop figures matched, all thirteen breaks exact by name. PC.4a and PC.4b complete 2026-12-22; PC.4c (the restart, and whole instants before decisions) complete 2026-12-23: second-round breaks all 15 matched by name (see `docs/state.md`, "Break results, second round"). **PC.4 complete 2026-12-23.** PC.5 (exit) plan approved 2026-12-24 (PC.5a hand figures, PC.5b operator's property tests, PC.5c held breaks); PC.5a built 2026-12-24, WIP: tests skip, awaiting the operator's figures. Then orchestrator design, before phase 4.**

Last session 2026-11-17: laptop replaced and market data re-extracted, including M1 (new) and a tick sample. FTMO index history before 2021-09-15 (M1/M15) and 2021-01-22 (H1/H4) is not genuinely its timeframe; `bars_genuine_from` in `config/instruments.yaml` guards it. See `docs/state.md`.

Phase 2 exit criterion met (2026-09-30): `AlwaysLong` matched operator-computed buy-and-hold to the cent on two real XAUUSD M15 weeks, 5718.00 and 4740.00, both figures computed independently before the engine was run.

Note for any future fixture: only the 02:45-start fixture distinguishes filling at the next bar's open from filling at the deciding bar's close. In the 00:00-start fixture those two rules give the same answer, so it passes either way. A fixture must be checked for whether it can tell correct behaviour from the bug it exists to catch — see `docs/state.md`.

See `docs/state.md` for anything more recent than this line.

---

## Working agreement

**One phase at a time.** Do not begin the next phase until the current exit criterion passes. Phases and criteria are in spec §9. Phases 2 and 3 look trivial and matter most — if `AlwaysLong` does not reproduce buy-and-hold exactly, the accounting is wrong and every later result is wrong in the same invisible way.

**Do not write the property tests in `tests/properties/`.** They are hand-written by the operator by design — see spec §7.3. Tests generated from the same specification as the implementation confirm internal consistency, not correctness. If you misunderstood the spec, you would write both the bug and the test that passes it.

**The operator has no coding experience** and is reviewing your output. This is a deliberate premise, not a problem to work around.

- Define vocabulary the first time it appears. One line inline, not a lecture.
- Explain what each change does and why, in plain language, before the mechanics.
- Never say "just" or "simply".
- State what success looks like on screen after each step.
- Do not condescend about the architecture, reasoning or trade-offs — the judgement in these documents is the operator's and it is sound. The gap is vocabulary and mechanics, not thinking.

**Never edit files with PowerShell `Get-Content`/`Set-Content`.** Use the Edit tool, or a Python script that reads and writes UTF-8 explicitly. PowerShell 5.1 decodes BOM-less UTF-8 as Windows-1252 and writes UTF-8 with a BOM, so a bulk edit silently double-encodes every non-ASCII character and prepends a BOM. The result still parses, still passes its tests, and shows up only as mangled characters in a docstring.

**Never write Windows paths or other backslash text through Python string literals or shell heredocs.** Use forward slashes (`C:/trading/...`), raw strings, or the Edit tool. In an ordinary string, `\t` becomes a tab, `\r` a carriage return and `\202` a control character, so `C:\trading\data\raw` is silently garbled. This happened to the state.md recovery note on 2026-11-24 (fixed in 09d1c2a). **After any scripted edit to a doc, check the file for tabs, carriage returns and control characters before committing.**

**Running the tests (operator, 2026-12-23).**
- Quick run, while working: `uv run pytest` -- leaves out `requires_mt5` and the `slow`
  exhaustive restart loops (under a minute).
- Full run: `uv run pytest -m "not requires_mt5"` -- includes the `slow` loops (about six
  minutes). **Every commit that completes a step needs the full run.**

**When claiming a test passes, be prepared to show it failing.** A test that has never failed may be testing nothing. "Show me this test failing when the thing it checks is broken" is a standing question.

**At the end of a session,** write the session's decisions into `docs/state.md`: current phase, what was decided and why, what is blocked, what is next. Ten lines.

---

## Environment

| Thing | Value |
|---|---|
| OS | Windows, native (not WSL — `MetaTrader5` needs a Windows named pipe) |
| Python | 3.11 |
| Dependencies | `uv`. Run commands as `uv run <command>` |
| Repo root | `C:\trading\engine` |
| Market data | `C:\trading\data` — outside the repo, deliberately |
| Logs and state | `C:\trading\runtime` — outside the repo, deliberately |
| Private strategies | `C:\trading\private`, installed as a package, loaded by import string from config |
| Venue | Proprietary firm evaluation on MT5. Both FundedNext and FTMO profiles built; firm choice deferred to phase 7. FundedNext bars automation at $50k and above |

`data\` and `runtime\` sit outside the repository so that `git clean -xdf` cannot destroy historical data or persisted risk state.

**Market data lives outside the repo, so GitHub holds no copy of it. Back it up to Google Drive, in a new dated folder (`G:\My Drive\trading-data-backup\<date>`), after every extraction, and compare file count and total size at both ends.** Learned 2026-11-17, when a laptop replacement lost it.

`MetaTrader5` is an optional dependency with a `sys_platform == 'win32'` marker so that CI on Linux is unaffected. Tests touching it are marked `requires_mt5` and skipped by default.

---

## Conventions

- Line endings are LF, enforced by `.gitattributes`. CI runs on Linux.
- Prices and quantities are `Decimal`, not float.
- Structured logging, one JSON object per event, append-only JSONL.
- Rejections are logged as fully as executions. The trades the system declined are as informative as the ones it took.
- Expected fill price is recorded alongside realised fill price, always.
- Time zones in play: operator UTC+4, broker server UTC+2/+3 with DST, internal UTC, and the firm's accounting-day boundary in its own timezone with DST. Four bases. Store timezones as IANA names and let the library handle DST — never by arithmetic.
