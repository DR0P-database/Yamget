from pathlib import Path
from unittest.mock import Mock

import pytest
from mutagen.id3 import ID3
from yandex_music import Album, Track
from yandex_music.exceptions import NetworkError, NotFoundError

from music_download.engine import DownloadCancelled
from music_download.models import DownloadContext, DownloadOptions, TrackMetadata
from music_download.providers.yandex import YandexProvider
from music_download.service import DownloadService
from music_download.tags import read_track_id, read_track_source
from tests.conftest import (
    MINIMAL_MP3,
    MINIMAL_PNG,
    FakeEngine,
    FakeProvider,
    FakeYandexClient,
    make_album,
    make_download_info,
    make_track,
    write_tagged_mp3,
)


def make_service(engine: FakeEngine | None = None) -> tuple[DownloadService, FakeEngine]:
    resolved_engine = engine or FakeEngine()
    provider = YandexProvider(FakeYandexClient())
    return DownloadService(provider, resolved_engine), resolved_engine


@pytest.mark.parametrize(("desired", "expected"), [(128, 128), (192, 320), (None, 320)])
def test_selects_desired_bitrate_or_best_mp3(tmp_path, desired, expected):
    item = make_track(
        "1",
        title="Track",
        artist=None,
        download_infos=[
            make_download_info(codec="mp3", bitrate=128, direct_link="https://host/128"),
            make_download_info(codec="mp3", bitrate=320, direct_link="https://host/320"),
            make_download_info(codec="aac", bitrate=512, direct_link="https://host/512"),
        ],
    )
    service, engine = make_service()

    result = service.download(
        DownloadContext.from_track(item), tmp_path, DownloadOptions(bitrate=desired)
    )

    assert engine.downloads[0][0] == f"https://host/{expected}"
    assert result.path.suffix == ".mp3"
    assert read_track_id(result.path) == "1"


def test_missing_mp3_does_not_start_transfer(tmp_path):
    item = make_track(
        "1",
        title="Track",
        artist=None,
        download_infos=[make_download_info(codec="aac", bitrate=256)],
    )
    service, engine = make_service()

    with pytest.raises(ValueError, match="нет MP3"):
        service.download(DownloadContext.from_track(item), tmp_path, DownloadOptions(bitrate=320))

    assert engine.downloads == []
    assert not list(tmp_path.iterdir())


def test_selected_album_and_metadata_are_written_to_mp3_tags(tmp_path):
    album = make_album(2, title="Selected Album", year=2021)
    item = make_track(
        "1",
        title="Track",
        artist="Artist",
        albums=[album],
        cover_uri="cover",
        cover_bytes=MINIMAL_PNG,
        lyrics="Line 1\nLine 2",
    )
    service, _ = make_service()

    result = service.download(DownloadContext(item, album), tmp_path)

    tags = ID3(result.path)
    assert str(tags["TIT2"]) == "Track"
    assert str(tags["TALB"]) == "Selected Album"
    assert tags.getall("APIC")[0].data == MINIMAL_PNG
    assert tags.getall("USLT")[0].text == "Line 1\nLine 2"
    source = read_track_source(result.path)
    assert (source.track_id, source.album_id) == ("1", "2")


def test_cover_error_does_not_abort_download_or_lyrics(tmp_path, caplog):
    item = make_track(
        "1",
        title="Track",
        artist=None,
        cover_uri="cover",
        cover_bytes=NetworkError("secret-url"),
        lyrics="Lyrics",
    )
    service, _ = make_service()

    result = service.download(DownloadContext.from_track(item), tmp_path)

    tags = ID3(result.path)
    assert tags.getall("APIC") == []
    assert tags.getall("USLT")[0].text == "Lyrics"
    assert "NetworkError" in caplog.text
    assert "secret-url" not in caplog.text


