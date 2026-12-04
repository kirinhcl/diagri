#!/usr/bin/env python3
"""Deploy from the Mac with interactive prompts; SSH/sudo passwords are not stored.

    python3 scripts/deploy_split.py --pi <pi-user>@<pi-host> --server <server-user>@<server-host> \
        --admin <operator-name>

Run in a normal terminal with access to both hosts. This installs dedicated user directories,
a restricted server-to-Pi key and a lingering server service. It leaves controls disabled.
"""

import argparse
import contextlib
import io
import json
import shlex
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen


class Remote:
    def __init__(self, host, socket):
        self.host = host
        self.options = [
            "-o",
            f"ControlPath={socket}",
            "-o",
            "ControlMaster=auto",
            "-o",
            "ConnectTimeout=20",
            "-o",
            "ConnectionAttempts=2",
            "-o",
            "ServerAliveInterval=10",
            "-o",
            "ServerAliveCountMax=3",
        ]

    def connect(self):
        try:
            subprocess.run(
                ["ssh", *self.options, "-o", "ControlPersist=600", "-MNf", self.host],
                check=True,
            )
        except subprocess.CalledProcessError as error:
            raise SystemExit(
                f"SSH connection to {self.host} failed (exit {error.returncode}). "
                "The install phase has not started. Check the SSH message above: a timeout "
                "requires checking device power, current IP, routing/ZeroTier and TCP port 22; "
                "'Permission denied' requires checking SSH credentials."
            ) from None

    def run(self, *args, capture=False, tty=False, input=None):
        result = subprocess.run(
            ["ssh", *self.options, *(["-tt"] if tty else ["-T"]), self.host, shlex.join(args)],
            input=input,
            stdout=subprocess.PIPE if capture else None,
            text=isinstance(input, str) or input is None,
            check=True,
        )
        return result.stdout.strip() if capture else None

    def close(self):
        subprocess.run(
            ["ssh", *self.options, "-O", "exit", self.host],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


PREPARE = """
from pathlib import Path
import sys
p = Path.home() / sys.argv[1]
marker = p / '.diagri-split-deployment'
if p.exists() and not marker.exists():
    raise SystemExit(f'{p} already exists and is not a managed deployment; left unchanged')
p.mkdir(mode=0o700, exist_ok=True)
marker.touch(mode=0o600)
print(p)
"""

UPDATE_GUARD = """
from pathlib import Path
import subprocess
p = Path.home() / '.config/systemd/user/diagri.service'
if p.exists():
    if '# Managed by DiAGRI split deployment' not in p.read_text():
        raise SystemExit(f'Existing unmanaged service left unchanged: {p}')
    # An inactive unit that failed to load cannot be stopped ("not loaded"); there is
    # nothing running then, and the rerun must go on to replace the unit file.
    state = subprocess.run(
        ['systemctl', '--user', 'show', '-p', 'ActiveState', '--value', 'diagri'],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    if state not in ('inactive', 'failed'):
        subprocess.run(['systemctl', '--user', 'stop', 'diagri'], check=True)
"""


def source_archive(root):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for name in ("pyproject.toml", "README.md", "LICENSE", "constraints-tested.txt", "src"):
            archive.add(
                root / name,
                arcname=name,
                filter=lambda entry: None if "__pycache__" in entry.name else entry,
            )
        archive.add(root / "scripts/bootstrap_split.py", arcname="scripts/bootstrap_split.py")
    return output.getvalue()


def wait_for_readings(server, root, config, port):
    probe = """
import json, sys
from growbridge.config import load
from urllib.request import Request, urlopen
s = load(__import__('pathlib').Path(sys.argv[1]))
request = Request(s.url + '/status', headers={'Authorization': 'Bearer ' + s.token})
with urlopen(request, timeout=5) as r:
    status = json.load(r)
health = status.get('health', {})
print(json.dumps({'health': health, 'data': status.get('data', {})}))
sys.exit(0 if health.get('connected') and health.get('stale') is False
         and health.get('protocol_version') == 1 else 1)
"""
    first_sample = None
    print("Waiting for live AC5 readings to advance...", flush=True)
    for _ in range(20):
        try:
            summary = server.run(root + "/.venv/bin/python", "-c", probe, config, capture=True)
            sample = json.loads(summary)["health"]["last_sample_at"]
            if first_sample is not None and sample > first_sample:
                print(summary)
                return
            first_sample = sample
        except subprocess.CalledProcessError:
            pass
        time.sleep(4)
    server.run("journalctl", "--user", "-u", "diagri", "-n", "50", "--no-pager")
    raise SystemExit(
        "Service installed, but live BLE telemetry is NOT verified. Close Spider Farmer on the "
        "phone/Mac, check Pi proximity/Bluetooth and server-to-Pi networking, then rerun."
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pi", required=True, help="<pi-user>@<pi-host>")
    parser.add_argument("--server", required=True, help="<server-user>@<server-host>")
    parser.add_argument("--admin", required=True, help="name of the first administrator")
    parser.add_argument("--device", help="Pi BLE MAC; otherwise select the scanned SF-GGS-PS5")
    parser.add_argument("--port", type=int, default=8770)
    args = parser.parse_args()
    if not sys.stdin.isatty():
        parser.error("Run in an interactive terminal for SSH host-key/password and sudo prompts")
    if not 1024 <= args.port <= 65535 or args.port == 8766:
        parser.error("--port must be 1024..65535 and different from 8766")
    root = Path(__file__).resolve().parents[1]
    payload = source_archive(root)
    with tempfile.TemporaryDirectory(prefix="diagri-deploy-", dir="/tmp") as folder:
        pi, server = Remote(args.pi, folder + "/p"), Remote(args.server, folder + "/s")
        try:
            print(
                "Connecting to the Pi and RTX3090 (SSH will ask for passwords if needed).",
                flush=True,
            )
            pi.connect()
            server.connect()
            pi_root = pi.run("python3", "-c", PREPARE, "diagri-edge", capture=True)
            server_root = server.run("python3", "-c", PREPARE, "diagri-server", capture=True)
            # Check the edge is reachable from the server as well as from this Mac.
            server.run(
                "python3",
                "-c",
                "import socket,sys; socket.create_connection((sys.argv[1],22),timeout=8).close()",
                args.pi.rsplit("@", 1)[-1],
            )
            server.run("python3", "-c", UPDATE_GUARD)
            # Tar receives only packaged source, never the Mac's configuration or databases.
            for remote, target, role in ((pi, pi_root, "edge"), (server, server_root, "server")):
                remote.run("tar", "-xzf", "-", "-C", target, input=payload)
                remote.run(
                    "python3",
                    target + "/scripts/bootstrap_split.py",
                    "install",
                    "--role",
                    role,
                    tty=True,
                )
            device = args.device
            if not device:
                scanned = json.loads(
                    pi.run(pi_root + "/.venv/bin/growbridge", "scan", capture=True)
                )
                print("Pi Bluetooth scan:", json.dumps(scanned, ensure_ascii=False, indent=2))
                matches = [item for item in scanned if item.get("name") == "SF-GGS-PS5"]
                if len(matches) != 1:
                    raise SystemExit(
                        "Need exactly one SF-GGS-PS5; rerun with --device MAC from the scan"
                    )
                device = matches[0]["address"]
            key = server.run("cat", ".ssh/diagri-edge.pub", capture=True)
            host_key = pi.run("cat", "/etc/ssh/ssh_host_ed25519_key.pub", capture=True)
            pi.run(
                "python3", pi_root + "/scripts/bootstrap_split.py", "authorize", "--public-key", key
            )
            server_ip = args.server.rsplit("@", 1)[-1]
            server.run(
                server_root + "/.venv/bin/python",
                server_root + "/scripts/bootstrap_split.py",
                "configure",
                "--device",
                device,
                "--pi-host",
                args.pi,
                "--edge-python",
                pi_root + "/.venv/bin/python",
                "--server-ip",
                server_ip,
                "--host-key",
                host_key,
                "--port",
                str(args.port),
                "--admin",
                args.admin,
            )
            home = server.run(
                "python3", "-c", "from pathlib import Path; print(Path.home())", capture=True
            )
            config = home + "/.config/diagri-server/config.toml"
            wait_for_readings(server, server_root, config, args.port)
            server.run("systemctl", "--user", "is-enabled", "diagri")
            server.run("systemctl", "--user", "is-active", "diagri")
            server.run("loginctl", "show-user", "-p", "Linger")
            url = f"http://{server_ip}:{args.port}/workbench"
            try:
                with urlopen(url, timeout=8) as response:
                    if response.status != 200:
                        raise SystemExit("Workbench did not return HTTP 200")
            except URLError as error:
                raise SystemExit(
                    f"AC5 data verified on server, but this Mac cannot open {url}: {error}. "
                    "Check server firewall and LAN routing."
                ) from error
            print(f"\nLive AC5 and Mac access verified. Open {url}")
            print(f"Operator: {args.admin}. Initial secret (stored privately on the server):")
            server.run("cat", home + "/.config/diagri-server/operator-secret")
            print("Controls are disabled. Model roles need separate credentials/configuration.")
            print("Keep both Linux devices powered and the RTX3090 host awake.")
        finally:
            for remote in (pi, server):
                with contextlib.suppress(OSError):
                    remote.close()


if __name__ == "__main__":
    main()
