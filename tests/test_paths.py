from pathlib import Path

import pytest
from yandex_music import Album, Track

from downloader_app.arguments import parse_options
from music_download.models import DownloadContext, DownloadOptions
from music_download.paths import PathTemplate, build_target_path, select_target_path
from music_download.providers.yandex import YandexProvider
from music_download.service import DownloadService
from tests.conftest import (
    FakeEngine,
    FakeYandexClient,
    make_album,
    make_track,
    write_tagged_mp3,
)


def sample_context() -> DownloadContext:
    album = make_album(42, title="Album", year=2024, track_index=3, disc=1)
    track = make_track("123", title="Song", artist="Artist", albums=[album])
    return DownloadContext(track, album)


def test_default_path_preserves_flat_layout(tmp_path):
    assert build_target_path(tmp_path, sample_context(), PathTemplate("{title}")) == tmp_path / "Song"


def test_track_and_album_versions_are_included_in_paths(tmp_path):
    album = make_album(42, title="Album", version="Deluxe")
    remix = make_track("123", title="Song", artist="Artist", albums=[album], version="Remix")
    original = make_track("124", title="Song", artist="Artist", albums=[album])

    remix_path = build_target_path(
        tmp_path, DownloadContext(remix, album), PathTemplate("{album}/{title}")
    )
    original_path = build_target_path(
        tmp_path, DownloadContext(original, album), PathTemplate("{album}/{title}")
    )

    assert remix_path.relative_to(tmp_path) == Path("Album (Deluxe)/Song (Remix)")
    assert original_path.relative_to(tmp_path) == Path("Album (Deluxe)/Song")


def test_metadata_and_number_formatting(tmp_path):
    target = build_target_path(
        tmp_path,
        sample_context(),
        PathTemplate(
            "{artist}/{year:04d} - {album}/{disc_number}-{track_number:02d} - {title} [{track_id}]"
        ),
    )
    assert target.relative_to(tmp_path) == Path("Artist/2024 - Album/1-03 - Song [123]")


def test_missing_metadata_has_stable_defaults(tmp_path):
    item = DownloadContext(Track(id="1"), Album())
    target = build_target_path(
        tmp_path,
        item,
        PathTemplate("{artist}/{album}/{year}-{disc_number}-{track_number:02d}-{title}"),
    )
    assert target.relative_to(tmp_path) == Path("Unknown artist/Unknown album/0-0-00-track")


def test_metadata_cannot_add_directories(tmp_path):
    item = sample_context()
    item.track.artists[0].name = "../../Artist"
    item.album.title = "A/B\\C"
    item.track.title = "../../Song"
    target = build_target_path(tmp_path, item, PathTemplate("{artist}/{album}/{title}"))
    assert len(target.relative_to(tmp_path).parts) == 3
    assert target.resolve().is_relative_to(tmp_path.resolve())
    assert "/" not in target.name


@pytest.mark.parametrize("title", ["CON", "NUL", "..", "   ", "Song:*?", "я" * 300])
def test_names_are_portable_and_bounded(tmp_path, title):
    item = sample_context()
    item.track.title = title
    target = build_target_path(tmp_path, item, PathTemplate("{title}"))
    assert target.name not in {"", ".", "..", "CON", "NUL"}
    assert not any(char in target.name for char in ":*?")
    assert len(target.name.encode("utf-8")) <= 160


@pytest.mark.parametrize(
    "template",
    [
        "",
        "/{title}",
        "../{title}",
        "a/../{title}",
        "a//{title}",
        "a/./{title}",
        "C:/{title}",
        "a\\{title}",
        "{unknown}",
        "{track.id}",
        "{artist[0]}",
        "{title!r}",
        "{title:02d}",
        "{track_number:999999d}",
        "{title",
        "{track_number:{year}d}",
    ],
)
def test_invalid_templates_are_rejected(template):
    with pytest.raises(ValueError):
        PathTemplate(template)


def test_symlink_escape_is_rejected(tmp_path):
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "Artist").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="за пределы"):
        select_target_path(root, sample_context(), PathTemplate("{artist}/{title}"), ".mp3")


def test_cli_accepts_template_and_rejects_invalid_before_token(monkeypatch):
    monkeypatch.setenv("YANDEX_MUSIC_TOKEN", "token")
    options, _ = parse_options(["123", "--path-template", "{artist}/{title}"])
    assert options.path_template.pattern == "{artist}/{title}"
    monkeypatch.delenv("YANDEX_MUSIC_TOKEN")
    with pytest.raises(SystemExit) as error:
        parse_options(["123", "--path-template", "../{title}"])
    assert error.value.code == 2


def test_service_creates_nested_directory_and_keeps_temporary_file_there(tmp_path):
    item = sample_context()
    target = tmp_path / "Artist/Album/03 - Song.mp3"
    temp_parents: list[Path] = []

    def capture_download(url, temporary, on_progress):
        temp_parents.append(temporary.parent)
        temporary.write_bytes(FakeEngine().payload)

    engine = FakeEngine(on_download=capture_download)
    service = DownloadService(YandexProvider(FakeYandexClient()), engine)
    result = service.download(
        item,
        tmp_path,
        DownloadOptions(path_template="{artist}/{album}/{track_number:02d} - {title}"),
    )
    assert result.path == target
    assert temp_parents == [target.parent]
    assert list(target.parent.iterdir()) == [target]


