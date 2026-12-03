import os
from types import SimpleNamespace

import pytest
from yandex_music.exceptions import UnauthorizedError

from downloader_app.auth import authorize_and_save, default_env_path, load_local_token
from downloader_app.main import CliApp, main


def run_cli_expect_exit(monkeypatch, arguments: list[str], app: CliApp | None = None) -> int:
    monkeypatch.setattr("sys.argv", ["music-download", *arguments])
    monkeypatch.delenv("YANDEX_MUSIC_TOKEN", raising=False)
    with pytest.raises(SystemExit) as raised:
        if app is not None:
            app.run()
        else:
            main()
    return raised.value.code


def test_help_without_token_or_runtime_dependencies(monkeypatch, capsys):
    assert run_cli_expect_exit(monkeypatch, ["--help"]) == 0
    assert "usage:" in capsys.readouterr().out.lower()


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["--user", "u"],
        ["--playlist", "1"],
        ["1", "--playlist", "2", "--user", "u"],
        ["--playlist", "0", "--user", "u"],
        ["1:2:3"],
    ],
)
def test_invalid_argument_combinations(monkeypatch, capsys, arguments):
    assert run_cli_expect_exit(monkeypatch, arguments) == 2


def test_missing_token_without_tty_exits_with_code_2(monkeypatch, tmp_path, capsys):
    app = CliApp(env_path=tmp_path / ".env", is_tty=lambda: False)
    assert run_cli_expect_exit(monkeypatch, ["123"], app=app) == 2


def test_authorize_and_save_writes_secure_env_and_rejects_bad_token(tmp_path, capsys):
    env_path = tmp_path / ".env"
    env_path.write_text("OTHER_SETTING=value", encoding="utf-8")

    def request_token(on_code):
        on_code(SimpleNamespace(verification_url="https://ya.ru/device", user_code="CODE-123"))
        return "saved-token"

    token = authorize_and_save(env_path, request_token=request_token)

    assert token == "saved-token"
    assert load_local_token(env_path) == "saved-token"
    assert "OTHER_SETTING=value" in env_path.read_text(encoding="utf-8")
    if os.name == "posix":
        assert env_path.stat().st_mode & 0o777 == 0o600
    assert "CODE-123" in capsys.readouterr().err

    with pytest.raises(ValueError, match="некорректный токен"):
        authorize_and_save(tmp_path / "bad.env", request_token=lambda on_code: "bad token")


def test_first_run_saves_token_and_reuses_it_with_environment_override(monkeypatch, tmp_path):
    monkeypatch.delenv("YANDEX_MUSIC_TOKEN", raising=False)
    env_path = tmp_path / ".env"
    env_path.write_text("OTHER_SETTING=value", encoding="utf-8")
    auth_calls = 0
    used_tokens: list[str] = []

    def fake_runner(options, token):
        used_tokens.append(token)
        return 0

    def fake_authorize(path):
        nonlocal auth_calls
        auth_calls += 1
        return authorize_and_save(path, request_token=lambda on_code: "saved-token")

    app = CliApp(
        env_path=env_path,
        is_tty=lambda: True,
        authorize=fake_authorize,
        runner=fake_runner,
    )

    assert app.run(["123"]) == 0
    assert app.run(["123"]) == 0

    monkeypatch.setenv("YANDEX_MUSIC_TOKEN", "override")
    assert app.run(["123"]) == 0

    assert used_tokens == ["saved-token", "saved-token", "override"]
    assert auth_calls == 1


def test_default_env_path_uses_xdg_config_home(monkeypatch, tmp_path):
    monkeypatch.setattr("downloader_app.auth.sys.platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert default_env_path() == tmp_path / "xdg/yamget/.env"


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("YANDEX_MUSIC_TOKEN=plain\n", "plain"),
        ("export\tYANDEX_MUSIC_TOKEN = 'quoted'  # comment\n", "quoted"),
        ('export YANDEX_MUSIC_TOKEN="double" # note\n', "double"),
        ("# YANDEX_MUSIC_TOKEN=commented\n", None),
        ("YANDEX_MUSIC_TOKEN= # empty\n", None),
        ("YANDEX_MUSIC_TOKEN_OTHER=ignored\n", None),
    ],
)
def test_load_local_token_parses_env_formats(tmp_path, content, expected):
    env_path = tmp_path / ".env"
    env_path.write_text(content, encoding="utf-8")
    assert load_local_token(env_path) == expected


def test_authorize_and_save_updates_existing_token_without_duplicates(tmp_path):
    env_path = tmp_path / "nested/yamget/.env"
    env_path.parent.mkdir(parents=True)
    env_path.write_text(
        "# comment\nYANDEX_MUSIC_TOKEN=old-token\nOTHER_SETTING=value\nexport YANDEX_MUSIC_TOKEN=older\n",
        encoding="utf-8",
    )

    token = authorize_and_save(env_path, request_token=lambda on_code: "fresh-token")

    content = env_path.read_text(encoding="utf-8")
    assert token == "fresh-token"
    assert load_local_token(env_path) == "fresh-token"
    assert content.count("YANDEX_MUSIC_TOKEN=") == 1
    assert "# comment" in content
    assert "OTHER_SETTING=value" in content
    if os.name == "posix":
        assert env_path.stat().st_mode & 0o777 == 0o600


def test_cli_falls_back_to_legacy_local_env_when_xdg_missing(monkeypatch, tmp_path):
    monkeypatch.delenv("YANDEX_MUSIC_TOKEN", raising=False)
    xdg_env = tmp_path / "config/yamget/.env"
    legacy_env = tmp_path / "cwd/.env"
    legacy_env.parent.mkdir(parents=True)
    legacy_env.write_text("YANDEX_MUSIC_TOKEN=legacy-token\n", encoding="utf-8")
    seen: list[str] = []

    app = CliApp(
        env_path=xdg_env,
        fallback_env_path=legacy_env,
        is_tty=lambda: False,
        runner=lambda options, token: seen.append(token) or 0,
    )
    assert app.run(["123"]) == 0
    assert seen == ["legacy-token"]

    authorize_and_save(xdg_env, request_token=lambda on_code: "xdg-token")
    assert app.run(["123"]) == 0
    assert seen == ["legacy-token", "xdg-token"]


def test_unauthorized_error_logs_actionable_relogin_hint(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("YANDEX_MUSIC_TOKEN", "expired-secret")
    env_path = tmp_path / "yamget/.env"

    def fail_auth(options, token):
        raise UnauthorizedError("raw-secret-payload")

    app = CliApp(env_path=env_path, runner=fail_auth)
    assert app.run(["123"]) == 1

    stderr = capsys.readouterr().err
    assert "недействителен или истёк" in stderr
    assert str(env_path) in stderr
    assert "expired-secret" not in stderr
    assert "raw-secret-payload" not in stderr
