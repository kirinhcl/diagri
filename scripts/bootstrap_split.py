#!/usr/bin/env python3
"""Linux half of deploy_split.py. Uses fresh, dedicated directories; never seeds experiments."""

import argparse
import json
import os
import secrets
import shlex
import socket
import subprocess
import sys
from pathlib import Path


def run(*args, **kwargs):
    return subprocess.run([str(arg) for arg in args], check=True, **kwargs)


def quote(value):
    """Quote one ExecStart= word; systemd unquotes only command lines, not path settings."""
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def unit_path(value):
    """A WorkingDirectory=/EnvironmentFile= value: taken verbatim, %-specifiers expanded."""
    text = str(value)
    if "\n" in text or text != text.strip() or not Path(text).is_absolute():
        raise SystemExit(f"Path cannot be written to a systemd unit: {text!r}")
    return text.replace("%", "%%")


def render_unit(root, env, config):
    return (
        "# Managed by DiAGRI split deployment\n"
        "[Unit]\nDescription=DiAGRI server with Raspberry Pi edge radio\n"
        "StartLimitIntervalSec=0\n\n[Service]\nType=simple\n"
        f"WorkingDirectory={unit_path(root)}\nEnvironmentFile=-{unit_path(env)}\n"
        f"ExecStart={quote(root / '.venv/bin/growbridge')} --config {quote(config)} serve\n"
        "Restart=always\nRestartSec=5\nTimeoutStopSec=45\nKillMode=control-group\n"
        "UMask=0077\nNoNewPrivileges=true\n\n[Install]\nWantedBy=default.target\n"
    )


def create_environment(root, *, version=None):
    """Use a private managed Python when the OS still uses 3.10 (Ubuntu 22.04)."""
    target = root / ".venv"
    python = target / "bin" / "python"
    if python.exists():
        run(python, "-c", "import sys; assert sys.version_info >= (3,11), 'Need Python >=3.11'")
        return python
    if (version or sys.version_info) >= (3, 11):
        run(sys.executable, "-m", "venv", target)
    else:
        bootstrap = root / ".bootstrap" / "bin" / "python"
        if not bootstrap.exists():
            run(sys.executable, "-m", "venv", root / ".bootstrap")
        run(bootstrap, "-m", "pip", "install", "uv==0.11.15")
        uv = bootstrap.parent / "uv"
        env = {
            **os.environ,
            "UV_PYTHON_INSTALL_DIR": str(root / ".python"),
            "UV_CACHE_DIR": str(root / ".uv-cache"),
        }
        run(uv, "python", "install", "3.12", "--no-bin", env=env)
        run(uv, "venv", "--python", "3.12", "--managed-python", "--seed", target, env=env)
    return python


def install(root, role):
    packages = ["python3-venv", "openssh-client"]
    if role == "edge":
        packages += ["bluez", "dbus", "rfkill"]
    run("sudo", "apt-get", "update")
    run("sudo", "apt-get", "install", "-y", *packages)
    run("sudo", "loginctl", "enable-linger", os.environ["USER"])
    if role == "edge":
        run("sudo", "systemctl", "enable", "--now", "bluetooth")
        run("sudo", "rfkill", "unblock", "bluetooth")
    python = create_environment(root)
    run(python, "-m", "pip", "install", "-c", root / "constraints-tested.txt", "-e", root)
    if role == "server":
        ssh = Path.home() / ".ssh"
        ssh.mkdir(mode=0o700, exist_ok=True)
        key = ssh / "diagri-edge"
        if not key.exists():
            run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "diagri-edge", "-f", key)
    else:
        run("bluetoothctl", "show")


def authorize(root, public_key):
    """The server key can run only the BLE worker, with no shell or forwarding."""
    key = public_key.strip()
    if not key.startswith("ssh-ed25519 ") or "\n" in key:
        raise SystemExit("Expected one Ed25519 public key")
    command = shlex.join([str(root / ".venv/bin/python"), "-m", "growbridge.remote_ble"])
    command = command.replace("\\", "\\\\").replace('"', '\\"')
    line = f'restrict,command="{command}" {key}'
    ssh = Path.home() / ".ssh"
    ssh.mkdir(mode=0o700, exist_ok=True)
    path = ssh / "authorized_keys"
    old = path.read_text() if path.exists() else ""
    if line not in old.splitlines():
        with path.open("a") as stream:
            stream.write(("\n" if old and not old.endswith("\n") else "") + line + "\n")
    path.chmod(0o600)


