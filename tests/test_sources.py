import pytest

from music_download.sources import Source, parse_source


def test_parsed_attributes():
    track = Source.parse("https://music.yandex.ru/album/456/track/123")
    assert track == Source(album_id="456", track_id="123")
    assert track.kind == "album_track"

    playlist = Source.parse("https://music.yandex.ru/users/alex/playlists/42")
    assert playlist == Source(user_id="alex", playlist_id=42)
    assert playlist.kind == "playlist"


def test_requested_link_formats():
    source = Source.parse(
        "https://music.yandex.ru/album/31257385/track/126065334?utm_source=web&utm_medium=copy_link"
    )
    assert (source.album_id, source.track_id) == ("31257385", "126065334")

    identifier = "lk.356e8c3a-5b45-4bbc-b666-626119e5ee43"
    for segment in ("playlist", "playlists"):
        parsed = Source.parse(f"https://music.yandex.ru/{segment}/{identifier}")
        assert parsed.kind == "playlist"
        assert parsed.playlist_key == identifier

    for prefix in ("", "https://music.yandex.ru"):
        parsed = Source.parse(f"{prefix}/users/alex/playlists/42/visibility")
        assert (parsed.user_id, parsed.playlist_id) == ("alex", 42)


@pytest.mark.parametrize("suffix", ["", "/", "?utm_source=web"])
def test_album_urls(suffix):
    source = Source.parse(f"https://music.yandex.ru/album/31257385{suffix}")
    assert source == Source(album_id="31257385")
    assert source.kind == "album"


def test_playlist_track_urls():
    uuid = "lk.356e8c3a-5b45-4bbc-b666-626119e5ee43"
    for segment in ("playlist", "playlists"):
        source = Source.parse(f"https://music.yandex.ru/{segment}/{uuid}/track/123")
        assert source == Source(playlist_key=uuid, track_id="123")
        assert source.kind == "playlist_track"

    legacy = Source.parse("/users/alex/playlists/42/track/123")
    assert legacy == Source(user_id="alex", playlist_id=42, track_id="123")
    assert legacy.kind == "playlist_track"
    legacy_singular = Source.parse("https://music.yandex.ru/users/alex/playlist/42/track/123")
    assert legacy_singular == Source(user_id="alex", playlist_id=42, track_id="123")
    assert Source.parse("https://music.yandex.ru/track/123").kind == "track"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("123", Source(track_id="123")),
        ("123:456", Source(track_id="123", album_id="456")),
        (" https://music.yandex.ru/track/123?x=y#player ", Source(track_id="123")),
        ("https://music.yandex.com/album/456/track/123/", Source(track_id="123", album_id="456")),
    ],
)
def test_track_sources(value, expected):
    assert Source.parse(value) == expected
    assert parse_source(value) == expected


@pytest.mark.parametrize("domain", ["ru", "com", "kz", "by"])
def test_playlist_domains_and_encoded_owner(domain):
    value = f"https://music.yandex.{domain}/users/%D0%B8%D0%BC%D1%8F/playlists/42"
    assert Source.parse(value) == Source(user_id="имя", playlist_id=42)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "１２３",
        "1:2:3",
        "1:",
        ":1",
        "http://music.yandex.ru/track/1",
        "https://example.com/track/1",
        "https://music.yandex.ru.evil.org/track/1",
        "https://user@music.yandex.ru/track/1",
        "https://music.yandex.ru:123/track/1",
        "https://music.yandex.ru:bad/track/1",
        "https://music.yandex.ru/track/1/extra",
        "https://music.yandex.ru//track/1",
        "https://music.yandex.ru/users//playlists/1",
        "https://music.yandex.ru/users/alex/playlists/not-a-number",
        "-123",
        "bad - key",
    ],
)
def test_invalid_sources_are_rejected(value):
    with pytest.raises(ValueError):
        Source.parse(value)


def test_uuid_playlist_sources():
    uuid = "12345678-1234-5678-9abc-123456789abc"
    expected = Source(playlist_key=uuid)
    assert Source.parse(uuid) == expected
    assert Source.parse(uuid.upper()).playlist_key == uuid.upper()
    assert Source.parse(f"https://music.yandex.ru/playlists/{uuid}?utm=x") == expected


def test_identifier_validation_is_left_to_api():
    assert Source.from_url("https://music.yandex.ru/playlists/new-format") == Source(
        playlist_key="new-format"
    )
    assert Source.from_url("https://music.yandex.ru/album/0") == Source(album_id="0")


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (Source(track_id="123"), "123"),
        (Source(track_id="123", album_id="456"), "123:456"),
        (Source(track_id="123", playlist_key="key"), "123"),
    ],
)
def test_track_identifier_builds_api_id(source, expected):
    assert source.track_identifier == expected


@pytest.mark.parametrize("source", [Source(), Source(album_id="42"), Source(playlist_key="key")])
def test_track_identifier_rejects_non_track_sources(source):
    with pytest.raises(ValueError, match="трек"):
        _ = source.track_identifier
