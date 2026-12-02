"""Провайдер Яндекс Музыки над моделями yandex-music."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator, Sequence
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


def _require_available(value: object, model: type[Model], label: str) -> Model:
    """Проверить тип и доступность объекта, возвращённого API."""
    if not isinstance(value, model):
        raise ResourceError(label, "не найден")
    if value.available is False:
        raise ResourceError(label, "недоступен")
    return value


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


class _EntryResolver:
    """Разбирает списки треков и плейлисты в поток `PlaylistEntry` с изоляцией ошибок."""

    def __init__(
        self,
        client: Client,
        batch_size: int,
        fetch_playlist_by_key: Callable[[str], Playlist],
    ):
        self._client = client
        self._batch_size = batch_size
        self._fetch_playlist_by_key = fetch_playlist_by_key

    def resolve_tracks(
        self, tracks: Sequence[Track], album_id: str | None
    ) -> Iterator[PlaylistEntry]:
        """Проверить доступность последовательности треков и собрать `PlaylistEntry`."""
        for index, track in enumerate(tracks):
            yield self._build_entry(index, str(track.id), album_id, track)

    def resolve_playlist(self, playlist: Playlist) -> Iterator[PlaylistEntry]:
        """Сохранить порядок, выбранные альбомы и ошибки отдельных записей плейлиста."""
        items = self._playlist_items(playlist)
        index = 0
        for window in _iter_batches(items, self._batch_size):
            missing = [
                item for item in window if not isinstance(item, Track) and item.track is None
            ]
            fetched = self._fetch_tracks(missing)
            for item in window:
                yield self._make_entry(index, item, fetched)
                index += 1

    def _playlist_items(self, playlist: Playlist) -> list[Track | TrackShort]:
        if playlist.tracks is not None:
            return list(playlist.tracks)
        if playlist.playlist_uuid:
            # У плейлиста с ключом может не быть владельца/kind для fetch_tracks().
            refreshed = self._fetch_playlist_by_key(playlist.playlist_uuid)
            if refreshed.tracks is None:
                raise ValueError("API не вернул список треков плейлиста")
            return list(refreshed.tracks)
        return list(playlist.fetch_tracks() or [])

    def _fetch_tracks_one_by_one(
        self, shorts: Sequence[TrackShort]
    ) -> dict[str, Track | Exception]:
        """Запасная поштучная загрузка, чтобы один битый ID не уронил всё окно."""
        fetched: dict[str, Track | Exception] = {}
        for item in shorts:
            try:
                tracks = self._client.tracks([item.track_id])
            except YandexMusicError as error:
                fetched[item.track_id] = error
            else:
                if tracks:
                    fetched[item.track_id] = tracks[0]
        return fetched

    def _fetch_tracks(self, shorts: Sequence[TrackShort]) -> dict[str, Track | Exception]:
        """Догрузить недостающие треки окна одним запросом; при `BadRequestError` — по одному."""
        if not shorts:
            return {}
        try:
            tracks = self._client.tracks([item.track_id for item in shorts])
        except BadRequestError as error:
            if len(shorts) == 1:
                return {shorts[0].track_id: error}
            return self._fetch_tracks_one_by_one(shorts)
        except YandexMusicError as error:
            return {item.track_id: error for item in shorts}

        lookup = _TrackLookup(tracks or [])
        fetched: dict[str, Track | Exception] = {}
        for item in shorts:
            found = lookup.find(item)
            if found is not None:
                fetched[item.track_id] = found
        return fetched

    @staticmethod
    def _build_entry(
        index: int,
        identifier: str,
        album_id: str | None,
        raw: object,
    ) -> PlaylistEntry:
        try:
            if isinstance(raw, Exception):
                raise raw
            track = _require_available(raw, Track, f"Трек {identifier}")
        except (YandexMusicError, ValueError) as error:
            logger.debug("Не удалось получить трек %s: %s", identifier, type(error).__name__)
            return PlaylistEntry(index, identifier, album_id=album_id, error=error)
        return PlaylistEntry(index, identifier, album_id=album_id, track=track)

    def _make_entry(
        self,
        index: int,
        item: Track | TrackShort,
        fetched: dict[str, Track | Exception],
    ) -> PlaylistEntry:
        if isinstance(item, Track):
            raw: object = item
        elif item.track is not None:
            raw = item.track
        else:
            raw = fetched.get(item.track_id)
        return self._build_entry(index, str(item.id), _entry_album_id(item), raw)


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
        self._resolver = _EntryResolver(client, batch_size, self.playlist_by_key)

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

    def track(self, track_id: str | Source) -> Track:
        source = track_id if isinstance(track_id, Source) else Source.parse(track_id)
        identifier = source.track_identifier
        logger.debug("Получение трека %s", identifier)
        tracks = self.client.tracks([identifier])
        return _require_available(tracks[0] if tracks else None, Track, f"Трек {identifier}")

    def album_tracks(self, album_id: str) -> list[Track]:
        """Вернуть треки альбома в порядке дисков и позиций."""
        logger.debug("Получение треков альбома %s", album_id)
        album = _require_available(self.client.albums_with_tracks(album_id), Album, "Альбом")
        if album.volumes is None:
            raise ValueError("API не вернул треки альбома")
        return [track for volume in album.volumes for track in volume]

    def playlist(self, user: str, kind: int) -> Playlist:
        logger.debug("Получение плейлиста по владельцу и ID")
        return _require_available(
            self.client.users_playlists(kind, user_id=user), Playlist, "Плейлист"
        )

    def playlist_by_key(self, playlist_key: str) -> Playlist:
        logger.debug("Получение плейлиста по ключу")
        return _require_available(self.client.playlist(playlist_key), Playlist, "Плейлист")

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
        отдельных записей возвращаются в `PlaylistEntry.error`, ошибки получения
        самого источника выбрасываются вызывающему коду.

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

        yield from self._resolver.resolve_tracks(tracks, source.album_id)

    def resolve_playlist(self, playlist: Playlist) -> Iterator[PlaylistEntry]:
        """Сохранить порядок, выбранные альбомы и ошибки отдельных записей плейлиста."""
        return self._resolver.resolve_playlist(playlist)
