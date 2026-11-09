# SPDX-License-Identifier: Apache-2.0
"""Report the execution environment, then exec an unmodified application."""
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile


def read(path):
    try:
        return pathlib.Path(path).read_text().strip()
    except FileNotFoundError:
        return None


performance = os.environ.get("WORKLOAD_PROFILE") == "performance"
workload = sys.argv[1]
port = int(os.environ.get("WORKLOAD_PORT", "0"))
token = os.environ.get("WORKLOAD_TOKEN", "")
packages = pathlib.Path("/usr/local/libexec/workload-packages.tsv").read_bytes()
probe = {
    "kernel": os.uname().release,
    "machine": os.uname().machine,
    "tsi_hijack": read("/sys/module/kernel/parameters/tsi_hijack"),
    "interfaces": sorted(p.name for p in pathlib.Path("/sys/class/net").iterdir()),
    "hardware_interfaces": sorted(p.name for p in pathlib.Path("/sys/class/net").iterdir()
                                  if (p / "device").exists()),
    "packages_sha256": hashlib.sha256(packages).hexdigest(),
}
print("KRUN_WORKLOAD_PROBE " + json.dumps(probe, sort_keys=True), flush=True)
if workload == "probe":
    sys.exit(0)

response = subprocess.run(
    ["curl", "--noproxy", "*", "--fail", "--silent", "--show-error",
     "--connect-timeout", "5", "--max-time", "10", os.environ["WORKLOAD_EGRESS_URL"]],
    check=True, stdout=subprocess.PIPE,
)
if response.stdout.decode() != token:
    raise RuntimeError("outgoing curl response did not match this run")
print("KRUN_WORKLOAD_EGRESS_OK", flush=True)

if workload in ("nginx", "nginx-proxy"):
    proxy = workload == "nginx-proxy"
    upstream = int(os.environ["WORKLOAD_UPSTREAM_PORT"]) if proxy else 0
    upstream_config = f"""
  upstream workload_upstream {{
    server 127.0.0.1:{upstream};
    keepalive 16;
  }}
""" if proxy else ""
    routes = f"""
    location = /ready {{ return 200 "{token}"; }}
    location / {{
      proxy_pass http://workload_upstream;
      proxy_http_version 1.1;
      proxy_set_header Connection "";
      proxy_set_header X-Workload-Token "{token}";
    }}
""" if proxy else "    root /tmp/workload-www;"

    if not proxy:
        pathlib.Path("/tmp/workload-www").mkdir(exist_ok=True)
        pathlib.Path("/tmp/workload-www/index.html").write_text(token)
        payload = (token.encode() * (1048576 // len(token) + 1))[:1048576]
        pathlib.Path("/tmp/workload-www/bulk.bin").write_bytes(payload)
    pathlib.Path("/tmp/workload-nginx.conf").write_text(f"""
worker_processes {1 if proxy else 2};
pid /tmp/workload-nginx.pid;
error_log /dev/stderr {'warn' if performance else 'info'};
events {{ worker_connections 1024; }}
http {{
  access_log {'off' if performance else '/dev/stdout'};
  {upstream_config}
  server {{
    listen 127.0.0.1:{port};
    listen [::1]:{port};
    {routes}
    keepalive_timeout 30;
  }}
}}
""")
    args = ["nginx", "-c", "/tmp/workload-nginx.conf", "-g", "daemon off;"]
elif workload == "redis":
    args = ["redis-server", "--bind", "127.0.0.1", "::1", "--port", str(port),
            "--protected-mode", "yes", "--save", "", "--appendonly", "no", "--dir", "/tmp"]
elif workload in ("dnsmasq", "dnsmasq-forward"):
    forwarding = workload == "dnsmasq-forward"
    pathlib.Path("/tmp/workload-hosts").write_text("".join(
        f"192.0.2.{i} many.test\n" for i in range(1, 161)
    ))
    args = ["dnsmasq", "--keep-in-foreground", "--conf-file=/dev/null",
            "--no-resolv", "--no-hosts", "--interface=lo", "--edns-packet-max=4096", f"--port={port}",
            "--user=root", "--group=root", "--address=/workload.test/192.0.2.42",
            "--addn-hosts=/tmp/workload-hosts", "--log-facility=-"]
    if forwarding:
        args += ["--cache-size=0", f"--server=127.0.0.1#{int(os.environ['WORKLOAD_UPSTREAM_PORT'])}"]
    if not performance:
        args.append("--log-queries")
elif workload == "skopeo":
    with tempfile.TemporaryDirectory(prefix="workload-registry-") as directory:
        directory = pathlib.Path(directory)
        (directory / "ca.crt").write_text(os.environ["WORKLOAD_REGISTRY_CA"])
        layout = directory / "image"
        upstream = int(os.environ["WORKLOAD_UPSTREAM_PORT"])
        subprocess.run(
            ["skopeo", "copy", "--preserve-digests", "--src-tls-verify=true",
             "--src-cert-dir", str(directory), f"docker://127.0.0.1:{upstream}/{token}:latest",
             f"oci:{layout}:latest"],
            check=True, timeout=30,
        )
        index = json.loads((layout / "index.json").read_text())
        manifest = os.environ["WORKLOAD_REGISTRY_MANIFEST"]
        if [entry["digest"] for entry in index["manifests"]] != [manifest]:
            raise ValueError("Registry manifest digest mismatch")

        def blob(digest):
            data = (layout / "blobs" / "sha256" / digest.removeprefix("sha256:")).read_bytes()
            if "sha256:" + hashlib.sha256(data).hexdigest() != digest:
                raise ValueError(f"Registry blob digest mismatch: {digest}")
            return data

        image = json.loads(blob(manifest))
        blob(image["config"]["digest"])
        layers = [entry["digest"] for entry in image["layers"]]
        if layers != json.loads(os.environ["WORKLOAD_REGISTRY_LAYERS"]):
            raise ValueError("Registry layer digests mismatch")
        for digest in layers:
            blob(digest)
    print("KRUN_WORKLOAD_SKOPEO_OK", flush=True)
    args = ["sleep", "infinity"]
else:
    raise ValueError(f"Unknown workload: {workload}")
os.execvp(args[0], args)
