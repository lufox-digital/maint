"""Every lock file Renovate refreshes without a waiting time limits its own age.

renovate.json exempts the pip-compile refresh from minimumReleaseAge, because
Renovate reads no release date for it and would hold the pull request forever.
That is safe only while uv itself leaves out younger versions, which the
command in the header of each file has to say.
"""

import json
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_each_refreshed_lock_leaves_out_versions_younger_than_three_days():
    config = json.loads((ROOT / "renovate.json").read_text())
    patterns = [p.strip("/") for p in config["pip-compile"]["managerFilePatterns"]]
    locks = [
        path
        for path in (ROOT / "requirements").iterdir()
        if any(re.search(p, str(path.relative_to(ROOT))) for p in patterns)
    ]
    assert len(locks) >= 2
    for lock in locks:
        header = lock.read_text().split("\n")[1]
        assert " --exclude-newer=P3D " in header, lock.name


def test_only_the_refresh_is_exempt_from_the_waiting_time():
    rules = json.loads((ROOT / "renovate.json").read_text())["packageRules"]
    exempt = [r for r in rules if r.get("minimumReleaseAge", "unset") is None]
    assert [(r["matchManagers"], r["matchUpdateTypes"]) for r in exempt] == [
        (["pip-compile"], ["lockFileMaintenance"])
    ]
