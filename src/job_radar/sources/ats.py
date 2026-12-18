"""Company career boards via official public ATS job-board APIs.

Each supported ATS publishes a documented, unauthenticated read API for a single
company's open postings. Listings arrive with their descriptions (except
SmartRecruiters' list endpoint), so no detail pages are scraped. Every board is a
bounded, independent source: one broken board never hides another board's result.
"""

import html
import json
import re
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterator
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup

from job_radar.companies import Company
from job_radar.models import normalize_semantic_text
from job_radar.screening import load_rules
from job_radar.sources.base import CollectionBatch, PageClient, SourceVacancy

CONNECTOR_VERSIONS = {
    "greenhouse": "greenhouse-board-api-v1",
    "lever": "lever-postings-api-v1",
    "ashby": "ashby-posting-api-v1",
    "smartrecruiters": "smartrecruiters-posting-api-v1",
    "recruitee": "recruitee-offers-api-v1",
    "personio": "personio-xml-feed-v1",
}
MAX_DOCUMENT_CHARS = 10_000_000
MAX_XML_CHARS = 5_000_000
MAX_DESCRIPTION_CHARS = 20_000
SMARTRECRUITERS_PAGE_SIZE = 100
SMARTRECRUITERS_MAX_PAGES = 5
NATIVE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")
TRACKING_PARAMETERS = {
    "gh_src", "source", "src", "ref", "referrer", "trk", "fbclid", "gclid",
    "mc_cid", "mc_eid", "lever-source", "lever-source[]", "lever-origin",
}
# Broad regions where a remote role may well include Austria.
BROAD_REGION_TERMS = (
    "europe", "european union", "eu", "emea", "dach", "cee", "worldwide",
    "anywhere", "global", "international",
)
# Words that carry no place information; a location made only of these is unknown.
NON_PLACE_TERMS = (
    "remote", "remote first", "fully remote", "hybrid", "on site", "onsite", "office",
    "home office", "homeoffice", "work from home", "wfh", "multiple locations",
    "various locations", "flexible", "to be determined", "tbd", "n a", "unspecified",
    "location", "locations", "and", "or", "in", "from", "any",
)
BLOCK_TAGS = (
    "p", "div", "section", "article", "header", "footer", "h1", "h2", "h3", "h4", "h5",
    "h6", "ul", "ol", "table", "tr", "blockquote", "pre",
)


class SchemaError(ValueError):
    """The API answered, but not with the documented structure."""


@dataclass(frozen=True, slots=True)
class Posting:
    native_id: str
    title: str
    url: str
    locations: tuple[str, ...] = ()
    remote: bool = False
    hybrid: bool = False
    description: str = ""
    snippet: str = ""
    published_at: str = ""


@dataclass(slots=True)
class _Page:
    postings: list[Posting | None] = field(default_factory=list)
    reported_total: int | None = None
    failure: CollectionBatch | None = None


# --------------------------------------------------------------------- helpers


def api_url(board: Company, offset: int = 0) -> str:
    slug = quote(board.slug, safe="")
    if board.ats == "greenhouse":
        return f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
    if board.ats == "lever":
        host = "api.eu.lever.co" if board.instance == "eu" else "api.lever.co"
        return f"https://{host}/v0/postings/{slug}?mode=json"
    if board.ats == "ashby":
        return f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
    if board.ats == "smartrecruiters":
        return (
            f"https://api.smartrecruiters.com/v1/companies/{slug}/postings"
            f"?limit={SMARTRECRUITERS_PAGE_SIZE}&offset={offset}"
        )
    if board.ats == "recruitee":
        return f"https://{board.slug.lower()}.recruitee.com/api/offers/"
    if board.ats == "personio":
        return f"https://{board.slug.lower()}.jobs.personio.de/xml?language=en"
    raise ValueError(f"Unsupported ATS: {board.ats}")


