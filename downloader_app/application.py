"""Получение треков и выполнение очереди для консольного приложения."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Protocol, Self

from music_download.engine import Aria2Engine
from music_download.index import LibraryIndex
from music_download.models import DownloadContext, DownloadOptions
from music_download.providers.yandex import PlaylistEntry, YandexProvider
from music_download.queue import DownloadQueue
from music_download.service import AudioProvider, DownloadEngine, DownloadService
from music_download.sources import Source

from .arguments import CliOptions
from .output import report_job, report_track_error

logger = logging.getLogger(__name__)


class AppProvider(AudioProvider, Protocol):
    """Контракт провайдера для CLI-сценария загрузки."""

    def resolve_source(self, source: Source | str) -> Iterator[PlaylistEntry]: ...


class AppEngine(DownloadEngine, Protocol):
    """Контракт движка с проверкой доступности и жизненным циклом."""

    def check_available(self) -> None: ...
    def __enter__(self) -> Self: ...
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...


def _default_service(
    provider: AppProvider, engine: AppEngine, index: LibraryIndex
) -> DownloadService:
    return DownloadService(provider, engine, index=index)


@dataclass(frozen=True)
class AppFactories:
    """Фабрики зависимостей для сборки и тестирования сценария загрузки.

    :param engine: Создаёт движок передачи файлов (по умолчанию `Aria2Engine`).
    :param provider: Создаёт провайдер API по токену (по умолчанию `YandexProvider.from_token`).
    :param index: Создаёт индекс библиотеки для каталога назначения (`LibraryIndex`).
    :param service: Собирает `DownloadService` из провайдера, движка и индекса.
    :param queue: Создаёт `DownloadQueue` поверх `DownloadService`.
    """

    engine: Callable[[], AppEngine] = Aria2Engine
    provider: Callable[[str], AppProvider] = YandexProvider.from_token
    index: Callable[[Path], LibraryIndex] = LibraryIndex
    service: Callable[[AppProvider, AppEngine, LibraryIndex], DownloadService] = _default_service
    queue: Callable[[DownloadService], DownloadQueue] = DownloadQueue


_DEFAULT_FACTORIES = AppFactories()


def populate_queue(
    queue: DownloadQueue,
    provider: AppProvider,
    source: Source,
    options: DownloadOptions,
) -> int:
    """Добавить доступные треки, сохранив ошибки отдельных записей."""
    logger.info("Получение треков: тип источника=%s", source.kind)
    failed = 0
    added = 0
    for entry in provider.resolve_source(source):
        if entry.error is not None:
            failed += 1
            report_track_error(entry.track_id, entry.error)
            continue
        if entry.track is None:
            raise ValueError(f"API не вернул трек {entry.track_id}")
        album_id = entry.album_id if entry.album_id is not None else source.album_id
        try:
            context = DownloadContext.from_track(entry.track, album_id)
        except ValueError as error:
            failed += 1
            report_track_error(entry.track_id, error)
            continue
        queue.add(context, options)
        added += 1

    if not added and not failed:
        if source.kind == "album":
            logger.info("Альбом пуст")
        elif source.kind == "playlist":
            logger.info("Плейлист пуст")
    logger.info("Очередь подготовлена: заданий=%d, ошибок=%d", added, failed)
    return failed


def run_download(
    options: CliOptions,
    token: str,
    *,
    factories: AppFactories | None = None,
) -> int:
    """Выполнить полный сценарий CLI-загрузки и вернуть код завершения.

    :param options: Проверенные параметры командной строки.
    :param token: Токен авторизации Яндекс Музыки.
    :param factories: Необязательные фабрики зависимостей; при `None` используются стандартные.
    :returns: `0`, если все задания выполнены без ошибок и отмен, иначе `1`.
    """
    resolved = factories if factories is not None else _DEFAULT_FACTORIES
    logger.info("Запуск загрузки: битрейт=%s, перезапись=%s", options.bitrate, options.overwrite)
    engine = resolved.engine()
    engine.check_available()
    provider = resolved.provider(token)
    with resolved.index(options.output) as index:
        index.scan()
        service = resolved.service(provider, engine, index)
        queue = resolved.queue(service)
        download_options = DownloadOptions(
            overwrite=options.overwrite,
            bitrate=options.bitrate,
            path_template=options.path_template,
        )
        failed = populate_queue(queue, provider, options.source, download_options)

        # Закрытие генератора завершает очередь и процесс aria2.
        with closing(queue.run(options.output)) as jobs:
            for job in jobs:
                failed += report_job(job)
    logger.info("Обработка завершена: ошибок=%d", failed)
    return 1 if failed else 0