def configure(root, args):
    # Imported only after install() has created the environment; this subcommand uses its Python.
    from growbridge.archive.clock import SystemClock
    from growbridge.archive.db import Database
    from growbridge.config import Settings, load
    from growbridge.runtime import register_write_host
    from growbridge.workbench.auth import Operators

    host = args.pi_host.rsplit("@", 1)[-1]
    with socket.create_connection((host, 22), timeout=8):
        pass  # catches client isolation before enabling any service
    config_dir = Path.home() / ".config" / "diagri-server"
    config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = config_dir / "config.toml"
    known_hosts = Path.home() / ".ssh" / "diagri-known-hosts"
    pinned = f"{host} {args.host_key.strip()}\n"
    if known_hosts.exists() and known_hosts.read_text() != pinned:
        raise SystemExit("Pinned Raspberry Pi host key changed; verify it before replacing it.")
    known_hosts.write_text(pinned)
    known_hosts.chmod(0o600)
    data_dir = Path.home() / ".local" / "share" / "diagri-server"
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    backups = Path.home() / "diagri-backups"
    backups.mkdir(mode=0o700, exist_ok=True)
    values = dict(
        device=args.device,
        token=secrets.token_urlsafe(32),
        data_dir=str(data_dir),
        controls_enabled=False,
        auto_research=True,
        multi_user=True,
        port=8766,
        lan_bind=args.server_ip,
        lan_port=args.port,
        lan_hosts=[args.server_ip, "localhost", "127.0.0.1", socket.gethostname()],
        report_timezone="Europe/Helsinki",
        backup_dir=str(backups),
        ble_ssh_host=args.pi_host,
        ble_ssh_python=args.edge_python,
        ble_ssh_identity=str(Path.home() / ".ssh" / "diagri-edge"),
        ble_ssh_known_hosts=str(known_hosts),
    )
    Settings(**values)  # validate before writing
    if path.exists():
        existing = load(path)
        if existing.device != args.device or existing.ble_ssh_host != args.pi_host:
            raise SystemExit("Existing DiAGRI config names another device/edge; left unchanged.")
    else:
        with path.open("x") as stream:
            for key, value in values.items():
                stream.write(f"{key} = {json.dumps(value, ensure_ascii=False)}\n")
        path.chmod(0o600)
    settings = load(path)
    register_write_host(settings)
    db = Database(data_dir / "workflow.sqlite3")
    try:
        operators = Operators(db, SystemClock())
        if operators.role(args.admin) is None:
            secret = secrets.token_urlsafe(18)
            operators.add(args.admin, secret, "admin")
            secret_path = config_dir / "operator-secret"
            with secret_path.open("x") as stream:
                stream.write(secret + "\n")
            secret_path.chmod(0o600)
    finally:
        db.close()
    env = config_dir / "service.env"
    if not env.exists():
        env.write_text("# Optional Anthropic credentials; configure [roles.*] in config.toml.\n")
        env.chmod(0o600)
    unit = Path.home() / ".config" / "systemd" / "user" / "diagri.service"
    unit.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if unit.exists() and "# Managed by DiAGRI split deployment" not in unit.read_text():
        raise SystemExit(f"Existing unmanaged service left unchanged: {unit}")
    unit.write_text(render_unit(root, env, path))
    run("systemctl", "--user", "daemon-reload")
    run("systemctl", "--user", "enable", "diagri")
    run("systemctl", "--user", "restart", "diagri")
    print(f"DiAGRI configured: {path}")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["install", "authorize", "configure"])
    parser.add_argument("--role", choices=["edge", "server"], default="server")
    parser.add_argument("--public-key")
    parser.add_argument("--host-key")
    parser.add_argument("--device")
    parser.add_argument("--pi-host")
    parser.add_argument("--edge-python")
    parser.add_argument("--server-ip")
    parser.add_argument("--port", type=int, default=8770)
    parser.add_argument("--admin", help="name of the first administrator (configure)")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    if not (root / ".diagri-split-deployment").exists():
        raise SystemExit("Not a managed split deployment directory")
    if args.command == "install":
        install(root, args.role)
    elif args.command == "authorize":
        authorize(root, args.public_key)
    else:
        if not args.admin:
            parser.error("configure requires --admin")
        configure(root, args)


if __name__ == "__main__":
    main()
