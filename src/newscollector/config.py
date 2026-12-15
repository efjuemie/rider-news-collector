import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import yaml

from .index.importer import has_credentials


def validate_config_urls(value, key=""):
    if isinstance(value, dict):
        for name, item in value.items():
            validate_config_urls(item, str(name).lower())
    elif isinstance(value, list):
        for item in value:
            validate_config_urls(item, key)
    elif isinstance(value, str) and ("://" in value or key.endswith("url")) and has_credentials(value):
        raise ValueError("Sensitive URL in configuration")


@dataclass(frozen=True)
class Search:
    start_date: date
    end_date: date
    order: str
    initial_window: str
    reported_display_cap: int
    split_threshold: int
    keyword_tiers: list[str]


@dataclass(frozen=True)
class Index:
    page_delay_seconds: list[float]
    detail_delay_seconds: list[float]
    page_timeout_seconds: float


@dataclass(frozen=True)
class Fetch:
    global_concurrency: int
    per_host_concurrency: int
    per_host_min_interval_seconds: float
    connect_timeout_seconds: float
    read_timeout_seconds: float
    max_attempts: int
    defer_browser_render: bool

    def __post_init__(self):
        if min(self.global_concurrency, self.per_host_concurrency, self.max_attempts) < 1:
            raise ValueError("Concurrency and max_attempts must be positive")
        if self.per_host_min_interval_seconds < 0:
            raise ValueError("Negative request interval")


@dataclass(frozen=True)
class Scheduler:
    detail_workers_per_source: int | dict[str, int] = 1

    def __post_init__(self):
        workers = self.detail_workers_per_source
        for n in workers.values() if isinstance(workers, dict) else [workers]:
            if type(n) is not int or n < 1:
                raise ValueError("detail_workers_per_source must specify positive integers")

    def workers(self, source):
        workers = self.detail_workers_per_source
        return workers.get(source, 1) if isinstance(workers, dict) else workers


@dataclass(frozen=True)
class Retry:
    auto_enabled: bool = True
    backoff_seconds: list[float] = field(default_factory=lambda: [15, 60, 180])
    jitter_ratio: float = 0.2
    max_auto_retries: int = 3
    max_idle_wait_seconds: float = 120

    def __post_init__(self):
        if not self.backoff_seconds or min(self.backoff_seconds) < 0 or not 0 <= self.jitter_ratio <= 1:
            raise ValueError("Invalid retry backoff")
        if self.max_auto_retries < 0 or self.max_idle_wait_seconds < 0:
            raise ValueError("Invalid retry limits")


@dataclass(frozen=True)
class Parse:
    worker_threads: int
    default_engine: str
    fallback_engine: str


@dataclass(frozen=True)
class Paths:
    db_path: Path
    html_dir: Path
    exports_dir: Path
    diagnostics_dir: Path
    logs_dir: Path
    chrome_profile_dir: Path


@dataclass(frozen=True)
class ExportConfig:
    default_carrier: str = "newspaper"
    explicit: bool = False

    def __post_init__(self):
        if self.default_carrier not in ("all", "newspaper", "website", "unknown"):
            raise ValueError("Invalid export.default_carrier")


@dataclass(frozen=True)
class Config:
    search: Search
    index: Index
    fetch: Fetch
    parse: Parse
    paths: Paths
    keywords: dict[str, list[str]]
    templates: list[dict]
    selectors: dict
    probes: dict[str, str | None]
    config_json: str
    xhr: dict | None = None
    sources: dict | list[str] = field(default_factory=dict)
    newspapers: dict = field(default_factory=dict)
    plan_name: str | None = None
    scheduler: Scheduler = field(default_factory=Scheduler)
    retry: Retry = field(default_factory=Retry)
    export: ExportConfig = field(default_factory=ExportConfig)

    def enabled_sources(self) -> list[str]:
        if isinstance(self.sources, list):
            return self.sources
        return [name for name, settings in self.sources.items()
                if (settings.get("enabled", True) if isinstance(settings, dict) else settings is not False)]

    @property
    def config_hash(self) -> str:
        return hashlib.sha256(self.config_json.encode()).hexdigest()