def html_to_text(value: str, limit: int = MAX_DESCRIPTION_CHARS) -> str:
    """Readable plain text with paragraph and list structure preserved."""
    if not value or not value.strip():
        return ""
    soup = BeautifulSoup(value, "html.parser")
    for tag in soup(["script", "style", "noscript", "template", "iframe"]):
        tag.decompose()
    for tag in soup.find_all("br"):
        tag.replace_with("\n")
    for tag in soup.find_all("li"):
        # Editors often wrap list text in <p>; keep each bullet on one line.
        for inner in tag.find_all(["p", "div"]):
            inner.insert_after(" ")
            inner.unwrap()
        tag.insert_before("\n- ")
    for tag in soup.find_all(BLOCK_TAGS):
        tag.insert_before("\n\n")
        tag.insert_after("\n\n")
    return normalize_text(soup.get_text())[:limit].strip()


def normalize_text(value: str) -> str:
    lines = [
        re.sub(r"[ \t\r\f\v\u00a0\u200b]+", " ", line).strip()
        for line in value.replace("\r\n", "\n").split("\n")
    ]
    output: list[str] = []
    blank = False
    for line in lines:
        if not line:
            blank = bool(output)
            continue
        if blank:
            output.append("")
        output.append(line)
        blank = False
    return "\n".join(output)