def test_invalid_cover_format_is_omitted_without_aborting_download(tmp_path, caplog):
    item = make_track(
        "1",
        title="Track",
        artist=None,
        cover_uri="cover",
        cover_bytes=b"RIFF\x00\x00\x00\x00WEBPinvalid",
        lyrics="Lyrics",
    )
    service, _ = make_service()

    result = service.download(DownloadContext.from_track(item), tmp_path)

    tags = ID3(result.path)
    assert tags.getall("APIC") == []
    assert tags.getall("USLT")[0].text == "Lyrics"
    assert "обложка пропущена" in caplog.text
    assert "RIFF" not in caplog.text


def test_lyrics_error_does_not_abort_download_or_cover(tmp_path, caplog):
    item = make_track(
        "1",
        title="Track",
        artist=None,
        cover_uri="cover",
        cover_bytes=MINIMAL_PNG,
        lyrics=NotFoundError("missing lyrics"),
    )
    service, _ = make_service()

    result = service.download(DownloadContext.from_track(item), tmp_path)

    tags = ID3(result.path)
    assert tags.getall("APIC")[0].data == MINIMAL_PNG
    assert tags.getall("USLT") == []
    assert "NotFoundError" in caplog.text
    assert "missing lyrics" not in caplog.text


def test_cancel_between_cover_and_lyrics_skips_lyrics(tmp_path):
    cancelled = False
    lyrics_called = False
    item = make_track("1", title="Track", artist=None, cover_uri="cover", lyrics="Lyrics")

    def download_cover(*args, **kwargs):
        nonlocal cancelled
        cancelled = True
        return MINIMAL_PNG

    def track_lyrics(*args, **kwargs):
        nonlocal lyrics_called
        lyrics_called = True
        return Mock(fetch_lyrics=lambda: "Lyrics")

    item.download_cover_bytes = download_cover  # type: ignore[method-assign]
    item.get_lyrics = track_lyrics  # type: ignore[method-assign]
    service, _ = make_service()

    def check_cancelled():
        if cancelled:
            raise DownloadCancelled()

    with pytest.raises(DownloadCancelled):
        service.download(
            DownloadContext.from_track(item), tmp_path, check_cancelled=check_cancelled
        )
    assert not lyrics_called
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("container", ["m4a", "flac"])
def test_unsupported_download_container_fails_before_transfer(tmp_path, container):
    item = make_track("1", title="Track", artist=None)
    service, engine = make_service()

    with pytest.raises(ValueError, match="Контейнер скачивания не поддерживается"):
        service.download(
            DownloadContext.from_track(item), tmp_path, DownloadOptions(container=container)
        )
    assert engine.downloads == []
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("existing_id", "existing_album", "expected"),
    [
        ("1", "9", "Track.mp3"),
        ("1", "42", "Track [1].mp3"),
        ("2", "9", "Track [1].mp3"),
        (None, None, "Track [1].mp3"),
    ],
)
def test_filename_collision_uses_metadata(tmp_path, existing_id, existing_album, expected):
    original = tmp_path / "Track.mp3"
    if existing_id is None:
        original.write_bytes(b"unknown")
    else:
        write_tagged_mp3(original, track_id=existing_id, album_id=existing_album)
    before = original.read_bytes()
    service, _ = make_service()
    context = DownloadContext(make_track("1", title="Track", artist=None), Album(id=9))

    result = service.download(context, tmp_path, DownloadOptions(overwrite=True))

    assert result.path.name == expected
    if (existing_id, existing_album) != ("1", "9"):
        assert original.read_bytes() == before
    else:
        source = read_track_source(result.path)
        assert (source.track_id, source.album_id) == ("1", "9")


def test_different_album_edition_is_not_skipped(tmp_path):
    existing = write_tagged_mp3(tmp_path / "Track.mp3", track_id="1", album_id="42")
    original = existing.read_bytes()
    service, _ = make_service()

    result = service.download(
        DownloadContext(make_track("1", title="Track", artist=None), Album(id=99)), tmp_path
    )

    assert not result.skipped
    assert result.path.name == "Track [1].mp3"
    assert read_track_source(result.path).album_id == "99"
    assert existing.read_bytes() == original


