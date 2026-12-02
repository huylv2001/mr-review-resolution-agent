import pytest

from mr_agent.ui_verify.paths import evidence_dir

SHA = "0123456789abcdef0123456789abcdef01234567"


def test_evidence_dir_is_created_0700_under_the_home(tmp_path):
    d = evidence_dir(tmp_path, 7, SHA, "android")
    assert d == tmp_path / "evidence" / "7" / SHA / "android"
    assert d.is_dir() and (d.stat().st_mode & 0o777) == 0o700
    for level in (tmp_path / "evidence", tmp_path / "evidence" / "7", tmp_path / "evidence" / "7" / SHA):
        assert (level.stat().st_mode & 0o777) == 0o700


def test_evidence_dir_has_a_platform_level_and_is_0700(tmp_path):
    assert evidence_dir(tmp_path, 1, SHA, "ios") != evidence_dir(tmp_path, 1, SHA, "android")


@pytest.mark.parametrize("platform", ["", "web", "../x", "ios/../../x", "IOS"])
def test_evidence_dir_rejects_an_unknown_platform(tmp_path, platform):
    with pytest.raises(ValueError, match="platform"):
        evidence_dir(tmp_path, 1, SHA, platform)
    assert not (tmp_path / "evidence").exists()


@pytest.mark.parametrize("sha", ["", "../x", "abc", "G" * 40, "a" * 39, "a" * 41, "A" * 40, f"{SHA}/../../x"])
def test_evidence_dir_rejects_a_bad_sha(tmp_path, sha):
    with pytest.raises(ValueError, match="sha"):
        evidence_dir(tmp_path, 1, sha, "ios")
    assert not (tmp_path / "evidence").exists()


@pytest.mark.parametrize("item_id", [0, -1])
def test_evidence_dir_rejects_a_non_positive_item(tmp_path, item_id):
    with pytest.raises(ValueError, match="item"):
        evidence_dir(tmp_path, item_id, SHA, "ios")
