from pathlib import Path
from unittest.mock import Mock

import pytest
from yandex_music import Album, Track

from downloader_app.application import AppFactories, populate_queue, run_download
from downloader_app.arguments import CliOptions, parse_options
from downloader_app.main import CliApp
from downloader_app.output import describe_error, report_job
from music_download.engine import Aria2Error
from music_download.models import DownloadContext, DownloadOptions, DownloadResult
from music_download.providers.yandex import PlaylistEntry, ResourceError
from music_download.queue import DownloadJob, JobState
from music_download.relocation import RelocationError
from music_download.sources import Source
from tests.conftest import FakeEngine, FakeProvider, make_track


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (["--playlist", "12", "--user", "owner"], Source(user_id="owner", playlist_id=12)),
        (["--playlist", "playlist-key"], Source(playlist_key="playlist-key")),
        (["https://music.yandex.ru/album/42"], Source(album_id="42")),
    ],
)
def test_playlist_and_album_arguments(monkeypatch, arguments, expected):
    monkeypatch.setenv("YANDEX_MUSIC_TOKEN", "token")
    options, token = parse_options(arguments)
    assert options.source == expected
    assert token == "token"


def test_populate_queue_preserves_album_and_continues_after_entry_error(caplog):
    album = Album(id=42)
    track = Track(id="1", albums=[album])
    provider = FakeProvider(
        entries=[
            PlaylistEntry(0, "2", error=ValueError("Недоступен")),
            PlaylistEntry(1, "1", track=track),
        ]
    )
    queue = Mock()
    options = DownloadOptions(bitrate=320)

    with caplog.at_level("ERROR", logger="downloader_app.output"):
        failed = populate_queue(queue, provider, Source(album_id="42"), options)

    assert failed == 1
    assert "Ошибка трека 2" in caplog.text
    queue.add.assert_called_once_with(DownloadContext(track, album), options)


def test_populate_queue_uses_playlist_entry_album_and_isolates_missing_album(caplog):
    first_album = Album(id=10)
    selected_album = Album(id=20)
    track = Track(id="1", albums=[first_album, selected_album])
    other = Track(id="2", albums=[first_album])
    provider = FakeProvider(
        entries=[
            PlaylistEntry(0, "1", album_id="20", track=track),
            PlaylistEntry(1, "2", album_id="999", track=other),
        ]
    )
    queue = Mock()
    options = DownloadOptions()

    with caplog.at_level("ERROR", logger="downloader_app.output"):
        failed = populate_queue(queue, provider, Source(playlist_key="key"), options)

    assert failed == 1
    assert "Ошибка трека 2" in caplog.text
    queue.add.assert_called_once_with(DownloadContext(track, selected_album), options)


@pytest.mark.parametrize(
    ("job", "expected_failed", "expected_message"),
    [
        (
            DownloadJob(DownloadContext(Track(id="1"), Album()), state=JobState.CANCELLED),
            True,
            "Отменён",
        ),
        (
            DownloadJob(DownloadContext(Track(id="1"), Album()), error=ValueError("Ошибка API")),
            True,
            "ValueError",
        ),
        (
            DownloadJob(
                DownloadContext(Track(id="1"), Album()),
                result=DownloadResult(Track(id="1"), Path("a.mp3")),
            ),
            False,
            "Скачан",
        ),
        (
            DownloadJob(
                DownloadContext(Track(id="1"), Album()),
                result=DownloadResult(Track(id="1"), Path("a.mp3"), skipped=True),
            ),
            False,
            "Пропущен",
        ),
        (
            DownloadJob(
                DownloadContext(Track(id="1"), Album()),
                result=DownloadResult(Track(id="1"), Path("a.mp3"), relocated=True),
            ),
            False,
            "Перенесён",
        ),
    ],
)
def test_report_job_results(caplog, job, expected_failed, expected_message):
    with caplog.at_level("INFO", logger="downloader_app.output"):
        assert report_job(job) is expected_failed
    assert expected_message in caplog.text


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ResourceError("Трек 1", "недоступен"), "недоступен"),
        (RelocationError("Исходный файл изменился"), "Исходный файл изменился"),
        (
            Aria2Error("aria2 сообщил об ошибке загрузки (код 22)", error_code=22),
            "aria2 сообщил об ошибке загрузки (код 22)",
        ),
        (ValueError("raw secret payload"), "ValueError"),
        (OSError("raw path/secret"), "OSError"),
    ],
)
def test_describe_error_shows_only_sanitized_domain_messages(error, expected):
    assert describe_error(error) == expected


def test_run_download_executes_end_to_end_via_factories(tmp_path):
    album = Album(id=42, title="Album")
    track = make_track("1", title="Song", albums=[album])
    engine = FakeEngine()
    provider = FakeProvider(entries=[PlaylistEntry(0, "1", album_id="42", track=track)])
    tokens: list[str] = []

    def provider_factory(token: str) -> FakeProvider:
        tokens.append(token)
        return provider

    options = CliOptions(Source(track_id="1"), tmp_path, 320, False)
    factories = AppFactories(engine=lambda: engine, provider=provider_factory)

    exit_code = run_download(options, "my-token", factories=factories)

    assert exit_code == 0
    assert tokens == ["my-token"]
    assert engine.entered == 1
    assert engine.exited == 1
    assert (tmp_path / "Song.mp3").is_file()


def test_run_download_returns_1_on_job_failure_and_closes_engine(tmp_path):
    track = make_track("1", title="Song")

    def fail_download(url, target, on_progress):
        raise Aria2Error("failed")

    engine = FakeEngine(on_download=fail_download)
    provider = FakeProvider(entries=[PlaylistEntry(0, "1", track=track)])
    options = CliOptions(Source(track_id="1"), tmp_path, 320, True)
    factories = AppFactories(engine=lambda: engine, provider=lambda token: provider)

    assert run_download(options, "token", factories=factories) == 1
    assert engine.entered == 1
    assert engine.exited == 1


@pytest.mark.parametrize(("error", "expected_code"), [(OSError("aria2"), 1), (KeyboardInterrupt(), 130)])
def test_main_exit_codes(monkeypatch, error, expected_code):
    monkeypatch.setenv("YANDEX_MUSIC_TOKEN", "token")

    def failing_runner(options, token):
        raise error

    assert CliApp(runner=failing_runner).run(["123"]) == expected_code
