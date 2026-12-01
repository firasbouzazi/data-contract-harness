## What and why

## Checklist

- [ ] `uv run ruff format . && uv run ruff check .` and `uv run pytest -q` pass
- [ ] New or changed blocks have planning and rendering tests, and a bumped `version` if behaviour changed
- [ ] After template changes: `uv run python scripts/update_workflows.py` and `uv run harness --root examples/orders build`
- [ ] `CHANGELOG.md` updated for user-visible changes
