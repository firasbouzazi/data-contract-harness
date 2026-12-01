# Contributing

Thanks for helping. Bug reports, new blocks, docs and fixes are all welcome.

## Development setup

```bash
git clone https://github.com/firasbouzazi/data-contract-harness
cd data-contract-harness
uv sync --extra dev --extra claude --extra openai
uv run pytest -q
```

Before opening a pull request:

```bash
uv run ruff format . && uv run ruff check --fix .
uv run pytest -q
```

## Repository layout

| Path | What |
|---|---|
| `harness/` | the package: contract loading, catalog, planners, validators, renderer, CLI |
| `harness/blocks/` | the built-in block catalog (one directory per block) |
| `harness/templates/` | the pipeline/bundle skeleton, and `init/` for what `harness init` creates |
| `examples/orders/` | a complete example project, also used as the integration test |
| `scripts/update_workflows.py` | regenerates this repo's workflows from the `init` templates |
| `tests/` | pytest suite; no network or Databricks needed |

## Rules that keep the harness deterministic

- **Blocks are the only way to add behaviour.** A new capability is a new block with a manifest,
  templates and tests, never a special case in the renderer.
- **Feasibility is decided in code.** A block's `supports` must express everything a planner
  needs, so that it can't pick a block that doesn't fit.
- **Rendering is pure.** The same lock must render byte-identical output. Iterate in stage order,
  never in dict or file order.
- **Changing a block changes the catalog hash**, which makes every user's lock re-plan. Bump the
  block's `version` when its behaviour changes.

## Adding a block

1. Copy the closest block in `harness/blocks/` and rename its directory and `name`.
2. Declare `supports`. Use only the keys listed in `harness/catalog.py` (`_MATCHERS`); adding a
   key means adding a matcher and a requirement in `build_requirements`.
3. Write the templates for its stage (see the README's block section) and any `files` or `job_tasks`.
4. Add tests:
   - planning: when the block is and isn't chosen (`tests/test_planning.py`)
   - rendering: what it generates (`tests/test_render.py`)
5. If it can run in the example project, run `uv run harness --root examples/orders build` and
   commit the result.

Teams can also keep blocks in their own repository (`blocks:` in `harness.yaml`) without
contributing them upstream.

## Workflow templates

What `harness init` creates lives in `harness/templates/init/`. This repo's
`.github/workflows/contract-pr.yml` and `pr-cleanup.yml` are generated from the same templates;
after changing a template, run:

```bash
uv run python scripts/update_workflows.py
```

## Integration test on Databricks

`contract-pr.yml` deploys `examples/orders` to the maintainers' Databricks workspace for pull
requests from branches of this repository. It is skipped for forks, which get no secrets, so
contributors don't need a workspace. A maintainer can push your branch to run it.

## Releasing (maintainers)

1. Update `version` in `pyproject.toml` and `harness/__init__.py`, and add a `CHANGELOG.md` entry.
2. Run `uv run python scripts/update_workflows.py` and `uv run harness --root examples/orders build`,
   then commit.
3. Tag and push: `git tag v0.x.y && git push origin v0.x.y`. The `release` workflow tests,
   builds, publishes to PyPI and creates the GitHub release.

One-time PyPI setup: on https://pypi.org add a trusted publisher for project
`data-contract-harness` with owner `firasbouzazi`, repository `data-contract-harness`, workflow
`release.yml` and environment `pypi`. Then create the `pypi` environment in this repository's
settings.

## License

By contributing you agree that your contributions are licensed under the Apache License 2.0.
