from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mutagen.id3 import ID3, WOAF
from yandex_music import Album
from yandex_music.exceptions import NetworkError, NotFoundError

from music_download.engine import DownloadCancelled
from music_download.models import DownloadContext, DownloadOptions, TrackMetadata
from music_download.service import DownloadService
from music_download.sources import Source
from music_download.tags import read_track_id


def track():
    return SimpleNamespace(albums=[], id="1", title="Track", artists=[], cover_uri=None, lyrics_info=None,
        get_download_info=lambda: [SimpleNamespace(codec="mp3", bitrate_in_kbps=320,
                                                   get_direct_link=lambda: "https://host/audio")])


@pytest.mark.parametrize("desired, expected", [(128, 128), (192, 320), (None, 320)])
def test_selects_desired_bitrate_or_best_mp3(tmp_path, monkeypatch, desired, expected):
    item = track()
    item.get_download_info = lambda: [
        SimpleNamespace(codec=codec, bitrate_in_kbps=rate,
                        get_direct_link=lambda rate=rate: f"https://host/{rate}")
        for codec, rate in [("mp3", 128), ("mp3", 320), ("aac", 512)]
    ]
    engine = Mock()
    engine.download.side_effect = lambda url, path, **kwargs: path.write_bytes(b"audio")
    tags = Mock()
    monkeypatch.setattr("music_download.service.write_tags", tags)
    result = DownloadService(Mock(), engine).download(DownloadContext.from_track(item), tmp_path, DownloadOptions(bitrate=desired))
    assert engine.download.call_args.args[0] == f"https://host/{expected}"
    assert result.path.suffix == ".mp3"
    assert tags.call_args.kwargs["options"].container == "mp3"


def test_missing_mp3_does_not_start_transfer(tmp_path):
    item = track()
    item.get_download_info = lambda: [SimpleNamespace(codec="aac", bitrate_in_kbps=256)]
    engine = Mock()
    with pytest.raises(ValueError, match="нет MP3"):
        DownloadService(Mock(), engine).download(DownloadContext.from_track(item), tmp_path, DownloadOptions(bitrate=320))
    engine.download.assert_not_called()
    assert not list(tmp_path.iterdir())


def test_selected_album_reaches_tags(tmp_path, monkeypatch):
    engine = Mock()
    engine.download.side_effect = lambda url, path, **kwargs: path.write_bytes(b"audio")
    tags = Mock()
    monkeypatch.setattr("music_download.service.write_tags", tags)
    context = DownloadContext(track(), Album(id=2))
    DownloadService(Mock(), engine).download(context, tmp_path)
    assert tags.call_args.args[1] is context


def test_fetched_metadata_reaches_tags(tmp_path, monkeypatch):
    item = track()
    item.cover_uri = "cover"
    item.download_cover_bytes = Mock(return_value=b"cover")
    item.lyrics_info = SimpleNamespace(has_available_text_lyrics=True)
    item.get_lyrics = Mock(return_value=SimpleNamespace(fetch_lyrics=lambda: "Lyrics"))
    engine = Mock()
    engine.download.side_effect = lambda url, path, **kwargs: path.write_bytes(b"audio")
    tags = Mock()
    monkeypatch.setattr("music_download.service.write_tags", tags)
    context = DownloadContext.from_track(item)
    DownloadService(Mock(), engine).download(context, tmp_path)
    assert tags.call_args.kwargs["metadata"] == TrackMetadata(cover=b"cover", lyrics="Lyrics")
    assert tags.call_args.kwargs["options"] == DownloadOptions()


