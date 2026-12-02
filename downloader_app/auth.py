"""Локальное хранение токена и вход через OAuth Device Flow."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

TOKEN_KEY = "YANDEX_MUSIC_TOKEN"


class DeviceCodeProtocol(Protocol):
    """Код подтверждения устройства для отображения пользователю."""

    verification_url: str
    user_code: str


TokenRequester = Callable[[Callable[[DeviceCodeProtocol], None]], str]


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
        key, separator, value = line.strip().removeprefix("export ").partition("=")
        if separator and key.strip() == TOKEN_KEY:
            token = value.split("#", 1)[0].strip().strip("'\"").strip()
            return token or None
    return None


def _request_yandex_token(on_code: Callable[[DeviceCodeProtocol], None]) -> str:
    from yandex_music import Client

    return Client().device_auth(on_code=on_code).access_token


def authorize_and_save(
    path: Path,
    *,
    request_token: TokenRequester = _request_yandex_token,
) -> str:
    """Выполнить вход через OAuth Device Flow и дописать токен в `.env` с правами `0600`.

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
    if not token or any(char.isspace() or char in "\"'#" for char in token):
        raise ValueError("Яндекс вернул некорректный токен")

    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8") as env_file:
        if os.name == "posix":
            os.fchmod(env_file.fileno(), 0o600)
        prefix = "\n" if os.fstat(env_file.fileno()).st_size else ""
        env_file.write(f"{prefix}{TOKEN_KEY}={token}\n")
    return token
