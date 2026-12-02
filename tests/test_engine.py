from collections.abc import Callable
from typing import Any

import pytest

from music_download.engine import Aria2Engine, Aria2Error, DownloadCancelled
from tests.conftest import FakeAria2Process


def build_fake_engine(
    rpc_handler: Callable[[str, list[Any]], Any] | None = None,
    *,
    startup_timeout: float = 2,
    poll_interval: float = 0,
    exit_immediately: int | None = None,
    offline: bool = False,
    hang_on_wait: bool = False,
    executable_found: str | None = "/usr/bin/aria2c",
) -> tuple[Aria2Engine, list[FakeAria2Process]]:
    spawned: list[FakeAria2Process] = []

    def fake_launcher(command):
        process = FakeAria2Process(
            command,
            rpc_handler,
            exit_immediately=exit_immediately,
            offline=offline,
            hang_on_wait=hang_on_wait,
        )
        spawned.append(process)
        return process

    engine = Aria2Engine(
        startup_timeout=startup_timeout,
        poll_interval=poll_interval,
        which=lambda name: executable_found,
        launcher=fake_launcher,
    )
    return engine, spawned


def test_check_available_fails_when_binary_missing():
    engine, _ = build_fake_engine(executable_found=None)
    with pytest.raises(Aria2Error, match="Не найден aria2c"):
        engine.check_available()


def test_add_serializes_url_and_options_over_authenticated_rpc(tmp_path):
    url = 'https://example.org/audio?token=secret&name="track"'
    engine, spawned = build_fake_engine(
        lambda method, params: "gid-1" if method == "addUri" else "OK",
    )

    with engine:
        assert engine.add(url, tmp_path / "track.part") == "gid-1"

    add_call = next(params for method, params in spawned[0].rpc_calls if method == "addUri")
    assert add_call[0] == [url]
    assert add_call[1]["out"] == "track.part"
    assert add_call[1]["dir"] == str(tmp_path.resolve())


@pytest.mark.parametrize("url", ["ftp://host/file", "https://", "https://host/a\nb"])
def test_invalid_url_never_reaches_rpc(tmp_path, url):
    engine, spawned = build_fake_engine()
    with engine:
        with pytest.raises(ValueError):
            engine.add(url, tmp_path / "file")
        assert all(method != "addUri" for method, _ in spawned[0].rpc_calls)


def test_rpc_errors_do_not_expose_secret_or_url():
    def fail_rpc(method, params):
        return {"error": {"message": "https://host/?token=private-secret"}}

    engine, spawned = build_fake_engine(fail_rpc)
    with engine:
        secret = spawned[0].secret
        with pytest.raises(Aria2Error) as raised:
            engine.pause("gid")
    assert secret not in str(raised.value)
    assert "private-secret" not in str(raised.value)
    assert "https://" not in str(raised.value)


def test_process_death_is_reported_explicitly():
    engine, spawned = build_fake_engine()
    with engine:
        spawned[0].kill()
        with pytest.raises(Aria2Error, match="завершился"):
            engine.status("gid")


def test_lifecycle_starts_once_protects_secret_and_cleans_config():
    engine, spawned = build_fake_engine()
    with engine:
        engine.start()
        process = spawned[0]
        assert len(spawned) == 1
        assert process.config_mode == 0o600
        assert process.secret in process.config_text
        assert all(process.secret not in arg for arg in process.command)
        assert "--rpc-listen-all=false" in process.command
    assert process.wait_calls == 1
    assert not process.config_path.exists()


def test_startup_failure_reaps_process_and_removes_config():
    engine, spawned = build_fake_engine(startup_timeout=0, offline=True)
    with pytest.raises(Aria2Error, match="готовности"):
        engine.start()
    process = spawned[0]
    assert process.terminated
    assert process.wait_calls == 1
    assert not process.config_path.exists()


@pytest.mark.parametrize("status", ["complete", "error", "removed"])
def test_terminal_downloads_report_progress_and_clean_result(tmp_path, status):
    target = tmp_path / "track"
    target.write_bytes(b"audio")
    progress_events = []

    def handle_rpc(method, params):
        if method == "addUri":
            return "gid"
        if method == "tellStatus":
            return {
                "status": status,
                "completedLength": "5",
                "totalLength": "5",
                "downloadSpeed": "0",
            }
        return "OK"

    engine, spawned = build_fake_engine(handle_rpc)
    with engine:
        if status == "complete":
            engine.download("https://host/audio", target, progress_events.append)
        else:
            expected = DownloadCancelled if status == "removed" else Aria2Error
            with pytest.raises(expected):
                engine.download("https://host/audio", target, progress_events.append)

    assert progress_events[0].gid == "gid"
    assert progress_events[0].completed_bytes == 5
    assert ("removeDownloadResult", ["gid"]) in spawned[0].rpc_calls


def test_download_error_exposes_aria2_error_code(tmp_path):
    progress_events = []

    def handle_rpc(method, params):
        if method == "addUri":
            return "gid"
        if method == "tellStatus":
            return {
                "status": "error",
                "completedLength": "0",
                "totalLength": "0",
                "downloadSpeed": "0",
                "errorCode": "22",
            }
        return "OK"

    engine, _ = build_fake_engine(handle_rpc)
    with engine, pytest.raises(Aria2Error, match="код 22") as raised:
        engine.download("https://host/audio", tmp_path / "track", progress_events.append)

    assert raised.value.error_code == 22
    assert progress_events[0].error_code == 22


def test_keyboard_interrupt_cancels_active_download(tmp_path):
    def handle_rpc(method, params):
        if method == "addUri":
            return "gid"
        if method == "tellStatus":
            return {
                "status": "active",
                "completedLength": "0",
                "totalLength": "0",
                "downloadSpeed": "0",
            }
        return "OK"

    engine, spawned = build_fake_engine(handle_rpc)

    def interrupt(progress):
        raise KeyboardInterrupt

    with engine, pytest.raises(KeyboardInterrupt):
        engine.download("https://host/audio", tmp_path / "track", interrupt)

    assert ("forceRemove", ["gid"]) in spawned[0].rpc_calls
    assert ("removeDownloadResult", ["gid"]) in spawned[0].rpc_calls


def test_hung_process_is_killed_and_reaped():
    engine, spawned = build_fake_engine(hang_on_wait=True)
    with engine:
        pass
    process = spawned[0]
    assert process.killed
    assert process.wait_calls == 2