def test_cover_error_does_not_abort_download_or_lyrics(tmp_path, monkeypatch, caplog):
    item = track()
    item.cover_uri = "cover"
    item.download_cover_bytes = Mock(side_effect=NetworkError("secret-url"))
    item.lyrics_info = SimpleNamespace(has_available_text_lyrics=True)
    item.get_lyrics = Mock(return_value=SimpleNamespace(fetch_lyrics=lambda: "Lyrics"))
    engine = Mock()
    engine.download.side_effect = lambda url, path, **kwargs: path.write_bytes(b"audio")
    tags = Mock()
    monkeypatch.setattr("music_download.service.write_tags", tags)

    result = DownloadService(Mock(), engine).download(DownloadContext.from_track(item), tmp_path)

    assert result.path.read_bytes() == b"audio"
    assert tags.call_args.kwargs["metadata"] == TrackMetadata(cover=None, lyrics="Lyrics")
    assert "NetworkError" in caplog.text
    assert "secret-url" not in caplog.text


def test_lyrics_error_does_not_abort_download_or_cover(tmp_path, monkeypatch, caplog):
    item = track()
    item.cover_uri = "cover"
    item.download_cover_bytes = Mock(return_value=b"cover")
    item.lyrics_info = SimpleNamespace(has_available_text_lyrics=True)
    item.get_lyrics = Mock(side_effect=NotFoundError("missing lyrics"))
    engine = Mock()
    engine.download.side_effect = lambda url, path, **kwargs: path.write_bytes(b"audio")
    tags = Mock()
    monkeypatch.setattr("music_download.service.write_tags", tags)

    result = DownloadService(Mock(), engine).download(DownloadContext.from_track(item), tmp_path)

    assert result.path.read_bytes() == b"audio"
    assert tags.call_args.kwargs["metadata"] == TrackMetadata(cover=b"cover", lyrics=None)
    assert "NotFoundError" in caplog.text
    assert "missing lyrics" not in caplog.text


def test_cancel_between_cover_and_lyrics_skips_lyrics(tmp_path, monkeypatch):
    item = track()
    item.cover_uri = "cover"
    cancelled = False

    def download_cover(*args, **kwargs):
        nonlocal cancelled
        cancelled = True
        return b"cover"

    item.download_cover_bytes = Mock(side_effect=download_cover)
    item.lyrics_info = SimpleNamespace(has_available_text_lyrics=True)
    item.get_lyrics = Mock()
    engine = Mock()
    engine.download.side_effect = lambda url, path, **kwargs: path.write_bytes(b"audio")
    monkeypatch.setattr("music_download.service.write_tags", Mock())

    def check_cancelled():
        if cancelled:
            raise DownloadCancelled()

    with pytest.raises(DownloadCancelled):
        DownloadService(Mock(), engine).download(
            DownloadContext.from_track(item), tmp_path, check_cancelled=check_cancelled
        )
    item.get_lyrics.assert_not_called()


@pytest.mark.parametrize("container", ["m4a", "flac"])
def test_unsupported_download_container_fails_before_transfer(tmp_path, container):
    engine = Mock()
    context = DownloadContext.from_track(track())
    with pytest.raises(ValueError, match="Контейнер скачивания не поддерживается"):
        DownloadService(Mock(), engine).download(context, tmp_path, DownloadOptions(container=container))
    engine.download.assert_not_called()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "existing_id, existing_album, expected",
    [
        ("1", "9", "Track.mp3"),
        ("1", "42", "Track [1].mp3"),
        ("2", "9", "Track [1].mp3"),
        (None, None, "Track [1].mp3"),
    ],
)
def test_filename_collision_uses_metadata(
    tmp_path, monkeypatch, existing_id, existing_album, expected
):
    original = tmp_path / "Track.mp3"
    if existing_id is None:
        original.write_bytes(b"unknown")
    else:
        tags = ID3()
        tags.add(WOAF(url=f"https://music.yandex.ru/album/{existing_album}/track/{existing_id}"))
        tags.save(original)
    before = original.read_bytes()
    engine = Mock()
    engine.download.side_effect = lambda url, path, **kwargs: path.write_bytes(b"audio")
    monkeypatch.setattr("music_download.service.write_tags", Mock())
    service = DownloadService(Mock(), engine)
    context = DownloadContext(track(), Album(id=9))
    result = service.download(context, tmp_path, DownloadOptions(overwrite=True))
    assert result.path.name == expected
    if (existing_id, existing_album) != ("1", "9"):
        assert original.read_bytes() == before
    else:
        assert result.path.read_bytes() == b"audio"


