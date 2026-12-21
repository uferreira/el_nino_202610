"""The update step shared by the two writers of main (enso.publish), and
the staleness check (enso.status).

The git tests use throwaway repositories: a bare "remote" and two clones,
one per writer, with a stand-in build whose output (docs/footer.txt) depends
on both writers' data, as the real footer date does.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from enso import publish, status


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repos(tmp_path, monkeypatch):
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org",
                 "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.org"}.items():
        monkeypatch.setenv(k, v)
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", "-q", str(remote), str(seed))
    (seed / "data" / "series").mkdir(parents=True)
    for k in ("sst", "sea"):
        (seed / "data" / "series" / f"{k}.csv").write_text(f"{k} v0\n")
    _build(seed)
    _git(seed, "add", "-A")
    _git(seed, "commit", "-qm", "seed")
    _git(seed, "push", "-q", "origin", "main")
    clones = {}
    for name in ("ci", "pc"):
        clones[name] = tmp_path / name
        _git(tmp_path, "clone", "-q", str(remote), str(clones[name]))
    return SimpleNamespace(remote=remote, tmp=tmp_path, **clones)


def _build(root: Path) -> None:
    """docs/ as a pure function of all the data, like the real build."""
    data = sorted((root / "data" / "series").glob("*.csv"))
    (root / "docs").mkdir(exist_ok=True)
    (root / "docs" / "footer.txt").write_text("".join(p.read_text() for p in data))


def _cfg():
    def ds(key, kind):
        return SimpleNamespace(key=key, source={"type": kind}, group=SimpleNamespace(label=kind))
    datasets = [ds("sst", "noaa_sst"), ds("sea", "uhslc")]
    return SimpleNamespace(datasets=datasets, dataset=lambda k: next(d for d in datasets if d.key == k))


class Fake(publish.Publisher):
    def __init__(self, root, kind, value, before_publish=None, extra=None, **kw):
        super().__init__(_cfg(), kind, root=root, **kw)
        self.value, self.before_publish, self.extra = value, before_publish, extra

    def fetch(self):
        for k in self.keys:
            (self.root / "data" / "series" / f"{k}.csv").write_text(f"{k} {self.value}\n")
        if self.extra:
            (self.root / self.extra).write_text("not mine\n")
        return [(k, f"OK     {k}") for k in self.keys]

    def build(self):
        _build(self.root)

    def test(self):
        return True

    def message(self):
        return f"data: {self.source_type} {self.value}"

    def _publish(self):
        if self.before_publish:
            self.before_publish()
        super()._publish()


def _remote_file(repos, path):
    return _git(repos.remote, "show", f"main:{path}")


def test_one_writer_publishes(repos):
    assert Fake(repos.ci, "noaa_sst", "v1").run() == publish.EXIT_OK
    assert _remote_file(repos, "data/series/sst.csv") == "sst v1\n"
    assert _remote_file(repos, "docs/footer.txt") == "sea v0\nsst v1\n"


def test_nothing_new_commits_nothing(repos):
    head = _git(repos.remote, "rev-parse", "main")
    assert Fake(repos.ci, "noaa_sst", "v0").run() == publish.EXIT_OK
    assert _git(repos.remote, "rev-parse", "main") == head


def test_a_race_on_the_shared_docs_is_rebuilt_and_retried(repos):
    """The PC pushes while CI is between its commit and its push: both
    touched docs/footer.txt, so CI's rebase conflicts. CI resets to the
    remote, re-applies only its own data, rebuilds and pushes."""
    pc = Fake(repos.pc, "uhslc", "v1", write_status=True)
    ci = Fake(repos.ci, "noaa_sst", "v1", before_publish=pc.run)
    assert ci.run() == publish.EXIT_OK
    assert _remote_file(repos, "data/series/sst.csv") == "sst v1\n"
    assert _remote_file(repos, "data/series/sea.csv") == "sea v1\n"
    assert _remote_file(repos, "docs/footer.txt") == "sea v1\nsst v1\n"   # both writers' data
    assert "uhslc" in _remote_file(repos, "data/status/uhslc.json")
    log = _git(repos.remote, "log", "--format=%s", "main").split("\n")
    assert log[:2] == ["data: noaa_sst v1", "data: uhslc v1"]


def test_a_second_failure_stops_loudly_and_leaves_the_remote_alone(repos):
    hook = repos.remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho rejected by test >&2\nexit 1\n")
    hook.chmod(0o755)
    head = _git(repos.remote, "rev-parse", "main")
    with pytest.raises(publish.PublishError, match="failed twice"):
        Fake(repos.ci, "noaa_sst", "v1").run()
    assert _git(repos.remote, "rev-parse", "main") == head


class Dies(Fake):
    """A run that is cut off after its build, as on 9 December 2026: the PC slept
    during the tests and the updater crashed when it woke up."""
    restores = True

    def test(self):
        raise RuntimeError("cut off")

    def _restore(self):
        if self.restores:
            super()._restore()


def test_a_run_that_crashes_leaves_a_clean_tree(repos):
    with pytest.raises(RuntimeError, match="cut off"):
        Dies(repos.pc, "uhslc", "v1", write_status=True).run()
    assert _git(repos.pc, "status", "--porcelain") == ""


@pytest.mark.parametrize("staged", [False, True])
def test_leftovers_of_a_killed_run_do_not_block_the_next_one(repos, staged):
    """A run killed outright cannot clean up. Its files are only what the
    next run downloads and builds again, so that run drops them and goes on."""
    killed = Dies(repos.pc, "uhslc", "v1", write_status=True)
    killed.restores = False
    with pytest.raises(RuntimeError):
        killed.run()
    if staged:                                 # killed between git add and git commit
        _git(repos.pc, "add", "-A")
    assert _git(repos.pc, "status", "--porcelain") != ""
    Fake(repos.ci, "noaa_sst", "v1").run()     # meanwhile the other writer publishes
    assert Fake(repos.pc, "uhslc", "v2", write_status=True).run() == publish.EXIT_OK
    assert _remote_file(repos, "docs/footer.txt") == "sea v2\nsst v1\n"
    assert _git(repos.pc, "status", "--porcelain") == ""


def _reject_pushes(repos):
    hook = repos.remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    return hook


def test_a_commit_that_was_never_pushed_does_not_block_the_next_run(repos):
    """Its docs/ conflicts with the other writer's, so git pull --rebase fails."""
    hook = _reject_pushes(repos)
    with pytest.raises(publish.PublishError, match="failed twice"):
        Fake(repos.pc, "uhslc", "v1").run()
    hook.unlink()
    Fake(repos.ci, "noaa_sst", "v1").run()
    assert Fake(repos.pc, "uhslc", "v2").run() == publish.EXIT_OK
    assert _remote_file(repos, "docs/footer.txt") == "sea v2\nsst v1\n"


