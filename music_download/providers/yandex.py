"""Провайдер Яндекс Музыки над моделями yandex-music."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import Literal, TypeVar

from yandex_music import Album, Client, DownloadInfo, Playlist, Track, TrackShort
from yandex_music.exceptions import BadRequestError, YandexMusicError

from music_download.sources import Source

logger = logging.getLogger(__name__)

Model = TypeVar("Model", Track, Album, Playlist)
_ItemT = TypeVar("_ItemT")
_DEFAULT_BATCH_SIZE = 100


class ResourceError(ValueError):
    """Контролируемая причина отсутствия объекта без содержимого ответа API."""

    def __init__(self, label: str, reason: Literal["не найден", "недоступен"]):
        self.reason = reason
        super().__init__(f"{label} {reason}")


@dataclass(frozen=True)
class PlaylistEntry:
    index: int
    track_id: str
    album_id: str | None = None
    track: Track | None = None
    error: Exception | None = None


def _iter_batches(items: Sequence[_ItemT], size: int) -> Iterator[Sequence[_ItemT]]:
    """Нарезать последовательность на непересекающиеся окна фиксированного размера."""
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _entry_album_id(item: Track | TrackShort) -> str | None:
    """Извлечь ID альбома из TrackShort, если он указан."""
    if isinstance(item, Track) or item.album_id is None or item.album_id == "":
        return None
    return str(item.album_id)


class _TrackLookup:
    """Индекс батча треков для поиска по изданию `(track_id, album_id)` или `track_id`."""

    def __init__(self, tracks: Iterable[Track]):
        self._by_edition: dict[tuple[str, str], Track] = {}
        self._by_id: dict[str, Track] = {}
        for track in tracks:
            if not isinstance(track, Track):
                continue
            track_id = str(track.id)
            self._by_id.setdefault(track_id, track)
            for album in track.albums or []:
                if album.id is not None:
                    self._by_edition.setdefault((track_id, str(album.id)), track)

    def find(self, item: TrackShort) -> Track | None:
        """Найти трек с приоритетом точного издания `(track_id, album_id)`."""
        track_id = str(item.id)
        album_id = _entry_album_id(item)
        if album_id is not None and (track_id, album_id) in self._by_edition:
            return self._by_edition[(track_id, album_id)]
        return self._by_id.get(track_id)


class YandexProvider:
    """Единая точка обращений к API Яндекс Музыки на моделях yandex-music."""

    def __init__(self, client: Client, *, batch_size: int = _DEFAULT_BATCH_SIZE):
        """Создать провайдер поверх клиента `yandex-music`.

        :param client: Инициализированный клиент `yandex_music.Client`.
        :param batch_size: Максимальный размер окна при пакетной дозагрузке треков плейлиста.
        :raises ValueError: `batch_size` меньше 1.
        """
        if batch_size < 1:
            raise ValueError("Размер пакета должен быть положительным")
        self.client = client
        self.batch_size = batch_size

    @classmethod
    def from_token(cls, token: str, *, batch_size: int = _DEFAULT_BATCH_SIZE) -> YandexProvider:
        """Авторизоваться по токену и создать провайдер.

        :param token: OAuth-токен Яндекс Музыки.
        :param batch_size: Размер батча при дозагрузке треков плейлиста.
        """
        logger.debug("Авторизация в Яндекс Музыке")
        provider = cls(Client(token).init(), batch_size=batch_size)
        logger.info("Авторизация в Яндекс Музыке выполнена")
        return provider

    @staticmethod
    def _require_available(value: object, model: type[Model], label: str) -> Model:
        """Проверить тип и доступность объекта, возвращённого API."""
        if not isinstance(value, model):
            raise ResourceError(label, "не найден")
        if value.available is False:
            raise ResourceError(label, "недоступен")
        return value

    def track(self, track_id: str | Source) -> Track:
        source = track_id if isinstance(track_id, Source) else Source.parse(track_id)
        identifier = source.track_identifier
        logger.debug("Получение трека %s", identifier)
        tracks = self.client.tracks([identifier])
        return self._require_available(tracks[0] if tracks else None, Track, f"Трек {identifier}")

    def album_tracks(self, album_id: str) -> list[Track]:
        """Вернуть треки альбома в порядке дисков и позиций."""
        logger.debug("Получение треков альбома %s", album_id)
        album = self._require_available(self.client.albums_with_tracks(album_id), Album, "Альбом")
        if album.volumes is None:
            raise ValueError("API не вернул треки альбома")
        return [track for volume in album.volumes for track in volume]

    def playlist(self, user: str, kind: int) -> Playlist:
        logger.debug("Получение плейлиста по владельцу и ID")
        return self._require_available(
            self.client.users_playlists(kind, user_id=user), Playlist, "Плейлист"
        )

    def playlist_by_key(self, playlist_key: str) -> Playlist:
        logger.debug("Получение плейлиста по ключу")
        return self._require_available(self.client.playlist(playlist_key), Playlist, "Плейлист")

    def get_download_info(self, track: Track) -> list[DownloadInfo]:
        """Получить доступные варианты скачивания аудио для трека."""
        return list(track.get_download_info())

    def get_direct_link(self, info: DownloadInfo) -> str:
        """Получить прямую ссылку на аудиофайл."""
        return info.get_direct_link()

    def download_cover(self, track: Track, *, size: str = "400x400") -> bytes | None:
        """Скачать байты обложки трека, если она указана."""
        if not track.cover_uri:
            return None
        return track.download_cover_bytes(size=size)

    def fetch_lyrics(self, track: Track) -> str | None:
        """Получить текст песни, если он доступен для трека."""
        if not (track.lyrics_info and track.lyrics_info.has_available_text_lyrics):
            return None
        track_lyrics = track.get_lyrics(format_="TEXT")
        return track_lyrics.fetch_lyrics() if track_lyrics else None

    def resolve_source(self, source: Source | str) -> Iterator[PlaylistEntry]:
        """Разрешить источник по `kind`, сохранив порядок, альбомы и ошибки плейлиста.

        Для `track`, `album_track` и `playlist_track` возвращается один трек;
        для `album` и `playlist` — все записи в исходном порядке. Ошибки
        отдельных записей плейлиста возвращаются в `PlaylistEntry.error`,
        ошибки получения самого источника выбрасываются вызывающему коду.

        :param source: Разобранный `Source` или строка для `Source.parse()`.
        """
        if isinstance(source, str):
            source = Source.parse(source)
        logger.debug("Получение записей источника: тип=%s", source.kind)
        match source.kind:
            case "track" | "album_track" | "playlist_track":
                tracks: Sequence[Track] = (self.track(source),)
            case "album":
                tracks = self.album_tracks(source.album_id)
            case "playlist":
                playlist = (
                    self.playlist_by_key(source.playlist_key)
                    if source.playlist_key is not None
                    else self.playlist(source.user_id, source.playlist_id)
                )
                yield from self.resolve_playlist(playlist)
                return

        for index, track in enumerate(tracks):
            yield PlaylistEntry(index, str(track.id), album_id=source.album_id, track=track)

    def _playlist_items(self, playlist: Playlist) -> list[Track | TrackShort]:
        if playlist.tracks is not None:
            return list(playlist.tracks)
        if playlist.playlist_uuid:
            # У плейлиста с ключом может не быть владельца/kind для fetch_tracks().
            refreshed = self.playlist_by_key(playlist.playlist_uuid)
            if refreshed.tracks is None:
                raise ValueError("API не вернул список треков плейлиста")
            return list(refreshed.tracks)
        return list(playlist.fetch_tracks() or [])

    def _fetch_missing_individually(
        self, missing: Sequence[tuple[int, TrackShort]]
    ) -> dict[int, tuple[Track | None, Exception | None]]:
        results: dict[int, tuple[Track | None, Exception | None]] = {}
        for offset, item in missing:
            track_id = str(item.id)
            try:
                tracks = self.client.tracks([item.track_id])
                track = self._require_available(
                    tracks[0] if tracks else None, Track, f"Трек {track_id}"
                )
            except (YandexMusicError, ValueError) as error:
                results[offset] = (None, error)
            else:
                results[offset] = (track, None)
        return results

    def _fetch_missing_batch(
        self, missing: Sequence[tuple[int, TrackShort]]
    ) -> dict[int, tuple[Track | None, Exception | None]]:
        """Загрузить недостающие треки окна одним запросом с fallback при BadRequestError."""
        identifiers = [item.track_id for _, item in missing]
        try:
            fetched = self.client.tracks(identifiers)
        except BadRequestError as error:
            if len(missing) == 1:
                return {missing[0][0]: (None, error)}
            return self._fetch_missing_individually(missing)
        except YandexMusicError as error:
            return {offset: (None, error) for offset, _ in missing}

        lookup = _TrackLookup(fetched or [])
        results: dict[int, tuple[Track | None, Exception | None]] = {}
        for offset, item in missing:
            candidate = lookup.find(item)
            try:
                validated = self._require_available(candidate, Track, f"Трек {item.id}")
            except ValueError as error:
                results[offset] = (None, error)
            else:
                results[offset] = (validated, None)
        return results

    def _resolve_entry(
        self,
        index: int,
        item: Track | TrackShort,
        prefetched: tuple[Track | None, Exception | None] | None,
    ) -> PlaylistEntry:
        identifier = str(item.id)
        album_id = _entry_album_id(item)
        if prefetched is not None:
            track, error = prefetched
        else:
            candidate = item if isinstance(item, Track) else item.track
            try:
                track = self._require_available(candidate, Track, f"Трек {identifier}")
                error = None
            except (YandexMusicError, ValueError) as item_error:
                track, error = None, item_error
        if error is not None:
            logger.debug("Не удалось получить трек %s: %s", identifier, type(error).__name__)
            return PlaylistEntry(index, identifier, album_id=album_id, error=error)
        return PlaylistEntry(index, identifier, album_id=album_id, track=track)

    def resolve_playlist(self, playlist: Playlist) -> Iterator[PlaylistEntry]:
        """Сохраняет порядок, выбранные альбомы и ошибки отдельных записей."""
        entries = self._playlist_items(playlist)
        index = 0
        for window in _iter_batches(entries, self.batch_size):
            missing = [
                (offset, item)
                for offset, item in enumerate(window)
                if not isinstance(item, Track) and item.track is None
            ]
            fetched = self._fetch_missing_batch(missing) if missing else {}
            for offset, item in enumerate(window):
                yield self._resolve_entry(index, item, fetched.get(offset))
                index += 1
