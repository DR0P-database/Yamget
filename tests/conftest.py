"""Общие фабрики, минимальный MP3 и поведенческие DI-фейки для тестов."""

from __future__ import annotations

import json
import subprocess
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace, TracebackType
from typing import Any, Self

from mutagen.id3 import ID3, WOAF
from yandex_music import Album, Artist, DownloadInfo, Playlist, Track, TrackPosition

from music_download.providers.yandex import PlaylistEntry
from music_download.sources import Source

# Минимальный валидный 2-кадровый MP3 (MPEG1 Layer 3, 128 kbps, 44.1 kHz).
MINIMAL_MP3 = (b"\xff\xfb\x90\x00" + b"\x00" * 413) * 2
MINIMAL_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
MINIMAL_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 16


def make_album(
    album_id: int | None = 42,
    *,
    title: str = "Album",
    year: int | None = 2024,
    release_date: str | None = None,
    genre: str | None = None,
    artists: list[Artist] | None = None,
    track_index: int | None = 3,
    disc: int | None = 1,
    volumes: list[list[Track]] | None = None,
    available: bool | None = True,
    version: str | None = None,
) -> Album:
    position = (
        TrackPosition(index=track_index, volume=disc)
        if track_index is not None or disc is not None
        else None
    )
    return Album(
        id=album_id,
        title=title,
        year=year,
        release_date=release_date,
        genre=genre,
        artists=artists or [],
        track_position=position,
        volumes=volumes,
        available=available,
        version=version,
    )


def make_download_info(
    *,
    codec: str = "mp3",
    bitrate: int = 320,
    direct_link: str = "https://host/audio.mp3",
) -> DownloadInfo:
    info = SimpleNamespace(
        codec=codec,
        bitrate_in_kbps=bitrate,
        get_direct_link=lambda: direct_link,
    )
    return info  # type: ignore[return-value]


def make_track(
    track_id: str = "123",
    *,
    title: str = "Song",
    artist: str | None = "Artist",
    artists: list[Artist] | None = None,
    albums: list[Album] | None = None,
    available: bool | None = True,
    version: str | None = None,
    cover_uri: str | None = None,
    cover_bytes: bytes | Exception | None = None,
    lyrics: str | Exception | None = None,
    has_lyrics: bool | None = None,
    download_infos: list[Any] | None = None,
) -> Track:
    resolved_artists = (
        artists
        if artists is not None
        else ([Artist(id=1, name=artist)] if artist is not None else [])
    )
    track = Track(
        id=track_id,
        title=title,
        artists=resolved_artists,
        albums=albums if albums is not None else [],
        available=available,
        version=version,
        cover_uri=cover_uri,
    )
    infos = download_infos if download_infos is not None else [make_download_info()]
    track.get_download_info = lambda *args, **kwargs: list(infos)  # type: ignore[method-assign]

    if cover_bytes is not None:
        if isinstance(cover_bytes, Exception):
            error = cover_bytes

            def _fail_cover(*args, **kwargs):
                raise error

            track.download_cover_bytes = _fail_cover  # type: ignore[method-assign]
        else:
            data = cover_bytes
            track.download_cover_bytes = lambda *args, **kwargs: data  # type: ignore[method-assign]

    lyrics_available = has_lyrics if has_lyrics is not None else (lyrics is not None)
    if lyrics_available:
        track.lyrics_info = SimpleNamespace(has_available_text_lyrics=True)  # type: ignore[assignment]
        if isinstance(lyrics, Exception):
            error = lyrics

            def _fail_lyrics(*args, **kwargs):
                raise error

            track.get_lyrics = _fail_lyrics  # type: ignore[method-assign]
        else:
            text = lyrics
            track.get_lyrics = lambda *args, **kwargs: SimpleNamespace(  # type: ignore[method-assign]
                fetch_lyrics=lambda: text
            )
    else:
        track.lyrics_info = None

    return track


