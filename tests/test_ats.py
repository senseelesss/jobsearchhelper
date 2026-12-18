import json
from pathlib import Path

import pytest

from job_radar.cli import _load_boards, main, parser
from job_radar.companies import (
    Company,
    board_sources,
    is_board_url,
    load_companies,
    parse_board_url,
)
from job_radar.daily import daily_cycle
from job_radar.enrichment import enrich_jobs
from job_radar.http import HttpResponse
from job_radar.ingestion import ingest_observations
from job_radar.sources.ats import (
    api_url,
    collect_board,
    html_to_text,
    is_target_geography,
    parse_board,
)
from job_radar.storage import JobRepository

FIXTURES = Path(__file__).parent / "fixtures" / "ats"
NOW = "2026-12-18T08:00:00+00:00"
FILES = {
    "greenhouse": "greenhouse.json",
    "lever": "lever.json",
    "ashby": "ashby.json",
    "smartrecruiters": "smartrecruiters_page1.json",
    "recruitee": "recruitee.json",
    "personio": "personio.xml",
}
EMPTY = {
    "greenhouse": '{"jobs": [], "meta": {"total": 0}}',
    "lever": "[]",
    "ashby": '{"apiVersion": "1", "jobs": []}',
    "smartrecruiters": '{"offset": 0, "limit": 100, "totalFound": 0, "content": []}',
    "recruitee": '{"offers": []}',
    "personio": '<?xml version="1.0" encoding="UTF-8"?><workzag-jobs></workzag-jobs>',
}
SCHEMA_CHANGED = {
    "greenhouse": '{"positions": []}',
    "lever": '{"ok": false, "error": "Document not found"}',
    "ashby": '{"jobs": {"id": 1}}',
    "smartrecruiters": '{"content": []}',
    "recruitee": '{"offers": null}',
    "personio": "<jobs><position><id>1</id></position></jobs>",
}


def board(ats, slug="examplelabs", **extra):
    return Company("Example Labs", ats, slug, **extra)


def fixture(ats):
    return (FIXTURES / FILES[ats]).read_text(encoding="utf-8")


class FakeClient:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def get(self, url):
        self.calls.append(url)
        value = self.responses[url]
        if isinstance(value, Exception):
            raise value
        if isinstance(value, HttpResponse):
            return value
        return HttpResponse(200, value, url)


def fixture_client(*companies):
    responses = {}
    for company in companies:
        if company.ats == "smartrecruiters":
            responses[api_url(company, 0)] = (FIXTURES / "smartrecruiters_page1.json").read_text()
            responses[api_url(company, 2)] = (FIXTURES / "smartrecruiters_page2.json").read_text()
        else:
            responses[api_url(company)] = fixture(company.ats)
    return FakeClient(responses)


# ---------------------------------------------------------------- parsing


@pytest.mark.parametrize(
    ("ats", "kept", "native"),
    [
        ("greenhouse", 2, "4001001"),
        ("lever", 2, "0f1e2d3c-1111-4aaa-9bbb-000000000001"),
        ("ashby", 2, "a5b6c7d8-0000-4000-8000-00000000000a"),
        ("smartrecruiters", 1, "744000000000001"),
        ("recruitee", 1, "2200001"),
        ("personio", 1, "1500001"),
    ],
)
def test_each_ats_parses_full_listings_with_scoped_ids(ats, kept, native):
    result = parse_board(fixture(ats), board(ats), observed_at=NOW)
    assert result.status == "success"
    assert len(result.jobs) == kept
    assert result.invalid_cards == 0
    assert result.cards_seen == kept + 1
    assert "1 postings outside target geography skipped" in result.warnings
    first = result.jobs[0]
    assert first.source == ats
    assert first.source_job_id == f"examplelabs:{native}"
    assert first.dedupe_key == f"{ats}:examplelabs:{native}"
    assert first.company == "Example Labs"
    assert first.observed_at == NOW
    assert first.search_url == board(ats).url
    assert first.published_at.startswith("2026-")
    assert first.url.startswith("https://")
    assert "utm_" not in first.url
    if ats == "smartrecruiters":
        assert first.description_kind == "snippet"
        assert first.fetch_status == ""
        assert "Entry Level" in first.snippet
    else:
        assert first.description_kind == "full"
        assert first.fetch_status == "success"
        assert first.description_confidence == "high"
        assert len(first.description) > 20


@pytest.mark.parametrize("ats", sorted(FILES))
def test_genuinely_empty_board_is_empty(ats):
    result = parse_board(EMPTY[ats], board(ats))
    assert result.status == "empty"
    assert result.jobs == ()
    assert result.error == ""