def test_collision_suffix_stays_in_nested_directory(tmp_path):
    folder = tmp_path / "Artist"
    folder.mkdir()
    (folder / "Song.mp3").write_bytes(b"existing")
    assert (
        select_target_path(tmp_path, sample_context(), PathTemplate("{artist}/{title}"), ".mp3")
        == folder / "Song [123].mp3"
    )


@pytest.mark.parametrize("overwrite", [False, True])
def test_nested_existing_track_respects_overwrite(tmp_path, overwrite):
    item = sample_context()
    target = write_tagged_mp3(tmp_path / "Artist/Song.mp3", track_id="123", album_id="42")
    original = target.read_bytes()
    engine = FakeEngine()
    service = DownloadService(YandexProvider(FakeYandexClient()), engine)

    result = service.download(
        item, tmp_path, DownloadOptions(path_template="{artist}/{title}", overwrite=overwrite)
    )
    assert result.path == target
    assert result.skipped is not overwrite
    assert len(engine.downloads) == int(overwrite)
    if not overwrite:
        assert target.read_bytes() == original


def test_failed_nested_download_cleans_temporary_files(tmp_path):
    def fail_download(url, temporary, on_progress):
        temporary.write_bytes(b"partial")
        Path(str(temporary) + ".aria2").write_bytes(b"control")
        raise OSError("transfer failed")

    engine = FakeEngine(on_download=fail_download)
    with pytest.raises(OSError, match="transfer failed"):
        DownloadService(YandexProvider(FakeYandexClient()), engine).download(
            sample_context(), tmp_path, DownloadOptions(path_template="{artist}/{album}/{title}")
        )
    assert not (tmp_path / "Artist").exists()


def test_failed_download_preserves_preexisting_empty_directory(tmp_path):
    existing_dir = tmp_path / "Artist"
    existing_dir.mkdir()

    def fail_download(url, temporary, on_progress):
        raise OSError("transfer failed")

    engine = FakeEngine(on_download=fail_download)
    with pytest.raises(OSError, match="transfer failed"):
        DownloadService(YandexProvider(FakeYandexClient()), engine).download(
            sample_context(), tmp_path, DownloadOptions(path_template="{artist}/{album}/{title}")
        )
    assert existing_dir.exists()
    assert not (existing_dir / "Album").exists()


def test_options_reuse_validated_template_and_validate_string_template():
    with pytest.raises(ValueError, match="Неизвестное поле"):
        DownloadOptions(path_template="{unknown}")
    template = PathTemplate("{artist}/{title}")
    assert DownloadOptions(path_template=template).path_template is template
    assert isinstance(DownloadOptions(path_template="{artist}/{title}").path_template, PathTemplate)


def test_collision_preserves_dots_in_title_and_adds_extension_once(tmp_path):
    item = sample_context()
    item.track.title = "Song.live"
    (tmp_path / "Song.live.mp3").write_bytes(b"unknown")
    assert select_target_path(tmp_path, item, PathTemplate(), ".mp3").name == "Song.live [123].mp3"


def test_collision_suffix_cannot_follow_symlink_outside_root(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "Song.mp3").write_bytes(b"unknown")
    outside = tmp_path / "outside.mp3"
    outside.write_bytes(b"outside")
    (root / "Song [123].mp3").symlink_to(outside)
    with pytest.raises(ValueError, match="за пределы"):
        select_target_path(root, sample_context(), PathTemplate(), ".mp3")
    assert outside.read_bytes() == b"outside"


def test_different_album_editions_of_same_track_get_distinct_paths(tmp_path):
    first = write_tagged_mp3(tmp_path / "Song.mp3", track_id="123", album_id="42")
    second = write_tagged_mp3(tmp_path / "Song [123].mp3", track_id="123", album_id="99")

    same_edition = DownloadContext(Track(id="123", title="Song"), Album(id=42))
    second_edition = DownloadContext(Track(id="123", title="Song"), Album(id=99))
    third_edition = DownloadContext(Track(id="123", title="Song"), Album(id=100))

    assert select_target_path(tmp_path, same_edition, PathTemplate(), ".mp3") == first
    assert select_target_path(tmp_path, second_edition, PathTemplate(), ".mp3") == second
    assert (
        select_target_path(tmp_path, third_edition, PathTemplate(), ".mp3")
        == tmp_path / "Song [123-100].mp3"
    )


def test_directory_at_target_path_triggers_collision_suffix(tmp_path):
    (tmp_path / "Song.mp3").mkdir()
    assert select_target_path(tmp_path, sample_context(), PathTemplate(), ".mp3") == (
        tmp_path / "Song [123].mp3"
    )


def test_corrupted_mp3_at_target_path_triggers_collision_suffix(tmp_path, caplog):
    (tmp_path / "Song.mp3").write_bytes(b"ID3\xff\xff\x00\x00\x00\x00\x00")
    assert select_target_path(tmp_path, sample_context(), PathTemplate(), ".mp3") == (
        tmp_path / "Song [123].mp3"
    )
    assert "ID3UnsupportedVersionError" in caplog.text


def test_internal_and_broken_symlinks_trigger_collision_suffix(tmp_path):
    other = write_tagged_mp3(tmp_path / "other.mp3", track_id="123", album_id="42")
    (tmp_path / "Song.mp3").symlink_to(other)
    assert select_target_path(tmp_path, sample_context(), PathTemplate(), ".mp3") == (
        tmp_path / "Song [123].mp3"
    )

    (tmp_path / "Song [123].mp3").symlink_to(tmp_path / "missing.mp3")
    assert select_target_path(tmp_path, sample_context(), PathTemplate(), ".mp3") == (
        tmp_path / "Song [123-42].mp3"
    )
