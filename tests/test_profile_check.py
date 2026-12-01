import copy
from pathlib import Path

import pytest
import yaml

from scanner.config import PROFILE_DIR
from scanner.profile_check import check, main

REAL = PROFILE_DIR / "pardo-digital.yaml"


@pytest.fixture
def profile():
    return yaml.safe_load(REAL.read_text(encoding="utf-8"))


def errors_of(p):
    return check(p)[0]


def test_real_profile_is_valid(profile):
    errors, warnings = check(profile)
    assert errors == []
    assert warnings == []


def test_cli_passes_on_real_profiles(capsys):
    assert main() == 0
    assert "ok" in capsys.readouterr().out


@pytest.mark.parametrize("mutate, expected", [
    (lambda p: p.update(treshold={"interested": 50}), "unknown top-level key 'treshold'"),
    (lambda p: p.pop("tracks"), "missing required key 'tracks'"),
    (lambda p: p["thresholds"].update(maybe=60), "thresholds.maybe (60) must be below"),
    (lambda p: p["thresholds"].update(interested="fifty"), "thresholds.interested must be a number"),
    (lambda p: p["tracks"]["cloud_it"]["keywords"].update(aws="12"), "keywords.aws must be a number"),
    (lambda p: p["tracks"]["cloud_it"]["keywords"].update(aws=-5), "is negative"),
    (lambda p: p["tracks"]["cloud_it"].update(remote="yes"), "unknown key tracks.cloud_it.remote"),
    (lambda p: p["tracks"]["cloud_it"]["naics"].update({"54151a": 5}), "is not a NAICS code"),
    (lambda p: p["geography"]["states"].update(Georgia=10), "'Georgia' is not a 2-letter state code"),
    (lambda p: p["jev"].update(mode="on"), "jev.mode must be 'shadow' or 'active'"),
    (lambda p: p["jev"].update(drop_below=80), "jev.drop_below (80) must be below jev.promote_at"),
    (lambda p: p["jev"].update(remote_it_pass=60), "remote_it_pass is a probability"),
    (lambda p: p["notify"]["email"].update(to="julio@example.com"), "notify.email.to must be a list"),
    (lambda p: p["set_asides"].update(SDVOSBC=None), "set_asides.SDVOSBC must be a number"),
])
def test_catches_mistakes(profile, mutate, expected):
    p = copy.deepcopy(profile)
    mutate(p)
    errs = errors_of(p)
    assert any(expected in e for e in errs), errs


def test_too_strict_min_relevance_warns(profile):
    p = copy.deepcopy(profile)
    p["min_relevance"] = 500
    errors, warnings = check(p)
    assert errors == []
    assert any("textbook flooring notice" in w for w in warnings), warnings


def test_keyword_also_negative_warns(profile):
    p = copy.deepcopy(profile)
    p["tracks"]["flooring"]["negative_keywords"]["carpet"] = 5
    assert any("carpet is both a keyword and a negative keyword" in w for w in check(p)[1])


def test_bad_yaml_and_duplicate_ids_fail(tmp_path: Path, capsys):
    bad = tmp_path / "bad.yaml"
    bad.write_text("id: x\ntracks: [unclosed\n", encoding="utf-8")
    dup = tmp_path / "dup.yaml"
    dup.write_text(REAL.read_text(encoding="utf-8"), encoding="utf-8")
    assert main([bad, REAL, dup]) == 1
    out = capsys.readouterr().out
    assert "not valid YAML" in out
    assert "also used by pardo-digital.yaml" in out
