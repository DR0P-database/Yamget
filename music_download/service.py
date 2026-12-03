"""Сервис загрузки треков: выбор пути, перенос, скачивание, метаданные и теги."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Protocol, TypeVar

from yandex_music import DownloadInfo, Track
from yandex_music.exceptions import YandexMusicError

from music_download.engine import Aria2Engine, DownloadProgress
from music_download.formats import DownloadFormat, get_download_format, select_download_info
from music_download.index import LibraryIndex
from music_download.models import DownloadContext, DownloadOptions, DownloadResult, TrackMetadata
from music_download.paths import (
    cleanup_empty_parents,
    ensure_inside,
    find_existing_ancestor,
    select_target_path,
)
from music_download.relocation import relocate_file
from music_download.tags import detect_cover_mime, write_tags

logger = logging.getLogger(__name__)
_DEFAULT_OPTIONS = DownloadOptions()
_ValueT = TypeVar("_ValueT")


class AudioProvider(Protocol):
    """Минимальный контракт провайдера, достаточный для DownloadService."""

    def get_download_info(self, track: Track) -> list[DownloadInfo]: ...
    def get_direct_link(self, info: DownloadInfo) -> str: ...
    def download_cover(self, track: Track, *, size: str = "400x400") -> bytes | None: ...
    def fetch_lyrics(self, track: Track) -> str | None: ...


class DownloadEngine(Protocol):
    """Минимальный контракт движка передачи файлов."""

    def download(
        self,
        url: str,
        target: Path,
        on_progress: Callable[[DownloadProgress], None] | None = None,
    ) -> None: ...


class TagWriter(Protocol):
    """Контракт записи тегов в аудиофайл."""

    def __call__(
        self,
        path: Path,
        context: DownloadContext,
        *,
        metadata: TrackMetadata = ...,
        options: DownloadOptions = ...,
    ) -> None: ...


def _check_if_cancelled(check_cancelled: Callable[[], None] | None) -> None:
    if check_cancelled is not None:
        check_cancelled()


def _safe_fetch(
    label: str, track_id: object, loader: Callable[[], _ValueT | None]
) -> _ValueT | None:
    """Выполнить опциональный запрос метаданных, логируя сетевую ошибку без прерывания."""
    try:
        return loader()
    except (YandexMusicError, OSError) as error:
        logger.warning("Не удалось загрузить %s трека %s: %s", label, track_id, type(error).__name__)
        return None


class DownloadService:
    def __init__(
        self,
        provider: AudioProvider,
        engine: DownloadEngine | None = None,
        index: LibraryIndex | None = None,
        *,
        tag_writer: TagWriter = write_tags,
    ):
        """Создать сервис скачивания.

        :param provider: Провайдер API для получения ссылок, обложки и текста.
        :param engine: Движок загрузки; при None создаётся Aria2Engine.
            Запуском и закрытием движка управляет вызывающий код.
        :param index: Общий индекс библиотеки; жизненным циклом управляет вызывающий код.
        :param tag_writer: Функция записи тегов; по умолчанию write_tags.
        """
        self.provider = provider
        self.engine = engine if engine is not None else Aria2Engine()
        self.index = index
        self.tag_writer = tag_writer

    def download(
        self,
        context: DownloadContext,
        directory: Path,
        options: DownloadOptions = _DEFAULT_OPTIONS,
        on_progress: Callable[[DownloadProgress], None] | None = None,
        check_cancelled: Callable[[], None] | None = None,
    ) -> DownloadResult:
        """Скачать аудио, записать теги и опубликовать итоговый файл.

        Путь строится по шаблону; при конфликте имени добавляется ID трека/альбома.
        Ошибки API и записи тегов передаются вызывающему коду.

        :param context: Трек и выбранный альбом.
        :param directory: Каталог назначения; создаётся при необходимости.
        :param options: Контейнер, битрейт, шаблон пути и режим замены.
        :param on_progress: Callback движка с текущим `DownloadProgress`.
        :param check_cancelled: Callback без аргументов, выбрасывающий
            `DownloadCancelled` при запросе отмены; вызывается между этапами.
        :returns: Результат с итоговым путём и флагами пропуска/переноса.
        :raises ValueError: Формат не поддерживается, нет аудио или данные тегов некорректны.
        :raises FileExistsError: Все варианты имени заняты другими или неизвестными файлами.
        :raises DownloadCancelled: Загрузка отменена движком или callback.
        :raises OSError: Ошибка движка/файловой системы или пустой аудиофайл.
        """
        _check_if_cancelled(check_cancelled)
        audio_format = get_download_format(options.container)  # TODO: Добавить FLAC, m4a

        track = context.track
        album_id = str(context.album.id) if context.album.id is not None else None
        logger.info("Обработка трека %s", track.id)

        directory = Path(directory)
        self._validate_directory(directory)
        target = select_target_path(
            directory, context, options.path_template, audio_format.extension
        )

        reused = self._try_reuse_existing(track, album_id, target, options, check_cancelled)
        if reused is not None:
            return reused

        self._download_and_publish(
            context, directory, target, audio_format, options, on_progress, check_cancelled
        )
        if self.index is not None:
            self.index.record(target, str(track.id), album_id)
        logger.info("Трек %s сохранён", track.id)
        return DownloadResult(track, target)

    def _validate_directory(self, directory: Path) -> None:
        if self.index is not None and directory.resolve() != self.index.directory:
            raise ValueError("Корень индекса не совпадает с каталогом загрузки")

    def _try_reuse_existing(
        self,
        track: Track,
        album_id: str | None,
        target: Path,
        options: DownloadOptions,
        check_cancelled: Callable[[], None] | None,
    ) -> DownloadResult | None:
        if options.overwrite:
            return None
        if target.is_file() and target.stat().st_size > 0:
            return DownloadResult(track, target, skipped=True)
        if self.index is None:
            return None
        existing = self.index.find(str(track.id), album_id)
        if existing is None:
            return None
        relocate_file(existing, target, self.index, check_cancelled)
        return DownloadResult(track, target, relocated=True)

    def _download_and_publish(
        self,
        context: DownloadContext,
        directory: Path,
        target: Path,
        audio_format: DownloadFormat,
        options: DownloadOptions,
        on_progress: Callable[[DownloadProgress], None] | None,
        check_cancelled: Callable[[], None] | None,
    ) -> None:
        track = context.track
        infos = self.provider.get_download_info(track)
        info = select_download_info(infos, audio_format, options.bitrate, track_id=track.id)
        direct_link = self.provider.get_direct_link(info)

        existing_ancestor = find_existing_ancestor(target.parent)
        target.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=target.parent, suffix=".part", delete=False) as handle:
            temporary = Path(handle.name)
        published = False
        try:
            logger.debug("Скачивание аудио трека %s", track.id)
            self.engine.download(direct_link, temporary, on_progress=on_progress)
            if temporary.stat().st_size == 0:
                raise OSError("Сервер вернул пустой файл")
            _check_if_cancelled(check_cancelled)
            logger.debug("Получение метаданных трека %s", track.id)
            metadata = self._fetch_metadata(track, check_cancelled=check_cancelled)
            _check_if_cancelled(check_cancelled)
            self.tag_writer(temporary, context, metadata=metadata, options=options)
            _check_if_cancelled(check_cancelled)
            ensure_inside(directory, target)
            temporary.replace(target)
            published = True
        finally:
            temporary.unlink(missing_ok=True)
            Path(str(temporary) + ".aria2").unlink(missing_ok=True)
            if not published:
                cleanup_empty_parents(target.parent, root=directory, stop_at=existing_ancestor)

    def _fetch_metadata(
        self,
        track: Track,
        check_cancelled: Callable[[], None] | None = None,
    ) -> TrackMetadata:
        """Получить обложку и текст песни через провайдер без срыва загрузки при ошибке."""
        cover = _safe_fetch("обложку", track.id, lambda: self.provider.download_cover(track))
        if cover is not None and detect_cover_mime(cover) is None:
            logger.warning("Неподдерживаемый формат обложки трека %s, обложка пропущена", track.id)
            cover = None
        _check_if_cancelled(check_cancelled)
        lyrics = _safe_fetch("текст", track.id, lambda: self.provider.fetch_lyrics(track))
        return TrackMetadata(cover=cover, lyrics=lyrics)
