"""ops/auto-update.sh (Dec 24): deploys only the release branch, rolls back only
when the deploy made health worse, and doesn't retry a rolled-back commit.
Runs the real script against a throwaway git repo with fake docker and curl."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(shutil.which("git") is None or shutil.which("sh") is None,
                                reason="needs git and sh")


def run(cmd, cwd, env=None, check=True):
    return subprocess.run(cmd, cwd=cwd, env=env, check=check, capture_output=True, text=True)


@pytest.fixture
def setup(tmp_path):
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"          # a developer clone that moves release
    laptop = tmp_path / "laptop"      # the server clone
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    git_env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.test",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.test"}
    env = {**os.environ, **git_env}
    run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], tmp_path, env)
    run(["git", "clone", "-q", str(origin), str(work)], tmp_path, env)
    (work / "ops").mkdir()
    for f in ("auto-update.sh", "stamp-build.sh"):
        shutil.copy(ROOT / "ops" / f, work / "ops" / f)
    (work / "scanner").mkdir()
    (work / "scanner" / "__init__.py").write_text("")
    (work / ".gitignore").write_text("scanner/BUILD_INFO.json\nlogs/\n.auto-update/\n")
    (work / "version.txt").write_text("1\n")
    run(["git", "add", "-A"], work, env)
    run(["git", "commit", "-qm", "v1"], work, env)
    run(["git", "push", "-q", "origin", "HEAD:main", "HEAD:release"], work, env)
    run(["git", "clone", "-q", "-b", "release", str(origin), str(laptop)], tmp_path, env)

    # fake docker: records builds; fake curl: answers from a file the test sets
    (bin_ / "docker").write_text(f'#!/bin/sh\necho "$@" >> "{tmp_path}/docker.log"\n'
                                 f'[ -f "{tmp_path}/build_fails" ] && exit 1\nexit 0\n')
    (bin_ / "curl").write_text(f'#!/bin/sh\n'
                               f'v=$(cat "{laptop}/version.txt")\n'
                               f'f="{tmp_path}/health_$v"\n'
                               f'[ -f "$f" ] || f="{tmp_path}/health"\n'
                               f's=$(cat "$f")\n[ "$s" = down ] && exit 7\n'
                               f'printf \'{{"ok": true, "status": "%s"}}\' "$s"\n')
    for f in ("docker", "curl"):
        os.chmod(bin_ / f, 0o755)
    (tmp_path / "health").write_text("ok")
    script_env = {**env, "PATH": f"{bin_}:{os.environ['PATH']}", "HEALTH_WAIT": "10"}

    def release(version):
        (work / "version.txt").write_text(f"{version}\n")
        run(["git", "commit", "-qam", f"v{version}"], work, env)
        run(["git", "push", "-q", "origin", "HEAD:main", "HEAD:release"], work, env)

    def update():
        return run(["sh", "ops/auto-update.sh"], laptop, script_env, check=False)

    def live():
        return (laptop / "version.txt").read_text().strip()

    def builds():
        p = tmp_path / "docker.log"
        return len(p.read_text().splitlines()) if p.exists() else 0

    return {"tmp": tmp_path, "release": release, "update": update, "live": live, "builds": builds,
            "laptop": laptop}


def test_nothing_to_do_when_release_has_not_moved(setup):
    assert setup["update"]().returncode == 0 and setup["builds"]() == 0


def test_deploys_the_new_release_and_stamps_it(setup):
    setup["release"](2)
    r = setup["update"]()
    assert r.returncode == 0, r.stdout + r.stderr
    assert setup["live"]() == "2" and setup["builds"]() == 1
    assert (setup["laptop"] / "scanner" / "BUILD_INFO.json").exists()
    assert "live:" in (setup["laptop"] / "logs" / "auto-update.log").read_text()


def test_rolls_back_when_ok_turns_into_a_problem_and_does_not_retry(setup):
    (setup["tmp"] / "health_2").write_text("error")
    setup["release"](2)
    assert setup["update"]().returncode == 1
    assert setup["live"]() == "1" and setup["builds"]() == 2            # deploy, then rollback
    assert setup["update"]().returncode == 0 and setup["builds"]() == 2  # same bad commit: left alone
    setup["release"](3)                                                   # the fix
    assert setup["update"]().returncode == 0 and setup["live"]() == "3"


def test_already_degraded_stays_on_the_new_code(setup):
    (setup["tmp"] / "health").write_text("degraded")
    setup["release"](2)
    assert setup["update"]().returncode == 0 and setup["live"]() == "2"


def test_rolls_back_when_it_stops_answering(setup):
    (setup["tmp"] / "health").write_text("degraded")
    (setup["tmp"] / "health_2").write_text("down")
    setup["release"](2)
    assert setup["update"]().returncode == 1 and setup["live"]() == "1"


def test_a_failed_build_rolls_back(setup):
    (setup["tmp"] / "build_fails").write_text("")
    setup["release"](2)
    assert setup["update"]().returncode == 1 and setup["live"]() == "1"


def test_stops_when_a_tracked_file_was_edited_on_the_laptop(setup):
    (setup["laptop"] / "version.txt").write_text("hand edit\n")
    setup["release"](2)
    r = setup["update"]()
    assert r.returncode == 1 and setup["builds"]() == 0
    assert (setup["laptop"] / "version.txt").read_text() == "hand edit\n"
