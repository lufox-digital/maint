"""Shape of the daily Matrix digest built by scripts/check-stars.py."""

import re
from pathlib import Path

from test_check_stars import check_stars

REPO = "[ofelia](https://github.com/netresearch/ofelia)"


def _event(kind, line, count=1):
    return {"kind": kind, "count": count, "line": line}


def test_summary_counts_stars_forks_and_dependents():
    events = [
        _event("star", f"⭐ {REPO} gained 1 new star"),
        _event("star", f"⭐ {REPO} gained 2 new stars", 2),
        _event("fork", f"🍴 {REPO} forked by [bob](https://github.com/bob) (0 👥) → "
                       "[bob/ofelia](https://github.com/bob/ofelia)"),
    ]
    text, html_body = check_stars.build_digest(events, "2026-10-30")
    lines = text.splitlines()

    assert lines[0] == (f"📊 {check_stars.ORG_NAME} 2026-10-30: ⭐ 3 stars · 🍴 1 fork · "
                        f"📦 0 dependents ([?]({check_stars.HELP_URL}))")
    assert lines[1:] == [e["line"] for e in events]
    assert html_body.startswith(
        f"<details><summary>📊 {check_stars.ORG_NAME} 2026-10-30: ⭐ 3 stars · 🍴 1 fork · "
        f'📦 0 dependents (<a href="{check_stars.HELP_URL}">?</a>)</summary>')
    assert html_body.endswith("</details>")
    assert html_body.count("<br>") == len(events) - 1


def test_event_lines_become_links_and_profile_text_is_escaped():
    line = f"🍴 {REPO} forked by [mallory](https://github.com/mallory) (<b>Evil</b> & Co, 0 👥)"
    _, html_body = check_stars.build_digest([_event("fork", line)], "2026-10-30")

    assert '<a href="https://github.com/netresearch/ofelia">ofelia</a>' in html_body
    assert '<a href="https://github.com/mallory">mallory</a>' in html_body
    assert "&lt;b&gt;Evil&lt;/b&gt; &amp; Co" in html_body
    assert "<b>" not in html_body


def test_markdown_link_with_a_query_string_keeps_its_href_valid():
    rendered = check_stars.markdown_links_to_html("[log](https://example.org/run?a=1&b=2)")
    assert rendered == '<a href="https://example.org/run?a=1&amp;b=2">log</a>'


def test_help_link_opens_the_readme_section_that_defines_the_counts():
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    # GitHub's anchor for the heading "Event Types"
    assert check_stars.HELP_URL == "https://github.com/lufox-digital/maint#event-types"
    section = re.search(r"^#+ Event Types\n(.*?)(?=^#|\Z)", readme, re.M | re.S)
    for kind in ("Stars", "Forks", "Dependents"):
        assert f" {kind}:**" in section[1]
