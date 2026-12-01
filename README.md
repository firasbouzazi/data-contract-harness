# data-contract-harness

[![ci](https://github.com/firasbouzazi/data-contract-harness/actions/workflows/ci.yml/badge.svg)](https://github.com/firasbouzazi/data-contract-harness/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/data-contract-harness)](https://pypi.org/project/data-contract-harness/)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue)](LICENSE)

**Write a data contract and get a tested Databricks pipeline.**

You describe *what* a table is and the rules it must follow: source, keys, history, freshness,
privacy and quality. The harness works out *how* to build it on Databricks, from a fixed catalog
of pre-tested building blocks. An AI planner chooses among the blocks that can meet the
contract, but it can't write code, so every pipeline has the same, tested shape.

```yaml
# contracts/orders.yaml
source:    {location: s3://raw/salesforce/orders/, format: json}
target:    {table: main.silver.orders, primary_keys: [order_id], sequence_by: updated_at, scd: type_2, cdc: true}
freshness: 2h
privacy:   {gdpr: personal_data}
schema:
  - {name: order_id,       type: string, nullable: false}
  - {name: customer_email, type: string, pii: true, mask: keyed_hash}
  - {name: amount,         type: "decimal(18,2)"}
  - {name: status,         type: string, allowed: [new, paid, cancelled]}
  - {name: updated_at,     type: timestamp, nullable: false}
quality:
  - not_null: [order_id, amount]
  - unique_current: [order_id]
```

From that, a pull request gets, with no other code:

- **Auto Loader ingestion** into a bronze table
- an **SCD type 2 silver table** built with AUTO CDC
- **HMAC-masked emails**, with PII tags in Unity Catalog
- **expectations** that fail the run on bad data
- a **one-current-row-per-order check** after each run
- a **scheduled job** that meets the 2-hour freshness
- a **test deployment** on synthetic data, with the results posted on the PR

Merging deploys it to production.

```
contracts/*.yaml ─► validate ─► plan (AI, catalog blocks only) ─► check ─► render ─► bundle/
                                      │                                                 │
                           plans/*.plan.lock.json                deploy to test ─► run ─► PR comment
                                                                        merge ─► deploy to prod
```

## Quick start

```bash
uvx data-contract-harness init my-data-platform
cd my-data-platform && git init && git add -A && git commit -m "Start from data-contract-harness"
```

This creates a repository with:
- `harness.yaml`, the settings
- an example contract
- GitHub workflows, pinned to the harness version
- a first plan and Asset Bundle
- **`SETUP.md`**: the one-time GitHub and Databricks steps for your names (service principals,
  secrets, test catalog, PII key)

Push it to GitHub, follow `SETUP.md`, and open a pull request that changes a contract.

Until GitHub and Databricks are set up, the workflows skip themselves, so a fresh repository
never shows red CI.

## Who does what

| Role | Writes | Never touches |
|---|---|---|
| Contract writers | `contracts/*.yaml` | Spark, bundles, CI |
| Data platform team (small) | `harness.yaml`, optional own blocks | individual pipelines |
| This project | the harness, the built-in blocks, the workflow templates | your data |

When something can't be expressed, the answer is a new block, never a one-off pipeline.

## Using it (contract writers)

1. Create a branch, then add or edit a contract in `contracts/`.
2. Open a pull request. Within a few minutes the bot:
   - commits `plans/<name>.plan.lock.json` and the rendered `bundle/` to your branch
   - deploys to the PR's own test schemas (`<test catalog>.pr_<number>_bronze` / `_silver`)
   - runs the pipeline on synthetic data generated from the contract, then the governance
     and post-check tasks
   - comments with the chosen blocks, a reason for each, and the test run output
3. Read the report:
   - `ready to deploy` and a green check mean it works end to end.
   - `blocked` lists what to fix. For example, a freshness that no block can meet comes with
     the contract change that would make it feasible.
   - **Default? no** means the planner deviated from the catalog default; a reviewer should
     check its reason.
4. Merge to deploy to production. Closing the PR removes its test environment.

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
  table: main.silver.orders     # catalog.schema.table (the catalog is the production catalog)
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

Checked on top of the [JSON schema](harness/schemas/contract.schema.json):

- Keys and `sequence_by` must exist in `schema`.
- `cdc` and `scd` need `primary_keys` and `sequence_by`, and `cdc: true` needs `scd` other than `none`.
- PII columns need a `mask`, a primary key cannot be PII, and `privacy.gdpr` must be declared.
- `unique_current` requires `scd: type_2`.
- `schedule` cannot run less often than `freshness` allows.
- All contracts in a repository use the same production catalog.

What the generated pipeline does with these fields:

- Columns are cast to the contract types.
- `keyed_hash` columns are replaced by HMAC-SHA256, using a key from a secret scope. The result
  is stable for joins and can't be reversed without the key. `redact` stores NULL.
- `nullable: false`, `quality.not_null` and `allowed` become pipeline expectations that fail the update.
- `unique_current` runs as a post-check task after the pipeline.
- PII columns and the table are tagged in Unity Catalog.

## Settings (`harness.yaml`)

```yaml
project: my-data-platform                               # Asset Bundle name
test:
  catalog: harness_test                                 # per-PR test schemas go here
  landing_volume: /Volumes/harness_test/landing/files   # synthetic test data goes here
pii_secret_scope: harness                               # secret scope holding pii_hash_key
blocks: [blocks]                                        # optional: your own block directories
```

Every key is optional. Changing a name here changes it everywhere: bundle, workflows and test
runs. To regenerate `SETUP.md` and the workflows with new names or a new harness version, run
`harness init --force`. It also rewrites `README.md` and `contracts/orders.yaml`, so commit first
and review the diff. Locks that are still current are kept.

## How it adapts to constraints

You never name a tool; the constraints decide. Same contract, different constraints:

| Contract change | Ingest | Orchestration |
|---|---|---|
| S3 JSON, `@hourly` | Auto Loader | triggered job, hourly |
| `freshness: 1m` | Auto Loader | continuous pipeline |
| `source.kind: event_push`, `freshness: 10s` | Zerobus | continuous pipeline |
| `source: {kind: saas, system: salesforce, object: Order}`, `freshness: 30m` | Lakeflow Connect | triggered job every 15 min |
| files with `freshness: 10s` | **infeasible**: the report names the contract change that fixes it | – |

Without a `schedule`, a triggered job runs at least twice per freshness window, so one failed run
doesn't breach it. Continuous pipelines are the most expensive option (cost tier 3), so ask for
minute-level freshness only where it's needed.

## Why it is deterministic even though an AI plans it

1. **Feasibility is code.** Each block's `manifest.yaml` declares what it supports. Blocks that
   can't meet the contract are filtered out before the planner sees the options.
2. **The planner only has four tools**: `list_candidates`, `select_block`, `report_infeasible`
   and `finalize_plan`. It can't write code, invent blocks or skip validation, and an
   infeasible selection is refused.
3. **The plan is locked.** The lock pins blocks and their versions to the hash of the contract,
   the catalog and the harness version. While those are unchanged the lock is reused without a
   model call. Production deploys use `--frozen`, so no AI runs on the way to production.
4. **Rendering is pure templating** in a fixed stage order. The same lock always renders
   byte-identical output, and CI checks the committed `bundle/` against it.
5. **Every pipeline has the same shape:** ingest → prepare (cast, mask PII, expectations) →
   transform, with governance and post-check tasks around it.

### Planners

| `--planner` | Uses | Notes |
|---|---|---|
| `rules` | the catalog default for each stage | no model; the local default and the CI fallback |
| `openai` | any OpenAI-compatible API: Gemini (CI default), Groq, OpenRouter, Databricks Model Serving | `PLANNER_BASE_URL`, `PLANNER_MODEL`, `PLANNER_API_KEY` |
| `claude` | the Anthropic API | `ANTHROPIC_API_KEY` |

In CI, if the model is unavailable (an outage, a rate limit or a used-up quota), the workflow
warns and plans with `rules`, so the PR is not blocked. Contracts that are invalid or can't be
satisfied still fail.

## Block catalog

| Stage | Built-in blocks |
|---|---|
| ingest | `ingest_autoloader`, `ingest_zerobus`, `ingest_lakeflow_connect` (experimental) |
| transform | `transform_auto_cdc_scd2`, `transform_auto_cdc_scd1`, `transform_append` |
| privacy | `privacy_masking` (`keyed_hash` HMAC-SHA256 or `redact`, plus Unity Catalog tags) |
| quality | `quality_expectations` (pipeline expectations, fail on violation) |
| post_check | `post_check_unique_current` |
| orchestrate | `orchestrate_triggered_job`, `orchestrate_continuous` |

Among feasible blocks the default is the stable one before experimental, managed before custom,
then the lower cost tier, then the name.

**Your own blocks:** put them in a directory listed under `blocks:` in `harness.yaml`. They join
the built-in catalog and can't reuse a built-in name. A block is a `manifest.yaml` (name, stage,
version, description, `supports`) plus the templates for its stage. Copy the closest built-in
block from [`harness/blocks/`](harness/blocks) as a starting point. See
[CONTRIBUTING.md](CONTRIBUTING.md#adding-a-block) to contribute one upstream.

## Command line

```bash
harness init [dir]          # create a contracts repository
harness validate            # check contracts
harness build               # plan + check + render
harness plan [--planner rules|openai|claude] [--force] [--frozen]
harness check               # validate plan locks
harness render [--check]    # write bundle/, or verify it's current
harness report              # the PR report (markdown)
harness sample --out DIR    # synthetic data from the contracts
harness test-commands       # the bundle run commands a test run uses
harness ci-env --pr N       # test-run settings for a PR, as KEY=VALUE lines
```

`--root DIR` points at a project other than the current directory. The exit code is 1 for an
invalid or infeasible contract, and 3 when the planner model is unavailable.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Workflows show as skipped | `DATABRICKS_HOST` isn't set yet. Follow `SETUP.md`. |
| `Function calling is not enabled for this model` | `PLANNER_MODEL` points at a model without tool use. Use a Flash model. |
| `503 high demand` / `429 exceeded your current quota` | Provider capacity or quota. CI falls back to `rules`; re-plan later with `--force`. |
| `Catalog '...' does not exist` | Run the SQL in `SETUP.md` step 3. |
| `Secret does not exist with scope: ... key: pii_hash_key` | Create the secret scope and key, and grant the service principal READ (`SETUP.md` step 4). |
| `An active update ... already exists` | An earlier run's update is still going. Test runs use `--restart`, so re-running clears it. |
| `Cluster ... was terminated` right after another run | Two runs overlapped. Re-run once. |
| `EXPECTATION_VIOLATION ... <rule>` | The data broke a contract rule. In a PR test run, the report shows the row. |
| `contract changed since the plan was locked` | Expected after editing a contract. CI re-plans; locally run `harness plan`. |
| `put-acl ... command not found` | Backticks around an ID in a shell; remove them. |

## Known limitations

- `ingest_lakeflow_connect` is experimental: confirm that change data feed is enabled on its
  destination table. Source deletes are not propagated.
- Zerobus test runs need CI to push synthetic events; the sample generator only writes files today.
- One production catalog per repository.
- Schema evolution means re-planning when the contract changes. There is no breaking-change
  classifier or production full-refresh gate yet.

## Contributing

Issues and pull requests are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). The
[example project](examples/orders) is deployed to a real Databricks workspace on every pull
request from this repository's branches. Report security issues privately ([SECURITY.md](SECURITY.md)).

## License

[Apache License 2.0](LICENSE).
