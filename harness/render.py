"""Render validated plans into a Databricks Asset Bundle.

Rendering is pure templating: the plan names the blocks, each block's templates produce its
fragment, and the harness core (``harness/templates``) composes them into the same pipeline shape
every time: ingest -> prepare (cast, mask, expect) -> transform, inside one orchestration.
"""

from __future__ import annotations

import ast
import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from jinja2 import ChoiceLoader, Environment, FileSystemLoader, StrictUndefined

from harness.catalog import STAGES, Catalog
from harness.config import Config
from harness.contract import Contract
from harness.plan import Plan
from harness.validators import validate_plan

_TEMPLATES = Path(__file__).parent / "templates"
_CRON_LADDER = [  # (seconds, quartz) - intervals a derived schedule may use
    (300, "0 0/5 * * * ?"),
    (600, "0 0/10 * * * ?"),
    (900, "0 0/15 * * * ?"),
    (1800, "0 0/30 * * * ?"),
    (3600, "0 0 * * * ?"),
    (7200, "0 0 0/2 * * ?"),
    (10800, "0 0 0/3 * * ?"),
    (21600, "0 0 0/6 * * ?"),
    (43200, "0 0 0/12 * * ?"),
    (86400, "0 0 0 * * ?"),
]


class RenderError(ValueError):
    """Raised when a plan cannot be rendered or the rendered bundle is malformed."""


@dataclass(frozen=True)
class Unit:
    contract: Contract
    plan: Plan


def _backtick(name: str) -> str:
    return f"`{name}`"


def _sql_literal(value: Any) -> str:
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int | float):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


def build_expectations(contract: Contract) -> list[tuple[str, str]]:
    expectations = [(f"{col}_not_null", f"`{col}` IS NOT NULL") for col in contract.not_null_columns()]
    for col in contract.columns:
        if col.allowed:
            values = ", ".join(_sql_literal(v) for v in col.allowed)
            expr = f"`{col.name}` IN ({values})"
            if col.nullable:
                expr = f"`{col.name}` IS NULL OR {expr}"
            expectations.append((f"{col.name}_allowed", expr))
    return expectations


def compute_job_cron(contract: Contract) -> str:
    if contract.quartz_cron:
        return contract.quartz_cron
    if contract.freshness_seconds is None:
        return _CRON_LADDER[-1][1]
    # Run at least twice per freshness window so one failed run does not breach it.
    budget = contract.freshness_seconds // 2
    usable = [quartz for seconds, quartz in _CRON_LADDER if seconds <= budget]
    return usable[-1] if usable else _CRON_LADDER[0][1]


def _environment(catalog: Catalog) -> Environment:
    env = Environment(
        loader=ChoiceLoader([FileSystemLoader(_TEMPLATES), *(FileSystemLoader(r) for r in catalog.roots)]),
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    )
    env.filters["backtick"] = _backtick
    env.filters["py"] = json.dumps  # Python/JSON literal without Jinja's HTML escaping
    return env


