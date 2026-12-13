# Hermes Runtime Shell — Investigation Pass and Integration Decision

Status: **proposal, not yet accepted.** No code has been changed.
Verified against: this repo at `1b15027` (working tree dirty, see §9) and
Hermes at `bf0203a794` (`v0.22.5`) in `~/.hermes/hermes-agent`.

This document is the basal pass: what is true, what we decided, why the
rejected options are rejected, and what the implementation would touch. It
does not authorize implementation by itself — §10 lists the questions that
still need a human answer.

---

## 0. Decision at a glance

| # | Question | Decision |
|---|---|---|
| D1 | Where does Hermes run? | Same docker-compose stack as the runtime, on its own network, beside Redis. No VPS move, no tunnel. |
| D2 | How is Hermes installed? | Base-image composition: `FROM nousresearch/hermes-agent:<pin>`. No fork, no vendoring, no pip into the repo venv. |
| D3 | Native tools or MCP? | Four native tools registered by an in-image plugin. **MCP is not built in v1.** |
| D4 | Which toolsets? | An explicit list set through `platform_toolsets.telegram`, not the `hermes-telegram` bundle. |
| D5 | Do we edit Hermes' built-in toolsets? | We add, subtract, and select. We do **not** patch built-in toolset contents — no fork is needed for what was asked. |
| D6 | Shell and code execution? | Yes: `terminal` + `code_execution`. The read-only guarantee is moved to the Redis ACL and the network, not the tool list. |
| D7 | Which model? | MiniMax, reusing the credential the runtime already uses. No new vendor. |
| D8 | How does Telegram work? | The gateway runs in the same container and owns the bot token. Data presentation rides the `MEDIA:` marker. |
| D9 | Does it ever see raw evidence? | No. Normalisations only. Raw, governance, telemetry, inference, agent-memory, poller, heartbeat families are closed by name. |
| D10 | CodeAct / NOOA-style interpretation? | Yes, but over `terminal` + the repo's Python API, not over `execute_code`'s sandbox — see §6.4. |

---

## 1. What was verified

Everything below was read in the two checkouts. Citations are
`path:line` relative to the repo named in the column.

### 1.1 Hermes side

