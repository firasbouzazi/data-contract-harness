# data-contract-harness

You write a data contract and open a pull request. The harness and its agent do the rest: they
pick building blocks from a fixed, pre-tested Databricks catalog, render an Asset Bundle, deploy
it to an isolated test target, run it on synthetic data, and report back on the PR. Merging
deploys to production.

```
contracts/orders.yaml ─► validate ─► plan (Claude, catalog blocks only) ─► check ─► render ─► bundle/
                                         │                                                    │
                                plans/orders.plan.lock.json                 deploy -t test ─► run ─► PR report
                                                                                 merge ─► deploy -t prod
```

## Who does what

| Role | Writes | Never touches |
|---|---|---|
| Contract writers | `contracts/*.yaml` | Spark, bundles, CI |
| Data team (small) | `blocks/*` (the catalog), `harness/*`, CI | individual pipelines |

When something can't be expressed, the data team adds a block. Nobody writes a one-off pipeline.

## Why the result is deterministic even though an AI plans it

1. **Feasibility is code.** Each block's `manifest.yaml` declares what it supports. Blocks that
   cannot meet the contract are filtered out before the agent sees the options.
2. **The agent only has four tools**: `list_candidates`, `select_block`, `report_infeasible`
   and `finalize_plan`. It cannot write code, invent blocks or skip validation, and selecting
   an infeasible block is refused.
3. **The plan is locked.** `plans/<name>.plan.lock.json` pins blocks and versions to the
   contract hash and the catalog hash. While both are unchanged the lock is reused with no model
   call. Production deploys use `--frozen`, so no AI runs on the way to prod.
4. **Rendering is pure templating**, in a fixed stage order. The same lock always renders
   byte-identical output, and CI checks that the committed `bundle/` matches.
5. **Every pipeline has the same shape:** ingest → prepare (cast to contract types, mask PII,
   expectations) → transform, inside one orchestration with governance and post-check tasks.

The agent adds judgement among feasible blocks, a reason per choice that reviewers can check,
and concrete contract fixes when a constraint can't be met. A choice that differs from the
catalog default is flagged in the PR report. `--planner rules` picks the defaults without a model.

The model is pluggable: `--planner claude` uses the Anthropic API, `--planner openai` uses any
OpenAI-compatible API (Gemini, Groq, OpenRouter, Databricks Model Serving) configured with
`PLANNER_BASE_URL`, `PLANNER_MODEL` and `PLANNER_API_KEY`. CI defaults to Gemini
(`gemini-flash-latest`) and falls back to `rules` when no key is set.

## How it adapts to constraints

The same `orders` contract with different constraints (all covered in `tests/test_planning.py`):

| Contract change | Ingest | Orchestration |
|---|---|---|
| as committed (S3 JSON, `@hourly`) | Auto Loader | triggered job, hourly |
| `freshness: 1m` | Auto Loader | continuous pipeline |
| `source.kind: event_push`, `freshness: 10s` | Zerobus | continuous pipeline |
| `source: {kind: saas, system: salesforce, object: Order}`, `freshness: 30m` | Lakeflow Connect | triggered job every 15 min |
| files with `freshness: 10s` | **infeasible**: the plan says which contract change would fix it | – |

## Block catalog

| Stage | Blocks |
|---|---|
| ingest | `ingest_autoloader`, `ingest_zerobus`, `ingest_lakeflow_connect` (experimental) |
| transform | `transform_auto_cdc_scd2`, `transform_auto_cdc_scd1`, `transform_append` |
| privacy | `privacy_masking` (HMAC-SHA256 `keyed_hash` or `redact`, plus Unity Catalog tags) |
| quality | `quality_expectations` (pipeline expectations, fail on violation) |
| post_check | `post_check_unique_current` |
| orchestrate | `orchestrate_triggered_job`, `orchestrate_continuous` |

Default ranking among feasible blocks: stable before experimental, managed before custom, then
lower cost tier, then name.

### Adding a block

1. Create `blocks/<name>/manifest.yaml` (`name`, `stage`, `version`, `description`, `supports`,
   optional `maturity`, `cost_tier`, `notes`, `files`, `job_tasks`).
2. Add the templates its stage uses: `pipeline.py.j2` (ingest, privacy, quality, transform),
   `resources.yml.j2` and `pipeline_settings.yml.j2` (orchestrate), `column.py.j2` (privacy),
   plus any `files`.
3. Add tests. Changing any block file changes the catalog hash, so every lock re-plans in the
   next PR.

## Contract reference

See `contracts/orders.yaml` and `harness/schemas/contract.schema.json`. On top of the schema,
these semantic rules are checked:

- keys and `sequence_by` must exist in the schema
- `cdc` and `scd` need `primary_keys` and `sequence_by`
- PII columns need a `mask`, and `privacy.gdpr` must be declared
- `unique_current` requires `scd: type_2`
- `schedule` cannot run less often than `freshness` allows

## Local usage

```bash
uv sync --extra dev --extra openai
uv run harness validate                  # contracts only
uv run harness build                     # plan + check + render with catalog defaults, no model call
export PLANNER_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
export PLANNER_MODEL=gemini-flash-latest PLANNER_API_KEY=<your Gemini key>
uv run harness build --planner openai --force   # re-plan with the model
uv run harness report                    # the markdown posted on PRs
uv run pytest -q
```

## CI setup

| Workflow | When | What |
|---|---|---|
| `ci.yml` | every PR and push | lint and tests; on `main`, also checks locks and bundle are current |
| `contract-pr.yml` | PR touching contracts/blocks/harness | plan, render, commit locks and bundle, deploy to `test` with `schema_prefix=pr_<n>_`, run, comment |
| `pr-cleanup.yml` | PR closed | `bundle destroy` for the PR's test target |
| `deploy-prod.yml` | push to `main` | `plan --frozen`, `render --check`, `bundle deploy -t prod` |

Repository configuration:

- variable `DATABRICKS_HOST`
- secrets `DATABRICKS_TEST_CLIENT_ID`/`_SECRET` and `DATABRICKS_PROD_CLIENT_ID`/`_SECRET`
  (OAuth service principals; only the prod one can write to the prod catalog)
- secret `GEMINI_API_KEY` (from https://aistudio.google.com); optional variables `PLANNER_MODEL`
  and `PLANNER_BASE_URL` to pin a model or switch provider
- a `production` GitHub environment (add required reviewers if you want a gate beyond the merge)

Workspace prerequisites: catalog `harness_test` with a volume at
`/Volumes/harness_test/landing/files`, and a secret scope `harness` with key `pii_hash_key`.

The bot commit made by `contract-pr.yml` uses `GITHUB_TOKEN`, which does not trigger new
workflow runs. If branch protection requires `ci` on the final commit, push with a GitHub App
token instead.

## Known limitations

- Not yet run against a live workspace. `databricks bundle validate` and the test run are the
  first things to check.
- `ingest_lakeflow_connect` is experimental: confirm that change data feed is enabled on its
  destination table. Source deletes are not propagated.
- Zerobus test runs need CI to push synthetic events; the sample generator only writes files today.
- One catalog per bundle: every contract's `target.table` must use the same catalog.
- Schema evolution is limited to re-planning when the contract changes. There is no
  breaking-change classifier or full-refresh gate yet.
