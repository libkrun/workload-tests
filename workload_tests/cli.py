# SPDX-License-Identifier: Apache-2.0
import argparse
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time
import tomllib
import traceback
import uuid

from .checks import CHECKS, http_check, require
from .protocols import dns_query, redis_reply, redis_request
from .registry import Registry
from .upstreams import DNSForwarder, ReverseProxy

ROOT = Path(__file__).resolve().parents[1]
UPSTREAMS = {'nginx-proxy': ReverseProxy, 'dnsmasq-forward': DNSForwarder}
WORKLOADS = (*CHECKS, *UPSTREAMS, 'skopeo')


def dump(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def sha256(path):
    with open(path, "rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def command(args, timeout=30, env=None):
    result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, timeout=timeout, env=env)
    return {"argv": args, "exit_code": result.returncode,
            "stdout": result.stdout, "stderr": result.stderr}


class Podman:
    def __init__(self, config):
        settings = config.get("podman", {})
        self.prefix = [settings.get("binary", "podman")]
        self.env = dict(os.environ)

    def call(self, *args, timeout=30, check=True):
        result = command(self.prefix + list(args), timeout, self.env)
        if check and result["exit_code"]:
            raise RuntimeError(json.dumps(result, indent=2))
        return result


def stack_metadata(name, stack):
    runtime = Path(stack["runtime"]).expanduser().absolute()
    require(runtime.is_file() and os.access(runtime, os.X_OK), f"Runtime is not executable: {runtime}")
    metadata = {"name": name, "backend": stack["backend"], "runtime": str(runtime),
                "runtime_sha256": sha256(runtime), "runtime_version": command([str(runtime), "--version"]),
                "libraries": {}, "sources": {}, "executables": {}, "build": stack.get("build", "unspecified")}
    for label, path in stack.get("libraries", {}).items():
        path = Path(path).expanduser().resolve(strict=True)
        metadata["libraries"][label] = {"path": str(path), "sha256": sha256(path)}
    for label, path in stack.get("executables", {}).items():
        path = Path(path).expanduser().resolve(strict=True)
        metadata["executables"][label] = {"path": str(path), "sha256": sha256(path)}
    for label, path in stack.get("sources", {}).items():
        revision = command(["git", "-C", path, "rev-parse", "HEAD"])
        require(revision["exit_code"] == 0, f"Cannot read source revision: {path}")
        diff = command(["git", "-C", path, "diff", "--binary", "HEAD"])
        require(diff["exit_code"] == 0, f"Cannot read source changes: {path}")
        metadata["sources"][label] = {"path": path, "revision": revision["stdout"].strip(),
                                       "dirty": bool(diff["stdout"]),
                                       "diff_sha256": hashlib.sha256(diff["stdout"].encode()).hexdigest()}
    return metadata


def verify_probe(log, stack, host_kernel):
    probes = [line.split("KRUN_WORKLOAD_PROBE ", 1)[1] for line in log.splitlines()
              if "KRUN_WORKLOAD_PROBE " in line]
    require(len(probes) == 1, f"Expected one execution probe, found {len(probes)}")
    probe = json.loads(probes[0])
    if stack["backend"] == "krun":
        require(probe["kernel"] != host_kernel, "Workload ran on the host kernel")
        require(probe["kernel"].startswith(stack["guest_kernel_prefix"]), "Unexpected guest kernel")
        require(probe["tsi_hijack"] in ("Y", "1"), "Automatic TSI hijacking is disabled")
        require("lo" in probe["interfaces"] and set(probe["interfaces"]) <= {"lo", "dummy0"},
                "Guest has an unexpected network interface")
        require(not probe["hardware_interfaces"], "Guest has an attached network device")
    elif stack["backend"] == "native":
        require(probe["kernel"] == host_kernel, "Native control did not use the host kernel")
    else:
        raise ValueError(f"Unknown backend {stack['backend']}")
    return probe


@contextmanager
def egress_server(token):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = token.encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/egress"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def available_port():
    for _ in range(32):
        with socket.socket() as tcp, socket.socket(type=socket.SOCK_DGRAM) as udp:
            tcp.bind(("127.0.0.1", 0))
            port = tcp.getsockname()[1]
            try:
                udp.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("Could not select an available TCP/UDP port")


def ready(workload, port, token, log):
    if workload == "nginx":
        http_check("127.0.0.1", port, token)
    elif workload == "nginx-proxy":
        http_check("127.0.0.1", port, token, path="/ready")
    elif workload == "skopeo":
        require("KRUN_WORKLOAD_SKOPEO_OK" in log, "Waiting for the guest registry copy")
    elif workload == "redis":
        with socket.create_connection(("127.0.0.1", port), timeout=0.3) as client:
            with client.makefile("rb") as stream:
                client.sendall(redis_request("PING"))
                require(redis_reply(stream) == b"PONG", "Redis not ready")
    else:
        require(dns_query("127.0.0.1", port)[1] == {"192.0.2.42"}, "DNS not ready")


def capture(podman, container, directory, suffix=""):
    logs = podman.call("logs", container, check=False)
    (directory / f"container{suffix}.log").write_text(logs["stdout"] + logs["stderr"])
    inspect = podman.call("inspect", container, check=False)
    (directory / f"inspect{suffix}.json").write_text(inspect["stdout"] or json.dumps(inspect))
    if inspect["exit_code"]:
        return logs, None
    return logs, json.loads(inspect["stdout"])[0]


def run_case(podman, image, name, stack, metadata, workload, output,
             exercise=None, performance=False):
    directory = output / name / workload
    directory.mkdir(parents=True)
    token = "krun-workloads-" + uuid.uuid4().hex
    port = available_port()
    container = "krun-workload-" + uuid.uuid4().hex
    report = {"stack": name, "workload": workload, "status": "failed", "port": port,
              "checks": {}, "containers": [], "errors": [], "cleanup": []}
    started = time.monotonic()
    try:
        with egress_server(token) as url, ExitStack() as fixtures:
            fixture = None
            if workload == "skopeo":
                fixture = fixtures.enter_context(Registry(token, directory).run())
            elif workload in UPSTREAMS:
                fixture = fixtures.enter_context(UPSTREAMS[workload](token).run())
            runs = 3 if workload == "nginx" and not performance else 1
            for cycle in range(runs):
                current = f"{container}-{cycle}"
                report["containers"].append(current)
                args = ["run", "--detach", "--name", current, "--pull=never", "--network=host",
                        "--runtime", stack["runtime"], "--log-driver=k8s-file", "--stop-timeout=2",
                        "--env", f"WORKLOAD_PORT={port}", "--env", f"WORKLOAD_TOKEN={token}",
                        "--env", f"WORKLOAD_EGRESS_URL={url}"]
                if fixture is not None:
                    for key, value in fixture.environment.items():
                        args += ["--env", f"{key}={value}"]
                if performance:
                    args += ["--env", "WORKLOAD_PROFILE=performance"]
                if stack["backend"] == "krun":
                    args += ["--annotation", "krun.cpus=2", "--annotation", "krun.ram_mib=512"]
                for key, value in stack.get("annotations", {}).items():
                    args += ["--annotation", f"{key}={value}"]
                args += stack.get("extra_args", [])
                args += [image, workload]
                launch_started = time.monotonic()
                result = podman.call(*args, timeout=90, check=False)
                dump(directory / f"start-{cycle}.json", result)
                require(result["exit_code"] == 0, f"Container launch failed: {result['stderr']}")
                require(re.fullmatch(r"[0-9a-f]{64}\s*", result["stdout"]), "Missing container ID")
                deadline = time.monotonic() + 45
                last_error = "Guest probe and outgoing curl marker not observed"
                while time.monotonic() < deadline:
                    logs, info = capture(podman, current, directory, f"-{cycle}")
                    require(info and info["State"]["Running"], f"Container exited before readiness: {info and info['State']}")
                    combined = logs["stdout"] + logs["stderr"]
                    if "KRUN_WORKLOAD_EGRESS_OK" in combined:
                        try:
                            if performance and workload == "dnsmasq":
                                require(dns_query("127.0.0.1", port, tcp=True)[1] == {"192.0.2.42"},
                                        "DNS TCP not ready")
                            else:
                                ready(workload, port, token, combined)
                            break
                        except (OSError, ValueError, AssertionError) as error:
                            last_error = str(error)
                    time.sleep(0.01 if performance else 0.15)
                else:
                    raise TimeoutError(f"Workload readiness deadline: {last_error}")
                probe = verify_probe(combined, stack, os.uname().release)
                report["probe"] = probe
                report["launch_to_ready_seconds"] = time.monotonic() - launch_started
                report["egress_curl"] = True
                if stack["backend"] == "krun":
                    pid = info["State"]["Pid"]
                    maps = Path(f"/proc/{pid}/maps").read_text()
                    (directory / f"runtime-maps-{cycle}.txt").write_text(maps)
                    for library in metadata["libraries"].values():
                        require(library["path"] in maps, f"Expected loaded library absent: {library['path']}")
                if exercise:
                    checks = exercise(port, token, info, directory, fixture)
                elif fixture is not None:
                    checks = fixture.check(port)
                else:
                    checks = CHECKS[workload](port, token)
                report["checks"][str(cycle)] = checks
                capture(podman, current, directory, f"-{cycle}")
                removed = podman.call("rm", "--force", "--time=2", current, timeout=20, check=False)
                report["cleanup"].append(removed)
                require(removed["exit_code"] == 0, "Container removal failed")
            report["status"] = "passed"
            report["restart_cycles"] = runs - 1
    except Exception as error:
        report["errors"].append({"message": str(error), "traceback": traceback.format_exc()})
    finally:
        for current in report["containers"]:
            try:
                exists = podman.call("container", "exists", current, check=False)
                if exists["exit_code"] == 0:
                    capture(podman, current, directory, "-failure")
                    removed = podman.call("rm", "--force", "--time=2", current, timeout=20, check=False)
                    report["cleanup"].append(removed)
                    if removed["exit_code"]:
                        report["status"] = "failed"
                        report["errors"].append({"message": "Container cleanup failed", "command": removed})
                elif exists["exit_code"] != 1:
                    raise RuntimeError(f"Cannot establish container cleanup: {exists}")
            except Exception as error:
                report["status"] = "failed"
                report["errors"].append({"message": f"Cleanup failed: {error}"})
        report["duration_seconds"] = time.monotonic() - started
        dump(directory / "result.json", report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description="Podman/crun real application functional suite")
    parser.add_argument("action", choices=["list", "doctor", "run", "bench"])
    parser.add_argument("--config", type=Path, default=ROOT / ".cache/local.toml")
    parser.add_argument("--stack", action="append")
    parser.add_argument("--workload", action="append", choices=sorted(WORKLOADS))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--repetitions", type=int, default=7)
    parser.add_argument("--seconds", type=int, default=5)
    parser.add_argument("--warmup", type=int, default=2)
    parser.add_argument("--functional-results", type=Path)
    args = parser.parse_args(argv)
    if args.action == "list":
        print("\n".join(WORKLOADS))
        return 0
    with args.config.open("rb") as source:
        config = tomllib.load(source)
    podman = Podman(config)
    selected = args.stack or list(config["stacks"])
    stacks = {name: config["stacks"][name] for name in selected}
    info = podman.call("info", "--format=json")
    image = config["image"]
    require(re.fullmatch(r"sha256:[0-9a-f]{64}", image), "Use a locked local image content ID, not a mutable tag")
    image_info = podman.call("image", "inspect", image)
    metadata = {name: stack_metadata(name, stack) for name, stack in stacks.items()}
    provenance = {"schema_version": 1, "created_at": datetime.now(timezone.utc).isoformat(),
                  "host_kernel": os.uname().release, "podman": json.loads(info["stdout"]),
                  "image": json.loads(image_info["stdout"]), "stacks": metadata,
                  "suite_revision": command(["git", "-C", str(ROOT), "rev-parse", "HEAD"]),
                  "suite_diff_sha256": hashlib.sha256(command(["git", "-C", str(ROOT), "diff", "--binary", "HEAD"])["stdout"].encode()).hexdigest(),
                  "configuration": config,
                  "network": "host; implicit publication; no -p or virtio-net",
                  "performance_gating": False}
    if args.action == "doctor":
        print(json.dumps(provenance, indent=2))
        return 0
    output = args.output or ROOT / "results" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    output.mkdir(parents=True, exist_ok=False)
    dump(output / "provenance.json", provenance)
    if args.action == "bench":
        functional = None
        if args.functional_results:
            functional = json.loads(args.functional_results.read_text())
            previous = json.loads((args.functional_results.parent / 'provenance.json').read_text())
            require(previous['image'][0]['Id'] == provenance['image'][0]['Id'], 'Functional image differs')
            for name in stacks:
                for field in ['libraries', 'runtime_sha256', 'executables']:
                    require(previous['stacks'][name][field] == metadata[name][field],
                            f'Functional stack {field} differs')
            dump(output / 'functional-results.json', functional)
            dump(output / 'functional-provenance.json', previous)
        from .benchmark import run_benchmarks
        return run_benchmarks(podman, config, stacks, metadata, output, args, functional)
    results = []
    for name, stack in stacks.items():
        for workload in args.workload or WORKLOADS:
            report = run_case(podman, image, name, stack, metadata[name], workload, output)
            results.append(report)
            print(f"{name}/{workload}: {report['status']}", flush=True)
            if report["errors"]:
                print(report["errors"][0]["message"], file=sys.stderr, flush=True)
    dump(output / "results.json", {"schema_version": 1, "results": results,
                                   "passed": sum(r["status"] == "passed" for r in results),
                                   "failed": sum(r["status"] != "passed" for r in results)})
    print(f"Artifacts: {output}")
    return int(any(r["status"] != "passed" for r in results))
