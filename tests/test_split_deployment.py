"""Validate actual generated server config/accounts and rerun behavior without SSH/root."""

import importlib.util
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from growbridge.archive.clock import SystemClock
from growbridge.archive.db import Database
from growbridge.config import load
from growbridge.workbench.auth import Operators


def script(name):
    path = Path(__file__).resolve().parents[1] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_server_configuration_preserves_tokens_data_and_disabled_controls(tmp_path, monkeypatch):
    module = script("bootstrap_split")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(
        module.socket, "create_connection", lambda *a, **k: __import__("io").BytesIO()
    )
    calls = []
    monkeypatch.setattr(module, "run", lambda *args, **kwargs: calls.append(args))
    (tmp_path / ".ssh").mkdir()
    args = SimpleNamespace(
        pi_host="pi@edge.example",
        host_key="ssh-ed25519 AAAA",
        device="AA:BB:CC:DD:EE:FF",
        port=8770,
        server_ip="192.0.2.11",
        edge_python="/home/user/diagri-edge/.venv/bin/python",
        admin="alice",
    )
    module.configure(tmp_path / "diagri-server", args)
    path = tmp_path / ".config/diagri-server/config.toml"
    original = load(path)
    assert original.controls_enabled is False
    assert original.auto_research and original.multi_user
    assert original.lan_bind == args.server_ip
    assert original.roles == {}
    assert path.stat().st_mode & 0o777 == 0o600
    secret = (path.parent / "operator-secret").read_text()
    assert len(secret.strip()) >= 12
    assert secret.strip() not in path.read_text()
    # A repeat install must not rotate the token/password or create another host identity.
    host_id = (original.data_dir / "host_id").read_text()
    module.configure(tmp_path / "diagri-server", args)
    assert load(path).token == original.token
    assert (path.parent / "operator-secret").read_text() == secret
    assert (original.data_dir / "host_id").read_text() == host_id
    assert ("systemctl", "--user", "enable", "diagri") in calls


def test_replaced_pi_host_key_is_refused(tmp_path, monkeypatch):
    module = script("bootstrap_split")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(
        module.socket, "create_connection", lambda *a, **k: __import__("io").BytesIO()
    )
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "diagri-known-hosts").write_text("192.0.2.10 ssh-ed25519 ORIGINAL\n")
    args = SimpleNamespace(pi_host="pi@edge.example", host_key="ssh-ed25519 CHANGED")
    with pytest.raises(SystemExit, match="host key changed"):
        module.configure(tmp_path / "diagri-server", args)
    assert "ORIGINAL" in (ssh / "diagri-known-hosts").read_text()


def test_upload_contains_source_without_mac_credentials_or_history():
    import io
    import tarfile

    module = script("deploy_split")
    root = Path(__file__).resolve().parents[1]
    payload = module.source_archive(root)
    with tarfile.open(fileobj=io.BytesIO(payload)) as archive:
        names = archive.getnames()
    assert "src/growbridge/remote_ble.py" in names
    assert "scripts/bootstrap_split.py" in names
    assert not any(
        name.endswith((".env", ".sqlite3", ".jsonl", "config.toml")) or "/.git/" in name
        for name in names
    )


def test_python310_gets_private_managed_python_instead_of_system_replacement(tmp_path, monkeypatch):
    module = script("bootstrap_split")
    calls = []
    monkeypatch.setattr(module, "run", lambda *args, **kwargs: calls.append((args, kwargs)))
    python = module.create_environment(tmp_path, version=(3, 10))
    assert python == tmp_path / ".venv/bin/python"
    # All uv runtime/cache paths stay in this deployment, including when started by systemd.
    args, kwargs = calls[-1]
    assert "--managed-python" in args and "3.12" in args
    assert kwargs["env"]["UV_PYTHON_INSTALL_DIR"] == str(tmp_path / ".python")
    assert any("--no-bin" in args for args, _ in calls)
    assert not any("sudo" in args for args, _ in calls)


def test_existing_virtual_environment_is_validated_and_reused(tmp_path, monkeypatch):
    module = script("bootstrap_split")
    python = tmp_path / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.touch()
    calls = []
    monkeypatch.setattr(module, "run", lambda *args, **kwargs: calls.append(args))
    assert module.create_environment(tmp_path, version=(3, 10)) == python
    assert len(calls) == 1
    assert calls[0][0] == python
    assert "Need Python >=3.11" in calls[0][-1]