@pytest.mark.parametrize("ats", sorted(FILES))
def test_changed_schema_fails_instead_of_reporting_empty(ats):
    result = parse_board(SCHEMA_CHANGED[ats], board(ats))
    assert result.status == "failed"
    assert result.jobs == ()


@pytest.mark.parametrize("ats", sorted(FILES))
@pytest.mark.parametrize("document", ["", "<html>Maintenance</html>", "{\"jobs\": ["])
def test_malformed_documents_fail(ats, document):
    assert parse_board(document, board(ats)).status == "failed"


@pytest.mark.parametrize(
    ("status_code", "expected", "error"),
    [
        (404, "failed", "HTTP 404: board not found"),
        (429, "rate_limited", "HTTP 429"),
        (403, "blocked", "HTTP 403"),
        (401, "blocked", "HTTP 401"),
        (503, "failed", "HTTP 503"),
    ],
)
@pytest.mark.parametrize("ats", sorted(FILES))
def test_http_failures_are_typed(ats, status_code, expected, error):
    company = board(ats)
    client = FakeClient({api_url(company): HttpResponse(status_code, "{}", api_url(company))})
    result = collect_board(client, company)
    assert (result.status, result.http_status, result.error) == (expected, status_code, error)
    assert result.jobs == ()


def test_transport_failure_reports_exception_type_only():
    company = board("greenhouse")
    client = FakeClient({api_url(company): RuntimeError("token=secret-value https://x")})
    result = collect_board(client, company)
    assert result.status == "failed"
    assert result.error == "Transport failure: RuntimeError"
    assert "secret" not in json.dumps(result.to_dict())


def test_redirect_to_another_host_is_not_trusted():
    company = board("recruitee")
    client = FakeClient(
        {api_url(company): HttpResponse(200, fixture("recruitee"), "https://recruitee.com/")}
    )
    result = collect_board(client, company)
    assert result.status == "failed"
    assert "redirect" in result.error


def test_invalid_postings_are_partial_and_all_invalid_is_failed():
    data = json.loads(fixture("greenhouse"))
    data["jobs"][1]["id"] = None
    partial = parse_board(json.dumps(data), board("greenhouse"))
    assert partial.status == "partial"
    assert partial.invalid_cards == 1
    assert [job.source_job_id for job in partial.jobs] == ["examplelabs:4001001"]
    for item in data["jobs"]:
        item["title"] = ""
    broken = parse_board(json.dumps(data), board("greenhouse"))
    assert broken.status == "failed"
    assert "schema" in broken.error


def test_only_foreign_postings_is_success_without_jobs():
    data = json.loads(fixture("greenhouse"))
    data["jobs"] = data["jobs"][2:]
    result = parse_board(json.dumps(data), board("greenhouse"))
    assert result.status == "success"
    assert result.jobs == ()
    assert result.cards_seen == 1
    assert result.warnings == ("1 postings outside target geography skipped",)


def test_job_limit_truncates_and_reports():
    result = parse_board(fixture("greenhouse"), board("greenhouse"), limit=1)
    assert len(result.jobs) == 1
    assert "1 relevant postings beyond the job limit skipped" in result.warnings
    assert not result.coverage_complete


def test_greenhouse_html_entities_become_structured_text():
    job = parse_board(fixture("greenhouse"), board("greenhouse")).jobs[0]
    assert job.description == (
        "We build APIs for logistics.\n\nYour tasks\n\n- Python services\n"
        "- Integrations & automation\n\nHybrid work in Wien."
    )
    assert job.snippet == "Engineering"
    assert job.location == "Vienna, Austria"


def test_lever_combines_plain_text_lists_and_additional():
    first, second = parse_board(fixture("lever"), board("lever")).jobs
    assert first.description.startswith("We automate workflows.\nYou help us grow.")
    assert "What you will do\n- Build integrations\n- Write Node.js tools" in first.description
    assert first.description.endswith("20 hours per week.")
    assert first.location == "Wien; Austria; Hybrid"
    assert first.published_at == "2026-12-01T10:00:00+00:00"
    assert second.location == "Remote"
    assert second.description == "Remote role with TypeScript.\n\nEquipment provided."


def test_ashby_secondary_locations_keep_vienna_and_skip_unlisted():
    result = parse_board(fixture("ashby"), board("ashby"))
    titles = [job.title for job in result.jobs]
    assert titles == ["Junior AI Automation Engineer", "Integration Engineer"]
    assert "Vienna" in result.jobs[0].location
    assert result.jobs[0].description == "Automate internal processes with LLMs.\n\nStack: Python, APIs"
    assert result.cards_seen == 3  # the unlisted posting is not a public posting