| Fact | Evidence |
|---|---|
| Distribution is a Dockerfile + compose, published as `nousresearch/hermes-agent` on Docker Hub. The digest is not pinned anywhere upstream. | `.github/workflows/docker.yml:65`, `scripts/releases/docker.py:18`, `docker-compose.windows.yml:14` |
| Image entrypoint is `docker/entrypoint-dispatch.sh`; `/init` (s6-overlay) must stay PID 1. Overriding `entrypoint` breaks supervision. | `Dockerfile:543`, `docker/entrypoint-dispatch.sh:17-26` |
| `HERMES_HOME=/opt/data`, declared as a `VOLUME`; code and venv live in immutable `/opt/hermes`. | `Dockerfile:462`, `Dockerfile:509` |
| Runs as non-root `hermes`, UID 10000; services drop privileges via `s6-setuidgid`. | `Dockerfile:176`, `Dockerfile:386-389` |
| One gateway process per host; per-profile gateways are s6 slots `gateway-<profile>`, re-created at boot. | `hermes_cli/service_manager.py:228`, `hermes_cli/container_boot.py:87` |
| A bare `gateway run` is upgraded to the supervised s6 longrun automatically. | `hermes_cli/gateway.py:4919-4930` |
| `cont-init.d` is the supported injection point for boot-time profile work. | `Dockerfile:436-441` |
| Telegram is a platform plugin gated on `TELEGRAM_BOT_TOKEN`; disabling the env var disables the surface. | `plugins/platforms/telegram/plugin.yaml:9-13`, `gateway/config.py:398-405` |
| `config.yaml` keys we depend on: `terminal.backend: local`, `agent.coding_context: auto`, `skills.external_dirs: []`, `skills.auto_load: []`, `tool_output.max_bytes: 50000`, `agent.environment_probe: true`. | `hermes_cli/config_defaults.py:298,205,1463,1477,569,192` |
| `toolsets:` at the top level is **legacy**; the live control is `platform_toolsets.<platform>`. | `config_defaults.py:42`, `hermes_cli/tools_config.py:578-588` |
| `disabled_toolsets` is subtracted **last, at tool granularity**, so it strips a tool even from a composite that re-enables it. | `model_tools.py:332-337` |
| Plugins register tools with `register_tool(name, toolset, schema, handler, …, override=False)`; `override=True` replaces a same-named built-in and needs `plugins.entries.<id>.allow_tool_override: true`. | `hermes_cli/plugins.py:462-500` |
| A plugin can put a tool **inside an existing built-in toolset** — `get_toolset()` unions static tools with registry-registered ones. | `toolsets.py:298-306` |
| There is **no** `register_toolset` and **no** hook to change a built-in toolset's `description`/`includes`. A plugin toolset is implicit in the `toolset=` argument. | `hermes_cli/plugins.py:2170-2197` |
| The system prompt is three ordered tiers; SOUL.md is identity slot #1; project context is first-found-wins, one type only. | `agent/system_prompt.py:736-799`, `agent/prompt_builder.py:1540-1561`, `:1748-1778` |
| The only prompt *append* hooks are `register_system_prompt_section` (4 000 chars/section, 8 000 total, `after_memory` only), `agent.coding_instructions`, `agent.environment_hint`. There is no `system_prompt_append`/`prompt_overrides`. | `hermes_cli/plugins.py:967-992`, `plugins_dispatch.py:79-83`, `config_defaults.py:209,198` |
| `agent.coding_context: auto` is prompt-only. The toolset collapse and skill demotion happen under `focus`, not `auto`. | `agent/coding_context.py:262-277,328-334` |
| `execute_code` exists as the `code_execution` toolset, but its sandbox may only call a fixed allow-list: `web_search, web_extract, read_file, write_file, search_files, patch, terminal`. Plugin tools are **not** callable inside it. | `tools/code_execution_tool.py:43-45` |
| Telegram can deliver generated images/files through a **`MEDIA:<path>`** plain-text marker, dispatched by extension. `MEDIA:` inside code fences, quotes, or JSON is deliberately not delivered. | `gateway/platforms/base.py:3268-3283`, `gateway/run_turn.py:602-608`, `plugins/platforms/telegram/adapter.py:5383` |
| The environment-probe prompt line only fires for the `local` terminal backend. | `tools/env_probe.py:36-39` |
| Model provider `minimax` reads `MINIMAX_API_KEY`; base URLs `https://api.minimax.io/v1` (chat) and `/anthropic`. | `hermes_cli/auth.py:202`, `evals/reasoning_replay/harness.py:48` |

### 1.2 Runtime side (this repo)

| Fact | Evidence |
|---|---|
| `NAMESPACES` is the single declaration of every Redis key family — id, template, kind, writer, contract, retention — and both substrate and analysis families are written out **explicitly**, not discovered. | `market_service/runtime/redis_store.py:389`, `:342-380`, `:146-158` |
| Because of that, an external surface inventory can be derived from `NAMESPACES` with **no worker imports**. The current inventory reader is the only heavy path and it is a lazy import we can drop. | `read_paths.py:96-102` |
| `read_paths` is stdlib at module level; `redis_store` needs only `redis.asyncio` plus stdlib `contracts`/`scope`. `contracts.py` imports are `json/math/uuid/dataclasses/datetime/typing`. | `read_paths.py:18-22`, `redis_store.py:9-21`, `contracts.py:9-14` |
| The interaction-plane package is import-light: `stores.py` and `control.py` import only `os`/`typing`; `config` and `redis_store` are imported inside functions. | `interaction_plane/stores.py:9-10,20-31` |
| The response envelope already exists and is enforced: `{tool, status, reason, data, null_fields, budget_receipt}` with segment roofs and list caps. | `interaction_plane/parsing.py:116-141`, `budgets.py:27-53` |
| Null discipline is already codified: `None` never zero-substitutes; `null_fields` names every absent path. | `parsing.py:42-57`, `read_paths.py:156-179` |
| The stack is compose-only: redis, postgres, db-init, poller, microstructure-capture, ooagent, calculation, analysis. No Hermes service, no MCP server in-tree. | `docker-compose.yml` |
| Redis runs **with no password and no ACL**, with `allkeys-lru` eviction, port published only to `127.0.0.1:6379`. Anything that can reach it can write the runtime's state. | `docker-redis/redis-entrypoint.sh`, `docker-compose.yml:28` |
| Redis is `redis:7.4-alpine`, so ACL users are available. | `docker-redis/Dockerfile:1` |
| Identity authority is already singular: `SOLUSDT` on `futures`. | `market_service/runtime/scope.py:22-40` |
| No MCP **server** exists in this repo; the only MCP code is a CryptoQuant **client**. | `market_service/clients/cryptoquant.py` |
| `.env` is gitignored, but it is present on disk at the repo root and holds the Postgres password and the model key. | `.gitignore:6`, `.env` |