def test_systemd_unit_quotes_only_the_command_line():
    module = script("bootstrap_split")
    root = Path("/home/user/diagri server")
    text = module.render_unit(root, root / "service.env", root / "100%.toml")
    settings = dict(
        line.split("=", 1) for line in text.splitlines() if "=" in line and line[0] != "#"
    )
    # systemd takes these two values verbatim: quotes would be literal characters, making
    # WorkingDirectory non-absolute (unit rejected) and EnvironmentFile silently ignored.
    assert settings["WorkingDirectory"] == "/home/user/diagri server"
    assert settings["EnvironmentFile"] == "-/home/user/diagri server/service.env"
    assert settings["ExecStart"] == (
        '"/home/user/diagri server/.venv/bin/growbridge" '
        '--config "/home/user/diagri server/100%%.toml" serve'
    )


@pytest.mark.parametrize(
    ("state", "stopped"),
    [("inactive", False), ("failed", False), ("active", True), ("activating", True)],
)
def test_update_guard_stops_only_a_running_unit(tmp_path, monkeypatch, state, stopped):
    import subprocess

    module = script("deploy_split")
    unit = tmp_path / ".config/systemd/user/diagri.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("# Managed by DiAGRI split deployment\n")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout=state + "\n")

    monkeypatch.setattr(subprocess, "run", fake_run)
    # systemd refuses to stop an inactive unit that failed to load ("not loaded"), which
    # made a rerun after a bad unit file abort before it could install the fixed unit.
    exec(module.UPDATE_GUARD, {})
    assert (["systemctl", "--user", "stop", "diagri"] in calls) is stopped


@pytest.mark.parametrize(
    "given",
    [
        ["--server", "s@host", "--admin", "alice"],
        ["--pi", "p@host", "--admin", "alice"],
        ["--pi", "p@host", "--server", "s@host"],
    ],
)
def test_deploy_requires_explicit_hosts(given, monkeypatch):
    module = script("deploy_split")
    monkeypatch.setattr(sys, "argv", ["deploy_split.py", *given])
    # A terminal, so only argument parsing can stop the run; nothing may reach the network.
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))

    def proceeded(*args, **kwargs):
        raise RuntimeError("deploy went ahead without every required argument")

    monkeypatch.setattr(module, "source_archive", proceeded)
    with pytest.raises(SystemExit) as stop:
        module.main()
    assert stop.value.code == 2


def test_bootstrap_uses_the_given_admin(tmp_path, monkeypatch):
    module = script("bootstrap_split")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(
        module.socket, "create_connection", lambda *a, **k: __import__("io").BytesIO()
    )
    monkeypatch.setattr(module, "run", lambda *args, **kwargs: None)
    (tmp_path / ".ssh").mkdir()
    args = SimpleNamespace(
        pi_host="pi@edge.example",
        host_key="ssh-ed25519 AAAA",
        device="AA:BB:CC:DD:EE:FF",
        port=8770,
        server_ip="192.0.2.11",
        edge_python="/home/user/diagri-edge/.venv/bin/python",
        admin="alice",
    )
    module.configure(tmp_path / "diagri-server", args)
    settings = load(tmp_path / ".config/diagri-server/config.toml")
    db = Database(settings.data_dir / "workflow.sqlite3")
    try:
        operators = Operators(db, SystemClock())
        assert operators.role("alice") == "admin"
    finally:
        db.close()


# Patterns only: nothing here names a real host or person.
PRIVATE_HOSTS = re.compile(
    r"(?<![\d.])(?:10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.\d{1,3}\.\d{1,3}(?![\d.])"
    r"|/[U]sers/"
    r"|/home/(?!user\b)[\w.-]+"
    r"|[\w.-]+@\d{1,3}(?:\.\d{1,3}){3}"
)
SCANNED = [
    "tests/test_split_deployment.py",
    "scripts/bootstrap_split.py",
    "scripts/deploy_split.py",
    "src/growbridge/remote_ble.py",
    "tests/transport/test_transport_ssh.py",
    "deploy/SPLIT-DEPLOYMENT.zh-CN.md",
    "docs/wiki/en/Configuration-Reference.md",
    "docs/wiki/zh-CN/Configuration-Reference.md",
]


def test_split_files_name_no_private_hosts():
    root = Path(__file__).resolve().parents[1]
    hits = [
        f"{name}:{number}: {line.strip()}"
        for name in SCANNED
        for number, line in enumerate((root / name).read_text().splitlines(), 1)
        if PRIVATE_HOSTS.search(line)
    ]
    assert hits == []