def test_my_own_unpushed_commit_is_never_dropped(repos):
    (repos.pc / "notes.txt").write_text("my work\n")
    _git(repos.pc, "add", "-A")
    _git(repos.pc, "commit", "-qm", "my work")
    _reject_pushes(repos)
    with pytest.raises(publish.PublishError, match="other local commits"):
        Fake(repos.pc, "uhslc", "v1").run()
    assert "my work" in _git(repos.pc, "log", "--format=%s")
    assert (repos.pc / "notes.txt").exists()


def test_my_own_uncommitted_work_still_stops_the_run_and_is_not_touched(repos):
    (repos.pc / "notes.txt").write_text("my work\n")
    (repos.pc / "docs" / "footer.txt").write_text("built from my work\n")
    with pytest.raises(publish.PublishError, match="uncommitted changes"):
        Fake(repos.pc, "uhslc", "v1").run()
    assert (repos.pc / "notes.txt").read_text() == "my work\n"
    assert (repos.pc / "docs" / "footer.txt").read_text() == "built from my work\n"


def test_git_status_is_tried_again_after_a_failure(repos, monkeypatch):
    """On 15 December 2026 the first git status after the PC woke up failed."""
    real, calls = subprocess.run, []

    def flaky(cmd, *args, **kw):
        if cmd[:2] == ["git", "status"]:
            calls.append(cmd)
            if len(calls) == 1:
                return subprocess.CompletedProcess(cmd, 1, "", "just woke up")
        return real(cmd, *args, **kw)

    monkeypatch.setattr(publish.subprocess, "run", flaky)
    monkeypatch.setattr(publish.time, "sleep", lambda s: None)
    assert Fake(repos.pc, "uhslc", "v1").run() == publish.EXIT_OK
    assert _remote_file(repos, "data/series/sea.csv") == "sea v1\n"


