import contextlib
import io
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from yandex_music import Album, Playlist, Track

from downloader_app.arguments import parse_options
from downloader_app.main import CliApp, configure_logging
from downloader_app.output import report_track_error
from music_download.engine import Aria2Engine
from music_download.models import DownloadContext
from music_download.providers.yandex import YandexProvider
from music_download.queue import DownloadQueue
from tests.conftest import FakeAria2Process, FakeEngine, FakeYandexClient


@pytest.fixture(autouse=True)
def restore_package_loggers():
    loggers = [logging.getLogger(name) for name in ("downloader_app", "music_download")]
    saved = [(item.handlers[:], item.level, item.propagate) for item in loggers]
    yield
    for item, (handlers, level, propagate) in zip(loggers, saved):
        item.handlers[:] = handlers
        item.setLevel(level)
        item.propagate = propagate


def test_reconfiguration_does_not_duplicate_logs_or_modify_root():
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    with contextlib.redirect_stderr(io.StringIO()) as output:
        configure_logging("INFO")
        configure_logging("DEBUG")
        logging.getLogger("music_download.engine").debug("test event")
        logging.getLogger("downloader_app.application").info("application event")
    assert output.getvalue().count("test event") == 1
    assert output.getvalue().count("application event") == 1
    assert root.handlers == handlers
    assert root.level == level


def test_log_level_filters_debug():
    with contextlib.redirect_stderr(io.StringIO()) as output:
        configure_logging("WARNING")
        logging.getLogger("music_download.engine").debug("hidden")
        logging.getLogger("music_download.engine").warning("visible")
    assert "hidden" not in output.getvalue()
    assert "visible" in output.getvalue()


def test_queue_error_does_not_log_exception_payload():
    service = SimpleNamespace(
        engine=FakeEngine(),
        download=Mock(side_effect=ValueError("secret-token https://audio.test/?sign=secret")),
    )
    queue = DownloadQueue(service)
    queue.add(DownloadContext(Track(id="123"), Album()))
    with contextlib.redirect_stderr(io.StringIO()) as output:
        configure_logging("DEBUG")
        list(queue.run(Path("downloads")))
    assert "ValueError" in output.getvalue()
    assert "123" in output.getvalue()
    assert "secret" not in output.getvalue()
    assert "https://" not in output.getvalue()


def test_rpc_does_not_log_secret_or_parameters(tmp_path):
    spawned: list[FakeAria2Process] = []

    def fake_launcher(command):
        process = FakeAria2Process(
            command,
            lambda method, params: "gid" if method == "addUri" else "OK",
        )
        spawned.append(process)
        return process

    engine = Aria2Engine(
        poll_interval=0,
        which=lambda name: "/usr/bin/aria2c",
        launcher=fake_launcher,
    )

    with contextlib.redirect_stderr(io.StringIO()) as output:
        configure_logging("DEBUG")
        with engine:
            assert engine.add("https://audio.test/?sign=secret", tmp_path / "track.part") == "gid"

    assert "addUri" in output.getvalue()
    assert spawned[0].secret not in output.getvalue()
    assert "secret" not in output.getvalue()
    assert "https://" not in output.getvalue()


def test_cli_log_level(monkeypatch):
    monkeypatch.setenv("YANDEX_MUSIC_TOKEN", "secret-token")
    options, token = parse_options(["123", "--log-level", "debug"])
    assert options.log_level == "DEBUG"
    assert token == "secret-token"


def test_cli_errors_use_logging_without_exposing_exception_payload(monkeypatch):
    monkeypatch.setenv("YANDEX_MUSIC_TOKEN", "secret-token")

    def fail_runner(options, token):
        raise OSError("secret-token https://audio.test/?sign=secret")

    with contextlib.redirect_stderr(io.StringIO()) as output:
        assert CliApp(runner=fail_runner).run(["123"]) == 1
    assert "ERROR downloader_app.main" in output.getvalue()
    assert "OSError" in output.getvalue()
    assert "secret" not in output.getvalue()


def test_track_error_uses_error_level_without_exception_payload(caplog):
    with caplog.at_level("ERROR", logger="downloader_app.output"):
        report_track_error("123", ValueError("secret-token"))
    assert "Ошибка трека 123: ValueError" in caplog.text
    assert "secret-token" not in caplog.text


def test_unavailable_playlist_track_reports_reason_once():
    provider = YandexProvider(FakeYandexClient())
    playlist = Playlist(cover=None, tracks=[Track(id="150325301", available=False)])
    with contextlib.redirect_stderr(io.StringIO()) as output:
        configure_logging("INFO")
        entry = next(provider.resolve_playlist(playlist))
        report_track_error(entry.track_id, entry.error)
    assert "Ошибка трека 150325301: недоступен" in output.getvalue()
    assert output.getvalue().count("150325301") == 1
    assert "ValueError" not in output.getvalue()
