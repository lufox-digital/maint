"""fetch_dependents() reports the largest count among the packages GitHub lists."""

import json
import os
import sys
from pathlib import Path

# The module reads GITHUB_TOKEN at import time; provide a dummy value.
os.environ.setdefault("GITHUB_TOKEN", "synthetic-test-token")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import collect_impact

BASE = "https://github.com/netresearch/example/network/dependents"


def counts(package, repositories, packages, *, query=True):
    suffix = f"&amp;package_id={package}" if query else ""
    menu = "".join(f'<a href="/netresearch/example/network/dependents?package_id={p}" '
                   f'class="select-menu-item" aria-checked="{str(p == package).lower()}">{p}</a>'
                   for p in ("P1", "P2"))
    return (f"{menu}"
            f'<a class="btn-link" href="?dependent_type=REPOSITORY{suffix}"><svg></svg> {repositories} Repositories</a>'
            f'<a class="btn-link" href="?dependent_type=PACKAGE{suffix}"><svg></svg> {packages} Packages</a>')


def test_the_largest_package_count_is_reported(monkeypatch):
    # GitHub opened the page on P1; the dependents sit under P2.
    pages = {
        BASE: counts("P1", 3, 90, query=False),
        f"{BASE}?package_id=P2": counts("P2", "1,063", 82),
    }
    requested = []

    def scrape(url):
        requested.append(url)
        return pages.get(url)

    monkeypatch.setattr(collect_impact, "scrape_html", scrape)
    result = collect_impact.fetch_dependents("netresearch/example")
    assert (result["repositories"], result["packages"]) == (1063, 90)
    assert requested == [BASE, f"{BASE}?package_id=P2"], "P1 is not fetched a second time"


def test_a_failed_package_page_reports_no_count(monkeypatch):
    pages = {BASE: counts("P1", 5, 0, query=False)}
    monkeypatch.setattr(collect_impact, "scrape_html", pages.get)
    assert collect_impact.fetch_dependents("netresearch/example") is None


def ghcr_page(total, *days):
    bars = "".join(f'<rect data-merge-count="{n}"/>' for n in days)
    return (f'<span>Total downloads</span> <h3 title="{total}">x</h3>'
            f'<svg aria-label="Downloads for the last 30 days">{bars}</svg>')


def test_container_pulls_under_the_former_organisation_name_still_count(monkeypatch):
    # Packages did not move with the organisation rename: each name has its own.
    pages = {
        "https://github.com/orgs/lufox-digital/packages/container/package/ofelia": ghcr_page(1011, 1000, 11),
        "https://github.com/orgs/netresearch/packages/container/package/ofelia": ghcr_page(902671, 5, 6),
        "https://github.com/orgs/lufox-digital/packages/container/package/new": ghcr_page(7, 7),
    }
    monkeypatch.setattr(collect_impact, "ORG_NAME", "lufox-digital")
    monkeypatch.setattr(collect_impact, "scrape_html", pages.get)
    result = collect_impact.fetch_ghcr_for_repo("ofelia", [])
    assert (result["total"], result["thirty_day"]) == (903682, 1022)
    assert [p["url"] for p in result["packages"]] == list(pages)[:2]
    assert collect_impact.fetch_ghcr_for_repo("new", ["new"])["total"] == 7
    assert collect_impact.fetch_ghcr_for_repo("none", []) is None


def test_a_lower_pull_total_keeps_the_previous_counts(monkeypatch, tmp_path):
    # The total only grows, so a lower one means that a page did not load.
    previous = {"packages": [], "total": 903682, "thirty_day": 1022}
    repos = tmp_path / "data" / "repos"
    repos.mkdir(parents=True)
    (repos / "ofelia.json").write_text(json.dumps({"ghcr": previous}))
    (repos / "plain.json").write_text(json.dumps({"ghcr": None}))
    monkeypatch.setattr(collect_impact, "OUTPUT_DIR", tmp_path)
    higher = {"packages": [], "total": 903700, "thirty_day": 1000}
    assert collect_impact.keep_complete_ghcr("ofelia", {"packages": [], "total": 1011, "thirty_day": 1011}) == previous
    assert collect_impact.keep_complete_ghcr("ofelia", None) == previous
    assert collect_impact.keep_complete_ghcr("ofelia", higher) == higher
    assert collect_impact.keep_complete_ghcr("plain", higher) == higher
    assert collect_impact.keep_complete_ghcr("unknown", None) is None


def test_a_missing_package_page_keeps_the_previous_counts_despite_a_higher_sum(monkeypatch, tmp_path):
    page = "https://github.com/orgs/{}/packages/container/package/x"
    new, old = page.format("lufox-digital"), page.format("netresearch")

    def record(**totals):
        packages = [{"url": {"new": new, "old": old}[k], "total": n} for k, n in totals.items()]
        return {"packages": packages, "total": sum(totals.values()), "thirty_day": 1}

    repos = tmp_path / "data" / "repos"
    repos.mkdir(parents=True)
    monkeypatch.setattr(collect_impact, "OUTPUT_DIR", tmp_path)
    previous = record(new=100, old=10)
    (repos / "x.json").write_text(json.dumps({"ghcr": previous}))
    assert collect_impact.keep_complete_ghcr("x", record(new=120)) == previous
    # A page without a readable count reports 0.
    assert collect_impact.keep_complete_ghcr("x", record(new=120, old=0)) == previous
    assert collect_impact.keep_complete_ghcr("x", record(new=120, old=10)) == record(new=120, old=10)
    # Records in the published data can name a page by the repository's URL.
    legacy = {"packages": [{"url": "https://github.com/netresearch/x/pkgs/container/x", "total": 10}], "total": 10}
    (repos / "x.json").write_text(json.dumps({"ghcr": legacy}))
    assert collect_impact.keep_complete_ghcr("x", record(new=12)) == record(new=12)


def test_unreadable_dependents_keep_the_previous_counts(monkeypatch, tmp_path):
    previous = {"repositories": 63, "packages": 82, "url": BASE}
    repos = tmp_path / "data" / "repos"
    repos.mkdir(parents=True)
    (repos / "example.json").write_text(json.dumps({"dependents": previous}))
    monkeypatch.setattr(collect_impact, "OUTPUT_DIR", tmp_path)
    assert collect_impact.previous_dependents("example") == previous
    assert collect_impact.previous_dependents("unknown") is None


def test_scrape_waits_as_long_as_a_429_asks(monkeypatch):
    import requests

    answers = [(429, {"Retry-After": "120"}, ""), (200, {}, "page")]
    waits = []

    def get(url, **_kwargs):
        status, headers, body = answers.pop(0)
        response = requests.Response()
        response.status_code = status
        response.headers.update(headers)
        response._content = body.encode()
        response.url = url
        return response

    monkeypatch.setattr(collect_impact.requests, "get", get)
    monkeypatch.setattr(collect_impact.time, "sleep", waits.append)
    monkeypatch.setattr(collect_impact, "SCRAPE_INTERVAL", 0)
    assert collect_impact.scrape_html(BASE) == "page"
    assert waits == [120]