def test_recruitee_requirements_and_country_code():
    job = parse_board(fixture("recruitee"), board("recruitee")).jobs[0]
    assert job.url == "https://examplelabs.recruitee.com/o/praktikum-softwareentwicklung"
    assert job.description.endswith("Requirements\n- Studium Informatik\n- Deutsch oder Englisch")
    assert job.location == "Wien, Österreich; Austria; Hybrid"
    assert job.published_at == "2026-11-29T08:00:00+00:00"


def test_personio_sections_offices_and_public_url():
    job = parse_board(fixture("personio"), board("personio")).jobs[0]
    assert job.url == "https://examplelabs.jobs.personio.de/job/1500001"
    assert job.location == "Wien; Graz"
    assert job.description == (
        "Deine Aufgaben\n- REST APIs bauen\n- Automatisierung\n\n"
        "Dein Profil\nStudium der Informatik & Python-Kenntnisse."
    )


def test_personio_rejects_entities_and_accepts_inline_markup_and_bom():
    attack = (
        '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]>'
        "<workzag-jobs><position><id>1</id><name>&a;</name></position></workzag-jobs>"
    )
    result = parse_board(attack, board("personio"))
    assert result.status == "failed"
    assert "DOCTYPE" in result.error
    inline = (
        "\ufeff<workzag-jobs><position><id>7</id><name>Junior Developer</name>"
        "<office>Wien</office><jobDescriptions><jobDescription><name>Tasks</name>"
        "<value><p>Write <b>Python</b></p><p>Test it</p></value>"
        "</jobDescription></jobDescriptions></position></workzag-jobs>"
    )
    job = parse_board(inline, board("personio")).jobs[0]
    assert job.description == "Tasks\nWrite Python\n\nTest it"


def test_oversized_xml_is_rejected():
    document = "<workzag-jobs>" + " " * 5_000_001 + "</workzag-jobs>"
    assert parse_board(document, board("personio")).status == "failed"


def test_tracking_parameters_are_removed_but_identity_parameters_kept():
    greenhouse = parse_board(fixture("greenhouse"), board("greenhouse")).jobs
    assert greenhouse[0].url == "https://boards.greenhouse.io/examplelabs/jobs/4001001"
    assert greenhouse[1].url == "https://www.example.org/careers?gh_jid=4001002"
    lever = parse_board(fixture("lever"), board("lever")).jobs[0]
    assert "?" not in lever.url


def test_ids_are_scoped_per_company():
    first = parse_board(fixture("greenhouse"), Company("A", "greenhouse", "alpha")).jobs[0]
    second = parse_board(fixture("greenhouse"), Company("B", "greenhouse", "Beta")).jobs[0]
    assert first.dedupe_key == "greenhouse:alpha:4001001"
    assert second.dedupe_key == "greenhouse:beta:4001001"
    assert second.company == "B"


def test_html_to_text_keeps_paragraphs_lists_and_drops_scripts():
    value = (
        "<div><h2>Role</h2><p>Line one<br>line two</p><script>alert(1)</script>"
        "<ul><li><p>First</p></li><li>Second</li></ul><p>&nbsp;End&amp;more</p></div>"
    )
    assert html_to_text(value) == "Role\n\nLine one\nline two\n\n- First\n- Second\n\nEnd&more"
    assert html_to_text("") == ""


@pytest.mark.parametrize(
    ("locations", "expected"),
    [
        ((), True),
        (("Vienna, Austria",), True),
        (("Wien",), True),
        (("Österreich",), True),
        (("Remote",), True),
        (("Hybrid",), True),
        (("Remote - EMEA",), True),
        (("Remote, DACH",), True),
        (("Europe",), True),
        (("Multiple Locations",), True),
        (("Berlin", "Vienna"), True),
        (("Berlin, Germany",), False),
        (("Remote - US",), False),
        (("Munich (Hybrid)",), False),
        (("London",), False),
    ],
)
def test_geography_prefilter(locations, expected):
    assert is_target_geography(locations) is expected


# ------------------------------------------------------------- collection


def test_smartrecruiters_paginates_with_bounded_offsets():
    company = board("smartrecruiters")
    client = fixture_client(company)
    result = collect_board(client, company)
    assert client.calls == [api_url(company, 0), api_url(company, 2)]
    assert "limit=100&offset=0" in client.calls[0]
    assert result.status == "success"
    assert result.pages_fetched == 2
    assert result.cards_seen == 3
    assert result.reported_total == 3
    assert result.coverage_complete
    assert [job.title for job in result.jobs] == [
        "Junior Python Developer",
        "Software Engineering Intern",
    ]
    assert result.jobs[1].location == "Remote"


