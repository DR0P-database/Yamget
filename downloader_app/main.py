"""Точка входа CLI и коды завершения процесса."""

from __future__ import annotations

import logging
import sqlite3
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from .arguments import CliOptions, create_parser, parse_options
from .auth import TOKEN_KEY, authorize_and_save, load_local_token

logger = logging.getLogger(__name__)


def configure_logging(level: str) -> None:
    """Настроить вывод логов приложения, не включая HTTP-логи зависимостей."""
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s",
            datefmt="%H:%M:%S",
        )
    )
    for name in ("downloader_app", "music_download"):
        package_logger = logging.getLogger(name)
        package_logger.handlers[:] = [handler]
        package_logger.setLevel(level)
        package_logger.propagate = False


def _default_runner(options: CliOptions, token: str) -> int:
    """Лениво импортировать и запустить `run_download` после проверки аргументов CLI."""
    from .application import run_download

    return run_download(options, token)


class CliApp:
    """Точка входа CLI с внедряемыми зависимостями для авторизации и запуска."""

    def __init__(
        self,
        *,
        env_path: Path = Path(".env"),
        is_tty: Callable[[], bool] | None = None,
        authorize: Callable[[Path], str] = authorize_and_save,
        runner: Callable[[CliOptions, str], int] = _default_runner,
    ):
        """Создать CLI-приложение с настраиваемыми зависимостями.

        :param env_path: Путь к файлу `.env` для чтения и сохранения токена.
            По умолчанию `.env` в текущем рабочем каталоге.
        :param is_tty: Функция проверки интерактивного терминала; если `None`,
            используется `sys.stdin.isatty`. Нужна, чтобы решать, запускать ли
            интерактивный вход по коду устройства.
        :param authorize: Функция интерактивной авторизации, сохраняющая токен
            в `env_path` и возвращающая полученный токен.
        :param runner: Функция выполнения загрузки `(options, token) -> exit_code`.
            По умолчанию лениво вызывает `run_download`.
        """
        self.env_path = env_path
        self.is_tty = is_tty if is_tty is not None else sys.stdin.isatty
        self.authorize = authorize
        self.runner = runner

    def _resolve_token(self, token: str | None) -> str:
        """Вернуть токен из окружения, `.env` или интерактивного входа.

        :param token: Токен из переменной окружения или `None`.
        :returns: Непустой токен Яндекс Музыки.
        """
        if token:
            return token
        saved = load_local_token(self.env_path)
        if saved:
            return saved
        if not self.is_tty():
            create_parser().error(
                f"Задайте {TOKEN_KEY} или запустите Yamget в терминале для входа"
            )
        obtained = self.authorize(self.env_path)
        logger.info("Токен Яндекс Музыки сохранён в %s", self.env_path.name)
        return obtained

    def run(self, argv: Sequence[str] | None = None) -> int:
        """Разобрать аргументы, получить токен и выполнить загрузку.

        :param argv: Аргументы командной строки без имени программы; `None` берёт `sys.argv[1:]`.
        :returns: Код завершения процесса (`0` — успех, `1` — ошибка, `130` — прерывание Ctrl+C).
        """
        options, token = parse_options(argv)
        configure_logging(options.log_level)
        logger.debug("CLI запущен: тип источника=%s", options.source.kind)

        # Загрузка runtime-зависимостей после --help и проверки аргументов.
        from mutagen import MutagenError
        from yandex_music.exceptions import YandexMusicError

        from .output import describe_error

        try:
            resolved_token = self._resolve_token(token)
            exit_code = self.runner(options, resolved_token)
            logger.info("CLI завершён: код=%d", exit_code)
            return exit_code
        except (YandexMusicError, MutagenError, ValueError, OSError, sqlite3.Error) as error:
            logger.error("Загрузка завершилась ошибкой: %s", describe_error(error))
            return 1
        except KeyboardInterrupt:
            logger.info("Загрузка прервана пользователем")
            return 130


def main(argv: Sequence[str] | None = None) -> int:
    """Точка входа консольной команды `music-download`.

    :param argv: Аргументы командной строки; `None` берёт `sys.argv[1:]`.
    :returns: Код завершения процесса.
    """
    return CliApp().run(argv)


if __name__ == "__main__":
    raise SystemExit(main())
