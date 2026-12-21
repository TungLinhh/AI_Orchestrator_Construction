"""Native lifecycle tests use disposable local processes, never product API/model."""

import importlib.util
import json
import socket
import subprocess
import sys

import pytest

spec = importlib.util.spec_from_file_location("serve_service", "scripts/serve_service.py")
assert spec and spec.loader
service = importlib.util.module_from_spec(spec)
spec.loader.exec_module(service)


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def test_ready_child_has_actual_pid_owned_listener_and_verified_stop(tmp_path):
    port = free_port()
    server = tmp_path / "server.py"
    server.write_text(
        "from http.server import HTTPServer, BaseHTTPRequestHandler\n"
        "class Handler(BaseHTTPRequestHandler):\n"
        " def do_GET(self):\n"
        "  self.send_response(200 if self.path == '/ready' else 404); self.end_headers()\n"
        f"HTTPServer(('127.0.0.1', {port}), Handler).serve_forever()\n"
    )
    pidfile = tmp_path / "service.pid"
    receipt = service.start(
        pidfile, tmp_path / "log", port, [sys.executable, str(server)], tmp_path, 5
    )
    pid = int(pidfile.read_text())
    try:
        assert receipt["identity"] == service.identity(pid)
        assert receipt["identity"]["cwd"] == str(tmp_path)
        assert service.owns_listener(pid, port)
        assert service.stop(pidfile)
        assert service.identity(pid) is None
        assert not pidfile.exists()
        assert not service.record_path(pidfile).exists()
    finally:
        if pidfile.exists():
            service.stop(pidfile)


def test_stale_pid_without_receipt_never_signals_unrelated_process(tmp_path):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        pidfile = tmp_path / "service.pid"
        pidfile.write_text(str(child.pid))
        with pytest.raises(RuntimeError, match="no ownership receipt"):
            service.stop(pidfile)
        assert child.poll() is None
        forged = {"identity": {**service.identity(child.pid), "start_ticks": "wrong"}}
        service.record_path(pidfile).write_text(json.dumps(forged))
        with pytest.raises(RuntimeError, match="another process"):
            service.stop(pidfile)
        assert child.poll() is None
    finally:
        child.terminate()
        child.wait(timeout=5)


def test_start_waits_for_complete_exec_identity_before_recording(tmp_path, monkeypatch):
    """A transient empty /proc command line must not become permanent ownership."""
    port = free_port()
    server = tmp_path / "server.py"
    server.write_text(
        "from http.server import HTTPServer, BaseHTTPRequestHandler\n"
        "class Handler(BaseHTTPRequestHandler):\n"
        " def do_GET(self): self.send_response(200); self.end_headers()\n"
        f"HTTPServer(('127.0.0.1', {port}), Handler).serve_forever()\n"
    )
    pidfile = tmp_path / "service.pid"
    actual_identity = service.identity
    transient_reads = []

    def transient_identity(pid):
        current = actual_identity(pid)
        if current is not None and len(transient_reads) < 3:
            assert not service.record_path(pidfile).exists()
            assert not pidfile.exists()
            transient_reads.append(pid)
            return {**current, "argv": [""]}
        return current

    monkeypatch.setattr(service, "identity", transient_identity)
    receipt = service.start(
        pidfile, tmp_path / "log", port, [sys.executable, str(server)], tmp_path, 5
    )
    try:
        assert len(transient_reads) == 3
        assert receipt["identity"] == actual_identity(receipt["identity"]["pid"])
        assert receipt["identity"]["argv"] == [sys.executable, str(server)]
    finally:
        service.stop(pidfile)


def test_incomplete_exec_identity_times_out_and_reaps_only_owned_child(tmp_path, monkeypatch):
    actual_popen = subprocess.Popen
    actual_identity = service.identity
    children = []

    def capture_child(*args, **kwargs):
        child = actual_popen(*args, **kwargs)
        children.append(child)
        return child

    def incomplete_identity(pid):
        current = actual_identity(pid)
        return {**current, "argv": [""]} if current is not None else None

    monkeypatch.setattr(service.subprocess, "Popen", capture_child)
    monkeypatch.setattr(service, "identity", incomplete_identity)
    pidfile = tmp_path / "service.pid"
    with pytest.raises(RuntimeError, match="identity timed out"):
        service.start(
            pidfile,
            tmp_path / "log",
            free_port(),
            [sys.executable, "-c", "import time; time.sleep(30)"],
            tmp_path,
            0.1,
        )
    assert len(children) == 1
    assert children[0].poll() is not None
    assert not pidfile.exists()
    assert not service.record_path(pidfile).exists()


