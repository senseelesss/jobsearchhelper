"""Watchlist of company career boards served by official public ATS job-board APIs."""

import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote, urlsplit

import yaml

SUPPORTED_ATS = ("greenhouse", "lever", "ashby", "smartrecruiters", "recruitee", "personio")
# Only Lever documents a separate regional instance (api.eu.lever.co).
INSTANCES = {"lever": ("", "eu")}
# Recruitee and Personio boards live on a per-company subdomain: keep slugs DNS-safe.
SUBDOMAIN_ATS = {"recruitee", "personio"}
SLUG_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
SUBDOMAIN_PATTERN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
MAX_ENABLED_COMPANIES = 100
BOARD_SCHEME = "ats"


@dataclass(frozen=True, slots=True)
class Company:
    name: str
    ats: str
    slug: str
    enabled: bool = True
    instance: str = ""

    def __post_init__(self) -> None:
        validate_board(self.ats, self.slug, self.instance)
        if not isinstance(self.name, str) or not 1 <= len(self.name.strip()) <= 120:
            raise ValueError("Company name must contain 1–120 characters")

    @property
    def key(self) -> str:
        """Stable, unique board label; also the daily source/run-stage name."""
        prefix = f"{self.ats}-{self.instance}" if self.instance else self.ats
        return f"{prefix}:{self.slug.lower()}"

    @property
    def url(self) -> str:
        """Pseudo URL that lets the daily collector dispatch boards next to searches."""
        suffix = f"?instance={self.instance}" if self.instance else ""
        return f"{BOARD_SCHEME}://{self.ats}/{quote(self.slug, safe='')}{suffix}"


@dataclass(frozen=True, slots=True)
class BoardSource:
    """The `.name`/`.url` shape `daily_cycle` expects from a saved search."""

    name: str
    url: str
    company: Company


def validate_board(ats: str, slug: str, instance: str = "") -> None:
    if ats not in SUPPORTED_ATS:
        raise ValueError(f"Unsupported ATS; use one of: {', '.join(SUPPORTED_ATS)}")
    if not isinstance(slug, str) or not SLUG_PATTERN.fullmatch(slug):
        raise ValueError("Board slug must match [A-Za-z0-9][A-Za-z0-9._-]{0,99}")
    if ats in SUBDOMAIN_ATS and not SUBDOMAIN_PATTERN.fullmatch(slug):
        raise ValueError(f"{ats} slugs are subdomains: letters, digits and inner hyphens")
    if instance not in INSTANCES.get(ats, ("",)):
        raise ValueError(f"Unsupported instance {instance!r} for {ats}")


def is_board_url(url: str) -> bool:
    return url.startswith(f"{BOARD_SCHEME}://")


def parse_board_url(url: str, name: str = "") -> Company:
    parsed = urlsplit(url)
    if parsed.scheme != BOARD_SCHEME:
        raise ValueError("Not an ATS board URL")
    query = dict(parse_qsl(parsed.query))
    slug = unquote(parsed.path.lstrip("/"))
    return Company(name or slug, parsed.netloc, slug, True, query.get("instance", ""))


def board_sources(companies: list[Company]) -> list[BoardSource]:
    return [BoardSource(company.key, company.url, company) for company in companies]


def load_companies(
    path: Path, *, include_disabled: bool = False, repository=None
) -> list[Company]:
    """Read the watchlist file, or the database copy when the file is absent."""
    if repository is not None and not path.exists():
        data = repository.config_value("companies")
    else:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return parse_companies(data, include_disabled=include_disabled)


def parse_companies(data, *, include_disabled: bool = False) -> list[Company]:
    if data is None:
        return []
    if not isinstance(data, dict) or not isinstance(data.get("companies", []), list):
        raise ValueError("Expected a YAML mapping with a companies list")
    companies: list[Company] = []
    seen: set[str] = set()
    for index, item in enumerate(data.get("companies") or [], start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Company #{index} must be a mapping")
        unknown = set(item) - {"name", "ats", "slug", "enabled", "instance"}
        if unknown:
            raise ValueError(f"Company #{index} has unknown keys: {', '.join(sorted(unknown))}")
        enabled = item.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"Company #{index}: enabled must be a YAML boolean")
        ats, slug = item.get("ats"), item.get("slug")
        instance = item.get("instance") or ""
        if not all(isinstance(value, str) for value in (ats, slug, instance)):
            raise ValueError(f"Company #{index}: ats, slug and instance must be strings")
        name = item.get("name") or slug
        if not isinstance(name, str):
            raise ValueError(f"Company #{index}: name must be a string")
        try:
            company = Company(name.strip(), ats.strip().lower(), slug.strip(), enabled, instance)
        except ValueError as error:
            raise ValueError(f"Company #{index}: {error}") from None
        if company.key in seen:
            raise ValueError(f"Duplicate board {company.key}")
        seen.add(company.key)
        companies.append(company)
    if sum(company.enabled for company in companies) > MAX_ENABLED_COMPANIES:
        raise ValueError(f"At most {MAX_ENABLED_COMPANIES} enabled companies are supported")
    return companies if include_disabled else [c for c in companies if c.enabled]
