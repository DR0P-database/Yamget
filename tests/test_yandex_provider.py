from unittest.mock import Mock, patch

import pytest
from yandex_music import Album, Playlist, Track, TrackShort
from yandex_music.exceptions import BadRequestError, NetworkError

from music_download.providers.yandex import ResourceError, YandexProvider
from music_download.sources import Source
from tests.conftest import MINIMAL_PNG, FakeYandexClient, make_download_info, make_track


@pytest.fixture
def provider_pair():
    client = FakeYandexClient()
    return YandexProvider(client), client


def test_album_tracks_keep_disc_order(provider_pair):
    provider, client = provider_pair
    first, second, third = Track(id="1"), Track(id="2"), Track(id="3")
    client.album_handler = lambda album_id: Album(
        id=42, volumes=[[first, second], [third]], available=True
    )

    assert provider.album_tracks("42") == [first, second, third]
    assert client.calls == [("albums_with_tracks", ("42",), {})]


@pytest.mark.parametrize(
    "album",
    [None, Album(id=42, available=False), Album(id=42, volumes=None)],
)
def test_missing_or_unavailable_album_is_rejected(provider_pair, album):
    provider, client = provider_pair
    client.album_handler = lambda album_id: album
    with pytest.raises(ValueError):
        provider.album_tracks("42")


def test_track_returns_original_model(provider_pair):
    provider, client = provider_pair
    track = Track(id="1", available=True)
    client.tracks_handler = lambda ids: [track]

    assert provider.track("1:2") is track
    assert client.calls == [("tracks", (["1:2"],), {})]


@pytest.mark.parametrize("tracks", [[], [Track(id="1", available=False)]])
def test_track_missing_or_unavailable_raises_resource_error(provider_pair, tracks):
    provider, client = provider_pair
    client.tracks_handler = lambda ids: tracks
    with pytest.raises(ResourceError):
        provider.track("1")


def test_invalid_input_never_calls_api(provider_pair):
    provider, client = provider_pair
    with pytest.raises(ValueError):
        provider.track("1:2:3")
    assert client.calls == []


def test_playlist_returns_original_model(provider_pair):
    provider, client = provider_pair
    playlist = Playlist(cover=None, tracks=[])
    client.users_playlist_handler = lambda kind, user_id: playlist

    assert provider.playlist("owner", 42) is playlist
    assert client.calls == [("users_playlists", (42,), {"user_id": "owner"})]


def test_missing_playlist_and_api_errors(provider_pair):
    provider, client = provider_pair
    with pytest.raises(ResourceError):
        provider.playlist("owner", 1)

    def fail(ids):
        raise NetworkError("offline")

    client.tracks_handler = fail
    with pytest.raises(NetworkError):
        provider.track("1")


def test_playlist_order_and_per_entry_errors(provider_pair):
    provider, _ = provider_pair
    first, third, fourth = Track(id="1"), Track(id="3"), Track(id="4")
    playlist = Playlist(
        cover=None,
        tracks=[
            TrackShort(id="1", timestamp="", track=first),
            TrackShort(id="2", timestamp=""),
            TrackShort(id="3", timestamp="", track=third),
            fourth,
        ],
    )

    entries = list(provider.resolve_playlist(playlist))

    assert [entry.index for entry in entries] == [0, 1, 2, 3]
    assert [entry.track for entry in entries] == [first, None, third, fourth]
    assert isinstance(entries[1].error, ResourceError)


def test_short_track_resolves_with_album(provider_pair):
    provider, client = provider_pair
    track = Track(id="1")
    client.tracks_handler = lambda ids: [track]
    playlist = Playlist(cover=None, tracks=[TrackShort(id="1", album_id="2", timestamp="")])

    entry = next(provider.resolve_playlist(playlist))

    assert entry.track is track
    assert entry.album_id == "2"
    assert client.calls == [("tracks", (["1:2"],), {})]


