"""`harness init`: create a contracts repository that is ready for CI.

The result has settings, an example contract, GitHub workflows pinned to this harness version,
a SETUP.md with the one-time GitHub and Databricks steps, and a first plan and bundle, so it is
consistent from the first commit.
"""

from __future__ import annotations

import re
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from harness import __version__
from harness.catalog import Catalog
from harness.config import CONFIG_FILE, load_config
from harness.contract import find_contracts, load_contract
from harness.plan import read_lock, write_lock
from harness.planners.rules import plan_with_rules
from harness.render import Unit, render_bundle, write_bundle

INIT_TEMPLATES = Path(__file__).parent / "templates" / "init"
WORKFLOWS = ("contract-pr", "pr-cleanup", "deploy-prod")
PROJECT_TRIGGER_PATHS = ["contracts/**", "plans/**", "blocks/**", CONFIG_FILE]


class InitError(ValueError):
    """Raised when a project cannot be created."""


def package_spec() -> str:
    """What generated workflows install: this exact harness version, with the OpenAI-compatible planner."""
    return f"data-contract-harness[openai]=={__version__}"


def _environment() -> Environment:
    # [[ ]] / [% %] delimiters, because GitHub Actions uses ${{ }} in the same files.
    return Environment(
        loader=FileSystemLoader(INIT_TEMPLATES),
        undefined=StrictUndefined,
        keep_trailing_newline=True,
        trim_blocks=True,
        lstrip_blocks=True,
        variable_start_string="[[",
        variable_end_string="]]",
        block_start_string="[%",
        block_end_string="%]",
        comment_start_string="[#",
        comment_end_string="#]",
    )


def render_workflows(
    *, harness: str, install: str | None, paths: list[str], root: str, include_prod: bool
) -> dict[str, str]:
    """Workflow files keyed by file name.

    ``harness`` is the command that runs the CLI, ``install`` an optional setup command, ``paths``
    the files that trigger the workflows, and ``root`` the project directory prefix ("" or "x/").
    """
    env = _environment()
    names = [w for w in WORKFLOWS if include_prod or w != "deploy-prod"]
    return {
        f"{name}.yml": env.get_template(f"workflows/{name}.yml.j2").render(
            version=__version__, harness=harness, install=install, paths=paths, root=root
        )
        for name in names
    }


def _default_project_name(directory: Path) -> str:
    name = re.sub(r"[^A-Za-z0-9_-]+", "-", directory.resolve().name).strip("-_")
    return name or "data-platform"


def init_project(directory: Path, project: str | None = None, force: bool = False) -> list[Path]:
    project = project or _default_project_name(directory)
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_-]*$", project):
        raise InitError(f"project name must be letters, digits, '_' or '-', got {project!r}")
    env = _environment()
    files = {
        CONFIG_FILE: env.get_template("harness.yaml.j2").render(project=project),
        "contracts/orders.yaml": (INIT_TEMPLATES / "contracts" / "orders.yaml").read_text(),
        ".gitignore": (INIT_TEMPLATES / "gitignore").read_text(),
        "README.md": env.get_template("README.md.j2").render(project=project, package=package_spec()),
    }
    for name, text in render_workflows(
        harness=f"uvx --from '{package_spec()}' harness",
        install=None,
        paths=PROJECT_TRIGGER_PATHS,
        root="",
        include_prod=True,
    ).items():
        files[f".github/workflows/{name}"] = text

    existing = sorted(rel for rel in [*files, "SETUP.md"] if (directory / rel).exists())
    if existing and not force:
        raise InitError(f"{directory} already has {', '.join(existing)}; use --force to overwrite")

    written = []
    for rel, text in files.items():
        path = directory / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        written.append(path)

    config = load_config(directory)
    setup = directory / "SETUP.md"
    setup.write_text(
        env.get_template("SETUP.md.j2").render(project=project, config=config, volume=config.landing_volume_parts)
    )
    written.append(setup)

    # First plan and bundle with catalog defaults, so the repository is consistent from the start.
    catalog = Catalog(config.block_dirs)
    units = []
    for contract_file in find_contracts(config.contracts_dir):
        contract = load_contract(contract_file)
        plan = read_lock(config.plans_dir, contract)
        if plan is None or not plan.is_current(contract, catalog):  # keep current (possibly AI-made) locks
            plan = plan_with_rules(contract, catalog)
            written.append(write_lock(config.plans_dir, contract, plan))
        units.append(Unit(contract, plan))
    written += write_bundle(render_bundle(units, catalog, config), config.bundle_dir)
    return written
