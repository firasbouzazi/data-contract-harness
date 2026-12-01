# data-contract-harness

Write a data contract and open a pull request. The harness and its agent do the rest:

1. **Plan:** an AI planner (Gemini by default) picks building blocks from a fixed, pre-tested
   Databricks catalog that can meet the contract's constraints.
2. **Check:** validators confirm every contract requirement is covered by exactly one block.
3. **Render:** the plan becomes a Databricks Asset Bundle (pipeline code and job/pipeline config).
4. **Test:** the bundle deploys to an isolated test environment for the PR and runs on synthetic
   data generated from the contract: pipeline, expectations, governance tags and post-checks.
5. **Report:** the results are posted as a comment on the PR.
6. **Deploy:** merging the PR deploys to production.

```
contracts/orders.yaml ─► validate ─► plan (AI, catalog blocks only) ─► check ─► render ─► bundle/
                                         │                                                  │
                              plans/orders.plan.lock.json              deploy -t test ─► run ─► PR comment
                                                                              merge ─► deploy -t prod
```

Contents: [Using it](#using-it-contract-writers) · [Contract reference](#contract-reference) ·
[How it adapts](#how-it-adapts-to-constraints) · [Why it is deterministic](#why-the-result-is-deterministic) ·
[One-time setup](#one-time-setup) · [Working locally](#working-locally) · [Block catalog](#block-catalog) ·
[Troubleshooting](#troubleshooting) · [Limitations](#known-limitations)

## Who does what

| Role | Writes | Never touches |
|---|---|---|
| Contract writers | `contracts/*.yaml` | Spark, bundles, CI |
| Data team (small) | `blocks/*` (the catalog), `harness/*`, CI | individual pipelines |

When something can't be expressed, the data team adds a block. Nobody writes a one-off pipeline.

## Using it (contract writers)

1. **Create a branch** and add or edit a contract in `contracts/`, for example
   `contracts/orders.yaml` (see the [reference](#contract-reference) below).
2. **Open a pull request.** The `contract-pr` workflow runs automatically.
3. **Wait for the bot.** Within a few minutes it:
   - commits `plans/<name>.plan.lock.json` and the rendered `bundle/` to your branch
   - deploys your contract to its own test schemas (`harness_test.pr_<number>_bronze` / `_silver`)
   - runs the pipeline on synthetic data, then the governance and post-check tasks
   - posts a report comment with the chosen blocks, the reason for each, and the test run output
4. **Read the report.**
   - `ready to deploy` and a green check mean the contract works end to end.
   - `blocked` lists what to fix. For example, a freshness no block can meet comes with the
     contract change that would make it feasible.
   - A block marked **Default? no** means the planner deviated from the catalog default.
     A reviewer should confirm its reason.
5. **Merge.** `deploy-prod` deploys to production, and closing the PR removes its test environment.

Pull the bot's commits (`git pull`) before pushing more changes to the same branch.

## Contract reference

```yaml
name: orders                        # optional; defaults to the target table name
owner: sales-analytics@example.com  # optional; shown on the job

source:
  location: s3://raw/salesforce/orders/   # files: s3://, abfss://, gs:// or /Volumes/ (kind inferred)
  format: json                            # json | csv | parquet | avro | proto
  # kind: event_push                      # producers push records (Zerobus)
  # kind: saas | database                 # Lakeflow Connect, with system + object:
  # system: salesforce                    #   salesforce | servicenow | workday | sql_server
  # object: Order
  # connection: my_sf_connection          #   Unity Catalog connection name (defaults to system)

target:
  table: catalog.silver.orders  # catalog.schema.table
  primary_keys: [order_id]      # required for cdc and scd
  sequence_by: updated_at       # orders change events; required for cdc and scd
  scd: type_2                   # none | type_1 (latest row) | type_2 (full history)
  cdc: true                     # the source is a change feed

schedule: "@hourly"   # optional: @hourly, @daily, "@every 15m", or a Quartz cron
freshness: 2h         # optional max lag (30s, 15m, 2h, 1d); drives block choice

privacy:
  gdpr: personal_data           # none | personal_data | special_category

schema:
  - {name: order_id,       type: string,  nullable: false}
  - {name: customer_email, type: string,  pii: true, mask: keyed_hash}  # or mask: redact
  - {name: amount,         type: "decimal(18,2)"}
  - {name: status,         type: string,  allowed: [new, paid, cancelled]}
  - {name: updated_at,     type: timestamp, nullable: false}

quality:
  - not_null: [order_id, amount]
  - unique_current: [order_id]  # one current row per key (scd type_2 only)
```

Types: `string`, `int`, `bigint`, `double`, `boolean`, `date`, `timestamp`, `decimal(p,s)`.

Rules checked on top of the JSON schema (`harness/schemas/contract.schema.json`):

- Keys and `sequence_by` must exist in `schema`.
- `cdc` and `scd` need `primary_keys` and `sequence_by`, and `cdc: true` needs `scd` other than `none`.
- PII columns need a `mask`, a primary key cannot be PII, and `privacy.gdpr` must be declared.
- `unique_current` requires `scd: type_2`.
- `schedule` cannot run less often than `freshness` allows.

What the generated pipeline does with these fields:

- Columns are cast to the contract types.
- `keyed_hash` columns are replaced by HMAC-SHA256 with a key kept in a secret scope. The
  result is stable for joins and can't be reversed without the key. `redact` stores NULL.
- `nullable: false`, `quality.not_null` and `allowed` become pipeline expectations that fail the update.
- `unique_current` runs as a post-check task after the pipeline.
- PII columns and the table are tagged in Unity Catalog.

## How it adapts to constraints

You never name a tool; the contract's constraints decide. The same `orders` contract with
different constraints (covered in `tests/test_planning.py`):

| Contract change | Ingest | Orchestration |
|---|---|---|
| S3 JSON, `@hourly` | Auto Loader | triggered job, hourly |
| `freshness: 1m` | Auto Loader | continuous pipeline |
| `source.kind: event_push`, `freshness: 10s` | Zerobus | continuous pipeline |
| `source: {kind: saas, system: salesforce, object: Order}`, `freshness: 30m` | Lakeflow Connect | triggered job every 15 min |
| files with `freshness: 10s` | **infeasible**: the report names the contract change that fixes it | – |

Without a `schedule`, a triggered job runs at least twice per freshness window, so one failed run
does not breach it. Continuous pipelines are cost tier 3, so ask for minute-level freshness only
where it is needed.

## Why the result is deterministic

1. **Feasibility is code.** Each block's `manifest.yaml` declares what it supports. Blocks that
   cannot meet the contract are filtered out before the planner sees the options.
2. **The planner only has four tools**: `list_candidates`, `select_block`, `report_infeasible`
   and `finalize_plan`. It cannot write code, invent blocks or skip validation, and selecting
   an infeasible block is refused.
3. **The plan is locked.** `plans/<name>.plan.lock.json` pins blocks and versions to the
   contract hash and the catalog hash. While both are unchanged the lock is reused with no model
   call. Production deploys use `--frozen`, so no AI runs on the way to prod.
4. **Rendering is pure templating**, in a fixed stage order. The same lock always renders
   byte-identical output, and CI checks that the committed `bundle/` matches.
5. **Every pipeline has the same shape:** ingest → prepare (cast, mask PII, expectations) →
   transform, with governance and post-check tasks around it.

The AI adds judgement among the feasible blocks, a reason per choice that reviewers can check,
and specific contract fixes when a constraint can't be met.

### Planners

| `--planner` | What it uses | When |
|---|---|---|
| `rules` | catalog default for each stage, no model | local default; fallback in CI |
| `openai` | any OpenAI-compatible API: Gemini (CI default), Groq, OpenRouter, Databricks Model Serving | CI default when `GEMINI_API_KEY` is set |
| `claude` | Anthropic API (`ANTHROPIC_API_KEY`) | optional |

If the model is unavailable (outage, rate limit or quota), CI warns and plans with `rules`, so
the PR is not blocked. The lock then records `planner: rules`. To get the model's written
reasons back once it is available, re-plan with `--force` (see [Working locally](#working-locally)).

## One-time setup

### 1. GitHub (Settings → Secrets and variables → Actions)

| Kind | Name | Value |
|---|---|---|
| Variable | `DATABRICKS_HOST` | workspace URL, e.g. `https://dbc-1234abcd-5678.cloud.databricks.com` |
| Secret | `DATABRICKS_TEST_CLIENT_ID` / `DATABRICKS_TEST_CLIENT_SECRET` | OAuth secret of the **test** service principal |
| Secret | `DATABRICKS_PROD_CLIENT_ID` / `DATABRICKS_PROD_CLIENT_SECRET` | OAuth secret of the **prod** service principal |
| Secret | `GEMINI_API_KEY` | from https://aistudio.google.com → Get API key |
| Variable (optional) | `PLANNER_MODEL` | a model with **function calling**, e.g. `gemini-3.8-flash` (default `gemini-flash-latest`) |
| Variable (optional) | `PLANNER_BASE_URL` | another OpenAI-compatible provider's endpoint (default: Gemini's) |

Also create a `production` environment (Settings → Environments) and add required reviewers to it
if you want an approval step before prod deploys.

To create a service principal, go to Workspace settings → Identity and access → Service principals
→ Add, then open it → Secrets → Generate secret. That shows the client ID and the secret.

### 2. Databricks test workspace

Run as an admin in the SQL editor, using the test service principal's application ID:

```sql
CREATE CATALOG IF NOT EXISTS harness_test;
CREATE SCHEMA IF NOT EXISTS harness_test.landing;
CREATE VOLUME IF NOT EXISTS harness_test.landing.files;
GRANT USE CATALOG, CREATE SCHEMA ON CATALOG harness_test TO `<test-sp-application-id>`;
GRANT USE SCHEMA ON SCHEMA harness_test.landing TO `<test-sp-application-id>`;
GRANT READ VOLUME, WRITE VOLUME ON VOLUME harness_test.landing.files TO `<test-sp-application-id>`;
```

Then create the HMAC key for PII masking with the Databricks CLI. These are shell commands, so
don't put backticks around the ID:

```bash
databricks secrets create-scope harness
```
```bash
databricks secrets put-secret harness pii_hash_key --string-value "$(openssl rand -hex 32)"
```
```bash
databricks secrets put-acl harness <test-sp-application-id> READ
```

### 3. Production

- Every contract's `target.table` must use your real production catalog. The bundle's prod
  target uses the catalog named in the contracts, so the example `catalog.silver.orders`
  expects a catalog literally named `catalog`.
- Grant the prod service principal `USE CATALOG` and `CREATE SCHEMA` on that catalog, and
  `READ` on the `harness` secret scope.
- File sources must be readable by the pipeline in prod: an external location for the contract's
  `s3://` path, or a Unity Catalog volume.

## Working locally

```bash
uv sync --extra dev --extra openai
```
```bash
uv run harness validate                 # check contracts
```
```bash
uv run harness build                    # plan (rules) + check + render bundle/
```
```bash
uv run harness report                   # the markdown posted on PRs
```
```bash
uv run harness sample --out sample_data # synthetic data the test run uploads
```
```bash
uv run pytest -q
```

Re-plan with Gemini and commit the lock (for example after the model was unavailable in CI):

```bash
export PLANNER_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
export PLANNER_MODEL=gemini-3.8-flash
export PLANNER_API_KEY=<your Gemini key>
```
```bash
uv run harness plan --planner openai --force && uv run harness render
```

Commands: `validate`, `plan` (`--planner rules|openai|claude`, `--force`, `--frozen`), `check`,
`render` (`--check`), `build`, `sample`, `report`, `test-commands`. Exit code 1 means an invalid
or infeasible contract, and 3 means the planner model was unavailable.

## CI workflows

| Workflow | When | What |
|---|---|---|
| `ci.yml` | every PR and push | lint and tests; on `main`, also checks locks and bundle are current |
| `contract-pr.yml` | PR touching contracts/blocks/harness/plans | plan, render, commit, deploy to `test` with `schema_prefix=pr_<n>_`, run, comment |
| `pr-cleanup.yml` | PR closed | `bundle destroy` for the PR's test target and its synthetic data |
| `deploy-prod.yml` | push to `main` | `plan --frozen`, `render --check`, `bundle deploy -t prod` (no AI) |

Every test run starts from scratch: the pipeline runs with `--full-refresh-all`, and continuous
pipelines run as one triggered update in the test target so the run finishes.

The bot commit uses `GITHUB_TOKEN`, which does not trigger new workflow runs. If branch
protection requires `ci` on the final commit, push with a GitHub App token instead.

## Block catalog

| Stage | Blocks |
|---|---|
| ingest | `ingest_autoloader`, `ingest_zerobus`, `ingest_lakeflow_connect` (experimental) |
| transform | `transform_auto_cdc_scd2`, `transform_auto_cdc_scd1`, `transform_append` |
| privacy | `privacy_masking` (`keyed_hash` HMAC-SHA256 or `redact`, plus Unity Catalog tags) |
| quality | `quality_expectations` (pipeline expectations, fail on violation) |
| post_check | `post_check_unique_current` |
| orchestrate | `orchestrate_triggered_job`, `orchestrate_continuous` |

Default ranking among feasible blocks: stable before experimental, managed before custom, then
lower cost tier, then name.

### Adding a block (data team)

1. Create `blocks/<name>/manifest.yaml` with `name`, `stage`, `version`, `description` and
   `supports`, plus optional `maturity`, `cost_tier`, `notes`, `files` and `job_tasks`.
2. Add the templates its stage uses:
   - `pipeline.py.j2` for ingest, privacy, quality and transform
   - `resources.yml.j2` and `pipeline_settings.yml.j2` for orchestrate
   - `column.py.j2` for privacy
   - any files listed in `files`
3. Add tests. Changing any block file changes the catalog hash, so every lock re-plans in its
   next PR.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `Function calling is not enabled for this model` | `PLANNER_MODEL` points at a model without tool use (e.g. a transcription model). Use a Flash model. |
| `503 high demand` / `429 exceeded your current quota` | Provider capacity or free-tier quota. CI falls back to `rules`; re-plan later with `--force`. |
| `Catalog 'harness_test' does not exist` | Run the [test workspace SQL](#2-databricks-test-workspace). |
| `Secret does not exist with scope: harness and key: pii_hash_key` | Create the secret scope and key, and grant the test service principal READ. |
| `An active update ... already exists` | An earlier run's update is still going. Test runs use `--restart`, so re-running clears it. |
| `Cluster ... was terminated` right after another run | Two runs overlapped. Re-run once. |
| `EXPECTATION_VIOLATION ... <rule>` | The data broke a contract rule. In a PR test run, the report shows the offending row. |
| `contract changed since the plan was locked` | Expected after editing a contract. CI re-plans; locally run `harness plan`. |
| `put-acl ... command not found` | Backticks around the ID in a shell; remove them. |

## Known limitations

- `ingest_lakeflow_connect` is experimental: confirm that change data feed is enabled on its
  destination table. Source deletes are not propagated.
- Zerobus test runs need CI to push synthetic events; the sample generator only writes files today.
- One catalog per bundle: every contract's `target.table` must use the same catalog.
- Schema evolution is limited to re-planning when the contract changes. There is no
  breaking-change classifier or full-refresh gate for production yet.
