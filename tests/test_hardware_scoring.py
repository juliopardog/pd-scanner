from copy import deepcopy

import pytest
import yaml

from scanner.config import PROFILE_DIR, load_profiles
from scanner.profile_check import check
from scanner.scoring import score_notice


@pytest.fixture
def profile():
    return deepcopy(load_profiles()["pardo-digital"])


def notice(**fields):
    return {"title": "Laptops", "type": "Solicitation", "active": "Yes",
            "naics": "541519", "set_aside_code": "SBA", **fields}


@pytest.mark.parametrize("psc", ["7E20", "7b22", "7G21", "7B20", "7H20", "7E201"])
def test_exact_psc(profile, psc):
    opp = notice(psc=psc)
    result = score_notice(opp, profile)
    profile["discovery"]["hardware_psc"]["enabled"] = False
    baseline = score_notice(opp, profile)
    listed = psc not in ("7H20", "7E201")
    assert ("HARDWARE_PSC" in result["flags"]) == listed
    assert result["score"] - baseline["score"] == (3 if listed else 0)


@pytest.mark.parametrize("value", [None, 12000, 25000, 25001])
def test_sba_band(profile, value):
    opp = notice(estimated_value=value)
    result = score_notice(opp, profile)
    for code in ("SDVOSBC", "SDVOSBS"):
        vet = score_notice(dict(opp, set_aside_code=code), profile)
        assert vet["score"] >= result["score"]
        assert "SBA_HARDWARE" not in vet["flags"]
    profile["discovery"]["sba_hardware"]["enabled"] = False
    baseline = score_notice(opp, profile)
    eligible = value is None or value <= 25000
    assert ("SBA_HARDWARE" in result["flags"]) == eligible
    assert result["score"] - baseline["score"] == (3 if eligible else 0)


def test_services_and_psc_only(profile):
    opp = notice(title="Software Development Services", naics="541511")
    assert "SBA_HARDWARE" not in score_notice(opp, profile)["flags"]
    assert "SBA_HARDWARE" in score_notice(dict(opp, psc="7E20"), profile)["flags"]


def test_discovery_off(profile):
    profile["discovery"]["enabled"] = False
    opp = notice(psc="7E20")
    result = score_notice(opp, profile)
    del profile["discovery"]["hardware_psc"], profile["discovery"]["sba_hardware"]
    assert result["score"] == score_notice(opp, profile)["score"]
    assert not {"HARDWARE_PSC", "SBA_HARDWARE"}.intersection(result["flags"])


@pytest.mark.parametrize("block,key,value", [
    ("hardware_psc", "pscs", [123]), ("hardware_psc", "typo", True),
    ("sba_hardware", "max_value", 0), ("sba_hardware", "max_value", float("inf")),
])
def test_validation(block, key, value):
    raw = yaml.safe_load((PROFILE_DIR / "pardo-digital.yaml").read_text())
    assert check(raw) == ([], [])
    raw["discovery"][block][key] = value
    assert any(key in error for error in check(raw)[0])
