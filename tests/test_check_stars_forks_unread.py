"""When unread forks fail the run, and when the run waits for new API requests."""

import json

import pytest
import requests

from test_check_stars import check_stars

ORG = "lufox-digital"
DENIED = "403 for …/forks: Resource not accessible by integration"


@pytest.fixture
def scan(monkeypatch, tmp_path, capsys):
    """Run the script against `active` repos; the forks of the first `unread` raise `error`."""
    state_file = tmp_path / "state.json"
    messages = []
    monkeypatch.setattr(check_stars, "STATE_FILE", state_file)
    monkeypatch.setattr(check_stars, "ORG_NAME", ORG)
    monkeypatch.setattr(check_stars, "GITHUB_TOKEN", "synthetic-test-token")
    monkeypatch.setattr(check_stars, "_unread_forks", {})
    monkeypatch.setattr(check_stars, "get_dependents", lambda *_a, **_k: [])

    def run(active, unread, *, archived=0, star_count=1, error=None, send_error=None):
        def repo(name, is_archived):
            return {"name": name, "full_name": f"{ORG}/{name}", "url": f"https://github.com/{ORG}/{name}",
                    "stargazers_count": star_count, "is_empty": False, "archived": is_archived,
                    "created_at": "2020-01-01T00:00:00Z"}

        repos = [repo(f"r{i}", False) for i in range(active)] + [repo(f"old{i}", True) for i in range(archived)]
        failing = {f"/repos/{ORG}/r{i}/" for i in range(unread)}

        def github_request(url):
            if any(part in url for part in failing):
                raise error or check_stars.AuthError(DENIED)
            return []

        def notify(text, _html):
            messages.append(text)
            if send_error:
                raise send_error

        monkeypatch.setattr(check_stars, "get_org_repos", lambda: repos)
        monkeypatch.setattr(check_stars, "github_request", github_request)
        monkeypatch.setattr(check_stars, "notify_matrix", notify)
        state_file.write_text(json.dumps({"last_run": "2026-12-23T06:02:16", "repos": {
            r["full_name"]: {"star_count": 1, "forks": [], "forks_scope": check_stars.FORKS_SCOPE,
                             "dependents": [], "dependents_scope": check_stars.DEPENDENTS_SCOPE} for r in repos}}))
        code = check_stars.run()
        annotations = [line for line in capsys.readouterr().out.splitlines() if line.startswith("::")]
        return code, annotations, messages, json.loads(state_file.read_text())

    return run


@pytest.mark.parametrize("error", [None, requests.ConnectionError("no answer")])
@pytest.mark.parametrize("active,unread", [(1, 1), (20, 20), (20, 18)])
def test_nearly_all_forks_unread_fails_the_run_and_sends_nothing(scan, active, unread, error):
    code, annotations, messages, state = scan(active, unread, archived=30, error=error)
    assert code == 1
    assert len(annotations) == 1
    assert annotations[0].startswith("::error::")
    assert f"{unread} of {active} active repositories" in annotations[0]
    assert str(error or DENIED) in annotations[0]
    assert messages == []
    assert state["last_run"] > "2026-12-23T06:02:16"


def test_the_failed_run_reports_and_saves_the_star_counts_it_read(scan):
    code, _, messages, state = scan(2, 2, star_count=3)
    assert code == 1
    assert len(messages) == 1
    assert "gained 2 new stars" in messages[0]
    assert [repo["star_count"] for repo in state["repos"].values()] == [3, 3]


@pytest.mark.parametrize("active,unread", [(20, 1), (20, 17), (2, 1)])
def test_fewer_unread_repos_stay_a_warning(scan, active, unread):
    code, annotations, messages, _ = scan(active, unread, archived=30)
    assert code == 0
    assert len(annotations) == 1
    assert annotations[0].startswith(f"::warning::The forks of {unread} of {active} active repositories")
    assert messages == []


def test_an_undelivered_digest_does_not_hide_the_unread_forks(scan):
    code, annotations, _, state = scan(2, 2, star_count=3, send_error=requests.ConnectionError("webhook down"))
    assert code == 1
    assert [line.split("::")[1] for line in annotations] == ["warning", "error"]
    assert "2 of 2 active" in annotations[0]
    assert "not delivered" in annotations[1]
    assert state["last_run"] == "2026-12-23T06:02:16"


def test_archived_repos_alone_do_not_fail_the_run(scan):
    code, annotations, _, _ = scan(0, 0, archived=3)
    assert (code, annotations) == (0, [])


NOW = 1_800_000_000


@pytest.fixture
def budget(monkeypatch):
    """Answer API requests with the given remaining counts; returns the waits before each request."""
    monkeypatch.setattr(check_stars, "GITHUB_TOKEN", "synthetic-test-token")
    monkeypatch.setattr(check_stars, "_resume_at", 0.0)
    monkeypatch.setattr(check_stars, "_rate_limit_slept", 0.0)

    def run(*remaining, reset=NOW + 600):
        clock = [float(NOW)]
        log = []
        answers = iter(remaining)

        def sleep(seconds):
            log.append(seconds)
            clock[0] += seconds

        def get(_url, **_kwargs):
            log.append("request")
            response = requests.Response()
            response.status_code = 200
            response._content = b"[]"
            left = next(answers)
            if left is not None:
                response.headers.update({"X-RateLimit-Remaining": str(left), "X-RateLimit-Reset": str(reset)})
            return response

        monkeypatch.setattr(check_stars.time, "time", lambda: clock[0])
        monkeypatch.setattr(check_stars.time, "sleep", sleep)
        monkeypatch.setattr(check_stars._api_session, "get", get)
        for _ in remaining:
            check_stars.github_request("https://api.github.com/repos/example/one/forks")
        return log

    return run


def test_the_run_waits_once_for_the_reset_when_few_requests_are_left(budget):
    reserve = check_stars.RATE_LIMIT_RESERVE
    assert budget(reserve + 1, reserve, 1000, 999) == ["request", "request", 605.0, "request", "request"]
    assert check_stars._rate_limit_slept == 0.0, "the wait is not charged to the budget for refused requests"


def test_the_last_request_of_a_run_waits_for_nothing(budget):
    assert budget(0) == ["request"]


def test_a_reset_in_the_past_or_far_away_and_missing_headers_do_not_block(budget):
    assert budget(0, 0, reset=NOW - 60) == ["request", "request"]
    assert budget(0, 1000, reset=NOW + 10**6) == ["request", 3605.0, "request"]
    assert budget(None, None) == ["request", "request"]
