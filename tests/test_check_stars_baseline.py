"""What is announced for a repository the stored state does not know."""

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from test_check_stars import check_stars

NAME = "lufox-digital/example"
PREVIOUS_RUN = "2026-12-23T06:02:16.626123"
LONG_AGO = "2020-01-01T00:00:00Z"
KNOWN = {"stars": ["alice"], "star_count": 1, "star_count_only": False,
         "forks": ["alice"], "watchers": ["alice"], "dependents": [],
         "dependents_scope": check_stars.DEPENDENTS_SCOPE}


@pytest.fixture
def scan(monkeypatch, tmp_path):
    """Run main() against one repo; `people` starred, forked and watch it, None is a failed read."""
    state_file = tmp_path / "state.json"
    messages = []
    monkeypatch.setattr(check_stars, "STATE_FILE", state_file)
    monkeypatch.setattr(check_stars, "GITHUB_TOKEN", "synthetic-test-token")
    monkeypatch.setattr(check_stars, "_inaccessible", {})
    monkeypatch.setattr(check_stars, "get_dependents", lambda *_a, **_k: [])
    monkeypatch.setattr(check_stars, "notify_matrix", lambda text, _html: messages.append(text))
    monkeypatch.setattr(check_stars, "format_user_info", lambda login, _url: login)

    def run(people, repos=None, created_at=LONG_AGO, last_run=PREVIOUS_RUN, **state):
        if repos is not None:
            state_file.write_text(json.dumps({"repos": repos, "last_run": last_run, **state}))
        users = None if people is None else [{"login": p, "html_url": f"https://github.com/{p}"} for p in people]
        monkeypatch.setattr(check_stars, "get_org_repos", lambda: [{
            "name": "example", "full_name": NAME, "url": f"https://github.com/{NAME}",
            "stargazers_count": len(people or []), "is_empty": False, "archived": False,
            "created_at": created_at}])
        monkeypatch.setattr(check_stars, "get_stargazers",
                            lambda _repo: None if users is None else [{"user": u} for u in users])
        monkeypatch.setattr(check_stars, "get_forks", lambda _repo: None if users is None else [
            {"owner": u, "full_name": f"{u['login']}/example"} for u in users])
        monkeypatch.setattr(check_stars, "get_watchers", lambda _repo: users)
        messages.clear()
        check_stars.main()
        return list(messages), json.loads(state_file.read_text())["repos"]

    return run


def test_a_renamed_organisation_announces_only_what_is_new(scan):
    messages, repos = scan(["alice"], {"netresearch/example": KNOWN})
    assert messages == []
    assert list(repos) == [NAME]

    messages, _ = scan(["alice", "bob"], {"netresearch/example": KNOWN})
    assert len(messages) == 1
    assert "starred by bob" in messages[0]
    assert "alice" not in messages[0]


def test_a_repo_without_stored_state_is_recorded_silently(scan):
    messages, repos = scan(["alice"], {})
    assert messages == []
    assert repos[NAME]["stars"] == repos[NAME]["forks"] == repos[NAME]["watchers"] == ["alice"]

    messages, _ = scan(["alice", "bob"])
    assert len(messages) == 1
    for event in ("starred by bob", "forked by bob", "watched by bob"):
        assert event in messages[0]
    assert "alice" not in messages[0]


def test_a_repo_created_since_the_previous_run_is_announced(scan):
    messages, _ = scan(["alice"], {}, created_at="2026-12-23T07:00:00Z")
    assert len(messages) == 1
    for event in ("starred by alice", "forked by alice", "watched by alice"):
        assert event in messages[0]


def test_a_repo_created_during_the_previous_scan_is_announced(scan):
    during = {"created_at": "2026-12-23T05:50:00Z"}
    messages, _ = scan(["alice"], {}, last_scan_start="2026-12-23T05:43:00.000001", **during)
    assert len(messages) == 1

    messages, _ = scan(["alice"], {}, last_scan_start="2026-12-23T05:55:00.000001", **during)
    assert messages == [], "created before the previous scan began, so that scan has seen it"