def clean_url(value: Any) -> str:
    """Public posting URL without tracking parameters; empty when unusable."""
    if not isinstance(value, str) or len(value) > 2048:
        return ""
    parsed = urlsplit(value.strip())
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        return ""
    pairs = [
        (key, item)
        for key, item in parse_qsl(parsed.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in TRACKING_PARAMETERS
    ]
    return urlunsplit((parsed.scheme, parsed.netloc.lower(), parsed.path, urlencode(pairs), ""))


def iso_timestamp(value: Any) -> str:
    """ISO-8601 UTC timestamp from epoch milliseconds or an ISO-like string."""
    try:
        if isinstance(value, bool):
            return ""
        if isinstance(value, (int, float)):
            seconds = value / 1000 if value > 10**11 else value
            return datetime.fromtimestamp(seconds, timezone.utc).isoformat()
        if isinstance(value, str) and value.strip():
            text = value.strip().replace(" UTC", "+00:00").replace("Z", "+00:00")
            stamp = datetime.fromisoformat(text)
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            return stamp.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        pass
    return ""


def _native_id(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return ""
    text = str(value).strip()
    return text if NATIVE_ID.fullmatch(text) else ""


def _text(value: Any, limit: int = 300) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", " ", html.unescape(value)).strip()[:limit]


def _label(value: Any) -> str:
    if isinstance(value, dict):
        return _text(value.get("label") or value.get("name") or value.get("text"))
    return _text(value)


def _snippet(*parts: Any) -> str:
    return " · ".join(dict.fromkeys(filter(None, (_label(part) for part in parts))))[:300]


def _country(code: Any, name: Any = "") -> str:
    text = _text(name)
    if isinstance(code, str) and code.strip().upper() in {"AT", "AUT"}:
        return "Austria"
    return text


def _terms_present(text: str, terms) -> bool:
    return any(
        re.search(rf"\b{re.escape(normalize_semantic_text(term))}\b", text) for term in terms
    )


def is_target_geography(locations, rules=None) -> bool:
    """Keep Vienna/Austria, broad remote regions and unknown places; drop clear elsewhere."""
    active = rules or load_rules()
    texts = [normalize_semantic_text(item) for item in locations if item]
    texts = [text for text in texts if text]
    if not texts:
        return True
    joined = " | ".join(texts)
    if _terms_present(joined, [*active["vienna_terms"], *active["austria_terms"]]):
        return True
    if _terms_present(joined, BROAD_REGION_TERMS):
        return True
    filler = [*NON_PLACE_TERMS, *active["remote_terms"]]
    pattern = "|".join(
        rf"\b{re.escape(normalize_semantic_text(term))}\b"
        for term in sorted(filler, key=len, reverse=True)
    )
    residual = [re.sub(pattern, " ", text).strip() for text in texts]
    # Only remote/hybrid/vague words: the place is unknown, so keep it for review.
    return not any(residual)


def _location_label(locations, remote: bool, hybrid: bool) -> str:
    unique: list[str] = []
    for item in filter(None, (_text(item, 120) for item in locations)):
        words = f" {normalize_semantic_text(item)} "
        # "Wien" adds nothing after "Wien, Österreich"; keep the label short and stable.
        if not any(words in f" {normalize_semantic_text(kept)} " for kept in unique):
            unique.append(item)
    label = "; ".join(unique)
    normalized = normalize_semantic_text(label)
    if remote and "remote" not in normalized:
        unique.append("Remote")
    if hybrid and "hybrid" not in normalized:
        unique.append("Hybrid")
    return "; ".join(unique)[:300]


def _description(*sections: tuple[str, str]) -> str:
    """Join (heading, text) sections into one bounded plain-text description."""
    parts = []
    for heading, body in sections:
        body = body.strip()
        if not body:
            continue
        heading = _text(heading, 120)
        parts.append(f"{heading}\n{body}" if heading and heading not in body[:200] else body)
    return "\n\n".join(parts)[:MAX_DESCRIPTION_CHARS].strip()


def _dicts(value: Any) -> list[dict]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


# ------------------------------------------------------------------ extractors


def _greenhouse(data: Any, board: Company) -> tuple[Iterator[Posting | None], int | None]:
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        raise SchemaError("Greenhouse response has no jobs list")
    meta = data.get("meta")
    total = meta.get("total") if isinstance(meta, dict) else None

    def items():
        for item in data["jobs"]:
            if not isinstance(item, dict):
                yield None
                continue
            native = _native_id(item.get("id"))
            location = item.get("location")
            offices = [
                office.get("location") or office.get("name")
                for office in _dicts(item.get("offices"))
            ]
            locations = [location.get("name") if isinstance(location, dict) else location]
            content = item.get("content") if isinstance(item.get("content"), str) else ""
            yield Posting(
                native_id=native,
                title=_text(item.get("title")),
                url=clean_url(item.get("absolute_url"))
                or f"https://job-boards.greenhouse.io/{quote(board.slug, safe='')}/jobs/{native}",
                locations=tuple(_text(x) for x in [*locations, *offices] if _text(x)),
                description=html_to_text(html.unescape(content)),
                snippet=_snippet(*_dicts(item.get("departments"))),
                published_at=iso_timestamp(item.get("first_published")),
            )

    return items(), total if isinstance(total, int) and not isinstance(total, bool) else None


def _lever(data: Any, board: Company) -> tuple[Iterator[Posting | None], int | None]:
    if not isinstance(data, list):
        raise SchemaError("Lever response is not a postings list")
    host = "jobs.eu.lever.co" if board.instance == "eu" else "jobs.lever.co"

    def items():
        for item in data:
            if not isinstance(item, dict):
                yield None
                continue
            native = _native_id(item.get("id"))
            categories = item.get("categories") if isinstance(item.get("categories"), dict) else {}
            all_locations = categories.get("allLocations")
            locations = [
                categories.get("location"),
                *(all_locations if isinstance(all_locations, list) else []),
                _country(item.get("country")),
            ]
            workplace = _text(item.get("workplaceType")).casefold()
            plain = item.get("descriptionPlain")
            lists = [
                (_text(entry.get("text")), html_to_text(str(entry.get("content") or "")))
                for entry in _dicts(item.get("lists"))
            ]
            additional = item.get("additionalPlain")
            yield Posting(
                native_id=native,
                title=_text(item.get("text")),
                url=clean_url(item.get("hostedUrl"))
                or f"https://{host}/{quote(board.slug, safe='')}/{native}",
                locations=tuple(_text(x) for x in locations if _text(x)),
                remote=workplace == "remote",
                hybrid=workplace == "hybrid",
                description=_description(
                    (
                        "",
                        normalize_text(plain)
                        if isinstance(plain, str) and plain.strip()
                        else html_to_text(str(item.get("description") or "")),
                    ),
                    *lists,
                    (
                        "",
                        normalize_text(additional)
                        if isinstance(additional, str) and additional.strip()
                        else html_to_text(str(item.get("additional") or "")),
                    ),
                ),
                snippet=_snippet(
                    categories.get("team"), categories.get("department"),
                    categories.get("commitment"),
                ),
                published_at=iso_timestamp(item.get("createdAt")),
            )

    return items(), len(data)


def _ashby(data: Any, board: Company) -> tuple[Iterator[Posting | None], int | None]:
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        raise SchemaError("Ashby response has no jobs list")

    def items():
        for item in data["jobs"]:
            if not isinstance(item, dict):
                yield None
                continue
            if item.get("isListed") is False:
                continue
            native = _native_id(item.get("id"))
            address = item.get("address") if isinstance(item.get("address"), dict) else {}
            postal = address.get("postalAddress")
            postal = postal if isinstance(postal, dict) else {}
            country = postal.get("addressCountry")
            locations = [
                item.get("location"),
                *(entry.get("location") for entry in _dicts(item.get("secondaryLocations"))),
                postal.get("addressLocality"),
                _country(country, country),
            ]
            workplace = _text(item.get("workplaceType")).casefold()
            html_body = item.get("descriptionHtml")
            plain = item.get("descriptionPlain")
            yield Posting(
                native_id=native,
                title=_text(item.get("title")),
                url=clean_url(item.get("jobUrl"))
                or f"https://jobs.ashbyhq.com/{quote(board.slug, safe='')}/{native}",
                locations=tuple(_text(x) for x in locations if _text(x)),
                remote=item.get("isRemote") is True or workplace == "remote",
                hybrid=workplace == "hybrid",
                description=html_to_text(html_body)
                if isinstance(html_body, str) and html_body.strip()
                else normalize_text(plain if isinstance(plain, str) else "")[
                    :MAX_DESCRIPTION_CHARS
                ],
                snippet=_snippet(item.get("department"), item.get("team"), item.get("employmentType")),
                published_at=iso_timestamp(item.get("publishedAt")),
            )

    return items(), None


def _smartrecruiters(data: Any, board: Company) -> tuple[Iterator[Posting | None], int | None]:
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("content"), list)
        or not isinstance(data.get("totalFound"), int)
    ):
        raise SchemaError("SmartRecruiters response has no content/totalFound")

    def items():
        for item in data["content"]:
            if not isinstance(item, dict):
                yield None
                continue
            native = _native_id(item.get("id"))
            location = item.get("location") if isinstance(item.get("location"), dict) else {}
            city = _text(location.get("city"))
            country = _country(location.get("country"))
            place = location.get("fullLocation") or ", ".join(
                filter(None, (city, _text(location.get("region")), country))
            )
            yield Posting(
                native_id=native,
                title=_text(item.get("name")),
                url=f"https://jobs.smartrecruiters.com/{quote(board.slug, safe='')}/{native}",
                locations=tuple(x for x in (_text(place), country) if x),
                remote=location.get("remote") is True,
                hybrid=location.get("hybrid") is True,
                snippet=_snippet(
                    item.get("department"), item.get("function"),
                    item.get("typeOfEmployment"), item.get("experienceLevel"),
                ),
                published_at=iso_timestamp(item.get("releasedDate")),
            )

    return items(), data["totalFound"]