---

## 2. D1 — Topology: in the stack, on its own network

```
                         docker compose (host: Mac)
 ┌──────────────────────────────────────────────────────────────────────┐
 │                                                                      │
 │   default network                    substrate-read network          │
 │   ┌────────────┐  ┌──────────────┐   ┌────────────┐  ┌────────────┐  │
 │   │  postgres  │  │ calculation  │   │   redis    │  │  hermes    │  │
 │   │  :5432     │  │ :8041        │   │  :6379     │  │  gateway   │  │
 │   └────────────┘  └──────────────┘   └─────┬──────┘  └─────┬──────┘  │
 │   ┌────────────┐  ┌──────────────┐         │               │         │
 │   │  analysis  │  │   poller     │         └───────────────┘         │
 │   │  :8042     │  │              │        (ACL user: read-only)       │
 │   └────────────┘  └──────────────┘                                   │
 │                                                                      │
 └──────────────────────────────────────────────────────────────────────┘
          hermes egress: model provider + Telegram only (no Docker
          socket, no host mount, no DATABASE_URL, repo not mounted)
```

`redis` joins **both** networks. `hermes` joins **only** `substrate-read`.
This is the whole isolation story: `hermes` cannot resolve `postgres`,
`calculation`, `analysis`, or `poller`, and there is nothing in its
environment that would let it try.

Rejected:

- **Move the stack to the VPS.** Buys nothing for this feature and moves a
  working data plane. The Telegram connector is outbound long-poll, so a
  Mac behind NAT is not a problem.
- **WireGuard tunnel to Redis.** Adds a hop and a second network authority
  on the read path, and the tunnel would have to be authenticated anyway —
  at which point it is the ACL with more failure modes.