def test_an_unexpected_error_is_reported_as_nothing_published(monkeypatch, capsys):
    monkeypatch.setattr(publish.Publisher, "run", lambda self: 1 / 0)
    assert publish.main(["--source-type", "uhslc"]) == publish.EXIT_FAILED
    assert "PUBLISH FAILED: ZeroDivisionError" in capsys.readouterr().err


def test_a_file_the_writer_does_not_own_stops_the_run(repos):
    head = _git(repos.remote, "rev-parse", "main")
    with pytest.raises(publish.PublishError, match="does not own"):
        Fake(repos.ci, "noaa_sst", "v1", extra="data/series/sea.csv").run()
    assert _git(repos.remote, "rev-parse", "main") == head
    assert (repos.ci / "data" / "series" / "sst.csv").read_text() == "sst v0\n"   # restored


def test_a_branch_without_upstream_stops_the_run(repos):
    _git(repos.ci, "branch", "--unset-upstream")
    with pytest.raises(publish.PublishError, match="no upstream"):
        Fake(repos.ci, "noaa_sst", "v1").run()


def test_a_dirty_tree_stops_the_run(repos):
    (repos.ci / "notes.txt").write_text("work in progress\n")
    with pytest.raises(publish.PublishError, match="uncommitted"):
        Fake(repos.ci, "noaa_sst", "v1").run()


def test_status_records_checked_dates_and_flags_stale_datasets(tmp_path):
    status.record("uhslc", [("callao", "OK     callao"), ("palau", "FAILED palau: timeout")],
                  day="2026-11-01", directory=tmp_path)
    status.record("uhslc", [("callao", "SAME   callao"), ("palau", "HELD   palau")],
                  day="2026-11-06", directory=tmp_path)
    d = status.read("uhslc", tmp_path)["datasets"]
    assert d["callao"] == {"last_attempt": "2026-11-06", "last_result": "SAME", "checked": "2026-11-06"}
    assert "checked" not in d["palau"]           # a failure or a held record is not a check
    keys = ["callao", "palau"]
    assert [p.split(":")[0] for p in status.stale("uhslc", keys, 15, "2026-11-20", tmp_path)] == ["palau"]
    stale = status.stale("uhslc", keys, 15, "2026-11-22", tmp_path)
    assert [p.split(":")[0] for p in stale] == ["callao", "palau"]          # 16 days


def test_checked_label_is_the_last_successful_download(tmp_path):
    status.record("noaa_sst", [("nino12", "SAME   nino12"), ("nino3", "FAILED nino3: timeout")],
                  day="2026-11-04", directory=tmp_path)
    assert status.checked_label("noaa_sst", "nino12", tmp_path) == "4 Nov 2026"
    assert status.checked_label("noaa_sst", "nino3", tmp_path) is None       # never succeeded


SSTOI = """ YR   MON  NINO1+2  ANOM   NINO3    ANOM   NINO4    ANOM NINO3.4    ANOM
 2026   9   25.27    4.69   28.65    3.64   29.62    0.95   29.60    2.84
 2026  10   26.12    5.25   29.24    4.16   29.88    1.20   30.01    3.25
"""


def _site(tmp_path, ends):
    import json
    for key, last in ends.items():
        p = tmp_path / "data" / "phase" / f"{key}.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"periods": ["2026-08", last]}), encoding="utf-8")
    return tmp_path


