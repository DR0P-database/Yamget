"""Получение треков и выполнение очереди для консольного приложения."""

import logging
from contextlib import closing

from music_download.engine import Aria2Engine
from music_download.index import LibraryIndex
from music_download.models import DownloadContext, DownloadOptions
from music_download.providers.yandex import YandexProvider
from music_download.queue import DownloadQueue
from music_download.service import DownloadService
from music_download.sources import Source

from .arguments import CliOptions
from .output import report_job, report_track_error

logger = logging.getLogger(__name__)


def populate_queue(
    queue: DownloadQueue,
    provider: YandexProvider,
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


def run_download(options: CliOptions, token: str) -> int:
    logger.info("Запуск загрузки: битрейт=%s, перезапись=%s", options.bitrate, options.overwrite)
    engine = Aria2Engine()
    engine.check_available()
    provider = YandexProvider.from_token(token)  # Получаем тонкий клиент по токену
    with LibraryIndex(options.output) as index:
        index.scan()
        queue = DownloadQueue(DownloadService(provider, engine, index=index))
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
