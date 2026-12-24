"""When a refused token fails the run and when it stays a warning."""

import json
from pathlib import Path

import pytest
import yaml

from test_check_stars import check_stars

ORG = "lufox-digital"
DENIED = "403: Resource not accessible by personal access token"


@pytest.fixture
def scan(monkeypatch, tmp_path, capsys):
    """Run the script against `active` repos, of which the first `refused` answer 403."""
    state_file = tmp_path / "state.json"
    messages = []
    monkeypatch.setattr(check_stars, "STATE_FILE", state_file)
    monkeypatch.setattr(check_stars, "ORG_NAME", ORG)
    monkeypatch.setattr(check_stars, "GITHUB_TOKEN", "synthetic-test-token")
    monkeypatch.setattr(check_stars, "_inaccessible", {})
    monkeypatch.setattr(check_stars, "get_dependents", lambda *_a, **_k: [])
    monkeypatch.setattr(check_stars, "notify_matrix", lambda text, _html: messages.append(text))

    def run(active, refused, archived=0, star_count=1):
        def repo(name, is_archived):
            return {"name": name, "full_name": f"{ORG}/{name}", "url": f"https://github.com/{ORG}/{name}",
                    "stargazers_count": star_count, "is_empty": False, "archived": is_archived,
                    "created_at": "2020-01-01T00:00:00Z"}

        repos = [repo(f"r{i}", False) for i in range(active)] + [repo(f"old{i}", True) for i in range(archived)]
        denied = {f"/repos/{ORG}/r{i}/" for i in range(refused)}

        def github_request(url, **_kwargs):
            if any(part in url for part in denied):
                raise check_stars.AuthError(DENIED)
            return []

        monkeypatch.setattr(check_stars, "get_org_repos", lambda: repos)
        monkeypatch.setattr(check_stars, "github_request", github_request)
        state_file.write_text(json.dumps({"last_run": "2026-12-23T06:02:16", "repos": {
            r["full_name"]: {"stars": [], "star_count": 1, "star_count_only": True, "forks": [], "watchers": [],
                             "dependents": [], "dependents_scope": check_stars.DEPENDENTS_SCOPE} for r in repos}}))
        code = check_stars.run()
        out = capsys.readouterr().out
        return code, out, messages, json.loads(state_file.read_text())

    return run


@pytest.mark.parametrize("active,refused", [(1, 1), (20, 20), (20, 18)])
def test_a_token_refused_nearly_everywhere_fails_the_run_and_sends_nothing(scan, active, refused):
    code, out, messages, state = scan(active, refused, archived=30)
    errors = [line for line in out.splitlines() if line.startswith("::")]
    assert code == 1
    assert len(errors) == 1
    assert errors[0].startswith("::error::")
    for part in ("STAR_NOTIFICATIONS_PAT", "Metadata: read", ORG, f"{refused} of {active} active"):
        assert part in errors[0]
    assert messages == []
    assert state["last_run"] > "2026-12-23T06:02:16"


def test_the_failed_run_reports_and_saves_the_star_counts_it_read(scan):
    code, _, messages, state = scan(2, 2, star_count=3)
    assert code == 1
    assert len(messages) == 1
    assert "gained 2 new stars" in messages[0]
    assert "STAR_NOTIFICATIONS_PAT" not in messages[0]
    assert [repo["star_count"] for repo in state["repos"].values()] == [3, 3]


@pytest.mark.parametrize("active,refused", [(20, 1), (20, 17), (2, 1)])
def test_fewer_refused_repos_stay_a_warning(scan, active, refused):
    code, out, messages, _ = scan(active, refused, archived=30)
    assert code == 0
    assert "::error::" not in out
    assert f"::warning::Skipped {refused} of {active} active repo(s)" in out
    assert messages == []


def test_archived_repos_alone_do_not_fail_the_run(scan):
    code, out, _, _ = scan(0, 0, archived=3)
    assert code == 0
    assert "::" not in out


def test_the_workflow_uploads_the_state_of_a_failed_run():
    path = Path(__file__).resolve().parent.parent / ".github/workflows/star-notifications.yml"
    steps = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]["check-stars"]["steps"]
    uploads = [step["if"] for step in steps if step.get("uses", "").startswith("actions/upload-artifact@")]
    assert uploads == ["${{ !cancelled() }}"]
