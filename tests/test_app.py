import time
from pathlib import Path

import pytest
from conftest import PASSWORD, SHIM, USER
from test_engine import Desktop, answer, read_cards, review_card

from anki_crosspoint_api import formats as f
from anki_crosspoint_api.app import create_app
from anki_crosspoint_api.config import ConfigError, load_config

TOKEN = "t" * 32
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def client(tmp_path, monkeypatch, sync_url):
    monkeypatch.setenv("TZ", "America/Chicago")
    monkeypatch.setenv("ANKI_SYNC_URL", sync_url)
    monkeypatch.setenv("ANKI_SYNC_USERNAME", USER)
    monkeypatch.setenv("ANKI_SYNC_PASSWORD", PASSWORD)
    config = tmp_path / "config.toml"
    config.write_text('decks = ["Memory"]')
    return create_app(tmp_path / "data", config, SHIM, TOKEN).test_client()


def test_a_whole_sync(client, tmp_path, sync_url, clock):
    desktop = Desktop(tmp_path / "desktop.anki2", sync_url, clock)
    card = review_card(desktop, "r")
    desktop.sync(upload=True)

    response = client.get("/api/v1/cards", headers=AUTH)
    assert response.status_code == 200
    assert [c["id"] for c in read_cards(response.data)[1]] == [card]

    data = f.write_answer_log([answer(card, 3, time.time() - 60)])
    response = client.post("/api/v1/answers", headers=AUTH, data=data)
    assert response.json == {
        "received": 1, "damaged": 0, "replayed": 1, "already_recorded": 0, "history_only": 0, "outdated": 0, "actions": 0, "skipped": 0,
    }  # fmt: skip
    assert [p.read_bytes() for p in (tmp_path / "data/answers").iterdir()] == [data]
    desktop.sync()
    assert len(desktop.history(card)) == 4
    desktop.col.close()


@pytest.mark.parametrize(
    "header", [{}, {"Authorization": "Bearer nope"}, {"Authorization": TOKEN}, {"Authorization": "é"}]
)
def test_needs_the_token(client, header):
    assert client.get("/api/v1/cards", headers=header).status_code == 401
    assert client.post("/api/v1/answers", headers=header, data=b"").status_code == 401
    assert client.get("/healthz").status_code == 200


def test_refuses_what_is_not_an_answer_log(client, tmp_path):
    assert client.post("/api/v1/answers", headers=AUTH, data=b"x" * 40).status_code == 400
    assert client.post("/api/v1/answers", headers=AUTH, data=b"x" * (1024 * 1024 + 1)).status_code == 413
    assert not (tmp_path / "data/answers").exists()


def test_a_failed_sync_is_not_confirmed(client, tmp_path):
    # The server has no collection, so the worker gives up.
    earlier = f.write_answer_log([answer(2, 3, time.time())])
    log = [answer(1, 3, time.time())]
    longer = f.write_answer_log([*log, f.Answer(0, 0, 0, f.RECORD_SENDING)])
    for data in (earlier, f.write_answer_log(log), longer, longer):
        assert client.post("/api/v1/answers", headers=AUTH, data=data).status_code == 502
    # Only the last of the logs that grew.
    assert [p.read_bytes() for p in sorted((tmp_path / "data/answers").iterdir())] == [earlier, longer]


def test_refuses_to_start_with_a_weak_token(tmp_path):
    with pytest.raises(ConfigError):
        create_app(tmp_path, Path("config.toml"), SHIM, "short")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (('["Bible"]', '"Bible"'), "list of strings"),
        (("full_until = 13", 'full_until = "13"'), "whole numbers"),
        (('initials = "', 'initials = 5 # "'), "name of a field"),
    ],
)
def test_refuses_the_wrong_kind_of_setting(tmp_path, change, message):
    path = tmp_path / "config.toml"
    path.write_text((Path(__file__).parent.parent / "config.toml").read_text().replace(*change))
    with pytest.raises(ConfigError, match=message):
        load_config(path)


def test_the_shipped_config_is_valid():
    env = {"TZ": "America/Chicago", "ANKI_SYNC_URL": "u", "ANKI_SYNC_USERNAME": "n", "ANKI_SYNC_PASSWORD": "secret"}
    config = load_config(Path(__file__).parent.parent / "config.toml", env)
    assert config.days == 7
    assert config.layouts[("Bible Verse", "Verse Text")].hint.start_has_button
    assert "secret" not in repr(config)
    with pytest.raises(ConfigError, match="ANKI_SYNC_PASSWORD"):
        load_config(Path(__file__).parent.parent / "config.toml", {**env, "ANKI_SYNC_PASSWORD": ""})
    for zone in ("", "Mars/Base", "../etc"):
        with pytest.raises(ConfigError, match="TZ"):
            load_config(Path(__file__).parent.parent / "config.toml", {**env, "TZ": zone})
