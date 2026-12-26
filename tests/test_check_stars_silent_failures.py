"""Runs that read almost nothing turn red instead of looking like a quiet day."""

import json

import pytest

from test_check_stars import check_stars

ORG = "lufox-digital"
KNOWN = {"full_name": "someone/project", "url": "https://github.com/someone/project", "stars": 0, "forks": 0}


@pytest.fixture
def scan(monkeypatch, tmp_path, capsys):
    """Run the script with `saved` repos in the state and `listed` of them in the listing."""
    state_file = tmp_path / "state.json"
    messages = []
    monkeypatch.setattr(check_stars, "STATE_FILE", state_file)
    monkeypatch.setattr(check_stars, "ORG_NAME", ORG)
    monkeypatch.setattr(check_stars, "GITHUB_TOKEN", "synthetic-test-token")
    monkeypatch.setattr(check_stars, "_unread_forks", {})
    monkeypatch.setattr(check_stars, "github_request", lambda _url: [])
    monkeypatch.setattr(check_stars, "notify_matrix", lambda text, _html: messages.append(text))

    def run(saved, listed, *, unread=0, hidden=0, unused=0, star_count=1, first_run=False):
        names = [f"r{i}" for i in range(listed)]
        repos = [{"name": n, "full_name": f"{ORG}/{n}", "url": f"https://github.com/{ORG}/{n}",
                  "stargazers_count": star_count, "is_empty": False, "archived": False,
                  "created_at": "2020-01-01T00:00:00Z"} for n in names]
        # The first `unread` pages fail, the next `hidden` ones show no dependents,
        # and the last `unused` repos never had any.
        answers = [None] * unread + [[]] * hidden
        pages = {f"{ORG}/{n}": answers[i] if i < len(answers) else [] if i >= listed - unused else [KNOWN]
                 for i, n in enumerate(names)}

        monkeypatch.setattr(check_stars, "get_org_repos", lambda: repos)
        monkeypatch.setattr(check_stars, "get_dependents", lambda name, **_kwargs: pages[name])
        before = {"repos": {f"{ORG}/r{i}": {
            "star_count": 1, "forks": [], "forks_scope": check_stars.FORKS_SCOPE,
            "dependents": [] if i >= listed - unused else [KNOWN["full_name"]], "dependents_scope": check_stars.DEPENDENTS_SCOPE}
            for i in range(saved)}, "last_run": None if first_run else "2026-12-26T06:28:59"}
        state_file.write_text(json.dumps(before))
        code = check_stars.run()
        annotations = [line for line in capsys.readouterr().out.splitlines() if line.startswith("::")]
        return code, annotations, messages, before, json.loads(state_file.read_text())

    return run


# Case one is the listing of 2026-12-05 to 2026-12-23: one repository, where the
# state held 295. Each of these runs was green and sent nothing.
@pytest.mark.parametrize("saved,listed", [(295, 1), (295, 0), (295, 147), (1, 0)])
def test_a_listing_far_smaller_than_the_state_fails_and_keeps_the_state(scan, saved, listed):
    code, annotations, messages, before, after = scan(saved, listed, star_count=2)
    assert code == 1
    assert len(annotations) == 1
    assert annotations[0].startswith("::error::")
    assert f"{listed} public repositories of {ORG}" in annotations[0]
    assert f"holds {saved}" in annotations[0]
    assert messages == []
    assert after == before


@pytest.mark.parametrize("saved,listed", [(295, 148), (302, 301), (2, 1), (0, 0)])
def test_a_listing_of_half_the_state_or_more_is_processed(scan, saved, listed):
    code, annotations, messages, before, after = scan(saved, listed, star_count=2)
    assert (code, annotations) == (0, [])
    assert len(messages) == (1 if listed else 0)
    assert after["last_run"] > before["last_run"]


def test_the_first_run_needs_no_stored_repositories(scan):
    code, annotations, messages, _, after = scan(0, 3, first_run=True)
    assert (code, annotations, messages) == (0, [], [])
    assert len(after["repos"]) == 3


@pytest.mark.parametrize("unread,hidden,unused", [(20, 0, 0), (18, 0, 0), (0, 20, 0), (9, 9, 0), (9, 0, 10)])
def test_nearly_all_dependents_unread_fails_the_run_and_saves_the_rest(scan, unread, hidden, unused):
    code, annotations, messages, _, after = scan(20, 20, unread=unread, hidden=hidden, unused=unused, star_count=3)
    assert code == 1
    assert len(annotations) == 1
    assert annotations[0].startswith("::error::")
    assert f"dependents of {unread + hidden} of {20 - unused} repositories" in annotations[0]
    assert len(messages) == 1
    first = after["repos"][f"{ORG}/r0"]
    assert (first["star_count"], first["dependents"]) == (3, ["someone/project"])


@pytest.mark.parametrize("listed,unread,hidden,unused", [(20, 17, 0, 0), (20, 0, 17, 0), (20, 0, 0, 0), (2, 1, 0, 0),
                                                         (20, 0, 0, 20)])
def test_fewer_unread_dependents_do_not_fail_the_run(scan, listed, unread, hidden, unused):
    code, annotations, _, _, _ = scan(listed, listed, unread=unread, hidden=hidden, unused=unused)
    assert (code, annotations) == (0, [])


def test_unread_forks_and_dependents_are_reported_together(scan, monkeypatch):
    def refuse(_url):
        raise check_stars.AuthError("403")

    monkeypatch.setattr(check_stars, "github_request", refuse)
    code, annotations, _, _, _ = scan(4, 4, unread=4)
    assert code == 1
    assert len(annotations) == 1
    assert "forks of 4 of 4 active repositories" in annotations[0]
    assert "dependents of 4 of 4 repositories" in annotations[0]


def test_an_undelivered_digest_does_not_hide_the_unread_dependents(scan, monkeypatch):
    def fail(_text, _html):
        raise check_stars.requests.ConnectionError("webhook down")

    monkeypatch.setattr(check_stars, "notify_matrix", fail)
    code, annotations, _, before, after = scan(4, 4, unread=4, star_count=2)
    assert code == 1
    assert [line.split("::")[1] for line in annotations] == ["warning", "error"]
    assert "dependents of 4 of 4 repositories" in annotations[0]
    assert after["last_run"] == before["last_run"]
