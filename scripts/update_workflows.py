"""Regenerate this repository's integration-test workflows from the `harness init` templates.

The repository dogfoods its own templates: the example project in examples/orders/ is tested on
the maintainers' Databricks workspace with exactly the workflows `harness init` gives users, only
running the harness from source. tests/test_init.py fails if these files drift from the templates.

    uv run python scripts/update_workflows.py
"""

from __future__ import annotations

from pathlib import Path

from harness.init import render_workflows

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = "examples/orders"


def build_repo_workflows() -> dict[str, str]:
    return render_workflows(
        harness=f"uv run harness --root {EXAMPLE}",
        install="uv sync --extra openai",
        paths=["harness/**", f"{EXAMPLE}/**", "pyproject.toml", "uv.lock"],
        root=f"{EXAMPLE}/",
        include_prod=False,  # the example has no production; users get deploy-prod from `harness init`
    )


if __name__ == "__main__":
    for name, text in build_repo_workflows().items():
        path = ROOT / ".github" / "workflows" / name
        path.write_text(text)
        print(f"wrote {path.relative_to(ROOT)}")
