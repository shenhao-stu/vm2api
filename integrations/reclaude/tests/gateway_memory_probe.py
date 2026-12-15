"""Measure a seat gateway's memory under concurrent large request bodies.

Run on the gateway host as root:

    python3 gateway_memory_probe.py TEMPLATE '[{"name": "10 x 2 MB", "bodies": [[10, 2000000]]}]' \\
        [--memory-mib 1536] [--set NODE_OPTIONS=--max-old-space-size=768]

For each scenario it starts a replica of the seat gateway container TEMPLATE —
the same image, the same read-only overlays, the same settings — with NO
network, fresh random secrets and an empty state directory, and beside it a
load container (gateway_memory_load.cjs) that shares only the replica's
loopback. Nothing here can reach a relay, a seat or the internet; the template
container is only inspected. Every replica, its state and its secrets are
removed when the scenario ends. A scenario's `bodies` are [count, bytes] pairs
sent at once; one line of JSON is printed per scenario.
"""
import argparse
import json
import os
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path

LOAD = Path(__file__).with_name("gateway_memory_load.cjs").read_text()
ROOT = Path("/root/gwprobe-%d" % os.getpid())


def sh(arguments, timeout=90, **more):
    return subprocess.run(arguments, capture_output=True, text=True, timeout=timeout, **more)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("template")
    parser.add_argument("scenarios")
    parser.add_argument("--memory-mib", type=int, default=0, help="the replica's memory limit; 0 = as the template")
    parser.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", help="a setting that differs from the template's")
    options = parser.parse_args()
    scenarios = json.loads(options.scenarios)
    settings = dict(item.split("=", 1) for item in options.set)
    inspection = json.loads(sh(["docker", "inspect", options.template]).stdout)[0]
    host, config = inspection["HostConfig"], inspection["Config"]
    source = Path(next(m["Source"] for m in inspection["Mounts"] if m["Destination"] == "/state"))
    environment = {**dict(entry.split("=", 1) for entry in config["Env"]), **settings}
    memory = options.memory_mib * 1048576 or host["Memory"]
    free = int(next(line.split()[1] for line in Path("/proc/meminfo").read_text().splitlines() if line.startswith("MemAvailable")))
    print(json.dumps({"host_available_mib": free // 1024, "replica_memory_mib": memory // 1048576,
                      "node_options": environment.get("NODE_OPTIONS"), "max_body": environment.get("KIN_MAX_BODY"),
                      "image": inspection["Image"][7:19]}), flush=True)
    if free < 1500 * 1024:
        print(json.dumps({"stopped": "host memory low"}))
        return
    ROOT.mkdir(mode=0o700)
    try:
        for number, scenario in enumerate(scenarios):
            free = int(next(line.split()[1] for line in Path("/proc/meminfo").read_text().splitlines() if line.startswith("MemAvailable")))
            if free < (memory or 0) // 1024 + 1100 * 1024:
                print(json.dumps({"scenario": scenario["name"], "skipped": "host has %d MiB available" % (free // 1024)}), flush=True)
                continue
            print(json.dumps(one(number, scenario, inspection, host, config, source, environment, memory)), flush=True)
    finally:
        shutil.rmtree(ROOT, ignore_errors=True)
        left = sh(["docker", "ps", "-a", "--filter", "label=vm2api.probe=1", "--format", "{{.Names}}"]).stdout.split()
        print(json.dumps({"left_behind": left, "scratch_removed": not ROOT.exists()}), flush=True)


def one(number, scenario, inspection, host, config, source, environment, memory):
    name = "vm2api-gwprobe-%d-%d" % (os.getpid(), number)
    state = ROOT / ("state-%d" % number)
    (state / "src/config").mkdir(parents=True, mode=0o700)
    for item in ("src/config/routing.json", "gateway-v2.public.json"):
        if (source / item).is_file():
            shutil.copyfile(source / item, state / item)
            os.chmod(state / item, 0o600)
    own = {**environment, "VM2API_ADMIN_PASSWORD": secrets.token_urlsafe(32), "VM2API_API_KEY": secrets.token_urlsafe(40),
           "VM2API_DB_SECRET": secrets.token_hex(32), "PORT": "18999", "HOST": "127.0.0.1",
           "PUBLIC_BASE_URL": "http://127.0.0.1:18999"}
    env_file = ROOT / ("env-%d" % number)
    env_file.write_text("".join("%s=%s\n" % pair for pair in own.items()))
    os.chmod(env_file, 0o600)
    arguments = ["docker", "run", "-d", "--name", name, "--restart", "no", "--network", "none", "--label", "vm2api.probe=1",
                 "--cpus", "1", "--pids-limit", str(host.get("PidsLimit") or 256)]
    if memory:
        arguments += ["--memory", str(memory), "--memory-swap", str(memory)]
    if host.get("ReadonlyRootfs"):
        arguments.append("--read-only")
    for path, options in (host.get("Tmpfs") or {}).items():
        arguments += ["--tmpfs", "%s:%s" % (path, options)]
    for capability in host.get("CapDrop") or []:
        arguments += ["--cap-drop", capability]
    for option in host.get("SecurityOpt") or []:
        arguments += ["--security-opt", option]
    arguments += ["--env-file", str(env_file), "-v", "%s:/state" % state,
                  "-v", "%s/gateway-v2.public.json:/opt/vm2api/src/config/gateway-v2.public.json:rw" % state]
    for mount in inspection["Mounts"]:
        target = mount["Destination"]
        if target.startswith("/opt/") and not target.endswith("gateway-v2.public.json"):
            arguments += ["--mount", "type=bind,src=%s,dst=%s,readonly" % (mount["Source"], target)]
    arguments += ["--entrypoint", config["Entrypoint"][0], inspection["Image"], *(config.get("Cmd") or [])]
    out = {"scenario": scenario["name"]}
    started = sh(arguments)
    if started.returncode:
        out["failed"] = "replica did not start: " + started.stderr.strip()[-200:]
        return out
    try:
        identity = sh(["docker", "inspect", "-f", "{{.Id}}", name]).stdout.strip()
        group = Path("/sys/fs/cgroup/system.slice/docker-%s.scope" % identity)
        highest, stop = [0], threading.Event()

        def watch():
            while not stop.is_set():
                try:
                    highest[0] = max(highest[0], int((group / "memory.current").read_text()))
                except (OSError, ValueError):
                    pass
                time.sleep(0.1)

        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        try:
            load = sh(["docker", "run", "--rm", "-i", "--name", name + "-load", "--label", "vm2api.probe=1",
                       "--network", "container:" + name, "--pid", "container:" + name, "--memory", "768m", "--cpus", "1",
                       "--env-file", str(env_file), "-e", "PROBE_SCENARIO=" + json.dumps(scenario),
                       "--entrypoint", "node", inspection["Image"], "-"], timeout=300, input=LOAD)
            for line in load.stdout.splitlines():
                try:
                    out.update(json.loads(line))
                except ValueError:
                    pass
            if load.returncode:
                out["load_exit"] = load.returncode
                out["load_error"] = load.stderr.strip()[-200:]
        except subprocess.TimeoutExpired:
            out["load_exit"] = "timeout"
        stop.set()
        watcher.join(2)
        condition = json.loads(sh(["docker", "inspect", "-f", "{{json .State}}", name]).stdout or "{}")
        out["replica"] = {"running": condition.get("Running"), "exit": condition.get("ExitCode"), "oom_killed": condition.get("OOMKilled"),
                          "cgroup_highest_mib": highest[0] // 1048576}
        try:
            out["replica"]["cgroup_peak_mib"] = int((group / "memory.peak").read_text()) // 1048576
            out["replica"]["events"] = {k: int(v) for k, v in (l.split() for l in (group / "memory.events").read_text().splitlines())
                                        if k in ("high", "max", "oom", "oom_kill") and int(v)}
        except (OSError, ValueError):
            pass
        logs = sh(["docker", "logs", "--tail", "300", name])
        fatal = [l.strip()[:170] for l in (logs.stdout + logs.stderr).splitlines()
                 if any(word in l for word in ("FATAL", "heap limit", "out of memory", "Allocation failed", "Killed"))]
        if fatal:
            out["replica"]["fatal"] = fatal[:3]
    finally:
        sh(["docker", "rm", "-f", name + "-load"])
        sh(["docker", "rm", "-f", name])
        shutil.rmtree(state, ignore_errors=True)
        env_file.unlink(missing_ok=True)
    return out


if __name__ == "__main__":
    main()
