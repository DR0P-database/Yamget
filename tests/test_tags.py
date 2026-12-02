from unittest.mock import MagicMock, Mock

import pytest
from mutagen.id3 import ID3, USLT, WOAF
from yandex_music import Album, Track, TrackPosition

from music_download.models import DownloadContext, DownloadOptions, TrackMetadata
from music_download.tags import read_track_source, write_tags
from tests.conftest import MINIMAL_JPEG, MINIMAL_MP3, MINIMAL_PNG


def test_album_metadata_follows_source_on_real_mp3(tmp_path):
    track = Track(
        id="123",
        title="Song",
        albums=[
            Album(id=1, title="First", year=2001),
            Album(id=2, title="Selected", year=2020),
        ],
    )
    for album_id, expected_album, expected_year in [("2", "Selected", "2020"), (None, "First", "2001")]:
        mp3 = tmp_path / f"track_{album_id or 'default'}.mp3"
        mp3.write_bytes(MINIMAL_MP3)
        write_tags(mp3, DownloadContext.from_track(track, album_id))

        tags = ID3(mp3)
        assert str(tags["TALB"]) == expected_album
        assert str(tags["TDRC"]) == expected_year
        source = read_track_source(mp3)
        assert (source.track_id, source.album_id) == ("123", album_id or "1")
    assert [album.id for album in track.albums] == [1, 2]


def test_missing_requested_album_is_rejected_when_creating_context():
    with pytest.raises(ValueError, match="нет альбома 2"):
        DownloadContext.from_track(Track(id="123", albums=[Album(id=1)]), album_id="2")


def test_track_without_album_keeps_track_link(tmp_path):
    mp3 = tmp_path / "track.mp3"
    mp3.write_bytes(MINIMAL_MP3)
    write_tags(mp3, DownloadContext.from_track(Track(id="123", albums=[])))

    tags = ID3(mp3)
    assert "TALB" not in tags
    assert tags.getall("WOAF")[0].url == "https://music.yandex.ru/track/123"


def test_mp3_cover_and_lyrics_roundtrip_on_real_file(tmp_path):
    mp3 = tmp_path / "track.mp3"
    mp3.write_bytes(MINIMAL_MP3)
    metadata = TrackMetadata(cover=MINIMAL_PNG, lyrics="Lyrics")

    write_tags(mp3, DownloadContext.from_track(Track(id="123")), metadata=metadata)

    tags = ID3(mp3)
    assert tags.getall("APIC")[0].data == MINIMAL_PNG
    assert tags.getall("APIC")[0].mime == "image/png"
    assert tags.getall("USLT")[0].text == "Lyrics"


def test_mp3_jpeg_cover_replaces_previous_apic(tmp_path):
    mp3 = tmp_path / "track.mp3"
    mp3.write_bytes(MINIMAL_MP3)
    context = DownloadContext.from_track(Track(id="123"))
    write_tags(mp3, context, metadata=TrackMetadata(cover=MINIMAL_PNG))
    write_tags(mp3, context, metadata=TrackMetadata(cover=MINIMAL_JPEG))

    apics = ID3(mp3).getall("APIC")
    assert len(apics) == 1
    assert apics[0].mime == "image/jpeg"
    assert apics[0].data == MINIMAL_JPEG


def test_mp3_write_replaces_existing_woaf_and_uslt_frames(tmp_path):
    mp3 = tmp_path / "track.mp3"
    mp3.write_bytes(MINIMAL_MP3)
    existing = ID3()
    existing.add(WOAF(url="https://music.yandex.ru/album/1/track/999"))
    existing.add(USLT(encoding=3, lang="rus", desc="old", text="Old lyrics"))
    existing.save(mp3)

    context = DownloadContext(Track(id="123", title="Song"), Album(id=42))
    write_tags(mp3, context, metadata=TrackMetadata(lyrics="New lyrics"))

    tags = ID3(mp3)
    woaf_frames = tags.getall("WOAF")
    uslt_frames = tags.getall("USLT")
    assert [frame.url for frame in woaf_frames] == ["https://music.yandex.ru/album/42/track/123"]
    assert [frame.text for frame in uslt_frames] == ["New lyrics"]
    source = read_track_source(mp3)
    assert (source.track_id, source.album_id) == ("123", "42")


@pytest.mark.parametrize("container, factory", [("m4a", "MP4"), ("flac", "FLAC")])
def test_m4a_and_flac_cover_and_lyrics(tmp_path, monkeypatch, container, factory):
    audio = MagicMock(tags={})
    loader = Mock(return_value=audio)
    monkeypatch.setattr(f"music_download.tags.{factory}", loader)
    context = DownloadContext.from_track(Track(id="123"))
    metadata = TrackMetadata(cover=MINIMAL_PNG, lyrics="Lyrics")
    path = tmp_path / f"track.{container}"

    write_tags(path, context, metadata=metadata, options=DownloadOptions(container=container))

    loader.assert_called_once_with(path)
    audio.save.assert_called_once()
    if container == "m4a":
        values = dict(call.args for call in audio.__setitem__.call_args_list)
        assert values["\xa9lyr"] == [metadata.lyrics]
        assert bytes(values["covr"][0]) == metadata.cover
    else:
        audio.__setitem__.assert_any_call("lyrics", metadata.lyrics)
        assert audio.add_picture.call_args.args[0].data == metadata.cover


def test_release_date_and_disc_position_on_real_mp3(tmp_path):
    mp3 = tmp_path / "track.mp3"
    mp3.write_bytes(MINIMAL_MP3)
    album = Album(
        id=42,
        year=2000,
        release_date="2024-02-03T01:30:00+03:00",
        track_position=TrackPosition(index=7, volume=2),
    )

    write_tags(mp3, DownloadContext(Track(id="123"), album))

    tags = ID3(mp3)
    assert str(tags["TDRC"]) == "2024-02-02 22:30:00"
    assert str(tags["TRCK"]) == "7"
    assert str(tags["TPOS"]) == "2"


@pytest.mark.parametrize("container", ["mp3", "m4a", "flac"])
def test_invalid_cover_does_not_save(tmp_path, monkeypatch, container):
    audio = MagicMock()
    for factory in ("MP3", "MP4", "FLAC"):
        monkeypatch.setattr(f"music_download.tags.{factory}", Mock(return_value=audio))
    with pytest.raises(ValueError, match="Обложка должна быть JPEG или PNG"):
        write_tags(
            tmp_path / "track",
            DownloadContext.from_track(Track(id="123")),
            metadata=TrackMetadata(cover=b"invalid"),
            options=DownloadOptions(container=container),
        )
    audio.save.assert_not_called()


def test_unsupported_tag_container(tmp_path):
    with pytest.raises(ValueError, match="Контейнер тегов не поддерживается"):
        write_tags(
            tmp_path / "missing",
            DownloadContext.from_track(Track(id="123")),
            options=DownloadOptions(container="wav"),
        )
