# AGENTS.md

Read-only reference material lives in `docs/`. `docs/CURRENT_STATE.md` is the dated
authority on what exists; `docs/FAILED_APPROACHES.md` (~290 entries, `F###`) is the
record of what was tried and why it was replaced. Both cite `F###` numbers, so a
comment referencing one is a pointer into a real decision, not folklore.
`docs/AI_HANDOFF_PROMPT.md` is a useful map but predates the console's split into
`web/*.js`; trust the source and the Makefile when they disagree.

The standing instruction in this repo is **run the thing rather than read it**: a
green suite is evidence about the functions it calls, not about the path a model
takes or what a script prints when it finishes. The README's measured claims were
all produced by running real work.

## Commands

There is no container runtime here. The stack is native processes; `make setup`
(venv + cluster + migrate + seed + `seed-process`) then `make page` is the whole
onboarding. `make dev` additionally starts NATS and Temporal, which only the
acceptance suite needs — `make page` needs neither. `make setup` creates both
databases but migrates only the dev one; run `make migrate-test` before an
integration run.

| Need | Command |
|---|---|
| Everything before `make dev` | `make setup` |
| Start NATS + Temporal + API (foreground) | `make dev` |
| Temporal workflow worker | `make dev-worker` |
| Unit + integration (skips `live_model`) | `make test` |
| Reset test DB, reseed catalogue, run suite | `make test-fresh` |
| Unit only / integration only | `make test-unit` / `make test-integration` |
| Real-provider tests (slow, spend free-model quota) | `make test-live` |
| Acceptance scenarios (needs NATS + Temporal) | `make test-e2e` (runs `preflight-e2e` first) |
| Lint **and** `ruff format --check` | `make lint` |
| mypy on `src` | `make typecheck` |
| Lint → typecheck → test | `make check` |
| Console on the scripted fake provider, port 8099 | `make page` |
| Console on a real model, port 8100 | `make serve` |
| Browser regressions (needs `ORG` + Playwright) | `make verify-ui ORG=org_...` |
| Regenerate ORM `__table_args__` from the schema | `make model-sync` (`--verify`, must be idempotent) |

Single test: `uv run pytest tests/unit/test_delegation_safety.py -q` — nothing else
is needed for unit tests. Integration tests need a live database and a migrated
*test* schema; see the gotchas below. `make test` is a large suite (thousands of
tests), so give it a long timeout or run it in the background rather than assuming
a default two-minute limit. It also collects `tests/e2e`; broker-dependent cases
skip when NATS is absent, so a green `make test` is not evidence the acceptance
scenarios ran — that is what `make test-e2e` and its preflight are for.

`make fmt` reformat-then-lint, `make format` is `ruff check --fix` plus format.

## Gotchas that will bite you

- **Postgres is on port 55432, not 5432.** 5433 belongs to another project and is
  never touched. `uv run python scripts/pgctl.py {init,start,stop,bootstrap,status}`.
  There is no `make pgctl` target; `make setup` calls `pgctl.py bootstrap` for
  you.
- **Migrations and the test schema are separate.** `make migrate` prepares the dev
  database; integration tests run against `ai_orchestrator_test` and need
  `make migrate-test`. A migration applied to only one of them shows up as a
  `UndefinedColumnError` in a test that passed a minute ago.
- **`make reset-test-db` truncates the reference catalogue too.** `sop_definitions`,
  `autonomy_policies` and `roles` are tenant-scoped, so after a reset use
  `make test-fresh` (reset + `seed-test-reference` + suite) or
  `test_agent_register_seeded.py` will skip all of its tests.
- **Integration tests connect as `ao_app` (`NOBYPASSRLS`), never the owner.**
  Use the `db` fixture, not `admin_db`, unless the point of the test is the
  privilege configuration itself. Connecting as owner makes every tenant-isolation
  assertion vacuous.
- **`tests/unit` is not all pure.** `tests/unit/test_hiring_process.py` is marked
  `integration` and reads the seeded catalogue; with the cluster stopped it fails
  with a `TimeoutError`, not a skip.
- **The ORM is generated from the schema, not hand-maintained.** Edit the
  migration, then `make model-sync`. `scripts/sync_model.sh` explains why its steps
  run in the order they do; do not reorder them. It reads the live database, so the
  cluster must be running and the migration applied first.
- **`models/` is provider routing, not the ORM.** Profiles, routing and the gateway
  live there; SQLAlchemy models are in `persistence/`, which is what `model-sync`
  rewrites. The `models` name is the most misleading one in the tree.
- **`make page` is not read-only.** It kills and restarts whatever it started on
  port 8099, sweeps stranded tasks, and seeds a scripted fixture if the tenant has
  no work. Don't run it while live runs are executing; to check an already-running
  server use `make verify-page BASE=http://127.0.0.1:8000 ORG=org_...`.
- **When nothing connects, Postgres is down before anything is wrong with the code.**
  `uv run python scripts/pgctl.py start`, then `status`. There is no daemon that
  restarts it for you.
- **Never `pkill -f` a pattern that also appears in your own command line.** It
  matches the shell running it and kills your own process. Use a bracket pattern
  such as `[r]un_pipeline`.