def load_config(path: Path | str = Path("config/default.yaml")) -> Config:
    path = Path(path).resolve()
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    validate_config_urls(raw)
    value = raw.get("keywords_file")
    if value is not None and (
        not isinstance(value, str)
        or not value.strip()
        or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]+:", value.strip())
        or "://" in value
        or has_credentials(value)
    ):
        raise ValueError("Invalid keywords_file")
    if "export" in raw and raw["export"] is not None and not isinstance(raw["export"], dict):
        raise ValueError("Invalid export section")
    sections = ("index", "fetch", "parse", "paths")
    limits = {"reported_display_cap": 10000, "split_threshold": 8500}
    default_path = path.with_name("default.yaml")
    defaults = {}
    missing = any(key not in raw for key in sections)
    if missing or (limits.keys() - raw["search"].keys() and default_path.exists()):
        defaults = yaml.safe_load(default_path.read_text("utf-8"))
    if missing:
        for key in sections:
            raw.setdefault(key, defaults[key])
        raw["scheduler"] = {**defaults.get("scheduler", {}), **raw.get("scheduler", {})}
        raw["retry"] = {**defaults.get("retry", {}), **raw.get("retry", {})}
    for key, fallback in limits.items():
        raw["search"].setdefault(key, defaults.get("search", {}).get(key, fallback))
    keywords = path.with_name("keywords.yaml")
    if value is not None:
        keywords = path.parent.parent / value
        if not keywords.is_file():
            keywords = path.parent / value
        if Path(value).is_absolute():
            root = path.parent.parent
            raw["keywords_file"] = keywords.relative_to(root).as_posix() if keywords.is_relative_to(root) else keywords.name
    raw["keywords"] = yaml.safe_load(keywords.read_text("utf-8"))
    for name in ("media_templates", "ringdata_selectors"):
        raw[name] = yaml.safe_load(path.with_name(name + ".yaml").read_text(encoding="utf-8"))
    for name in ("sources", "newspapers"):
        extra = path.with_name(name + ".yaml")
        if extra.exists() and name not in raw:
            settings = yaml.safe_load(extra.read_text("utf-8")) or {}
            raw[name] = settings.get(name, settings) if isinstance(settings, dict) else settings
    for file in sorted(path.with_name("newspapers").glob("*.yaml")):
        settings = yaml.safe_load(file.read_text("utf-8"))
        raw.setdefault("newspapers", {})[settings["source_id"]] = settings
    validate_config_urls(raw)
    for key in ("start_date", "end_date"):
        raw["search"][key] = date.fromisoformat(str(raw["search"][key]))
    search = Search(**raw["search"])
    if search.start_date > search.end_date or search.split_threshold < 1:
        raise ValueError("Invalid search range or threshold")
    # Keep profile links visible until browser-launch checks every component.
    paths = Paths(**{k: Path(os.path.abspath(path.parent.parent / v)) if k == "chrome_profile_dir"
                     else (path.parent.parent / v).resolve() for k, v in raw["paths"].items()})
    export = raw.get("export") or {}
    # Hash configured paths, independent of the checkout directory.
    canonical = json.dumps(raw, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return Config(search, Index(**raw["index"]), Fetch(**raw["fetch"]), Parse(**raw["parse"]),
                  paths, raw["keywords"], raw["media_templates"]["templates"],
                  **raw["ringdata_selectors"], config_json=canonical, retry=Retry(**raw.get("retry", {})),
                  scheduler=Scheduler(**raw.get("scheduler", {})),
                  export=ExportConfig(export.get("default_carrier", "newspaper"), "default_carrier" in export),
                  plan_name=raw.get("plan_name"), sources=raw.get("sources", {}), newspapers=raw.get("newspapers", {}))