def test_smartrecruiters_late_page_failure_keeps_first_page():
    company = board("smartrecruiters")
    client = fixture_client(company)
    client.responses[api_url(company, 2)] = HttpResponse(429, "", api_url(company, 2))
    result = collect_board(client, company)
    assert result.status == "partial"
    assert len(result.jobs) == 1
    assert result.error == "Page 2: HTTP 429"
    assert not result.coverage_complete


def test_smartrecruiters_page_budget():
    company = board("smartrecruiters")
    result = collect_board(fixture_client(company), company, max_pages=1)
    assert result.stop_reason == "page_limit"
    assert result.pages_fetched == 1
    assert not result.coverage_complete


def test_lever_eu_instance_uses_regional_hosts():
    company = board("lever", instance="eu")
    assert api_url(company) == "https://api.eu.lever.co/v0/postings/examplelabs?mode=json"
    data = json.loads(fixture("lever"))
    del data[1]["hostedUrl"]
    job = parse_board(json.dumps(data), company).jobs[1]
    assert job.url == "https://jobs.eu.lever.co/examplelabs/0f1e2d3c-1111-4aaa-9bbb-000000000002"
    assert company.url == "ats://lever/examplelabs?instance=eu"
    assert company.key == "lever-eu:examplelabs"


def test_api_urls_are_official_endpoints():
    assert api_url(board("greenhouse")) == (
        "https://boards-api.greenhouse.io/v1/boards/examplelabs/jobs?content=true"
    )
    assert api_url(board("ashby")) == "https://api.ashbyhq.com/posting-api/job-board/examplelabs"
    assert api_url(board("recruitee")) == "https://examplelabs.recruitee.com/api/offers/"
    assert api_url(board("personio")) == "https://examplelabs.jobs.personio.de/xml?language=en"


# --------------------------------------------------------------- watchlist


def write(tmp_path, text):
    path = tmp_path / "companies.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_load_companies_validates_and_filters(tmp_path):
    path = write(
        tmp_path,
        """companies:
  - {name: Alpha, ats: greenhouse, slug: alpha}
  - {ats: Lever, slug: beta, instance: eu}
  - {name: Gamma, ats: personio, slug: gamma-gmbh, enabled: false}
""",
    )
    companies = load_companies(path)
    assert [c.key for c in companies] == ["greenhouse:alpha", "lever-eu:beta"]
    assert companies[1].name == "beta"
    assert len(load_companies(path, include_disabled=True)) == 3
    assert parse_board_url(companies[1].url) == Company("beta", "lever", "beta", True, "eu")
    sources = board_sources(companies)
    assert sources[0].name == "greenhouse:alpha"
    assert is_board_url(sources[0].url)


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ("{ats: workday, slug: alpha}", "Unsupported ATS"),
        ("{ats: greenhouse, slug: '../x'}", "slug"),
        ("{ats: greenhouse, slug: alpha, instance: eu}", "instance"),
        ("{ats: personio, slug: bad.slug}", "subdomains"),
        ("{ats: greenhouse, slug: alpha, enabled: 'yes'}", "boolean"),
        ("{ats: greenhouse, slug: alpha, token: x}", "unknown keys"),
        ("{ats: greenhouse}", "strings"),
    ],
)
def test_load_companies_rejects_invalid_entries(tmp_path, entry, message):
    with pytest.raises(ValueError, match=message):
        load_companies(write(tmp_path, f"companies:\n  - {entry}\n"))


def test_load_companies_rejects_duplicates_and_too_many(tmp_path):
    duplicate = "companies:\n  - {ats: greenhouse, slug: Alpha}\n  - {ats: greenhouse, slug: alpha}\n"
    with pytest.raises(ValueError, match="Duplicate"):
        load_companies(write(tmp_path, duplicate))
    many = "companies:\n" + "".join(
        f"  - {{ats: greenhouse, slug: company{i}}}\n" for i in range(101)
    )
    with pytest.raises(ValueError, match="At most 100"):
        load_companies(write(tmp_path, many))


def test_example_watchlist_is_valid_and_empty():
    example = Path(__file__).parents[1] / "companies.example.yaml"
    assert load_companies(example) == []
    assert "unverified" in example.read_text()


def test_missing_or_invalid_watchlist_in_daily_cli(tmp_path):
    errors = []
    assert _load_boards(tmp_path / "missing.yaml", errors) == []
    assert errors == []
    assert _load_boards(write(tmp_path, "companies: [1]"), errors) == []
    assert errors == ["Company configuration: ValueError"]
    args = parser().parse_args(["daily"])
    assert args.companies == "data/companies.yaml"