def _recruitee(data: Any, board: Company) -> tuple[Iterator[Posting | None], int | None]:
    if not isinstance(data, dict) or not isinstance(data.get("offers"), list):
        raise SchemaError("Recruitee response has no offers list")

    def items():
        for item in data["offers"]:
            if not isinstance(item, dict):
                yield None
                continue
            extra = [
                ", ".join(filter(None, (_text(entry.get("city")),
                                        _country(entry.get("country_code"), entry.get("country")))))
                for entry in _dicts(item.get("locations"))
            ]
            locations = [
                item.get("location"),
                item.get("city"),
                _country(item.get("country_code"), item.get("country")),
                *extra,
            ]
            yield Posting(
                native_id=_native_id(item.get("id")),
                title=_text(item.get("title")),
                url=clean_url(item.get("careers_url")),
                locations=tuple(_text(x) for x in locations if _text(x)),
                remote=item.get("remote") is True,
                hybrid=item.get("hybrid") is True,
                description=_description(
                    ("", html_to_text(str(item.get("description") or ""))),
                    ("Requirements", html_to_text(str(item.get("requirements") or ""))),
                ),
                snippet=_snippet(item.get("department"), item.get("employment_type_code")),
                published_at=iso_timestamp(item.get("published_at") or item.get("created_at")),
            )

    return items(), None