@pytest.mark.parametrize("created_at,announced", [
    ("2026-12-23T05:43:00Z", False),  # same second, before the fraction
    ("2026-12-23T05:43:01Z", True),
    ("", False),
    (None, False),
    ("yesterday", False),
])
def test_the_creation_time_is_compared_as_a_time(scan, created_at, announced):
    messages, _ = scan(["alice"], {}, last_scan_start="2026-12-23T05:43:00.900000", created_at=created_at)
    assert bool(messages) is announced


def test_a_scan_stores_when_it_began(monkeypatch, tmp_path):
    state_file = tmp_path / "state.json"
    listed_at = []
    monkeypatch.setattr(check_stars, "STATE_FILE", state_file)
    monkeypatch.setattr(check_stars, "GITHUB_TOKEN", "synthetic-test-token")
    monkeypatch.setattr(check_stars, "get_org_repos",
                        lambda: listed_at.append(datetime.now(timezone.utc)) or [])
    state_file.write_text(json.dumps({"repos": {}, "last_run": PREVIOUS_RUN}))
    check_stars.main()
    state = json.loads(state_file.read_text())
    assert PREVIOUS_RUN < state["last_scan_start"] <= listed_at[0].replace(tzinfo=None).isoformat()


def test_the_listing_carries_the_creation_time(monkeypatch):
    listed = {"name": "a", "full_name": "o/a", "html_url": "u", "stargazers_count": 0,
              "forks_count": 0, "created_at": LONG_AGO}
    monkeypatch.setattr(check_stars, "github_request", lambda _url: [listed])
    assert check_stars.get_org_repos()[0]["created_at"] == LONG_AGO


def test_the_first_run_records_silently(scan):
    messages, repos = scan(["alice"], {NAME: {**KNOWN, "stars": [], "forks": [], "watchers": []}}, last_run=None)
    assert messages == []
    assert repos[NAME]["forks"] == ["alice"]


def test_an_empty_list_is_a_baseline(scan):
    messages, repos = scan([], {})
    assert messages == []
    assert repos[NAME]["stars"] == repos[NAME]["forks"] == repos[NAME]["watchers"] == []

    messages, _ = scan(["alice"])
    assert len(messages) == 1
    for event in ("starred by alice", "forked by alice", "watched by alice"):
        assert event in messages[0]


def test_a_failed_first_read_is_no_baseline(scan):
    _, repos = scan(None, {})
    assert not {"stars", "forks", "watchers"} & set(repos[NAME])

    messages, repos = scan(["alice"])
    assert messages == []
    assert repos[NAME]["stars"] == ["alice"]


def test_a_failed_first_read_of_a_new_repo_is_announced_later(scan):
    created = "2026-12-23T07:00:00Z"
    messages, _ = scan(None, {}, created_at=created)
    assert messages == []

    messages, _ = scan(["alice"], created_at=created)
    assert len(messages) == 1
    for event in ("starred by alice", "forked by alice", "watched by alice"):
        assert event in messages[0]


def test_a_failed_read_keeps_the_stored_lists(scan):
    messages, repos = scan(None, {NAME: KNOWN})
    assert messages == []
    assert {kind: repos[NAME][kind] for kind in ("stars", "forks", "watchers")} == {
        "stars": ["alice"], "forks": ["alice"], "watchers": ["alice"]}


def test_state_survives_a_run_under_the_old_organisation_name(monkeypatch):
    monkeypatch.setattr(check_stars, "ORG_NAME", check_stars.OLD_ORG_NAME)
    state = {"repos": {"netresearch/a": KNOWN}}
    assert check_stars.migrate_renamed_org(state) == {"repos": {"netresearch/a": KNOWN}}


def test_the_workflow_watches_the_organisation_that_owns_the_repository():
    path = Path(__file__).resolve().parent.parent / ".github/workflows/star-notifications.yml"
    steps = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]["check-stars"]["steps"]
    names = [step["env"]["ORG_NAME"] for step in steps if "ORG_NAME" in step.get("env", {})]
    assert names == ["${{ github.repository_owner }}"]