# ------------------------------------------------------ storage and daily


def test_board_replay_is_idempotent(tmp_path):
    companies = [board(ats) for ats in FILES]
    with JobRepository(tmp_path / "jobs.db") as repository:
        first = second = None
        for attempt in range(2):
            jobs = [
                job
                for company in companies
                for job in collect_board(fixture_client(company), company).jobs
            ]
            result = ingest_observations(repository, jobs)
            if attempt == 0:
                first = result
            else:
                second = result
        assert first.inserted == 10
        assert (second.inserted, second.changed, second.unchanged) == (0, 0, 10)
        rows = {row["dedupe_key"]: row for row in repository.all()}
        row = rows["greenhouse:examplelabs:4001001"]
        assert row["fetch_status"] == "success"
        assert row["description_confidence"] == "high"
        assert row["description"].startswith("We build APIs")
        assert row["connector"] == "greenhouse-board-api-v1"
        assert row["search_url"] == "ats://greenhouse/examplelabs"
        assert rows["smartrecruiters:examplelabs:744000000000001"]["fetch_status"] == ""


def test_daily_cycle_collects_boards_next_to_searches(tmp_path):
    companies = [board("greenhouse"), board("personio"), Company("Gone", "lever", "gone")]
    client = fixture_client(*companies[:2])
    client.responses[api_url(companies[2])] = HttpResponse(404, "{}", api_url(companies[2]))
    sources = board_sources(companies)
    by_url = {source.url: source.company for source in sources}

    def collect(url):
        assert is_board_url(url)
        return collect_board(client, by_url[url], observed_at=NOW)

    database = tmp_path / "jobs.db"
    report = daily_cycle(database, sources, collect, output=tmp_path / "out")
    statuses = {item["name"]: (item["status"], item["jobs"]) for item in report["sources"]}
    assert statuses == {
        "greenhouse:examplelabs": ("success", 2),
        "personio:examplelabs": ("success", 1),
        "lever:gone": ("failed", 0),
    }
    assert report["inserted"] == 3
    assert report["status"] == "partial"
    assert any(error.startswith("lever:gone: failed") for error in report["errors"])
    with JobRepository(database) as repository:
        rows = {row["dedupe_key"]: row for row in repository.all()}
    assert rows["greenhouse:examplelabs:4001001"]["screening_status"] == "eligible"
    again = daily_cycle(database, sources[:2], collect, output=tmp_path / "out")
    assert (again["inserted"], again["changed"]) == (0, 0)
    assert again["status"] == "success"


def test_enrichment_degrades_gracefully_for_board_sources(tmp_path):
    greenhouse = board("greenhouse")
    smart = board("smartrecruiters")
    jobs = [
        *collect_board(fixture_client(greenhouse), greenhouse).jobs,
        *collect_board(fixture_client(smart), smart).jobs,
    ]
    with JobRepository(tmp_path / "jobs.db") as repository:
        ingest_observations(repository, jobs)
        repository.screen_keys(row["dedupe_key"] for row in repository.all())
        client = FakeClient({})
        totals = enrich_jobs(repository, client, refresh=True)
        rows = {row["dedupe_key"]: row for row in repository.all()}
    assert client.calls == []  # no detail request for listing-delivered descriptions
    described = rows["greenhouse:examplelabs:4001001"]
    assert described["description"].startswith("We build APIs")
    assert described["fetch_error"] == "Refresh failed: failed"
    snippet = rows["smartrecruiters:examplelabs:744000000000001"]
    assert snippet["fetch_status"] == "snippet_only"
    assert snippet["description"].startswith("IT · Information Technology")
    assert totals["success"] >= 1


def test_ats_verify_cli_reports_and_fails_on_missing_board(monkeypatch, capsys):
    company = Company("examplelabs", "greenhouse", "examplelabs")
    responses = {api_url(company): fixture("greenhouse")}

    class Client(FakeClient):
        def __init__(self, *args):
            super().__init__(responses)

    monkeypatch.setattr("job_radar.http.HttpClient", Client)
    monkeypatch.setattr(
        "sys.argv", ["job-radar", "ats-verify", "--ats", "greenhouse", "--slug", "examplelabs"]
    )
    main()
    output = capsys.readouterr().out
    assert "status=success; postings=3; vienna_austria_remote_or_unknown=2" in output
    assert "Junior Backend Engineer (Python)" in output
    responses[api_url(company)] = HttpResponse(404, "{}", api_url(company))
    with pytest.raises(SystemExit) as exit_info:
        main()
    assert exit_info.value.code == 1
    assert "board not found" in capsys.readouterr().out
