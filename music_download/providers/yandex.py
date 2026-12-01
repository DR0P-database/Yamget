import logging
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal, TypeVar

from yandex_music import Album, Client, Playlist, Track, TrackShort
from yandex_music.exceptions import BadRequestError, YandexMusicError

from music_download.sources import Source

logger = logging.getLogger(__name__)
_TRACK_BATCH_SIZE = 100


Model = TypeVar("Model", Track, Album, Playlist)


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


class YandexProvider:
    """Тонкий провайдер над моделями и методами yandex-music."""

    def __init__(self, client: Client):
        self.client = client

    @classmethod
    def from_token(cls, token: str) -> "YandexProvider":
        logger.debug("Авторизация в Яндекс Музыке")
        provider = cls(Client(token).init())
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
        match source.kind:
            case "track" | "playlist_track":
                identifier = source.track_id
            case "album_track":
                identifier = f"{source.track_id}:{source.album_id}"
            case _:
                raise ValueError("Ожидается ID трека или ссылка на трек")
        logger.debug("Получение трека %s", identifier)
        tracks = self.client.tracks([identifier])
        return self._require_available(tracks[0] if tracks else None, Track, f"Трек {identifier}")

    def album_tracks(self, album_id: str) -> list[Track]:
        """Возвращает треки альбома в порядке дисков и позиций."""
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

    def resolve_source(self, source: Source | str) -> Iterator[PlaylistEntry]:
        """Разрешить источник по kind, сохранив порядок и ошибки плейлиста.

        Args:
            source: Разобранный Source или строка для Source.parse(). Для
                track, album_track и playlist_track возвращается один трек;
                для album и playlist — все записи в исходном порядке.

        Ошибки отдельных записей плейлиста возвращаются в PlaylistEntry.error.
        Ошибки получения самого источника выбрасываются вызывающему коду.
        """
        if isinstance(source, str):
            source = Source.parse(source)
        logger.debug("Получение записей источника: тип=%s", source.kind)
        match source.kind:
            case "track" | "album_track" | "playlist_track":
                tracks = (self.track(source),)
            case "album":
                tracks = self.album_tracks(source.album_id)
            case "playlist":
                if source.playlist_key is not None:
                    playlist = self.playlist_by_key(source.playlist_key)
                else:
                    playlist = self.playlist(source.user_id, source.playlist_id)
                yield from self.resolve_playlist(playlist)
                return

        yield from (
            PlaylistEntry(index, str(track.id), album_id=source.album_id, track=track)
            for index, track in enumerate(tracks)
        )

    @staticmethod
    def _entry_album_id(item: Track | TrackShort) -> str | None:
        if isinstance(item, Track):
            return None
        if item.album_id is None or item.album_id == "":
            return None
        return str(item.album_id)

    def _fetch_tracks_window(
        self, missing: list[tuple[int, TrackShort]]
    ) -> dict[int, tuple[Track | None, Exception | None]]:
        """Загрузить недостающие треки окна одним батчевым запросом к API."""
        identifiers = [item.track_id for _, item in missing]
        try:
            fetched = self.client.tracks(identifiers)
        except BadRequestError as error:
            if len(missing) == 1:
                return {missing[0][0]: (None, error)}
            results: dict[int, tuple[Track | None, Exception | None]] = {}
            for offset, item in missing:
                tid = str(item.id)
                try:
                    tracks = self.client.tracks([item.track_id])
                    track = self._require_available(
                        tracks[0] if tracks else None, Track, f"Трек {tid}"
                    )
                except (YandexMusicError, ValueError) as item_error:
                    results[offset] = (None, item_error)
                else:
                    results[offset] = (track, None)
            return results
        except YandexMusicError as error:
            return {offset: (None, error) for offset, _ in missing}

        by_edition: dict[tuple[str, str], Track] = {}
        by_id: dict[str, Track] = {}
        for track in fetched or []:
            if not isinstance(track, Track):
                continue
            tid = str(track.id)
            by_id.setdefault(tid, track)
            for album in track.albums or []:
                if album.id is not None:
                    by_edition.setdefault((tid, str(album.id)), track)

        results = {}
        for offset, item in missing:
            tid = str(item.id)
            album_id = self._entry_album_id(item)
            track = by_edition.get((tid, album_id)) if album_id is not None else None
            if track is None:
                track = by_id.get(tid)
            try:
                validated = self._require_available(track, Track, f"Трек {tid}")
            except ValueError as error:
                results[offset] = (None, error)
            else:
                results[offset] = (validated, None)
        return results

    def resolve_playlist(self, playlist: Playlist) -> Iterator[PlaylistEntry]:
        """Сохраняет порядок и ошибки отдельных записей вместо их потери."""
        if playlist.tracks is not None:
            items = playlist.tracks
        elif playlist.playlist_uuid:
            # У плейлиста с ключом может не быть владельца/kind для fetch_tracks().
            refreshed = self.playlist_by_key(playlist.playlist_uuid)
            if refreshed.tracks is None:
                raise ValueError("API не вернул список треков плейлиста")
            items = refreshed.tracks
        else:
            items = playlist.fetch_tracks()
        entries = list(items or [])
        for start in range(0, len(entries), _TRACK_BATCH_SIZE):
            window = entries[start : start + _TRACK_BATCH_SIZE]
            missing = [
                (offset, item)
                for offset, item in enumerate(window)
                if not isinstance(item, Track) and item.track is None
            ]
            fetched = self._fetch_tracks_window(missing) if missing else {}
            for offset, item in enumerate(window):
                index = start + offset
                identifier = str(item.id)
                album_id = self._entry_album_id(item)
                if offset in fetched:
                    track, error = fetched[offset]
                else:
                    try:
                        candidate = item if isinstance(item, Track) else item.track
                        track = self._require_available(candidate, Track, f"Трек {identifier}")
                        error = None
                    except (YandexMusicError, ValueError) as item_error:
                        track = None
                        error = item_error
                if error is not None:
                    logger.debug(
                        "Не удалось получить трек %s: %s", identifier, type(error).__name__
                    )
                    yield PlaylistEntry(index, identifier, album_id=album_id, error=error)
                else:
                    yield PlaylistEntry(index, identifier, album_id=album_id, track=track)