def write_tagged_mp3(
    path: Path,
    track_id: str | None = "1",
    album_id: str | None = "42",
    *,
    payload: bytes = MINIMAL_MP3,
) -> Path:
    """Создать реальный MP3-файл с опциональным WOAF-тегом."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    if track_id is not None:
        tags = ID3()
        url = (
            f"https://music.yandex.ru/album/{album_id}/track/{track_id}"
            if album_id is not None
            else f"https://music.yandex.ru/track/{track_id}"
        )
        tags.add(WOAF(url=url))
        tags.save(path)
    return path


class FakeYandexClient:
    """Поведенческий фейк yandex_music.Client для тестирования провайдера."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.tracks_handler: Callable[[list[str]], list[Track]] = lambda ids: []
        self.album_handler: Callable[[str], Album | None] = lambda album_id: None
        self.playlist_handler: Callable[[str], Playlist | None] = lambda key: None
        self.users_playlist_handler: Callable[[int, str | None], Playlist | None] = (
            lambda kind, user_id: None
        )

    def tracks(self, track_ids: list[str], *args: Any, **kwargs: Any) -> list[Track]:
        self.calls.append(("tracks", (list(track_ids),), kwargs))
        return self.tracks_handler(list(track_ids))

    def albums_with_tracks(self, album_id: str, *args: Any, **kwargs: Any) -> Album | None:
        self.calls.append(("albums_with_tracks", (album_id,), kwargs))
        return self.album_handler(album_id)

    def playlist(self, playlist_key: str, *args: Any, **kwargs: Any) -> Playlist | None:
        self.calls.append(("playlist", (playlist_key,), kwargs))
        return self.playlist_handler(playlist_key)

    def users_playlists(
        self, kind: int, user_id: str | None = None, *args: Any, **kwargs: Any
    ) -> Playlist | None:
        self.calls.append(("users_playlists", (kind,), {"user_id": user_id, **kwargs}))
        return self.users_playlist_handler(kind, user_id)


class FakeProvider:
    """Чистый DI-фейк провайдера без сетевых методов на моделях Track."""

    def __init__(
        self,
        *,
        entries: list[PlaylistEntry] | None = None,
        download_infos: list[Any] | None = None,
        direct_link: str = "https://host/audio.mp3",
        cover: bytes | Exception | None = None,
        lyrics: str | Exception | None = None,
    ) -> None:
        self.entries = entries if entries is not None else []
        self.download_infos = (
            download_infos if download_infos is not None else [make_download_info()]
        )
        self.direct_link = direct_link
        self.cover = cover
        self.lyrics = lyrics
        self.calls: list[str] = []

    def resolve_source(self, source: Source | str) -> Iterator[PlaylistEntry]:
        self.calls.append("resolve_source")
        yield from self.entries

    def get_download_info(self, track: Track) -> list[DownloadInfo]:
        self.calls.append("get_download_info")
        return list(self.download_infos)

    def get_direct_link(self, info: DownloadInfo) -> str:
        self.calls.append("get_direct_link")
        if hasattr(info, "get_direct_link"):
            return info.get_direct_link()
        return self.direct_link

    def download_cover(self, track: Track, *, size: str = "400x400") -> bytes | None:
        self.calls.append("download_cover")
        if isinstance(self.cover, Exception):
            raise self.cover
        return self.cover

    def fetch_lyrics(self, track: Track) -> str | None:
        self.calls.append("fetch_lyrics")
        if isinstance(self.lyrics, Exception):
            raise self.lyrics
        return self.lyrics