def test_playlist_batches_missing_tracks_and_preserves_album_editions(provider_pair):
    provider, client = provider_pair
    edition_a = Track(id="1", albums=[Album(id=10)])
    edition_b = Track(id="1", albums=[Album(id=20)])
    already_loaded = Track(id="3", albums=[Album(id=30), Album(id=31)])
    playlist = Playlist(
        cover=None,
        tracks=[
            TrackShort(id="1", album_id="10", timestamp=""),
            TrackShort(id="2", timestamp=""),
            TrackShort(id="3", album_id="31", timestamp="", track=already_loaded),
            TrackShort(id="1", album_id="20", timestamp=""),
        ],
    )
    client.tracks_handler = lambda ids: [edition_b, edition_a]

    entries = list(provider.resolve_playlist(playlist))

    assert client.calls == [("tracks", (["1:10", "2", "1:20"],), {})]
    assert [entry.index for entry in entries] == [0, 1, 2, 3]
    assert entries[0].track is edition_a and entries[0].album_id == "10"
    assert entries[1].track is None and isinstance(entries[1].error, ResourceError)
    assert entries[2].track is already_loaded and entries[2].album_id == "31"
    assert entries[3].track is edition_b and entries[3].album_id == "20"


def test_playlist_chunks_large_batches():
    client = FakeYandexClient()
    provider = YandexProvider(client, batch_size=2)
    playlist = Playlist(cover=None, tracks=[TrackShort(id=str(i), timestamp="") for i in range(5)])
    client.tracks_handler = lambda ids: [Track(id=item) for item in ids]

    entries = list(provider.resolve_playlist(playlist))

    assert [entry.track_id for entry in entries] == ["0", "1", "2", "3", "4"]
    assert [len(call[1][0]) for call in client.calls] == [2, 2, 1]


def test_provider_rejects_non_positive_batch_size():
    with pytest.raises(ValueError):
        YandexProvider(FakeYandexClient(), batch_size=0)


def test_provider_exposes_audio_and_metadata_api_calls(provider_pair):
    provider, _ = provider_pair
    info = make_download_info(codec="mp3", bitrate=320, direct_link="https://host/track.mp3")
    track = make_track(
        "1",
        cover_uri="cover",
        cover_bytes=MINIMAL_PNG,
        lyrics="Some lyrics",
        download_infos=[info],
    )
    bare_track = make_track("2", cover_uri=None, has_lyrics=False)

    assert provider.get_download_info(track) == [info]
    assert provider.get_direct_link(info) == "https://host/track.mp3"
    assert provider.download_cover(track) == MINIMAL_PNG
    assert provider.fetch_lyrics(track) == "Some lyrics"
    assert provider.download_cover(bare_track) is None
    assert provider.fetch_lyrics(bare_track) is None


def test_playlist_batch_bad_request_falls_back_per_item(provider_pair):
    provider, client = provider_pair
    good = Track(id="1")
    playlist = Playlist(
        cover=None,
        tracks=[TrackShort(id="1", timestamp=""), TrackShort(id="bad", timestamp="")],
    )

    def fetch(ids):
        if len(ids) > 1 or ids == ["bad"]:
            raise BadRequestError("bad id")
        return [good]

    client.tracks_handler = fetch

    entries = list(provider.resolve_playlist(playlist))

    assert entries[0].track is good
    assert isinstance(entries[1].error, BadRequestError)


def test_playlist_batch_network_error_marks_window_without_per_item_retries(provider_pair):
    provider, client = provider_pair
    playlist = Playlist(
        cover=None,
        tracks=[TrackShort(id="1", timestamp=""), TrackShort(id="2", timestamp="")],
    )

    def fail(ids):
        raise NetworkError("offline")

    client.tracks_handler = fail

    entries = list(provider.resolve_playlist(playlist))

    assert len(client.calls) == 1
    assert all(isinstance(entry.error, NetworkError) for entry in entries)


def test_empty_playlist_does_not_refetch(provider_pair):
    provider, _ = provider_pair
    playlist = Playlist(cover=None, tracks=[])
    with patch.object(Playlist, "fetch_tracks") as fetch:
        assert list(provider.resolve_playlist(playlist)) == []
        fetch.assert_not_called()