def _xml_text(element: ElementTree.Element | None, path: str) -> str:
    """Element content; nested (non-CDATA) markup is kept as HTML for html_to_text."""
    found = element.find(path) if element is not None else None
    if found is None:
        return ""
    inner = (found.text or "") + "".join(
        ElementTree.tostring(child, encoding="unicode") for child in found
    )
    return inner.strip()


def _personio(data: Any, board: Company) -> tuple[Iterator[Posting | None], int | None]:
    if not isinstance(data, ElementTree.Element) or data.tag != "workzag-jobs":
        raise SchemaError("Personio feed root is not workzag-jobs")
    positions = data.findall("position")
    host = f"https://{board.slug.lower()}.jobs.personio.de"

    def items():
        for position in positions:
            native = _native_id(_xml_text(position, "id"))
            offices = [_xml_text(position, "office")] + [
                (office.text or "").strip() for office in position.findall("additionalOffices/office")
            ]
            sections = [
                (_xml_text(entry, "name"), html_to_text(_xml_text(entry, "value")))
                for entry in position.findall("jobDescriptions/jobDescription")
            ]
            yield Posting(
                native_id=native,
                title=_text(_xml_text(position, "name")),
                url=f"{host}/job/{native}",
                locations=tuple(_text(x) for x in offices if _text(x)),
                description=_description(*sections),
                snippet=_snippet(
                    _xml_text(position, "subcompany"), _xml_text(position, "department"),
                    _xml_text(position, "employmentType"), _xml_text(position, "schedule"),
                    _xml_text(position, "seniority"),
                ),
                published_at=iso_timestamp(_xml_text(position, "createdAt")),
            )

    return items(), len(positions)


EXTRACTORS = {
    "greenhouse": _greenhouse,
    "lever": _lever,
    "ashby": _ashby,
    "smartrecruiters": _smartrecruiters,
    "recruitee": _recruitee,
    "personio": _personio,
}


# ---------------------------------------------------------------- parse/collect


def _decode(ats: str, document: str) -> Any:
    if ats == "personio":
        if len(document) > MAX_XML_CHARS:
            raise SchemaError("XML feed exceeds the size limit")
        # Never resolve DTDs or entities from a remote feed.
        if re.search(r"<!\s*(DOCTYPE|ENTITY)", document, re.IGNORECASE):
            raise SchemaError("XML feed contains a DOCTYPE/ENTITY declaration")
        try:
            return ElementTree.fromstring(document.lstrip("\ufeff"))
        except ElementTree.ParseError:
            raise SchemaError("Malformed XML") from None
    if len(document) > MAX_DOCUMENT_CHARS:
        raise SchemaError("Response exceeds the size limit")
    try:
        return json.loads(document)
    except ValueError:
        raise SchemaError("Malformed JSON") from None


