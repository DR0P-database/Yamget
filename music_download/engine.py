"""Управление процессом aria2 и его локальным JSON-RPC."""

from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any, Protocol, Self
from urllib.error import URLError
from urllib.parse import urlparse
from urllib.request import ProxyHandler, Request, build_opener

logger = logging.getLogger(__name__)
_TERMINAL_STATUSES = frozenset({"complete", "error", "removed"})


class Aria2Error(OSError):
    """Санитизированная ошибка процесса, транспорта или RPC aria2."""

    def __init__(self, message: str, *, error_code: int | None = None):
        self.error_code = error_code
        super().__init__(message)


class DownloadCancelled(Exception):
    pass


@dataclass(frozen=True)
class DownloadProgress:
    gid: str
    status: str
    completed_bytes: int
    total_bytes: int | None
    bytes_per_second: int
    error_code: int | None = None


class _Aria2RpcClient:
    """Локальный HTTP JSON-RPC клиент для aria2 в обход системного прокси."""

    def __init__(self, endpoint: str, secret: str, default_timeout: float):
        self._endpoint = endpoint
        self._secret = secret
        self._default_timeout = default_timeout
        self._opener = build_opener(ProxyHandler({}))

    def call(self, method: str, *params: Any, timeout: float | None = None) -> Any:
        if method != "tellStatus":
            logger.debug("RPC aria2: %s", method)
        request_id = secrets.token_hex(8)
        payload = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": f"aria2.{method}",
            "params": [f"token:{self._secret}", *params],
        }
        request = Request(
            self._endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        effective_timeout = self._default_timeout if timeout is None else timeout
        try:
            with self._opener.open(request, timeout=effective_timeout) as response:
                result = json.load(response)
        except (OSError, URLError, ValueError):
            raise Aria2Error("Нет связи с RPC aria2") from None
        if not isinstance(result, dict) or result.get("id") != request_id:
            raise Aria2Error("Некорректный ответ RPC aria2")
        if "error" in result:
            # aria2 error messages can contain signed URLs. Never expose them.
            raise Aria2Error(f"RPC aria2 отклонил операцию {method}")
        if "result" not in result:
            raise Aria2Error("В ответе RPC aria2 отсутствует результат")
        return result["result"]


def _reserve_loopback_port() -> int:
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        return int(reservation.getsockname()[1])


def _validate_http_url(url: str) -> None:
    parsed = urlparse(url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or any(char in url for char in "\r\n")
    ):
        raise ValueError("aria2 ожидает корректную HTTP(S)-ссылку")


class ManagedProcess(Protocol):
    """Минимальный контракт дочернего процесса aria2."""

    def poll(self) -> int | None: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...
    def wait(self, timeout: float | None = None) -> int: ...


def _launch_subprocess(command: Sequence[str]) -> ManagedProcess:
    """Запустить aria2c как дочерний процесс с отключёнными потоками ввода-вывода."""
    return subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


class Aria2Engine:
    def __init__(
        self,
        executable: str = "aria2c",
        *,
        startup_timeout: float = 10,
        rpc_timeout: float = 2,
        poll_interval: float = 0.2,
        which: Callable[[str], str | None] = shutil.which,
        launcher: Callable[[Sequence[str]], ManagedProcess] = _launch_subprocess,
    ):
        """Создать движок; процесс aria2 запускается отдельно через start().

        :param executable: Имя бинарника `aria2c` в `PATH` или путь к нему.
        :param startup_timeout: Время ожидания готовности RPC после запуска, в секундах.
        :param rpc_timeout: Таймаут отдельного JSON-RPC запроса, в секундах.
        :param poll_interval: Интервал опроса готовности RPC и прогресса загрузки, в секундах.
        :param which: Функция поиска исполняемого файла (по умолчанию `shutil.which`).
        :param launcher: Функция запуска процесса по списку аргументов команды.
        """
        self.executable = executable
        self.startup_timeout = startup_timeout
        self.rpc_timeout = rpc_timeout
        self.poll_interval = poll_interval
        self._which = which
        self._launcher = launcher
        self._process: ManagedProcess | None = None
        self._config: tempfile.TemporaryDirectory[str] | None = None
        self._rpc_client: _Aria2RpcClient | None = None

    def check_available(self) -> None:
        """Проверить наличие исполняемого файла aria2.

        :raises Aria2Error: Исполняемый файл не найден в PATH или по заданному пути.
        """
        logger.debug("Проверка доступности aria2c")
        if self._which(self.executable) is None:
            logger.error("Исполняемый файл aria2c не найден")
            raise Aria2Error("Не найден aria2c. Установите aria2 и добавьте его в PATH")

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def _create_secret_config(self, secret: str) -> Path:
        self._config = tempfile.TemporaryDirectory(prefix="yamget-aria2-")
        config = Path(self._config.name) / "aria2.conf"
        config.touch(mode=0o600)
        config.write_text(f"rpc-secret={secret}\n", encoding="utf-8")
        return config

    def _build_command(self, config: Path, port: int) -> list[str]:
        return [
            self.executable,
            f"--conf-path={config}",
            "--enable-rpc=true",
            "--rpc-listen-all=false",
            "--rpc-allow-origin-all=false",
            f"--rpc-listen-port={port}",
            "--disable-ipv6=true",
            "--daemon=false",
            f"--stop-with-process={os.getpid()}",
            "--max-concurrent-downloads=1",
            "--max-tries=3",
            "--retry-wait=2",
            "--connect-timeout=15",
            "--timeout=60",
            "--summary-interval=0",
            "--console-log-level=error",
            "--download-result=hide",
            "--file-allocation=none",
            "--max-connection-per-server=4",
            "--split=4",
        ]

    def _wait_until_ready(self) -> None:
        deadline = time.monotonic() + self.startup_timeout
        while True:
            remaining = max(0.01, deadline - time.monotonic())
            try:
                self._rpc("getVersion", timeout=min(self.rpc_timeout, remaining))
                logger.info("RPC aria2 готов")
                return
            except Aria2Error:
                if self._process is None or self._process.poll() is not None:
                    raise Aria2Error(
                        "aria2 не запустился: проверьте executable и RPC-порт"
                    ) from None
                if time.monotonic() >= deadline:
                    raise Aria2Error("Истекло время ожидания готовности RPC aria2") from None
                time.sleep(min(self.poll_interval, max(0, deadline - time.monotonic())))

    def start(self) -> None:
        """Запустить aria2 и дождаться готовности локального RPC.

        Повторный вызов для работающего процесса ничего не меняет.

        :raises Aria2Error: aria2 недоступен, завершился или не ответил вовремя.
        :raises OSError: Не удалось выделить порт, создать конфиг или процесс.
        """
        if self._process is not None:
            if self._process.poll() is not None:
                raise Aria2Error("Процесс aria2 завершился")
            return
        logger.info("Запуск процесса aria2")
        self.check_available()
        port = _reserve_loopback_port()
        secret = secrets.token_hex(32)
        config = self._create_secret_config(secret)
        self._rpc_client = _Aria2RpcClient(
            f"http://127.0.0.1:{port}/jsonrpc", secret, self.rpc_timeout
        )
        try:
            self._process = self._launcher(self._build_command(config, port))
            self._wait_until_ready()
        except BaseException:
            self.close()
            raise

    def _rpc(self, method: str, *params: Any, timeout: float | None = None) -> Any:
        """Выполнить авторизованный запрос к локальному RPC aria2.

        :param method: Имя RPC-метода без префикса `aria2.`.
        :param params: Позиционные параметры RPC после токена авторизации.
        :param timeout: Таймаут запроса в секундах; `None` использует `rpc_timeout`.
        :returns: Значение поля `result` из ответа JSON-RPC.
        :raises Aria2Error: Процесс недоступен, запрос отклонён или ответ некорректен.
        """
        if self._process is None or self._process.poll() is not None or self._rpc_client is None:
            raise Aria2Error("Процесс aria2 не запущен или завершился")
        return self._rpc_client.call(method, *params, timeout=timeout)

    def add(self, url: str, target: Path) -> str:
        """Добавить загрузку в работающий движок.

        :param url: Прямая HTTP(S)-ссылка на аудиофайл.
        :param target: Путь файла назначения; передаётся aria2 как абсолютный путь.
        :returns: GID, назначенный загрузке aria2.
        :raises ValueError: Ссылка некорректна или использует другую схему.
        :raises Aria2Error: Ошибка RPC или отсутствие GID в ответе.
        """
        _validate_http_url(url)
        resolved = target.resolve()
        gid = self._rpc(
            "addUri",
            [url],
            {
                "dir": str(resolved.parent),
                "out": resolved.name,
                "allow-overwrite": "true",
                "auto-file-renaming": "false",
                "continue": "false",
            },
        )
        if not isinstance(gid, str) or not gid:
            raise Aria2Error("aria2 не вернул GID загрузки")
        logger.debug("Передача добавлена: gid=%s", gid)
        return gid

    def status(self, gid: str) -> DownloadProgress:
        """Получить текущее состояние загрузки.

        :param gid: Идентификатор загрузки aria2.
        :returns: Статус, загруженные/общие байты и скорость в байтах в секунду.
            Неизвестный или нулевой общий размер представлен как `None`.
        :raises Aria2Error: Ошибка RPC или некорректные данные прогресса.
        """
        data = self._rpc(
            "tellStatus",
            gid,
            ["status", "completedLength", "totalLength", "downloadSpeed", "errorCode"],
        )
        try:
            raw_error_code = data.get("errorCode")
            error_code = int(raw_error_code) if raw_error_code not in (None, "", "0", 0) else None
            return DownloadProgress(
                gid,
                data["status"],
                int(data["completedLength"]),
                int(data["totalLength"]) or None,
                int(data["downloadSpeed"]),
                error_code=error_code,
            )
        except (KeyError, TypeError, ValueError):
            raise Aria2Error("Некорректное состояние загрузки aria2") from None

    def pause(self, gid: str) -> None:
        """Запросить принудительную паузу загрузки.

        :param gid: Идентификатор загрузки aria2.
        :raises Aria2Error: RPC недоступен или операция отклонена.
        """
        logger.debug("Пауза передачи: gid=%s", gid)
        self._rpc("forcePause", gid)

    def resume(self, gid: str) -> None:
        """Запросить продолжение приостановленной загрузки.

        :param gid: Идентификатор приостановленной загрузки aria2.
        :raises Aria2Error: RPC недоступен или операция отклонена.
        """
        logger.debug("Продолжение передачи: gid=%s", gid)
        self._rpc("unpause", gid)

    def cancel(self, gid: str) -> None:
        """Запросить принудительное удаление загрузки из aria2.

        :param gid: Идентификатор загрузки aria2.
        :raises Aria2Error: RPC недоступен или операция отклонена.
        """
        logger.debug("Отмена передачи: gid=%s", gid)
        self._rpc("forceRemove", gid)

    def _poll_until_terminal(
        self,
        gid: str,
        on_progress: Callable[[DownloadProgress], None] | None,
    ) -> DownloadProgress:
        """Опрашивать `tellStatus` с интервалом `poll_interval` до конечного статуса.

        Внешние команды (`pause`, `resume`, `cancel`) меняют состояние внутри aria2
        через отдельные RPC-вызовы; этот цикл наблюдает за результатом или прерывается
        исключением из `on_progress` (например `DownloadCancelled` или `KeyboardInterrupt`).
        """
        while True:
            progress = self.status(gid)
            if on_progress is not None:
                on_progress(progress)
            if progress.status in _TERMINAL_STATUSES:
                return progress
            time.sleep(self.poll_interval)

    def _cleanup_transfer(self, gid: str, terminal: bool) -> None:
        """Отменить незавершённую передачу и удалить запись о ней из памяти aria2.

        :param gid: Идентификатор загрузки aria2.
        :param terminal: `True`, если передача уже достигла конечного статуса.
        """
        try:
            if not terminal:
                current = self.status(gid)
                if current.status not in _TERMINAL_STATUSES:
                    self.cancel(gid)
            self._rpc("removeDownloadResult", gid)  # Не удаляет из ОС
        except Aria2Error:
            # Stop the writer before the service deletes a temporary file.
            if not terminal:
                self.close()

    def download(
        self,
        url: str,
        target: Path,
        on_progress: Callable[[DownloadProgress], None] | None = None,
    ) -> None:
        """Скачать файл и опрашивать прогресс до завершения.

        Движок должен быть запущен заранее. При выходе незавершённая передача
        отменяется, а результат удаляется из памяти aria2.

        :param url: Прямая HTTP(S)-ссылка.
        :param target: Путь файла назначения.
        :param on_progress: Callback с `DownloadProgress` при каждом опросе,
            включая конечный статус. Исключения callback передаются наружу.
        :raises DownloadCancelled: aria2 сообщил об удалении загрузки или callback отменил её.
        :raises Aria2Error: Ошибка RPC, передачи или отсутствие непустого файла.
        :raises OSError: Ошибка проверки файла назначения.
        """
        gid = self.add(url, target)
        terminal = False
        try:
            progress = self._poll_until_terminal(gid, on_progress)
            terminal = True
            logger.debug(
                "Передача завершена: gid=%s, статус=%s, байт=%d, код_ошибки=%s",
                gid,
                progress.status,
                progress.completed_bytes,
                progress.error_code,
            )
            if progress.status == "removed":
                raise DownloadCancelled("Загрузка отменена")
            if progress.status == "error":
                if progress.error_code is not None:
                    raise Aria2Error(
                        f"aria2 сообщил об ошибке загрузки (код {progress.error_code})",
                        error_code=progress.error_code,
                    )
                raise Aria2Error("aria2 сообщил об ошибке загрузки")
            if not target.is_file() or target.stat().st_size == 0:
                raise Aria2Error("aria2 завершил загрузку без непустого файла")
        finally:
            self._cleanup_transfer(gid, terminal)

    def _stop_process(self, process: ManagedProcess) -> None:
        if process.poll() is not None:
            process.wait()
            return
        try:
            self._rpc("forceShutdown")
        except Aria2Error:
            logger.warning("RPC-завершение aria2 не удалось, отправляется terminate")
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            logger.warning("aria2 не завершился вовремя, отправляется kill")
            process.kill()
            process.wait()

    def close(self) -> None:
        """Завершить процесс aria2 и удалить временный конфиг.

        Если RPC-завершение не сработало, используются `terminate` и `kill`.
        Повторный вызов после закрытия допустим.
        """
        process = self._process
        if process is not None:
            logger.info("Остановка процесса aria2")
        try:
            if process is not None:
                self._stop_process(process)
        finally:
            self._process = None
            self._rpc_client = None
            if self._config is not None:
                self._config.cleanup()
                self._config = None