- **`ruff format --check` is part of `make lint`.** Formatting is enforced, not
  aspirational. A clean `ruff check` does not mean `make lint` passes.

## Invariants the suite enforces (read before touching these)

- **`domain/` is pure.** No I/O, no clock, no imports from sibling layers. An AST
  test parses every module in `src/ai_orchestrator/domain` and fails the build
  otherwise. (`domain/ids.py` is the sanctioned exception: it needs the wall clock
  for ULID monotonicity.) Business rules go there, not in `application/`.
- **Constraint names follow a convention with an asymmetry**: `CheckConstraint`
  carries the *suffix* (`name="status_known"` → `ck_table_status_known`), while
  `UniqueConstraint` carries the *full* name. Four separate incidents came from
  composing the prefix twice; `tests/unit/test_constraint_names_match_convention.py`
  is the instrument.
- **Identifiers must fit Postgres's 63 bytes.** Long names come back truncated with
  a hash, which breaks `downgrade`. `test_construction_schema.py::TestIdentifiersFitPostgres`.
- **Router registration order is load-bearing, in `api/app.py` and within each
  router.** Starlette matches in registration order: declare `/x/stats` above
  `/x/{id}`, and include a router with literal paths before one whose
  parameterised route would capture it (`construction` before `approvals`).
- **The schema and the ORM must agree.** `tests/integration/test_schema_matches_models.py`
  runs Alembic's `compare_metadata` in the suite. New table modules must be
  imported there, or the test passes only because another test imported them first.
- **A failure must be reported, not swallowed.** Several tests exist solely because
  code returned a plausible wrong answer (a consumer that consumed nothing, a
  relay reporting `published 0`, a probe reporting a healthy bus with no stream).
  F18–F30.
- **A thing in the DOM is not necessarily on the screen.** F287: the task detail
  rendered into a hidden section while every content check passed. When changing
  the console, assert `hidden`/visibility as well as text, and verify by executing
  the page (`make page` / `make verify-page`), not by grepping the HTML.
- **The i18n helper is `tr()`.** F285: a helper named `t` was shadowed by every
  `.map((t) => ...)` and blanked lists while the tiles stayed green. Don't name a
  task variable `t` in a scope that translates.

## Configuration

`config/settings.py` owns configuration; add new knobs there rather than reading
`os.environ` in a module (the secrets adapters in `security/secrets.py` are the
deliberate exception). Precedence: default → `.secrets/runtime.env` → environment.
Secrets in that file are unprefixed (`POSTGRES_PASSWORD`) by design.
`reset_settings_cache()` is required after mutating env in a test or fixture.

`tests/conftest.py` forces `AO_MODEL_PROVIDER_DEFAULT=fake` and
`AO_EMBEDDING_PROVIDER_DEFAULT=hash` session-wide, so the suite cannot spend money
on a model. That does not stub the brokers: NATS-dependent e2e cases still skip
without one. Real-provider calls are a separate, explicit step (`make smoke`,
`make run-fleet`).

## Layout worth knowing

- Layers are `domain` (pure rules) → `application` (use cases) → adapters in
  `persistence`, `api`, `agent_runtime`, `events` and `workflows`. Entrypoints:
  `main.py` exports the FastAPI app and `worker.py` runs the Temporal worker.
  `models/` is model-provider routing, not the ORM.
- The console is **not** one file. `src/ai_orchestrator/web/` holds `index.html`
  (a template) plus many `*.js`/`*.css` files; `web/page.py:render_console`
  assembles them per request and `api/stream.py` serves the result at
  `/api/v1/ui`. There is no bundler and no build step — edit the source file
  directly, and note that `page.py`'s `SCRIPTS` tuple sets concatenation order.
  `make page` executes the served JavaScript in Node against the live API
  (`scripts/verify_page.mjs`) and asserts on what rendered.
- `make page` runs the scripted `fake` provider (free, deterministic); `make serve`
  starts the same console on a real model and spends the free-model quota. Two
  servers on purpose; the page shows which provider it is running.
- `application/task_execution.py` is the real execution path. `make run-fleet`,
  `make demo`, and the Temporal activity all call the same
  `TaskExecutionService.execute_task`.
- `scripts/` holds both operational tools and one-shot repair scripts from past
  migrations. If a name looks historical (`repair_*`, `merge_*`, `dedupe_*`,
  `finish_migration.py`), it probably is — don't wire it into a new path.
- `mcp/` and `tests/integration/test_tools_and_mcp.py` speak real JSON-RPC to
  `examples/mcp_demo_server.py` spawned as a subprocess. Keep it that way; a mock
  hides the handshake, the timeout, the payload cap and the untrusted-content flag.
- `tests/e2e/test_a2a_remote_agent.py` spawns `examples/a2a_remote_agent.py` as a
  separate process and reaches it over a socket.

## Commit-gate order

There is no CI and no pre-commit hook: the Makefile is the only gate, so run it
yourself. `make lint` → `make typecheck` → `make test`. Add `make test-e2e` when
the change touches events, delegation, approvals or the A2A boundary, and
`make page` (or `make verify-page`/`make verify-ui ORG=...`) when it touches the
console. `make check` runs the first three; it does not run the UI or e2e gates.
