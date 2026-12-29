"""systemd helpers for the independent HTTP worker; never stop native OAuth."""
import argparse
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import time

from native_health import NativeHealth, daemon_process


def check_bind(host, port):
    with socket.socket() as sock:
        # Match HTTPServer.allow_reuse_address: a completed health connection's
        # TIME_WAIT is not an active listener. Do not enable SO_REUSEPORT.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))


def start_daemon(root, home, binding, reclaude, exit_ip, proc="/proc", wait=90):
    """One live daemon that has synced since it started. A running one is left as it is.

    Nothing starts the daemon when the seat's container does: its PID 1 is `sleep`.
    On 2026-12-18 two workers started on what the daemon had written before the reboot.
    """
    if (root / "auth-latch.json").exists():
        raise RuntimeError("native_not_ready")

    def daemons():
        return [p.name for p in Path(proc).iterdir() if p.name.isdigit() and daemon_process(proc, int(p.name))]

    running = daemons()
    if len(running) > 1:  # two on one HOME overwrite each other's state; see NATIVE-UPGRADE.md
        raise RuntimeError("several_native_daemons")
    if not running:
        address = subprocess.run(["curl", "--noproxy", "*", "-fsS", "--max-time", "18", "https://ifconfig.me/ip"],
                                 stdout=subprocess.PIPE, text=True, timeout=20).stdout.strip()
        if not exit_ip or address != exit_ip:
            raise RuntimeError("exit_not_verified")
        subprocess.run([reclaude, "service", "start"], check=True, timeout=60, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       env={**os.environ, "HOME": str(home), "RECLAUDE_AUTO_UPDATE": "0", "TZ": "UTC"})
    health = NativeHealth(home, binding, account_state=root, proc=proc)
    until = time.monotonic() + wait
    while True:
        failed = health.failed_health_checks()
        if not failed:
            state = health.state()
            synced = state["identities"]["claude"]["gateway"].get("last_check_at_ms") or 0
            if synced >= state["daemon"]["started_at_ms"]:  # not what the daemon before it had written
                return
        if time.monotonic() > until:
            raise RuntimeError(" ".join(["native_daemon_not_ready", *failed]))
        time.sleep(1)


def prepare(root, home, binding, host, port, proc="/proc"):
    health = NativeHealth(home, binding, account_state=root, proc=proc)
    if health.failed_health_checks() or (root / "auth-latch.json").exists():
        raise RuntimeError("native_not_ready")
    check_bind(host, port)
    for name in ("server.ready.safe.json", "server.stopped.safe.json"):
        (root / name).unlink(missing_ok=True)


def stop(root):
    ready = root / "server.ready.safe.json"
    if not ready.exists():
        return
    pid = json.loads(ready.read_text())["pid"]
    if type(pid) is not int or pid <= 1:
        raise ValueError("invalid_http_pid")
    process = Path("/proc") / str(pid)
    if not process.exists():
        return
    args = (process / "cmdline").read_bytes().split(b"\0")
    if b"native_http.py" not in args or str(root).encode() not in args:
        raise RuntimeError("http_pid_identity_mismatch")
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 60
    while process.exists() and time.monotonic() < deadline:
        time.sleep(.2)
    if process.exists():
        raise RuntimeError("http_stop_incomplete")


def arguments(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("daemon", "prepare", "stop"))
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--binding", type=int, required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--reclaude", help="the versioned executable; for `daemon`")
    parser.add_argument("--exit-ip", help="the address the seat must leave from; for `daemon`")
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = arguments()
    if args.action == "daemon":
        start_daemon(args.root, args.home, args.binding, args.reclaude, args.exit_ip)
    elif args.action == "prepare":
        prepare(args.root, args.home, args.binding, args.host, args.port)
    else:
        stop(args.root)
