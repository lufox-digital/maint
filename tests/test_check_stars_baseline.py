"""What is announced for a repository the stored state does not know."""

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
import requests
import yaml

from test_check_stars import check_stars

NAME = "lufox-digital/example"
PREVIOUS_RUN = "2026-12-23T06:02:16.626123"
LONG_AGO = "2020-01-01T00:00:00Z"
KNOWN = {"star_count": 1, "forks": ["alice"], "forks_scope": check_stars.FORKS_SCOPE, "dependents": [],
         "dependents_scope": check_stars.DEPENDENTS_SCOPE}


@pytest.fixture
def scan(monkeypatch, tmp_path):
    """Run main() against one repo that `people` starred and forked; None is a failed read of the forks."""
    state_file = tmp_path / "state.json"
    messages = []
    monkeypatch.setattr(check_stars, "STATE_FILE", state_file)
    monkeypatch.setattr(check_stars, "GITHUB_TOKEN", "synthetic-test-token")
    monkeypatch.setattr(check_stars, "_unread_forks", {})
    # A single repo would always be "nearly all" of them
    monkeypatch.setattr(check_stars, "UNREAD_FORKS_SHARE", 2)
    monkeypatch.setattr(check_stars, "get_dependents", lambda *_a, **_k: [])
    monkeypatch.setattr(check_stars, "notify_matrix", lambda text, _html: messages.append(text))
    monkeypatch.setattr(check_stars, "format_user_info", lambda login, _url: login)

    def run(people, repos=None, created_at=LONG_AGO, last_run=PREVIOUS_RUN, archived=False, **state):
        if repos is not None:
            state_file.write_text(json.dumps({"repos": repos, "last_run": last_run, **state}))
        users = None if people is None else [{"login": p, "html_url": f"https://github.com/{p}"} for p in people]
        monkeypatch.setattr(check_stars, "get_org_repos", lambda: [{
            "name": "example", "full_name": NAME, "url": f"https://github.com/{NAME}",
            "stargazers_count": len(people or []), "is_empty": False, "archived": archived,
            "created_at": created_at}])

        def github_request(_url):
            if users is None:
                raise requests.ConnectionError("no answer")
            return [{"owner": u, "full_name": f"{u['login']}/example"} for u in users]

        monkeypatch.setattr(check_stars, "github_request", github_request)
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
    assert "gained 1 new star\n" in messages[0]
    assert "forked by bob" in messages[0]
    assert "alice" not in messages[0]


def test_a_repo_without_stored_state_is_recorded_silently(scan):
    messages, repos = scan(["alice"], {})
    assert messages == []
    assert repos[NAME]["star_count"] == 1
    assert repos[NAME]["forks"] == ["alice"]

    messages, _ = scan(["alice", "bob"])
    assert len(messages) == 1
    for event in ("gained 1 new star\n", "forked by bob"):
        assert event in messages[0]
    assert "alice" not in messages[0]


def test_a_repo_created_since_the_previous_run_is_announced(scan):
    messages, _ = scan(["alice"], {}, created_at="2026-12-23T07:00:00Z")
    assert len(messages) == 1
    for event in ("gained 1 new star\n", "forked by alice"):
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


def test_forks_of_an_older_list_are_recorded_silently_once(scan):
    old = {"stars": ["alice"], "star_count": 1, "star_count_only": True, "forks": ["alice"], "watchers": ["zoe"],
           "dependents": [], "dependents_scope": check_stars.DEPENDENTS_SCOPE}
    messages, repos = scan(["alice", "bob"], {NAME: old})
    assert len(messages) == 1, "the star count was kept up to date, so its difference is news"
    assert "gained 1 new star" in messages[0]
    assert "forked by" not in messages[0]
    assert set(repos[NAME]["forks"]) == {"alice", "bob"}
    assert not {"stars", "watchers", "star_count_only"} & set(repos[NAME])

    messages, _ = scan(["alice", "bob", "carol"])
    assert "forked by carol" in messages[0]
    assert "bob" not in messages[0]


def test_a_failed_read_does_not_use_up_the_silent_start(scan):
    old = {"star_count": 0, "forks": ["alice"], "dependents": [], "dependents_scope": check_stars.DEPENDENTS_SCOPE}
    scan(None, {NAME: old})
    messages, _ = scan(["alice", "bob"])
    assert "forked by" not in messages[0]


def test_a_lost_star_is_saved_and_not_reported(scan):
    messages, repos = scan([], {NAME: {**KNOWN, "star_count": 3, "forks": []}})
    assert messages == []
    assert repos[NAME]["star_count"] == 0


def test_an_archived_repo_is_not_asked_and_keeps_its_state(scan):
    messages, repos = scan(None, {NAME: {**KNOWN, "star_count": 3}}, archived=True)
    assert messages == []
    assert repos[NAME]["star_count"] == 3
    assert repos[NAME]["forks"] == ["alice"]
    assert check_stars._unread_forks == {}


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
    messages, repos = scan(["alice"], {NAME: {**KNOWN, "star_count": 0, "forks": []}}, last_run=None)
    assert messages == []
    assert repos[NAME]["forks"] == ["alice"]


def test_an_empty_list_is_a_baseline(scan):
    messages, repos = scan([], {})
    assert messages == []
    assert repos[NAME]["star_count"] == 0
    assert repos[NAME]["forks"] == []

    messages, _ = scan(["alice"])
    assert len(messages) == 1
    for event in ("gained 1 new star\n", "forked by alice"):
        assert event in messages[0]


def test_a_failed_first_read_is_no_baseline(scan):
    scan(None, {})
    messages, repos = scan(["alice"])
    assert "forked by" not in "".join(messages)
    assert repos[NAME]["forks"] == ["alice"]


def test_a_failed_first_read_of_a_new_repo_is_announced_later(scan):
    created = "2026-12-23T07:00:00Z"
    messages, _ = scan(None, {}, created_at=created)
    assert messages == []

    messages, _ = scan(["alice"], created_at=created)
    assert len(messages) == 1
    assert "forked by alice" in messages[0]


def test_a_failed_read_keeps_the_stored_forks(scan):
    messages, repos = scan(None, {NAME: {**KNOWN, "star_count": 0}})
    assert messages == []
    assert repos[NAME]["forks"] == ["alice"]


def test_state_survives_a_run_under_the_old_organisation_name(monkeypatch):
    monkeypatch.setattr(check_stars, "ORG_NAME", check_stars.OLD_ORG_NAME)
    state = {"repos": {"netresearch/a": KNOWN}}
    assert check_stars.migrate_renamed_org(state) == {"repos": {"netresearch/a": KNOWN}}


def test_the_workflow_watches_the_organisation_that_owns_the_repository():
    path = Path(__file__).resolve().parent.parent / ".github/workflows/star-notifications.yml"
    steps = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]["check-stars"]["steps"]
    names = [step["env"]["ORG_NAME"] for step in steps if "ORG_NAME" in step.get("env", {})]
    assert names == ["${{ github.repository_owner }}"]


def test_the_workflow_uses_its_own_token():
    path = Path(__file__).resolve().parent.parent / ".github/workflows/star-notifications.yml"
    text = path.read_text(encoding="utf-8")
    steps = yaml.safe_load(text)["jobs"]["check-stars"]["steps"]
    assert [step["env"]["GITHUB_TOKEN"] for step in steps if "GITHUB_TOKEN" in step.get("env", {})] == [
        "${{ github.token }}"]
    assert "contents: write" not in text
    assert [step["if"] for step in steps if "upload-artifact@" in step.get("uses", "")] == ["${{ !cancelled() }}"]
