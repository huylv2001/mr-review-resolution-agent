import pytest

from mr_agent.ui_verify.paths import evidence_dir

SHA = "0123456789abcdef0123456789abcdef01234567"


def test_evidence_dir_is_created_0700_under_the_home(tmp_path):
    d = evidence_dir(tmp_path, 7, SHA)
    assert d == tmp_path / "evidence" / "7" / SHA
    assert d.is_dir() and (d.stat().st_mode & 0o777) == 0o700
    assert ((tmp_path / "evidence").stat().st_mode & 0o777) == 0o700


@pytest.mark.parametrize("sha", ["", "../x", "abc", "G" * 40, "a" * 39, "a" * 41, "A" * 40, f"{SHA}/../../x"])
def test_evidence_dir_rejects_a_bad_sha(tmp_path, sha):
    with pytest.raises(ValueError, match="sha"):
        evidence_dir(tmp_path, 1, sha)
    assert not (tmp_path / "evidence").exists()


@pytest.mark.parametrize("item_id", [0, -1])
def test_evidence_dir_rejects_a_non_positive_item(tmp_path, item_id):
    with pytest.raises(ValueError, match="item"):
        evidence_dir(tmp_path, item_id, SHA)
