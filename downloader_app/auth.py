"""Локальное хранение токена и вход через OAuth Device Flow."""

from __future__ import annotations

import os
import re
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

TOKEN_KEY = "YANDEX_MUSIC_TOKEN"
_APP_DIR_NAME = "yamget"
_TOKEN_LINE_RE = re.compile(rf"^(?:export\s+)?{TOKEN_KEY}\s*=\s*(?P<value>.*)$")


class DeviceCodeProtocol(Protocol):
    """Код подтверждения устройства для отображения пользователю."""

    verification_url: str
    user_code: str


TokenRequester = Callable[[Callable[[DeviceCodeProtocol], None]], str]


def default_env_path() -> Path:
    """Вернуть путь к файлу `.env` в пользовательском каталоге конфигурации.

    На Linux/POSIX учитывает `XDG_CONFIG_HOME` (по умолчанию `~/.config/yamget/.env`),
    на macOS — `~/Library/Application Support/yamget/.env`, на Windows — `%APPDATA%\\yamget\\.env`.
    """
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / _APP_DIR_NAME / ".env"


def _parse_token_line(line: str) -> str | None:
    """Извлечь значение `YANDEX_MUSIC_TOKEN` из строки `.env`, либо `None`, если строка другая."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    match = _TOKEN_LINE_RE.match(stripped)
    if match is None:
        return None
    value = match.group("value").strip()
    if value.startswith("#"):
        return ""
    value = re.sub(r"\s+#.*$", "", value).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        value = value[1:-1].strip()
    return value


def load_local_token(path: Path) -> str | None:
    """Прочитать последнее значение `YANDEX_MUSIC_TOKEN` из локального файла `.env`.

    :param path: Путь к файлу `.env`.
    :returns: Найденный токен либо `None`, если файл или непустое значение отсутствуют.
    """
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None

    for line in reversed(content.splitlines()):
        parsed = _parse_token_line(line)
        if parsed is not None:
            return parsed or None
    return None


def save_local_token(path: Path, token: str) -> None:
    """Атомарно сохранить `YANDEX_MUSIC_TOKEN` в `.env` с правами `0600` без дубликатов.

    :param path: Путь к файлу `.env`; родительский каталог создаётся при необходимости.
    :param token: Непустой токен доступа без пробелов и спецсимволов `.env`.
    :raises ValueError: Токен пуст или содержит недопустимые символы.
    """
    if not token or any(char.isspace() or char in "\"'#" for char in token):
        raise ValueError("Яндекс вернул некорректный токен")

    try:
        existing_lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        existing_lines = []

    kept_lines = [line for line in existing_lines if _parse_token_line(line) is None]
    kept_lines.append(f"{TOKEN_KEY}={token}")
    payload = "\n".join(kept_lines) + "\n"

    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(dir=path.parent, prefix=".env.", suffix=".tmp")
    temp_path = Path(temp_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as env_file:
            if os.name == "posix":
                os.fchmod(env_file.fileno(), 0o600)
            env_file.write(payload)
        temp_path.replace(path)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def _request_yandex_token(on_code: Callable[[DeviceCodeProtocol], None]) -> str:
    from yandex_music import Client

    return Client().device_auth(on_code=on_code).access_token


def authorize_and_save(
    path: Path,
    *,
    request_token: TokenRequester = _request_yandex_token,
) -> str:
    """Выполнить вход через OAuth Device Flow и сохранить токен в `.env` с правами `0600`.

    :param path: Путь к файлу `.env` для сохранения токена.
    :param request_token: Функция получения токена, принимающая callback вывода кода.
    :returns: Полученный и сохранённый токен доступа.
    :raises ValueError: Полученный токен пуст или содержит недопустимые символы.
    """

    def show_code(code: DeviceCodeProtocol) -> None:
        print(
            f"Откройте {code.verification_url} и введите код: {code.user_code}",
            file=sys.stderr,
            flush=True,
        )

    token = request_token(show_code)
    save_local_token(path, token)
    return token
