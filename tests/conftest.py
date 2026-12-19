import json
import shutil
from pathlib import Path

import pytest

from linkedin_agent.settings import Paths, load_config

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def paths(tmp_path, monkeypatch):
    shutil.copytree(ROOT / "templates", tmp_path / "templates")
    (tmp_path / "data").mkdir()
    shutil.copyfile(ROOT / "templates" / "config.example.json", tmp_path / "data" / "config.json")
    monkeypatch.setenv("LINKEDIN_AGENT_HOME", str(tmp_path))
    return Paths(tmp_path)


@pytest.fixture
def write_config(paths):
    def write(**overrides):
        data = json.loads(paths.config.read_text())
        data.update(overrides)
        paths.config.write_text(json.dumps(data))
        return load_config(paths)

    return write


@pytest.fixture(autouse=True)
def _no_real_telegram(monkeypatch, tmp_path):
    """No test may reach Telegram: a runner built without ``notify_error`` used
    to send a real alert to the owner on every test run."""

    def blocked(*args, **kwargs):
        raise AssertionError("a test tried to send a real Telegram alert; inject notify_error or urlopen")

    monkeypatch.setattr("linkedin_agent.notify._urlopen", blocked)
    monkeypatch.setattr("linkedin_agent.notify._state_file", lambda: tmp_path / "alert-state.json")
    for name in (
        "LINKEDIN_TELEGRAM_BOT_TOKEN",
        "TELEGRAM_NOTIFY_BOT_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "LINKEDIN_TELEGRAM_CHAT_ID",
        "TELEGRAM_NOTIFY_CHAT_ID",
        "TELEGRAM_CHAT_ID",
    ):
        monkeypatch.delenv(name, raising=False)