- **`network_mode: host`** (what upstream's compose does) — it would put
  Hermes on the same namespace as Redis *and* Postgres. Not acceptable.

---

## 3. D2 — Build shape: compose the base image, do not fork

```dockerfile
FROM nousresearch/hermes-agent:<tag>@sha256:<digest>   # pin both; record digest on first pull
USER root
COPY market_service/ /opt/market/market_service/        # read-path subtree only
COPY hermes/        /opt/market/hermes/
RUN … create /opt/market/.venv, install redis, warm the probe
COPY --chmod=0755 hermes/cont-init.d/10-market-profile /etc/cont-init.d/10-market-profile
```

Why not the alternatives:

- **pip dependency in the repo venv.** Hermes pins `openai==2.24.0` for
  Python 3.14 and owns its own package manager; this repo pins
  `openai>=1.40` on Python 3.12. Sharing a venv puts the interpretation
  plane inside the repo's dependency graph. Rejected on facts, not taste.
- **Vendored fork.** Only justified if we must change the agent loop,
  turn budgeting, compression, prompt order, or gateway internals. §5
  shows we do not need to for anything that was asked.

Because the image is immutable at `/opt/hermes`, our layer never touches
upstream files. Everything we own lives in `/opt/market` and enters Hermes
through three supported doors: the profile in `/opt/data`, the plugin
directory, and `cont-init.d`.

**Digest pinning is a real to-do**: upstream publishes tags, not pinned
digests in its own compose. First pull records the digest; the Dockerfile
then pins tag **and** digest, and a `LABEL` records which upstream build we
composed on.

---

## 4. D3 — Tool surface: four native tools, not an MCP server

The earlier plan proposed `python -m market_service.mcp_server` and one
config entry. After reading the plugin API, that is the wrong seam for an
agent that already has a shell in the same container:

1. **MCP buys no isolation here.** The agent's `terminal` can already reach
   Redis directly. A stdio MCP boundary is a process boundary, not a
   permission boundary.
2. **Native tools keep the byte discipline in-process.** The envelope,
   roofs, list caps, and null discipline are Python functions; a tool
   handler calls them and returns the envelope. Over MCP the same code
   would sit behind a JSON-RPC hop with a second lifecycle to supervise.
3. **Schema validation happens at registration**, so a malformed schema
   fails the build, not the model's turn (`tools/registry.py:718-733`).

The four tools:

| Tool | Answers | Backed by |
|---|---|---|
| `market.surface` | What may I read, and what is closed and why? | the declaration (§5) |
| `market.snapshot` | Give me the whole current picture for one symbol, bounded. | scalar projection over readable namespaces |
| `market.read` | Give me one declared namespace, whole. | `RedisRuntimeStore.read` |
| `market.availability` | What is present and how stale, right now? | `computed_at_ms` per namespace |

`market_service.mcp_server` remains a **thirty-line adapter** we can add
later if an external consumer (the VPS agent, Claude Desktop) needs the
same surface. It is not v1 work.

---

## 5. D9 + D5 — The declaration, and what "editing built-in toolsets" really means

### 5.1 Readable surface (derived from `NAMESPACES`, closed by family)

| Family | Status | Why |
|---|---|---|
| `substrate.{anchors,delta,density,ladders,large_print,migration,oi,signals,tape,technicals,tiers,volume_profile}` | **readable** | the normalised interpretation inputs |
| `analysis.{demand,liquidation,oi_analysis,regime,stage,wall_migration}` | **readable** | the normalised conclusions over them |
| `derivatives.latest` | **readable** | funding/OI/mark, TTL-bounded |
| `micro.evidence`, `micro.status` | **readable** | fit evidence and capture health |
| `micro.ofi` | **readable, bounded** | interval series; capped by the tool |
| `micro.book` | closed | 1 000-level unnormalised depth; `ladders`/`density` already normalise it |
| `micro.raw`, `micro.events`, `micro.status.events` | closed | raw capture tape |
| `raw.*` | closed | unnormalised poller evidence |
| `inference.latest`, `inference.stream` | closed | the cycle's own conclusions — reading them invites restating a past answer as a present fact |
| `governance.*` | closed | governance projections, out of scope by instruction |
| `telemetry.*` | closed | operational telemetry, not market evidence |
| `agent.artifacts` | closed | another agent's memory |
| `poller.active`, `poller.status` | closed | control plane |
| `*.events`, `*.supervisor` | closed | state history and heartbeat markers |

Every row in the closed set carries a **reason string** in the tool output,
so a refusal is explanatory rather than a wall.

### 5.2 Editing built-in toolsets

The brief said "edit the Hermes instance's built-in toolsets so this is a
better fit". The verified answer is that we do not need to, and the four
verbs that do the work are all supported:

- **Add** — `register_tool(..., toolset="market")` creates our toolset; the
  same call can place a tool inside a built-in toolset, because
  `get_toolset()` unions registry tools into static ones.
- **Subtract** — `disabled_toolsets` is applied last at tool granularity,
  so `[browser, computer_use, delegation, cronjob, connections]` strips
  those tools even if a bundle would have re-enabled them.
- **Select** — `platform_toolsets.telegram` takes an explicit list, so we
  never inherit a 60-tool bundle we did not choose.
- **Steer** — SOUL.md, an auto-loaded skill, and a generated plugin prompt
  section. All three are ours; none is a patch.

What a plugin **cannot** do (verified, no hook exists): change a built-in
toolset's description or `includes`, rewrite Hermes' fixed guidance
constants, or add its tools to the `execute_code` sandbox allow-list.
None of those are needed for the described system. If one becomes
necessary, the fallback order is: doctrine text → prompt section →
`override=True` on a single tool → fork. Fork remains last.

### 5.3 The prompt stack we would own

Four layers, each with a different mechanism and a different lifetime.
This is the whole "customised system prompt" answer — there is no single
blob to edit, and trying to edit one would be editing upstream source.

| Layer | Mechanism | Lifetime | What it carries |
|---|---|---|---|
| Identity | `SOUL.md` in `HERMES_HOME` (`agent/prompt_builder.py:1540-1561`) | always, identity slot #1 | who the agent is: interprets evidence, never trades or writes, cites `tool → data.field` |
| Runtime map | `HERMES.md` in the **cwd** (`prompt_builder.py:140-149`) | always, context tier | what the container is: which services are reachable, that Redis is read-only, the symbol and venue, what is out of reach |
| Doctrine | a skill with `skills.auto_load` + `skills.external_dirs` (`config_defaults.py:1463,1477`) | always, volatile tier | how to use the tools: surface → availability → snapshot → one targeted read; null is not zero; a refusal is a finding, not a retry |
| Contracts | plugin `register_system_prompt_section` (`hermes_cli/plugins.py:967-992`) | always, `after_memory`, ≤4 000 chars/section, ≤8 000 total | the generated surface declaration — readable ids and closed families with reasons, rendered from `NAMESPACES` at startup |

Two verified details decide the placement:

- **`HERMES.md` is found relative to the process cwd, and only up to the
  git root.** With no git root present it checks the cwd and nothing else
  (`_find_hermes_md`, `prompt_builder.py:140-149`). In the container there
  is no `.git`, so the file must be **copied into the cwd** — the
  workspace — by cont-init. Dropping it at the repo root and hoping would
  silently do nothing.
- **Project context is first-found-wins, one type only**
  (`prompt_builder.py:1748-1778`). Once `HERMES.md` is present, `AGENTS.md`
  and `CLAUDE.md` are not loaded. That is a feature here: the container
  must not inherit this repo's contributor `AGENTS.md`.

The tool contracts layer is the one that pays off twice: `NAMESPACES`
renders once into prompt text and once into the four tool schemas, so a
stale prose layer cannot make the model call a namespace that does not
exist.

---

## 6. D6 + D10 — Shell, code execution, and what "CodeAct" can mean here

### 6.1 The honest security statement

> A shell that can reach Redis is not read-only.

So the guarantee is not made of tool names. It is made of three rings:

1. **Network** — `hermes` is on `substrate-read` only. Postgres, the
   calculation control plane, and the analysis control plane are
   unreachable by name and by address.
2. **Redis ACL** — the container authenticates as a user that may read the
   `marketflow:*` keyspace and nothing else. No `@write`, no `@dangerous`,
   so no `KEYS`/`SCAN` sweep, no `CONFIG`, no `FLUSHALL`. The ACL is seeded
   idempotently by the Redis entrypoint and self-tested at boot.
3. **Environment** — `REDIS_URL` (read-only user), `MINIMAX_API_KEY`,
   `TELEGRAM_BOT_TOKEN`. No `DATABASE_URL`, no `POSTGRES_PASSWORD`, no
   repo mount (the repo root contains a live `.env`).

Consequence to accept explicitly: the agent still has **internet egress**
for the model and Telegram. It can therefore reach any URL it can name.
If that is unacceptable later, the fix is an egress proxy with an
allow-list, not a tool restriction.

### 6.2 Toolsets

```yaml
platform_toolsets:
  telegram: [market, terminal, code_execution, file, skills, memory, todo, clarify]
agent:
  disabled_toolsets: [browser, computer_use, delegation, cronjob, connections]
  coding_context: "off"
```

`web` is deliberately absent in v1 so the "egress is the model and
Telegram" claim stays true. Adding it later is one word — and turning it
on silently is exactly the kind of change that should require a review.

### 6.3 Data presentation

The agent writes a chart to `/opt/data/workspace/charts/<name>.png` with
`/opt/market/.venv/bin/python` (pandas/matplotlib), then emits a plain
`MEDIA:/opt/data/workspace/charts/<name>.png` line. The gateway dispatches
by extension to `send_image_file`/`send_document`. The doctrine must state
that the marker has to sit in plain response text — inside a code fence it
is silently dropped.

### 6.4 CodeAct: what is actually available

`execute_code` is Hermes' code-as-action tool, but its sandbox may only
call `web_search, web_extract, read_file, write_file, search_files, patch,
terminal`. **`market.*` is not callable inside it.** So:

- **Available today:** `execute_code` driving `terminal`, and `terminal`
  running `/opt/market/.venv/bin/python` against a typed probe module or
  the probe CLI. That is genuine code-as-action over the data plane, with
  one subprocess hop.
- **Not available without a fork:** `execute_code` calling `market.read`
  directly as a stub. That would require editing
  `SANDBOX_ALLOWED_TOOLS`.

This is why the probe ships as **both** a Python module and a CLI: the
agent's code path and the native tool path share one implementation, and
neither is a special case.

---

## 7. D7 + D8 — Provider, gateway, secrets

**Provider.** This repo already runs `minimax/MiniMax-M3` against
`api.minimax.io/v1` with `NOOA_API_KEY`; Hermes' `minimax` provider reads
`MINIMAX_API_KEY` from the same console. v1 reuses that vendor and keeps
the model name in config, so switching to OpenRouter later is a config
edit, not a code change.

**Gateway.** The Telegram gateway runs as the container's supervised
process (`gateway run`), owning `TELEGRAM_BOT_TOKEN` for a **new bot**.
One gateway, one profile, one bot — the multiplexed multi-profile topology
upstream describes is not needed for a single interaction plane.

**Secrets.** `config.yaml` is a **template** in the repo with `${VAR}`
placeholders; `cont-init.d/10-market-profile` renders it into `/opt/data`
at boot from the image copy, overwriting it every start so the repo stays
the source of truth. `sessions/`, `memories/`, and `workspace/` in the
volume are left alone. The bot token and the model key come from the
compose environment, never from git.

**Traps carried forward** (all verified, all cheap to get wrong):

- `agent.coding_context` must be `"off"`. Under `focus` it collapses the
  toolset to `coding` and demotes skills to names-only.
- Top-level `toolsets:` is legacy; `platform_toolsets.<platform>` is the
  live control.
- The environment probe line only fires for the `local` backend — which is
  what we want, and means the probe is a real signal here.
- `MEDIA:` inside code fences, quotes, or JSON is not delivered.

---

## 8. What the implementation would touch

### 8.1 Repo code pass (the only repo-side work)

| File | Change |
|---|---|
| `market_service/runtime/surface.py` | **new** — derive the readable/closed declaration from `NAMESPACES`; one source for tool schemas, prompt text, and CLI output |
| `market_service/runtime/probe.py` | **new** — the four tool functions returning the existing envelope |
| `market_service/commands/probe_cli.py` | **new** — `python -m market_service.commands.probe_cli <tool> --symbol … --json` |
| `docker-redis/redis-entrypoint.sh` | seed the read-only ACL user, idempotently, and self-test it |
| `docker-compose.yml` | `hermes` service, `substrate-read` network, redis dual-homed, `REDIS_URL` for the reader |
| `.env.example` | `HERMES_*`, `REDIS_READER_PASSWORD`, `TELEGRAM_BOT_TOKEN` (blank) |
| `tests/test_probe_surface.py` | **new** — pin the readable/closed sets, envelope shape, roofs, null discipline |
| `tests/test_redis_acl.py` | **new** — a write attempt under the reader user must fail |

### 8.2 The image layer (new directory)

```
hermes/
  Dockerfile                     # FROM hermes-agent@digest + our layer
  cont-init.d/10-market-profile  # render config, install plugin + HERMES.md
  profile/
    config.yaml.tmpl             # toolsets, model, skills, plugins, coding_context off
    SOUL.md                     # identity (→ /opt/data/SOUL.md)
    HERMES.md                   # runtime map (→ /opt/data/workspace/HERMES.md, the cwd)
    skills/market-doctrine/SKILL.md
  plugins/market/
    plugin.yaml
    __init__.py                  # register(ctx): 4 tools + generated prompt section
```

Two mechanics that are easy to miss and will otherwise cost a day:

- **Plugins are opt-in.** Discovery reads `$HERMES_HOME/plugins/`, but a
  plugin only loads when `plugins.enabled` lists it
  (`hermes_cli/plugins_discovery.py:122-131`). The profile therefore needs
  `plugins: {enabled: [market]}` **and** the cont-init script copying
  `plugins/market` into `/opt/data/plugins/market` on every boot.
- **`cont-init.d` runs as root, before s6 services.** Rendered files must
  be chowned to `hermes` (UID 10000) or the gateway cannot read its own
  profile.

### 8.3 Documentation mirror

- `ARCHITECTURE.md` — replace "Nous/Hermes analyst chat" with the runtime
  shell as the interpretation surface; add it to the topology section.
- `docs/RUNTIME_DATA_AUTHORITY.md` — add the reader as a consumer of the
  normalisations, and the closed families as *not* consumers.
- `README.md` — the "terminal-based agents shell out to the harness" line
  is now one option among two, not the only one.
- This document stays as the decision record.

### 8.4 Phasing

| Phase | Work | Gate |
|---|---|---|
| P0 | `surface.py` + `probe.py` + CLI + tests, no container | `pytest` green; probe returns the four envelopes against a live Redis |
| P1 | Redis ACL + reader user | a write from the reader fails; a read succeeds; existing services unaffected |
| P2 | `hermes/` layer + compose service + network | `docker compose up hermes`; `hermes tools` lists `market`; Postgres unreachable from inside |
| P3 | Profile, SOUL.md, skill, prompt section | a Telegram question gets an answer citing `tool → data.field` |
| P4 | Measurement | calls, wall time, bytes, and turns per interpretation, before tuning payload size |

P0 and P1 are independently useful and independently revertible. Neither
touches the running stack's behavior.

---

## 9. Constraints noticed during the pass

- **The working tree is dirty**: 30 modified files, mostly
  `market_service/nooa_harness/**` and `microstructure/fitting_*.py`, plus
  an untracked `flow_comparison.py`. The code pass should start from a
  clean, committed tree or it will be impossible to attribute a regression.
- **The repo root contains a live `.env`.** It must never be mounted into
  the Hermes container, and `.dockerignore` already excludes it from the
  build context.
- **Upstream digest is not pinned.** Until we pin it, an image rebuild can
  silently change the agent loop under us.
- **The base image is heavy** (Debian + Chromium + Node + a sealed uv
  venv). First build is slow; that is a one-time cost, not a runtime one.

---

## 10. Decisions that still need a human

1. **Model and budget for the runtime shell.** MiniMax (reuse, no new
   secret) versus OpenRouter (better tool use, one more credential). This
   affects cost per question more than anything else in the design.
2. **Web access.** Absent in v1 to keep the egress claim honest. Say now
   if you want it, because it changes the security story.
3. **Bot token ownership.** The runtime container owns a **new** bot.
   Confirm that, rather than sharing the existing bot with another agent.
4. **Whether `inference.latest` stays closed.** The runtime shell could
   reasonably read the last cycle's conclusion as context; the argument
   against is that it invites quoting a past answer as present fact.
   v1 says closed.