def test_dead_owned_receipt_is_removed_without_signalling(tmp_path):
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    expected = service.identity(child.pid)
    child.wait(timeout=5)
    pidfile = tmp_path / "service.pid"
    pidfile.write_text(str(child.pid))
    service.record_path(pidfile).write_text(json.dumps({"identity": expected}))
    assert service.stop(pidfile)
    assert not pidfile.exists()


def test_busy_port_does_not_accept_someone_elses_health(tmp_path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        with pytest.raises(RuntimeError, match="busy"):
            service.start(
                tmp_path / "service.pid",
                tmp_path / "log",
                port,
                [sys.executable, "-c", "pass"],
                tmp_path,
                1,
            )
        assert listener.fileno() != -1
        assert not (tmp_path / "service.pid").exists()


def test_failed_startup_returns_failure_and_removes_receipt(tmp_path):
    pidfile = tmp_path / "service.pid"
    with pytest.raises(RuntimeError, match="exited"):
        service.start(
            pidfile,
            tmp_path / "log",
            free_port(),
            [sys.executable, "-c", "raise SystemExit(7)"],
            tmp_path,
            2,
        )
    assert not pidfile.exists()
    assert not service.record_path(pidfile).exists()


def test_live_child_without_listener_times_out_and_is_stopped(tmp_path):
    pidfile = tmp_path / "service.pid"
    with pytest.raises(RuntimeError, match="timed out"):
        service.start(
            pidfile,
            tmp_path / "log",
            free_port(),
            [sys.executable, "-c", "import time; time.sleep(30)"],
            tmp_path,
            0.2,
        )
    assert not pidfile.exists()


def test_console_restart_closes_idle_event_stream_before_owned_stop(tmp_path, monkeypatch):
    """An open browser SSE stream must not hold the native restart indefinitely."""
    import urllib.request

    recorded = {}
    real_start = service.start

    def capture_start(pidfile, logfile, port, argv, cwd):
        recorded.update(argv=argv, port=port)
        return {}

    port = free_port()
    monkeypatch.setattr(service, "start", capture_start)
    monkeypatch.setattr(
        sys,
        "argv",
        ["serve_service.py", "start", "--port", str(port), "--pidfile", str(tmp_path / "cli.pid")],
    )
    service.main()
    monkeypatch.setattr(service, "start", real_start)
    argv = recorded["argv"]
    assert argv[argv.index("--timeout-graceful-shutdown") + 1] == "5"
    server = tmp_path / "server.py"
    server.write_text(
        "import asyncio\n"
        "async def app(scope, receive, send):\n"
        " if scope['type'] == 'lifespan':\n"
        "  while True:\n"
        "   msg=await receive()\n"
        "   if msg['type']=='lifespan.startup': await send({'type':'lifespan.startup.complete'})\n"
        "   else:\n"
        "    await send({'type':'lifespan.shutdown.complete'}); return\n"
        " await send({'type':'http.response.start','status':200,'headers':[]})\n"
        " if scope['path']=='/events':\n"
        "  await send({'type':'http.response.body','body':b'data: ready\\n\\n','more_body':True})\n"
        "  await asyncio.Event().wait()\n"
        " else: await send({'type':'http.response.body','body':b'ok'})\n"
    )
    argv[argv.index("ai_orchestrator.main:app")] = "server:app"
    pidfile = tmp_path / "service.pid"
    receipt = real_start(pidfile, tmp_path / "log", port, argv, tmp_path, 10)
    stream = urllib.request.urlopen(f"http://127.0.0.1:{port}/events", timeout=10)
    try:
        assert stream.readline() == b"data: ready\n"
        assert service.stop(pidfile)
        assert service.identity(receipt["identity"]["pid"]) is None
    finally:
        stream.close()
        if pidfile.exists():
            service.stop(pidfile)


def test_demo_recipe_overrides_inherited_real_provider_without_seed_or_sweep():
    """Offline 8100 must stay explicit even in an operator's real-model shell."""
    import os

    recipe = subprocess.run(
        ["make", "-n", "serve-demo", "PAGE_ORG=org_offline_recipe"],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "AO_MODEL_PROVIDER_DEFAULT": "openrouter"},
    ).stdout
    assert "AO_MODEL_PROVIDER_DEFAULT=fake" in recipe
    assert "AO_EMBEDDING_PROVIDER_DEFAULT=hash" in recipe
    assert "serve_service.py start --port 8100" in recipe
    assert "SCRIPTED DEMO, no live inference" in recipe
    assert "sweep_stranded" not in recipe
    assert "seed_" not in recipe
    live_recipe = subprocess.run(
        ["make", "-n", "serve", "PAGE_ORG=org_offline_recipe"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "AO_MODEL_PROVIDER_DEFAULT=openrouter" in live_recipe
    assert "AO_MODEL_PROVIDER_DEFAULT=fake" not in live_recipe
