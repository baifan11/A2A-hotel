"""Offline lifecycle tests for the quick-tunnel launcher; no real services are started."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "dev-tunnel.sh"


def executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def sandbox(root: Path, temp_root: Path | None = None) -> dict[str, str]:
    root.mkdir(parents=True, exist_ok=True)
    home = root / "home"
    old_config = home / ".cloudflared" / "config.yml"
    old_config.parent.mkdir(parents=True)
    old_config.write_text("ingress:\n  - service: http_status:404\n", encoding="utf-8")
    record = root / "record"
    record.mkdir()
    temp_root = temp_root or root / "tmp"
    temp_root.mkdir(parents=True, exist_ok=True)
    bin_dir = root / "bin"
    fake_tunnel = f'''#!{sys.executable}
import json, os, signal, sys, time
from pathlib import Path
record = Path(os.environ["RECORD_DIR"])
args = sys.argv[1:]
if "--config" not in args:
    print("missing isolated config", flush=True)
    sys.exit(66)
config = Path(args[args.index("--config") + 1])
data = {{"args": args, "config": str(config), "config_data": config.read_text(), "dir_mode": config.parent.stat().st_mode & 0o777, "pid": os.getpid()}}
def stop(signum, frame):
    (record / "tunnel-stopped").write_text(str(signum))
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
(record / "tunnel.tmp").write_text(json.dumps(data))
(record / "tunnel.tmp").replace(record / "tunnel.json")
mode = os.environ.get("TUNNEL_MODE", "ok")
if mode == "fail":
    print("synthetic startup failure", flush=True)
    sys.exit(23)
if mode != "timeout":
    print("https://fake-hotel.trycloudflare.com", flush=True)
else:
    print("synthetic missing URL", flush=True)
while True:
    if mode == "die" and (record / "app.json").exists():
        print("synthetic tunnel exit", flush=True)
        sys.exit(42)
    time.sleep(0.02)
'''
    fake_app = f'''#!{sys.executable}
import json, os, signal, sys, time
from pathlib import Path
record = Path(os.environ["RECORD_DIR"])
def stop(signum, frame):
    (record / "app-stopped").write_text(str(signum))
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
(record / "app.tmp").write_text(json.dumps({{
    "args": sys.argv[1:], "pid": os.getpid(),
    "base": os.environ.get("PUBLIC_BASE_URL"),
    "require": os.environ.get("REQUIRE_PUBLIC_URL"),
    "token": os.environ.get("ADMIN_TOKEN"),
}}))
(record / "app.tmp").replace(record / "app.json")
mode = os.environ.get("APP_MODE", "wait")
if mode == "ok": sys.exit(0)
if mode == "fail": sys.exit(37)
while True: time.sleep(0.02)
'''
    executable(bin_dir / "cloudflared", fake_tunnel)
    executable(bin_dir / "sleep", f"#!{sys.executable}\nimport time\ntime.sleep(0.03)\n")
    executable(root / ".venv" / "bin" / "uvicorn", fake_app)
    executable(root / ".venv" / "bin" / "python", "#!/bin/sh\nprintf 'test-generated-token\\n'\n")
    return {
        "PATH": f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin",
        "FAKE_HOME": str(home),
        "TMPDIR": str(temp_root),
        "RECORD_DIR": str(record),
        "ADMIN_TOKEN": "test-token",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def run(root: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    proc = launch(root, env)
    stdout, stderr = collect(proc)
    return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)


def launch(root: Path, env: dict[str, str]) -> subprocess.Popen[str]:
    return subprocess.Popen(
        ["/bin/sh", str(SCRIPT)], cwd=root, env=env, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
    )


def collect(proc: subprocess.Popen[str], timeout: float = 10) -> tuple[str, str]:
    try:
        return proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # The group was created exclusively for this test and contains only its fakes.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.communicate()
        raise


def wait_for(path: Path, proc: subprocess.Popen[str]) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if path.exists():
            return
        if proc.poll() is not None:
            raise AssertionError(f"launcher exited before {path.name}: {proc.communicate()}")
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {path}")


def assert_clean(env: dict[str, str]) -> None:
    assert list(Path(env["TMPDIR"]).glob("yunqi-cloudflared.*")) == []
    assert (Path(env["FAKE_HOME"]) / ".cloudflared" / "config.yml").read_text() == "ingress:\n  - service: http_status:404\n"


@pytest.mark.parametrize("token", ["test-token", "yunqi-admin-demo"])
def test_success_uses_private_config_and_cleans_up(tmp_path: Path, token: str) -> None:
    env = sandbox(tmp_path)
    env.update(ADMIN_TOKEN=token, APP_MODE="ok", PORT="9123")
    result = run(tmp_path, env)
    assert result.returncode == 0, result.stderr
    record = Path(env["RECORD_DIR"])
    tunnel = json.loads((record / "tunnel.json").read_text())
    app = json.loads((record / "app.json").read_text())
    assert tunnel["config_data"] == "{}\n"
    assert tunnel["dir_mode"] == 0o700
    assert Path(tunnel["config"]).parent.parent == Path(env["TMPDIR"])
    assert tunnel["args"] == ["tunnel", "--config", tunnel["config"], "--url", "http://127.0.0.1:9123", "--no-autoupdate"]
    assert app["args"] == ["app.main:app", "--host", "127.0.0.1", "--port", "9123", "--no-access-log"]
    assert app["base"] == "https://fake-hotel.trycloudflare.com" and app["require"] == "1"
    assert app["token"] == ("test-generated-token" if token == "yunqi-admin-demo" else token)
    assert (record / "tunnel-stopped").exists()
    assert_clean(env)


def test_paths_with_spaces_are_supported(tmp_path: Path) -> None:
    root = tmp_path / "test project with spaces"
    env = sandbox(root)
    env["APP_MODE"] = "ok"
    assert run(root, env).returncode == 0
    assert_clean(env)


@pytest.mark.parametrize("mode", ["fail", "timeout"])
def test_failed_tunnel_reports_log_and_cleans_up(tmp_path: Path, mode: str) -> None:
    env = sandbox(tmp_path)
    env["TUNNEL_MODE"] = mode
    result = run(tmp_path, env)
    assert result.returncode == 1
    assert ("synthetic startup failure" if mode == "fail" else "synthetic missing URL") in result.stderr
    assert not (Path(env["RECORD_DIR"]) / "app.json").exists()
    if mode == "timeout":
        assert (Path(env["RECORD_DIR"]) / "tunnel-stopped").exists()
    assert_clean(env)


def test_app_failure_preserves_status_and_cleans_tunnel(tmp_path: Path) -> None:
    env = sandbox(tmp_path)
    env["APP_MODE"] = "fail"
    result = run(tmp_path, env)
    assert result.returncode == 37
    assert (Path(env["RECORD_DIR"]) / "tunnel-stopped").exists()
    assert_clean(env)


def test_token_generation_failure_starts_nothing(tmp_path: Path) -> None:
    env = sandbox(tmp_path)
    env["ADMIN_TOKEN"] = "yunqi-admin-demo"
    executable(tmp_path / ".venv" / "bin" / "python", "#!/bin/sh\nexit 31\n")
    result = run(tmp_path, env)
    assert result.returncode == 31
    assert not (Path(env["RECORD_DIR"]) / "tunnel.json").exists()
    assert_clean(env)


def test_tunnel_failure_while_serving_stops_app(tmp_path: Path) -> None:
    env = sandbox(tmp_path)
    env["TUNNEL_MODE"] = "die"
    result = run(tmp_path, env)
    assert result.returncode == 1
    assert "synthetic tunnel exit" in result.stderr
    assert (Path(env["RECORD_DIR"]) / "app-stopped").exists()
    assert_clean(env)


@pytest.mark.parametrize(("sig", "status"), [(signal.SIGTERM, 143), (signal.SIGINT, 130), (signal.SIGHUP, 129)])
def test_signal_stops_both_children_and_removes_temp_files(tmp_path: Path, sig: int, status: int) -> None:
    env = sandbox(tmp_path)
    proc = launch(tmp_path, env)
    try:
        wait_for(Path(env["RECORD_DIR"]) / "app.json", proc)
        proc.send_signal(sig)
        collect(proc, timeout=8)
        assert proc.returncode == status
        assert (Path(env["RECORD_DIR"]) / "app-stopped").exists()
        assert (Path(env["RECORD_DIR"]) / "tunnel-stopped").exists()
        assert_clean(env)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()


def test_signal_during_startup_cleans_tunnel(tmp_path: Path) -> None:
    env = sandbox(tmp_path)
    env["TUNNEL_MODE"] = "timeout"
    proc = launch(tmp_path, env)
    try:
        wait_for(Path(env["RECORD_DIR"]) / "tunnel.json", proc)
        proc.terminate()
        collect(proc, timeout=8)
        assert proc.returncode == 143
        assert (Path(env["RECORD_DIR"]) / "tunnel-stopped").exists()
        assert not (Path(env["RECORD_DIR"]) / "app.json").exists()
        assert_clean(env)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()


def test_parallel_launches_cleanup_only_their_own_resources(tmp_path: Path) -> None:
    shared_temp = tmp_path / "temp"
    a, b = tmp_path / "a", tmp_path / "b"
    env_a, env_b = sandbox(a, shared_temp), sandbox(b, shared_temp)
    first = launch(a, env_a)
    second = launch(b, env_b)
    try:
        wait_for(Path(env_a["RECORD_DIR"]) / "app.json", first)
        wait_for(Path(env_b["RECORD_DIR"]) / "app.json", second)
        config_a = Path(json.loads((Path(env_a["RECORD_DIR"]) / "tunnel.json").read_text())["config"])
        config_b = Path(json.loads((Path(env_b["RECORD_DIR"]) / "tunnel.json").read_text())["config"])
        assert config_a != config_b and config_a.exists() and config_b.exists()
        first.terminate()
        collect(first, timeout=8)
        assert first.returncode == 143 and not config_a.exists()
        assert second.poll() is None and config_b.exists()
        assert not (Path(env_b["RECORD_DIR"]) / "tunnel-stopped").exists()
        second.terminate()
        collect(second, timeout=8)
        assert second.returncode == 143
        assert_clean(env_a)
        assert_clean(env_b)
    finally:
        for proc in (first, second):
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.communicate()