def _http_failure(status_code: int, url: str) -> CollectionBatch | None:
    if status_code == 200:
        return None
    if status_code == 429:
        return CollectionBatch("rate_limited", url, http_status=429, error="HTTP 429", warnings=())
    if status_code in {401, 403}:
        return CollectionBatch(
            "blocked", url, http_status=status_code, error=f"HTTP {status_code}", warnings=()
        )
    if status_code == 404:
        return CollectionBatch(
            "failed", url, http_status=404, error="HTTP 404: board not found", warnings=()
        )
    return CollectionBatch(
        "failed", url, http_status=status_code, error=f"HTTP {status_code}", warnings=()
    )


def _parse_page(document: str, board: Company, status_code: int) -> _Page:
    failure = _http_failure(status_code, board.url)
    if failure:
        return _Page(failure=failure)
    try:
        items, total = EXTRACTORS[board.ats](_decode(board.ats, document), board)
        return _Page(list(items), total)
    except Exception as error:
        # Unexpected shapes inside an otherwise valid document are schema drift too.
        message = (
            str(error) if isinstance(error, SchemaError)
            else f"Unexpected response schema ({type(error).__name__})"
        )
        return _Page(failure=CollectionBatch(
            "failed", board.url, http_status=status_code, error=message, warnings=()
        ))


class _Accumulator:
    def __init__(self, board: Company, limit: int, observed_at: str, rules) -> None:
        self.board = board
        self.limit = limit
        self.observed_at = observed_at
        self.rules = rules
        self.jobs: dict[str, SourceVacancy] = {}
        self.cards = self.invalid = self.geo_filtered = self.truncated = self.pages = 0
        self.reported_total: int | None = None

    def add(self, page: _Page) -> int:
        self.pages += 1
        if page.reported_total is not None:
            self.reported_total = page.reported_total
        slug = self.board.slug.lower()
        for posting in page.postings:
            self.cards += 1
            if posting is None or not posting.native_id or not posting.title or not posting.url:
                self.invalid += 1
                continue
            if not is_target_geography(posting.locations, self.rules):
                self.geo_filtered += 1
                continue
            vacancy = SourceVacancy(
                source=self.board.ats,
                source_job_id=f"{slug}:{posting.native_id}",
                title=posting.title,
                company=self.board.name,
                location=_location_label(posting.locations, posting.remote, posting.hybrid),
                snippet=posting.snippet or posting.description[:280].replace("\n", " "),
                url=posting.url,
                observed_at=self.observed_at,
                connector=CONNECTOR_VERSIONS[self.board.ats],
                description_kind="full" if posting.description else "snippet",
                published_at=posting.published_at,
                search_url=self.board.url,
                description=posting.description,
                fetch_status="success" if posting.description else "",
                description_confidence="high" if posting.description else "",
            )
            if vacancy.dedupe_key in self.jobs:
                continue
            if len(self.jobs) >= self.limit:
                self.truncated += 1
                continue
            self.jobs[vacancy.dedupe_key] = vacancy
        return len(page.postings)

    def finish(self, failure: CollectionBatch | None, stop: str) -> CollectionBatch:
        warnings = []
        if self.geo_filtered:
            warnings.append(f"{self.geo_filtered} postings outside target geography skipped")
        if self.truncated:
            warnings.append(f"{self.truncated} relevant postings beyond the job limit skipped")
        if self.board.ats == "smartrecruiters":
            warnings.append("List API carries no descriptions; snippets only")
        jobs = tuple(self.jobs.values())
        if failure is not None and not self.pages:
            return CollectionBatch(
                failure.status, self.board.url, http_status=failure.http_status,
                error=failure.error, warnings=tuple(warnings), stop_reason=failure.status,
            )
        if failure is not None:
            status, error = "partial", f"Page {self.pages + 1}: {failure.error}"
        elif self.cards and self.invalid == self.cards:
            status, error = "failed", "No valid postings; schema may have changed"
        elif self.invalid:
            status, error = "partial", f"{self.invalid} invalid postings skipped"
        elif not self.cards:
            status, error = "empty", ""
        else:
            status, error = "success", ""
        return CollectionBatch(
            status, self.board.url, jobs=jobs,
            http_status=failure.http_status if failure else 200,
            cards_seen=self.cards, invalid_cards=self.invalid,
            reported_total=self.reported_total,
            coverage_complete=failure is None and stop == "end_of_results"
            and not self.truncated and not self.invalid,
            error=error, warnings=tuple(warnings), pages_fetched=self.pages,
            stop_reason=failure.status if failure else stop,
        )