def test_different_album_edition_is_not_skipped(tmp_path, monkeypatch):
    existing = tmp_path / "Track.mp3"
    tags = ID3()
    tags.add(WOAF(url="https://music.yandex.ru/album/42/track/1"))
    tags.save(existing)
    original = existing.read_bytes()
    engine = Mock()
    engine.download.side_effect = lambda url, path, **kwargs: path.write_bytes(b"edition-99")
    monkeypatch.setattr("music_download.service.write_tags", Mock())

    result = DownloadService(Mock(), engine).download(
        DownloadContext(track(), Album(id=99)), tmp_path
    )

    assert not result.skipped
    assert result.path.name == "Track [1].mp3"
    assert result.path.read_bytes() == b"edition-99"
    assert existing.read_bytes() == original


def test_same_track_is_skipped_without_network(tmp_path):
    target = tmp_path / "Track.mp3"
    tags = ID3()
    tags.add(WOAF(url="https://music.yandex.ru/track/1"))
    tags.save(target)
    assert read_track_id(target) == "1"
    engine = Mock()
    result = DownloadService(Mock(), engine).download(DownloadContext.from_track(track()), tmp_path)
    assert result.skipped
    engine.download.assert_not_called()


def test_collision_with_existing_id_filename_is_not_overwritten(tmp_path):
    (tmp_path / "Track.mp3").write_bytes(b"unknown")
    (tmp_path / "Track [1].mp3").write_bytes(b"another")
    with pytest.raises(FileExistsError):
        DownloadService(Mock(), Mock()).download(DownloadContext.from_track(track()), tmp_path, DownloadOptions(overwrite=True))
    assert (tmp_path / "Track [1].mp3").read_bytes() == b"another"


def test_publish_after_transfer_and_tags(tmp_path, monkeypatch):
    engine = Mock()
    order = []

    def download(url, temporary, **kwargs):
        order.append("transfer")
        temporary.write_bytes(b"audio")

    def tags(temporary, *args, **kwargs):
        assert temporary.read_bytes() == b"audio"
        assert len(list(tmp_path.iterdir())) == 1
        order.append("tags")

    engine.download.side_effect = download
    monkeypatch.setattr("music_download.service.write_tags", tags)
    result = DownloadService(Mock(), engine).download(DownloadContext.from_track(track()), tmp_path)
    assert order == ["transfer", "tags"]
    assert result.path.read_bytes() == b"audio"
    assert result.path.name == "Track.mp3"
    assert list(tmp_path.iterdir()) == [result.path]


def test_cancel_before_publication_preserves_existing_file(tmp_path, monkeypatch):
    engine = Mock()
    state = {"cancelled": False}
    target = tmp_path / "Track.mp3"
    target.write_bytes(b"original")
    monkeypatch.setattr(
        "music_download.tags.read_track_source", lambda path: Source(track_id="1")
    )

    def download(url, temporary, **kwargs):
        temporary.write_bytes(b"replacement")
        Path(str(temporary) + ".aria2").write_bytes(b"control")

    def tags(*args, **kwargs):
        state["cancelled"] = True

    def check_cancelled():
        if state["cancelled"]:
            raise DownloadCancelled()

    engine.download.side_effect = download
    monkeypatch.setattr("music_download.service.write_tags", tags)
    with pytest.raises(DownloadCancelled):
        DownloadService(Mock(), engine).download(DownloadContext.from_track(track()), tmp_path, DownloadOptions(overwrite=True),
                                                check_cancelled=check_cancelled)
    assert list(tmp_path.iterdir()) == [target]
    assert target.read_bytes() == b"original"
