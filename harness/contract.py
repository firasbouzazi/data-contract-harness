"""Load, validate and normalize data contracts.

A contract is the only thing a contract writer authors. Everything the harness does later
(planning, rendering, deploying) reads the normalized :class:`Contract`, never the raw YAML.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

import jsonschema
import yaml

_DURATION_RE = re.compile(r"^([0-9]+)(s|m|h|d)$")
_DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_EVERY_RE = re.compile(r"^@every\s+([0-9]+(?:s|m|h|d))$")
_SCHEDULE_ALIASES = {
    "@hourly": ("0 0 * * * ?", 3600),
    "@daily": ("0 0 0 * * ?", 86400),
}
_FILE_SCHEMES = ("s3://", "abfss://", "gs://", "/Volumes/")


class ContractError(ValueError):
    """Raised when a contract is invalid. Carries every problem found, not just the first."""

    def __init__(self, path: str, problems: list[str]):
        self.path = path
        self.problems = problems
        super().__init__(f"{path}: " + "; ".join(problems))


@dataclass(frozen=True)
class Column:
    name: str
    type: str
    nullable: bool = True
    pii: bool = False
    mask: str | None = None
    allowed: tuple[Any, ...] | None = None

    @property
    def spark_type(self) -> str:
        return self.type.upper()


@dataclass(frozen=True)
class Source:
    kind: str
    location: str | None = None
    format: str | None = None
    system: str | None = None
    object: str | None = None
    connection: str | None = None


@dataclass(frozen=True)
class Target:
    table: str
    primary_keys: tuple[str, ...] = ()
    sequence_by: str | None = None
    scd: str = "none"
    cdc: bool = False

    @property
    def catalog(self) -> str:
        return self.table.split(".")[0]

    @property
    def schema(self) -> str:
        return self.table.split(".")[1]

    @property
    def table_name(self) -> str:
        return self.table.split(".")[2]

    @property
    def scd_type(self) -> int:
        return {"none": 0, "type_1": 1, "type_2": 2}[self.scd]


@dataclass(frozen=True)
class Contract:
    name: str
    path: str
    sha256: str
    source: Source
    target: Target
    columns: tuple[Column, ...]
    owner: str | None = None
    schedule: str | None = None
    quartz_cron: str | None = None
    schedule_interval_seconds: int | None = None
    freshness_seconds: int | None = None
    gdpr: str = "none"
    quality: tuple[tuple[str, tuple[str, ...]], ...] = field(default_factory=tuple)

    @property
    def filename(self) -> str:
        return Path(self.path).name

    @property
    def pii_columns(self) -> tuple[Column, ...]:
        return tuple(c for c in self.columns if c.pii)

    @property
    def masks(self) -> frozenset[str]:
        return frozenset(c.mask for c in self.columns if c.mask)

    @property
    def quality_rules(self) -> frozenset[str]:
        """Every rule kind the quality stage must enforce, including ones implied by the schema."""
        rules = {kind for kind, _ in self.quality if kind != "unique_current"}
        if any(not c.nullable for c in self.columns):
            rules.add("not_null")
        if any(c.allowed for c in self.columns):
            rules.add("allowed")
        return frozenset(rules)

    @property
    def post_check_rules(self) -> frozenset[str]:
        return frozenset(kind for kind, _ in self.quality if kind == "unique_current")

    def not_null_columns(self) -> list[str]:
        cols = [c.name for c in self.columns if not c.nullable]
        for kind, names in self.quality:
            if kind == "not_null":
                cols.extend(names)
        return sorted(set(cols))

    def rule_columns(self, kind: str) -> list[tuple[str, ...]]:
        return [names for k, names in self.quality if k == kind]

    def to_dict(self) -> dict[str, Any]:
        """Normalized view used in prompts and reports (stable key order)."""
        return {
            "name": self.name,
            "owner": self.owner,
            "source": self.source.__dict__,
            "target": {**self.target.__dict__, "primary_keys": list(self.target.primary_keys)},
            "schedule": self.schedule,
            "freshness_seconds": self.freshness_seconds,
            "gdpr": self.gdpr,
            "columns": [{**c.__dict__, "allowed": list(c.allowed) if c.allowed else None} for c in self.columns],
            "quality": [{kind: list(names)} for kind, names in self.quality],
        }


def parse_duration(value: str) -> int:
    match = _DURATION_RE.match(value)
    if not match:
        raise ValueError(f"invalid duration {value!r}, expected e.g. 30s, 15m, 2h, 1d")
    return int(match.group(1)) * _DURATION_UNITS[match.group(2)]


def parse_schedule(value: str) -> tuple[str, int | None]:
    """Return (quartz cron, interval seconds or None if not a fixed interval)."""
    if value in _SCHEDULE_ALIASES:
        return _SCHEDULE_ALIASES[value]
    every = _EVERY_RE.match(value)
    if every:
        seconds = parse_duration(every.group(1))
        if seconds < 60 or seconds % 60:
            raise ValueError(f"@every interval must be whole minutes, got {value!r}")
        minutes = seconds // 60
        if minutes < 60:
            return f"0 0/{minutes} * * * ?", seconds
        if minutes % 60 == 0 and minutes // 60 < 24:
            return f"0 0 0/{minutes // 60} * * ?", seconds
        raise ValueError(f"@every interval {value!r} must divide an hour or a day")
    fields = value.split()
    if len(fields) in (6, 7):  # already a quartz expression
        return value, None
    raise ValueError(f"unsupported schedule {value!r}: use @hourly, @daily, '@every 15m' or a quartz cron")


def _load_schema() -> dict[str, Any]:
    text = resources.files("harness").joinpath("schemas/contract.schema.json").read_text()
    return json.loads(text)


def _infer_source_kind(raw: dict[str, Any]) -> str | None:
    if raw.get("kind"):
        return raw["kind"]
    if raw.get("location", "").startswith(_FILE_SCHEMES):
        return "files"
    return None


def _check_semantics(raw: dict[str, Any], problems: list[str]) -> None:
    columns = {c["name"]: c for c in raw["schema"]}
    target = raw["target"]
    source = raw["source"]
    kind = _infer_source_kind(source)

    if len(columns) != len(raw["schema"]):
        problems.append("schema: duplicate column names")
    if kind is None:
        problems.append("source: set 'kind' or a 'location' on cloud storage (s3://, abfss://, gs://, /Volumes/)")
    elif kind == "files" and not (source.get("location") and source.get("format")):
        problems.append("source: kind 'files' needs 'location' and 'format'")
    elif kind in ("saas", "database") and not (source.get("system") and source.get("object")):
        problems.append(f"source: kind '{kind}' needs 'system' and 'object'")

    for key in target.get("primary_keys", []):
        if key not in columns:
            problems.append(f"target.primary_keys: column '{key}' is not in schema")
    seq = target.get("sequence_by")
    if seq and seq not in columns:
        problems.append(f"target.sequence_by: column '{seq}' is not in schema")
    scd = target.get("scd", "none")
    if scd != "none" and not (target.get("primary_keys") and seq):
        problems.append(f"target.scd {scd} needs primary_keys and sequence_by")
    if target.get("cdc") and not (target.get("primary_keys") and seq):
        problems.append("target.cdc needs primary_keys and sequence_by")
    if target.get("cdc") and scd == "none":
        problems.append("target.cdc is true but scd is 'none': choose type_1 or type_2")

    for col in raw["schema"]:
        if col.get("pii") and not col.get("mask"):
            problems.append(f"schema.{col['name']}: pii columns must declare a mask")
        if col.get("mask") and not col.get("pii"):
            problems.append(f"schema.{col['name']}: mask is set but pii is not true")
        if col["name"] in target.get("primary_keys", []) and col.get("pii"):
            problems.append(f"schema.{col['name']}: a primary key cannot be masked pii")
    has_pii = any(c.get("pii") for c in raw["schema"])
    gdpr = raw.get("privacy", {}).get("gdpr", "none")
    if has_pii and gdpr == "none":
        problems.append("privacy.gdpr: contract has pii columns, declare personal_data or special_category")

    for rule in raw.get("quality", []):
        ((kind_, names),) = rule.items()
        for name in names:
            if name not in columns:
                problems.append(f"quality.{kind_}: column '{name}' is not in schema")
        if kind_ == "unique_current" and scd != "type_2":
            problems.append("quality.unique_current only applies to scd type_2 targets")

    schedule = raw.get("schedule")
    interval = None
    if schedule:
        try:
            _, interval = parse_schedule(schedule)
        except ValueError as e:
            problems.append(f"schedule: {e}")
    freshness = raw.get("freshness")
    if freshness and interval and interval > parse_duration(freshness):
        problems.append(f"schedule {schedule!r} runs less often than freshness {freshness!r} allows")


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_contract(path: str | Path) -> Contract:
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text())
    except yaml.YAMLError as e:
        raise ContractError(str(path), [f"invalid YAML: {e}"]) from e
    if not isinstance(raw, dict):
        raise ContractError(str(path), ["contract must be a mapping"])

    validator = jsonschema.Draft202012Validator(_load_schema())
    problems = [
        f"{'.'.join(str(p) for p in err.absolute_path) or '<root>'}: {err.message}"
        for err in sorted(validator.iter_errors(raw), key=lambda e: list(map(str, e.absolute_path)))
    ]
    if problems:
        raise ContractError(str(path), problems)
    _check_semantics(raw, problems)
    if problems:
        raise ContractError(str(path), problems)

    src, tgt = raw["source"], raw["target"]
    quartz, interval = parse_schedule(raw["schedule"]) if raw.get("schedule") else (None, None)
    freshness = parse_duration(raw["freshness"]) if raw.get("freshness") else interval
    name = raw.get("name") or tgt["table"].split(".")[-1]
    return Contract(
        name=name,
        path=str(path),
        sha256=file_sha256(path),
        owner=raw.get("owner"),
        source=Source(
            kind=_infer_source_kind(src),
            location=src.get("location"),
            format=src.get("format"),
            system=src.get("system"),
            object=src.get("object"),
            connection=src.get("connection"),
        ),
        target=Target(
            table=tgt["table"],
            primary_keys=tuple(tgt.get("primary_keys", ())),
            sequence_by=tgt.get("sequence_by"),
            scd=tgt.get("scd", "none"),
            cdc=bool(tgt.get("cdc", False)),
        ),
        columns=tuple(
            Column(
                name=c["name"],
                type=c["type"],
                nullable=c.get("nullable", True),
                pii=c.get("pii", False),
                mask=c.get("mask"),
                allowed=tuple(c["allowed"]) if c.get("allowed") else None,
            )
            for c in raw["schema"]
        ),
        schedule=raw.get("schedule"),
        quartz_cron=quartz,
        schedule_interval_seconds=interval,
        freshness_seconds=freshness,
        gdpr=raw.get("privacy", {}).get("gdpr", "none"),
        quality=tuple((k, tuple(v)) for rule in raw.get("quality", []) for k, v in rule.items()),
    )


def find_contracts(root: str | Path) -> list[Path]:
    root = Path(root)
    if root.is_file():
        return [root]
    return sorted(p for p in root.glob("*.y*ml") if p.suffix in (".yaml", ".yml"))