def test_missing_playlist_tracks_refetch(provider_pair):
    provider, _ = provider_pair
    playlist = Playlist(cover=None, tracks=None)
    with patch.object(Playlist, "fetch_tracks", return_value=[]) as fetch:
        assert list(provider.resolve_playlist(playlist)) == []
        fetch.assert_called_once()


def test_token_initialization():
    with patch("music_download.providers.yandex.Client") as factory:
        provider = YandexProvider.from_token("test-token")
        factory.assert_called_once_with("test-token")
        factory.return_value.init.assert_called_once_with()
        assert provider.client is factory.return_value.init.return_value


def test_playlist_by_key_uses_current_api(provider_pair):
    provider, client = provider_pair
    uuid = "12345678-1234-5678-9abc-123456789abc"
    playlist = Playlist(cover=None, tracks=[], playlist_uuid=uuid)
    client.playlist_handler = lambda key: playlist

    assert provider.playlist_by_key(uuid) is playlist
    assert client.calls == [("playlist", (uuid,), {})]


def test_invalid_key_is_rejected_by_api(provider_pair):
    provider, client = provider_pair
    error = BadRequestError("invalid playlist key")

    def fail(key):
        raise error

    client.playlist_handler = fail
    with pytest.raises(BadRequestError) as raised:
        provider.playlist_by_key("")
    assert raised.value is error
    assert client.calls == [("playlist", ("",), {})]


@pytest.mark.parametrize("playlist", [None, Playlist(cover=None, available=False)])
def test_uuid_playlist_missing_and_unavailable(provider_pair, playlist):
    provider, client = provider_pair
    client.playlist_handler = lambda key: playlist
    with pytest.raises(ResourceError):
        provider.playlist_by_key("12345678-1234-5678-9abc-123456789abc")


def test_uuid_playlist_tracks_are_refetched_by_uuid(provider_pair):
    provider, client = provider_pair
    uuid = "12345678-1234-5678-9abc-123456789abc"
    playlist = Playlist(cover=None, tracks=None, playlist_uuid=uuid)
    client.playlist_handler = lambda key: Playlist(cover=None, tracks=[])
    with patch.object(Playlist, "fetch_tracks") as legacy_fetch:
        assert list(provider.resolve_playlist(playlist)) == []
        legacy_fetch.assert_not_called()
    assert client.calls == [("playlist", (uuid,), {})]


@pytest.mark.parametrize(
    ("source", "identifier"),
    [
        (Source(track_id="1"), "1"),
        (Source(track_id="1", album_id="2"), "1:2"),
        (Source(track_id="1", playlist_key="key"), "1"),
        (Source(track_id="1", playlist_id=42, user_id="owner"), "1"),
    ],
)
def test_all_track_kinds_resolve_only_one_track(provider_pair, source, identifier):
    provider, client = provider_pair
    track = Track(id="1")
    client.tracks_handler = lambda ids: [track]

    entries = list(provider.resolve_source(source))

    assert len(entries) == 1
    assert entries[0].track is track
    assert entries[0].index == 0
    assert client.calls == [("tracks", ([identifier],), {})]


def test_album_kind_keeps_volume_order(provider_pair):
    provider, client = provider_pair
    first, second = Track(id="1"), Track(id="2")
    client.album_handler = lambda album_id: Album(id=42, volumes=[[first], [second]])

    entries = list(provider.resolve_source(Source(album_id="42")))

    assert [entry.track for entry in entries] == [first, second]
    assert [entry.index for entry in entries] == [0, 1]
    assert [entry.album_id for entry in entries] == ["42", "42"]
    assert client.calls == [("albums_with_tracks", ("42",), {})]