def test_same_track_is_skipped_without_network(tmp_path):
    target = write_tagged_mp3(tmp_path / "Track.mp3", track_id="1", album_id=None)
    assert read_track_id(target) == "1"
    service, engine = make_service()

    result = service.download(
        DownloadContext.from_track(make_track("1", title="Track", artist=None)), tmp_path
    )

    assert result.skipped
    assert engine.downloads == []


def test_collision_with_existing_id_filename_is_not_overwritten(tmp_path):
    (tmp_path / "Track.mp3").write_bytes(b"unknown")
    (tmp_path / "Track [1].mp3").write_bytes(b"another")
    service, _ = make_service()

    with pytest.raises(FileExistsError):
        service.download(
            DownloadContext.from_track(make_track("1", title="Track", artist=None)),
            tmp_path,
            DownloadOptions(overwrite=True),
        )
    assert (tmp_path / "Track [1].mp3").read_bytes() == b"another"


def test_publish_writes_temp_file_first_and_leaves_only_final_mp3(tmp_path):
    temp_files: list[Path] = []

    def download(url, temporary, on_progress):
        temp_files.append(temporary)
        assert temporary.suffix == ".part"
        assert not (tmp_path / "Track.mp3").exists()
        temporary.write_bytes(MINIMAL_MP3)

    service, _ = make_service(FakeEngine(on_download=download))

    result = service.download(
        DownloadContext.from_track(make_track("1", title="Track", artist=None)), tmp_path
    )

    assert len(temp_files) == 1
    assert not temp_files[0].exists()
    assert result.path == tmp_path / "Track.mp3"
    assert list(tmp_path.iterdir()) == [result.path]


def test_cancel_before_publication_preserves_existing_file(tmp_path):
    cancelled = False
    target = write_tagged_mp3(tmp_path / "Track.mp3", track_id="1", album_id=None)
    original = target.read_bytes()
    item = make_track("1", title="Track", artist=None, cover_uri="cover")

    def download(url, temporary, on_progress):
        temporary.write_bytes(MINIMAL_MP3)
        Path(str(temporary) + ".aria2").write_bytes(b"control")

    def cancel_during_cover(*args, **kwargs):
        nonlocal cancelled
        cancelled = True
        return MINIMAL_PNG

    item.download_cover_bytes = cancel_during_cover  # type: ignore[method-assign]
    service, _ = make_service(FakeEngine(on_download=download))

    def check_cancelled():
        if cancelled:
            raise DownloadCancelled()

    with pytest.raises(DownloadCancelled):
        service.download(
            DownloadContext.from_track(item),
            tmp_path,
            DownloadOptions(overwrite=True),
            check_cancelled=check_cancelled,
        )
    assert list(tmp_path.iterdir()) == [target]
    assert target.read_bytes() == original


def test_service_uses_injected_provider_and_tag_writer_without_track_network_calls(tmp_path):
    bare_track = Track(id="77", title="Pure DI")
    provider = FakeProvider(
        download_infos=[make_download_info(codec="mp3", bitrate=192, direct_link="https://host/77")],
        cover=MINIMAL_PNG,
        lyrics="DI lyrics",
    )
    engine = FakeEngine()
    written: list[tuple[Path, DownloadContext, TrackMetadata, DownloadOptions]] = []

    def fake_tag_writer(path, context, *, metadata, options):
        written.append((path, context, metadata, options))

    service = DownloadService(provider, engine, tag_writer=fake_tag_writer)
    result = service.download(DownloadContext(bare_track, Album(id=5)), tmp_path)

    assert result.path == tmp_path / "Pure DI.mp3"
    assert engine.downloads[0][0] == "https://host/77"
    assert provider.calls == [
        "get_download_info",
        "get_direct_link",
        "download_cover",
        "fetch_lyrics",
    ]
    assert len(written) == 1
    assert written[0][2] == TrackMetadata(cover=MINIMAL_PNG, lyrics="DI lyrics")
