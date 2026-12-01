# Changelog

## 0.2.0

First open-source release.

- `pip install data-contract-harness` / `uvx`; `harness init` creates a ready-to-use contracts
  repository: settings, example contract, CI workflows pinned to the harness version, a
  SETUP.md for GitHub and Databricks, and a first plan and bundle.
- `harness.yaml` holds every environment-specific name (test catalog, landing volume, secret
  scope, bundle name) and lets teams add their own blocks.
- Planners: `rules` (no model), `openai` (Gemini, Groq, OpenRouter, Databricks Model Serving)
  and `claude`. CI falls back to `rules` when the model is unavailable.
- Built-in blocks for Auto Loader, Zerobus, Lakeflow Connect, AUTO CDC SCD1/SCD2, append,
  PII masking, expectations, the `unique_current` post-check, and triggered or continuous
  orchestration.
- PR test runs start from a clean slate, and PR reports redact workspace URLs and user IDs.
- Closing a PR cancels any running test deploy before tearing down its test environment.

## 0.1.0

Internal prototype.
