import pytest


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("MR_AGENT_HOME", str(tmp_path))
    return tmp_path
