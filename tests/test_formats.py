import pytest

from music_download.formats import DownloadFormat, get_download_format, select_download_info
from tests.conftest import make_download_info


def test_get_download_format_returns_mp3_and_rejects_unknown():
    audio_format = get_download_format("mp3")
    assert audio_format == DownloadFormat(codec="mp3", extension=".mp3")
    with pytest.raises(ValueError, match="Контейнер скачивания не поддерживается"):
        get_download_format("flac")


@pytest.mark.parametrize(("desired", "expected"), [(128, 128), (192, 320), (None, 320)])
def test_select_download_info_is_pure_and_picks_desired_or_best(desired, expected):
    infos = [
        make_download_info(codec="mp3", bitrate=128, direct_link="https://host/128"),
        make_download_info(codec="mp3", bitrate=320, direct_link="https://host/320"),
        make_download_info(codec="aac", bitrate=512, direct_link="https://host/512"),
    ]
    selected = select_download_info(infos, get_download_format("mp3"), desired, track_id="42")
    assert selected.codec == "mp3"
    assert selected.bitrate_in_kbps == expected


def test_select_download_info_raises_when_codec_missing():
    infos = [make_download_info(codec="aac", bitrate=256)]
    with pytest.raises(ValueError, match="Для трека 42 нет MP3"):
        select_download_info(infos, get_download_format("mp3"), 320, track_id="42")