def test_behind_flags_a_month_noaa_has_and_the_site_lacks(tmp_path):
    assert status.latest_in_sstoi(SSTOI) == "2026-10"
    docs = _site(tmp_path, {"nino12": "2026-09", "nino3": "2026-10"})
    problems = status.behind("2026-10", ["nino12", "nino3", "nino4"], docs)
    assert [p.split(":")[0] for p in problems] == ["nino12", "nino4"]        # behind; missing
    assert "2026-10" in problems[0] and "2026-09" in problems[0]
    assert status.behind("2026-09", ["nino12", "nino3"], docs) == []
    with pytest.raises(ValueError):
        status.latest_in_sstoi("no data here\n")


def test_behind_command_turns_red_when_noaa_is_ahead(monkeypatch, capsys):
    """Against the committed docs/: red for a month the site lacks, green for its own."""
    site_month, site_week = status.site_latest("nino12"), status.site_latest("nino12w")
    monkeypatch.setitem(status.UPSTREAM_WEEKLY, "noaa_sst", lambda: site_week)
    monkeypatch.setitem(status.UPSTREAM, "noaa_sst", lambda: "2099-01")
    assert status.main(["--behind", "noaa_sst"]) == 1
    out = capsys.readouterr().out      # "BEHIND nino12", or "::error::site behind nino12" on GitHub
    assert "BEHIND nino12" in out or "::error::site behind nino12" in out
    monkeypatch.setitem(status.UPSTREAM, "noaa_sst", lambda: site_month)
    assert status.main(["--behind", "noaa_sst"]) == 0


def test_behind_command_covers_the_weekly_file(monkeypatch, capsys):
    """A week NOAA has and the site lacks turns the check red, naming the weekly dataset."""
    site_month, site_week = status.site_latest("nino12"), status.site_latest("nino12w")
    assert len(site_week) == 10 and site_week > site_month                    # a date, "YYYY-MM-DD"
    monkeypatch.setitem(status.UPSTREAM, "noaa_sst", lambda: site_month)
    monkeypatch.setitem(status.UPSTREAM_WEEKLY, "noaa_sst", lambda: "2099-01-06")
    assert status.main(["--behind", "noaa_sst"]) == 1
    out = capsys.readouterr().out
    assert "BEHIND nino12w" in out or "site behind nino12w" in out
    assert "nino12:" not in out
    monkeypatch.setitem(status.UPSTREAM_WEEKLY, "noaa_sst", lambda: site_week)
    assert status.main(["--behind", "noaa_sst"]) == 0


def test_weekly_dataset_is_fetched_and_recorded_with_the_sst_writer(tmp_path):
    from enso import fetch
    from enso.config import load_config
    cfg = load_config()
    assert "nino12w" in publish.Publisher(cfg, "noaa_sst", push=False).keys
    assert fetch.weekly_path(tmp_path / "series") == tmp_path / "weekly" / "wksst.csv"
    # its download is recorded like the others, so "last checked" and --check cover it
    status.record("noaa_sst", [("nino12w", "OK     nino12w: 1 weeks")], "2026-11-04", tmp_path)
    assert status.checked_label("noaa_sst", "nino12w", tmp_path) == "4 Nov 2026"
    assert status.stale("noaa_sst", ["nino12w"], 15, "2026-12-01", tmp_path)       # 27 days: stale


def test_commit_message_names_both_the_months_and_the_weeks():
    from enso.config import load_config
    msg = publish.Publisher(load_config(), "noaa_sst", push=False).message()
    assert msg.startswith("data: Sea surface temperature through 20") and ", weekly through 20" in msg


def test_sst_workflow_runs_on_the_4th_records_its_check_and_goes_red_when_behind():
    wf = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "update-sst.yml").read_text()
    import re
    cron = re.search(r"cron: '([^']+)'", wf).group(1).split()
    assert cron[:2] == ["0", "6"]
    assert "4" in cron[2].split(",") and "1" in cron[2].split(",")
    assert "enso.publish --source-type noaa_sst --status" in wf
    step = wf[wf.index("python -m enso.status --behind noaa_sst") - 200:]
    assert "if: always()" in step[:200]