def parse_board(
    document: str,
    board: Company,
    *,
    status_code: int = 200,
    limit: int = 200,
    observed_at: str | None = None,
    rules=None,
) -> CollectionBatch:
    """Parse one API response (one page) into a typed, geo-filtered batch."""
    if not 1 <= limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    page = _parse_page(document, board, status_code)
    accumulator = _Accumulator(
        board, limit, observed_at or datetime.now(timezone.utc).isoformat(), rules or load_rules()
    )
    if page.failure:
        return accumulator.finish(page.failure, page.failure.status)
    accumulator.add(page)
    return accumulator.finish(None, "end_of_results")


def collect_board(
    client: PageClient,
    board: Company,
    *,
    limit: int = 200,
    max_pages: int = SMARTRECRUITERS_MAX_PAGES,
    observed_at: str | None = None,
    rules=None,
) -> CollectionBatch:
    """Fetch one board with bounded pagination; never raises for remote failures."""
    if not 1 <= limit <= 1000 or not 1 <= max_pages <= 20:
        raise ValueError("Limits: jobs 1–1000, pages 1–20")
    accumulator = _Accumulator(
        board, limit, observed_at or datetime.now(timezone.utc).isoformat(), rules or load_rules()
    )
    offset = 0
    while True:
        url = api_url(board, offset)
        try:
            response = client.get(url)
        except Exception as error:
            # Transport errors may embed URLs or headers; export the type only.
            failure = CollectionBatch(
                "failed", board.url, error=f"Transport failure: {type(error).__name__}"
            )
            return accumulator.finish(failure, "transport_failure")
        final = urlsplit(response.final_url or url)
        if final.hostname != urlsplit(url).hostname or final.scheme != "https":
            failure = CollectionBatch(
                "failed", board.url, http_status=response.status_code,
                error="Unexpected redirect; the board may not exist",
            )
            return accumulator.finish(failure, "redirect")
        page = _parse_page(response.body, board, response.status_code)
        if page.failure:
            return accumulator.finish(page.failure, page.failure.status)
        seen = accumulator.add(page)
        offset += seen
        if board.ats != "smartrecruiters" or not seen or offset >= (page.reported_total or 0):
            return accumulator.finish(None, "end_of_results")
        if len(accumulator.jobs) >= limit:
            return accumulator.finish(None, "job_limit")
        if accumulator.pages >= max_pages:
            return accumulator.finish(None, "page_limit")


def verify_board(client: PageClient, board: Company, *, samples: int = 3) -> dict[str, Any]:
    """Deterministic board probe for `ats-verify` and watchlist suggestions."""
    batch = collect_board(client, board)
    return {
        "board": board.key,
        "api_url": api_url(board),
        "status": batch.status,
        "total_postings": batch.cards_seen,
        "reported_total": batch.reported_total,
        "relevant_postings": len(batch.jobs),
        "with_full_description": sum(job.description_kind == "full" for job in batch.jobs),
        "sample_titles": [job.title for job in batch.jobs[:samples]],
        "error": batch.error,
        "warnings": list(batch.warnings),
        "ok": batch.status in {"success", "empty", "partial"},
    }