def test_album_kind_isolates_unavailable_tracks(provider_pair):
    provider, client = provider_pair
    first = Track(id="1", available=True)
    unavailable = Track(id="2", available=False)
    third = Track(id="3", available=True)
    client.album_handler = lambda album_id: Album(
        id=42, volumes=[[first, unavailable], [third]], available=True
    )

    entries = list(provider.resolve_source(Source(album_id="42")))

    assert [entry.index for entry in entries] == [0, 1, 2]
    assert [entry.track_id for entry in entries] == ["1", "2", "3"]
    assert [entry.album_id for entry in entries] == ["42", "42", "42"]
    assert entries[0].track is first and entries[0].error is None
    assert entries[1].track is None and isinstance(entries[1].error, ResourceError)
    assert entries[1].error.reason == "недоступен"
    assert entries[2].track is third and entries[2].error is None


@pytest.mark.parametrize(
    "source",
    [Source(playlist_key="key"), Source(user_id="owner", playlist_id=42)],
)
def test_both_playlist_forms_preserve_per_entry_errors(provider_pair, source):
    provider, client = provider_pair
    playlist = Playlist(cover=None, tracks=[Track(id="1"), Track(id="2", available=False)])
    client.playlist_handler = lambda key: playlist
    client.users_playlist_handler = lambda kind, user_id: playlist

    entries = list(provider.resolve_source(source))

    assert [entry.track_id for entry in entries] == ["1", "2"]
    assert isinstance(entries[1].error, ResourceError)
    if source.playlist_key:
        assert client.calls == [("playlist", ("key",), {})]
    else:
        assert client.calls == [("users_playlists", (42,), {"user_id": "owner"})]


def test_url_with_playlist_track_uses_track_route(provider_pair):
    provider, client = provider_pair
    client.tracks_handler = lambda ids: [Track(id="1")]

    entries = list(provider.resolve_source("https://music.yandex.ru/playlists/key/track/1"))

    assert entries[0].track_id == "1"
    assert client.calls == [("tracks", (["1"],), {})]


def test_empty_source_cannot_select_api_method(provider_pair):
    provider, client = provider_pair
    with pytest.raises(ValueError):
        list(provider.resolve_source(Source()))
    assert client.calls == []


@pytest.mark.parametrize(
    ("source", "expected_call"),
    [
        (Source(track_id="0"), ("tracks", (["0"],), {})),
        (Source(track_id="abc"), ("tracks", (["abc"],), {})),
        (Source(track_id="1", album_id="0"), ("tracks", (["1:0"],), {})),
        (Source(album_id="0"), ("albums_with_tracks", ("0",), {})),
        (Source(playlist_key=""), ("playlist", ("",), {})),
        (Source(playlist_key=" key "), ("playlist", (" key ",), {})),
        (Source(playlist_id=-1, user_id=""), ("users_playlists", (-1,), {"user_id": ""})),
        (Source(playlist_id=42), ("users_playlists", (42,), {"user_id": None})),
    ],
)
def test_input_validation_is_delegated_to_api(provider_pair, source, expected_call):
    provider, client = provider_pair
    error = BadRequestError("invalid input")

    def fail(*args, **kwargs):
        raise error

    client.tracks_handler = fail
    client.album_handler = fail
    client.playlist_handler = fail
    client.users_playlist_handler = fail

    with pytest.raises(BadRequestError) as raised:
        list(provider.resolve_source(source))

    assert raised.value is error
    assert client.calls == [expected_call]


def test_token_validation_is_delegated_to_client():
    error = BadRequestError("invalid token")
    with patch("music_download.providers.yandex.Client") as factory:
        factory.return_value.init = Mock(side_effect=error)
        with pytest.raises(BadRequestError) as raised:
            YandexProvider.from_token(" ")
        assert raised.value is error
        factory.assert_called_once_with(" ")
        factory.return_value.init.assert_called_once_with()


@pytest.mark.parametrize("source", [Source(album_id="42"), Source(playlist_key="key")])
def test_track_rejects_collection_sources(provider_pair, source):
    provider, client = provider_pair
    with pytest.raises(ValueError):
        provider.track(source)
    assert client.calls == []