@dataclass
class FakeEngine:
    """Поведенческий фейк движка загрузки, пишущий валидный MP3 в целевой путь."""

    payload: bytes = MINIMAL_MP3
    on_download: Callable[[str, Path, Any], None] | None = None
    downloads: list[tuple[str, Path]] = field(default_factory=list)
    paused: list[str] = field(default_factory=list)
    resumed: list[str] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)
    entered: int = 0
    exited: int = 0
    available_error: Exception | None = None

    def check_available(self) -> None:
        if self.available_error is not None:
            raise self.available_error

    def __enter__(self) -> Self:
        self.entered += 1
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.exited += 1

    def download(
        self,
        url: str,
        target: Path,
        on_progress: Callable[[Any], None] | None = None,
    ) -> None:
        self.downloads.append((url, target))
        if self.on_download is not None:
            self.on_download(url, target, on_progress)
            return
        target.write_bytes(self.payload)

    def pause(self, gid: str) -> None:
        self.paused.append(gid)

    def resume(self, gid: str) -> None:
        self.resumed.append(gid)

    def cancel(self, gid: str) -> None:
        self.cancelled.append(gid)


class _ReusableHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True


class FakeAria2Process:
    """Фейковый процесс aria2c с настоящим локальным HTTP JSON-RPC сервером."""

    def __init__(
        self,
        command: list[str],
        rpc_handler: Callable[[str, list[Any]], Any] | None = None,
        *,
        exit_immediately: int | None = None,
        offline: bool = False,
        hang_on_wait: bool = False,
    ) -> None:
        self.command = list(command)
        self.rpc_calls: list[tuple[str, list[Any]]] = []
        self.terminated = False
        self.killed = False
        self.wait_calls = 0
        self._hang_on_wait = hang_on_wait
        self._returncode: int | None = exit_immediately
        self._server: _ReusableHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._rpc_handler = rpc_handler

        conf_arg = next(arg for arg in command if arg.startswith("--conf-path="))
        port_arg = next(arg for arg in command if arg.startswith("--rpc-listen-port="))
        self.config_path = Path(conf_arg.split("=", 1)[1])
        self.config_mode = self.config_path.stat().st_mode & 0o777
        self.config_text = self.config_path.read_text(encoding="utf-8")
        self.secret = self.config_text.strip().removeprefix("rpc-secret=")
        self.port = int(port_arg.split("=", 1)[1])

        if exit_immediately is None and not offline:
            self._start_server()

    def _start_server(self) -> None:
        process = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                method = payload["method"].removeprefix("aria2.")
                params = payload["params"]
                req_id = payload["id"]

                if not params or params[0] != f"token:{process.secret}":
                    body = {"id": req_id, "error": {"code": 1, "message": "Unauthorized"}}
                else:
                    call_params = params[1:]
                    process.rpc_calls.append((method, call_params))
                    body = process._dispatch(req_id, method, call_params)

                encoded = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self._server = _ReusableHTTPServer(("127.0.0.1", self.port), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self._thread.start()

    def _dispatch(self, req_id: str, method: str, params: list[Any]) -> dict[str, Any]:
        if method == "getVersion":
            return {"id": req_id, "result": {"version": "1.37.0"}}
        if method == "forceShutdown":
            if not self._hang_on_wait:
                self._returncode = 0
            return {"id": req_id, "result": "OK"}
        if self._rpc_handler is not None:
            response = self._rpc_handler(method, params)
            if isinstance(response, dict) and ("error" in response or "raw" in response):
                if "raw" in response:
                    return response["raw"]
                return {"id": req_id, "error": response["error"]}
            return {"id": req_id, "result": response}
        return {"id": req_id, "result": "OK"}

    def _stop_server(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def poll(self) -> int | None:
        return self._returncode

    def terminate(self) -> None:
        self.terminated = True
        if not self._hang_on_wait:
            self._returncode = -15
        self._stop_server()

    def kill(self) -> None:
        self.killed = True
        self._returncode = -9
        self._stop_server()

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls += 1
        if self._hang_on_wait and not self.killed:
            raise subprocess.TimeoutExpired(self.command[0], timeout or 0)
        self._stop_server()
        if self._returncode is None:
            self._returncode = 0
        return self._returncode