class _ContractRenderer:
    def __init__(self, env: Environment, catalog: Catalog, unit: Unit):
        self.env = env
        self.catalog = catalog
        self.c = unit.contract
        self.plan = unit.plan
        # Iterate in pipeline stage order, never lock-file order, so output is identical for any planner.
        self.blocks = {
            stage: catalog.blocks[unit.plan.selections[stage].block]
            for stage in STAGES
            if stage in unit.plan.selections
        }
        self.base_ctx: dict[str, Any] = {"c": self.c, "n": self.c.name, "plan": self.plan}

    def _block_template(self, stage: str, filename: str, **extra: Any) -> str | None:
        block = self.blocks.get(stage)
        if block is None or not (block.path / filename).exists():
            return None
        template = self.env.get_template(f"{block.name}/{filename}")
        return template.render(**self.base_ctx, **extra).rstrip("\n")

    def _select_exprs(self) -> list[str]:
        exprs = []
        for col in self.c.columns:
            masked = col.mask and "privacy" in self.blocks
            if masked:
                exprs.append(self._block_template("privacy", "column.py.j2", col=col).strip())
            else:
                exprs.append(f'F.col("{col.name}").cast("{col.spark_type}").alias("{col.name}")')
        return exprs

    def _job_tasks(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        before, after = [], []
        for stage in self.blocks:
            for task in self.blocks[stage].job_tasks:
                (before if task["phase"] == "before_pipeline" else after).append(
                    {"key": task["key"], "pipeline": task.get("pipeline"), "python_file": task.get("python_file")}
                )
        return before, after

    def render(self) -> dict[str, str]:
        """Return {relative path: content} for this contract."""
        n = self.c.name
        tasks_before, tasks_after = self._job_tasks()
        fragments = {
            "ingest": self._block_template("ingest", "pipeline.py.j2", schema_hints=self._schema_hints()),
            "ingest_resources": self._block_template("ingest", "resources.yml.j2"),
            "privacy": self._block_template("privacy", "pipeline.py.j2"),
            "quality": self._block_template("quality", "pipeline.py.j2", expectations=build_expectations(self.c)),
            "transform": self._block_template("transform", "pipeline.py.j2"),
            "pipeline_settings": self._block_template("orchestrate", "pipeline_settings.yml.j2"),
            "jobs": self._block_template(
                "orchestrate",
                "resources.yml.j2",
                tasks_before=tasks_before,
                tasks_after=tasks_after,
                job_cron=compute_job_cron(self.c),
            ),
        }
        for required in ("ingest", "transform", "pipeline_settings"):
            if not fragments[required]:
                raise RenderError(f"{n}: the selected blocks provide no '{required}' fragment")
        fragments["jobs"] = fragments["jobs"] if fragments["jobs"] and fragments["jobs"].strip() else None
        ctx = {**self.base_ctx, "fragments": fragments, "select_exprs": self._select_exprs()}
        files = {
            f"src/{n}/pipeline.py": self.env.get_template("pipeline.py.j2").render(**ctx),
            f"resources/{n}.yml": self.env.get_template("resources.yml.j2").render(**ctx),
        }
        for block in self.blocks.values():
            for filename in block.files:
                template = self.env.get_template(f"{block.name}/{filename}.j2")
                files[f"src/{n}/{filename}"] = template.render(**self.base_ctx)
        return files

    def _schema_hints(self) -> str:
        return ", ".join(f"{col.name} {col.spark_type}" for col in self.c.columns)


def _check_output(files: dict[str, str]) -> None:
    for path, content in files.items():
        try:
            if path.endswith(".py"):
                ast.parse(content, filename=path)
            elif path.endswith(".yml"):
                yaml.safe_load(content)
        except (SyntaxError, yaml.YAMLError) as e:
            raise RenderError(f"rendered {path} is malformed: {e}") from e


def render_bundle(units: list[Unit], catalog: Catalog, config: Config | None = None) -> dict[str, str]:
    """Render every contract plus the shared databricks.yml. Plans must already be valid."""
    env = _environment(catalog)
    files: dict[str, str] = {}
    schemas: set[str] = set()
    continuous: set[str] = set()
    prod_catalogs = {u.contract.target.catalog for u in units}
    if len(prod_catalogs) > 1:
        raise RenderError(f"all contracts must target one catalog per bundle, found {sorted(prod_catalogs)}")
    for unit in sorted(units, key=lambda u: u.contract.name):
        problems = validate_plan(unit.contract, catalog, unit.plan)
        if problems:
            raise RenderError(f"{unit.contract.name}: plan is not valid:\n  " + "\n  ".join(problems))
        rendered = _ContractRenderer(env, catalog, unit).render()
        files.update(rendered)
        pipelines = yaml.safe_load(rendered[f"resources/{unit.contract.name}.yml"])["resources"]["pipelines"]
        continuous.update(name for name, spec in pipelines.items() if spec.get("continuous") is True)
        schemas.update({"bronze", unit.contract.target.schema})
    files["databricks.yml"] = env.get_template("databricks.yml.j2").render(
        schemas=sorted(schemas),
        continuous_pipelines=sorted(continuous),
        prod_catalog=next(iter(prod_catalogs), "main"),
        config=config or Config(root=Path(".")),
    )
    _check_output(files)
    return files


def write_bundle(files: dict[str, str], out_dir: str | Path) -> list[Path]:
    """Replace the generated parts of ``out_dir`` with ``files`` (stale outputs are removed)."""
    out = Path(out_dir)
    for generated in ("resources", "src"):
        if (out / generated).exists():
            shutil.rmtree(out / generated)
    written = []
    for rel, content in sorted(files.items()):
        path = out / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        written.append(path)
    return written


def build_test_run_commands(unit: Unit, catalog: Catalog) -> list[list[str]]:
    """`databricks bundle run` invocations that exercise one contract end to end in a test target.

    Every test run starts from scratch: the pipeline runs with --full-refresh-all, so tables and streaming
    checkpoints left by an earlier attempt cannot hide or repeat a result. Job tasks run around it in the
    same order as in production: setup tasks first, then the pipeline, then governance and post-checks.
    """
    n = unit.contract.name
    selected = [unit.plan.selections[stage].block for stage in STAGES if stage in unit.plan.selections]
    tasks = [t for name in selected for t in catalog.blocks[name].job_tasks]
    before = [t["key"] for t in tasks if t["phase"] == "before_pipeline"]
    after = [t["key"] for t in tasks if t["phase"] != "before_pipeline"]
    commands = []
    if before:
        commands.append(["databricks", "bundle", "run", f"{n}_job", "--only", ",".join(before)])
    # --restart replaces an update left running by an earlier attempt. Continuous pipelines are overridden
    # to triggered in the test target, so this is one update that finishes.
    commands.append(["databricks", "bundle", "run", "--restart", "--full-refresh-all", f"{n}_pipeline"])
    if after:
        commands.append(["databricks", "bundle", "run", f"{n}_job", "--only", ",".join(after)])
    return commands
