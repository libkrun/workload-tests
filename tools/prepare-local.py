#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Stage immutable runtime artifacts and write a machine-local stack config."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--crun", type=Path, required=True)
    parser.add_argument("--libkrun", type=Path, required=True)
    parser.add_argument("--init", type=Path, required=True)
    parser.add_argument("--firmware", type=Path, required=True)
    parser.add_argument("--image", required=True, help="Exact local image content ID")
    parser.add_argument("--guest-kernel-prefix", required=True)
    parser.add_argument("--source", action="append", default=[], metavar="NAME=REPOSITORY")
    parser.add_argument("--output", type=Path, default=ROOT / ".cache/local.toml")
    args = parser.parse_args()
    image = "sha256:" + args.image.removeprefix("sha256:")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        parser.error("--image must be an image content ID")
    info = json.loads(subprocess.run(["podman", "image", "inspect", image],
                                     check=True, text=True, stdout=subprocess.PIPE).stdout)[0]
    if info["Id"].removeprefix("sha256:") != image.removeprefix("sha256:"):
        parser.error("Image inspection did not match the requested content ID")
    artifacts = {"bin/crun": args.crun, "lib/libkrun.so.2": args.libkrun,
                 "lib/libkrun_init.so.0.1.0": args.init,
                 "lib/libkrunfw.so.6.0.0": args.firmware}
    hashes = {name: digest(path.resolve(strict=True)) for name, path in artifacts.items()}
    key = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()[:20]
    prefix = ROOT / ".cache/stacks" / key
    for name, source in artifacts.items():
        destination = prefix / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            if digest(destination) != hashes[name]:
                raise RuntimeError(f"Staged artifact changed: {destination}")
        else:
            shutil.copyfile(source, destination)
            destination.chmod(0o755)
    for name, target in {"bin/krun": "crun", "lib/libkrun_init.so.0": "libkrun_init.so.0.1.0",
                         "lib/libkrunfw.so.6": "libkrunfw.so.6.0.0"}.items():
        path = prefix / name
        if not path.exists():
            path.symlink_to(target)
    wrapper = prefix / "bin/krun-runtime"
    content = ("#!/bin/sh\nexport LD_LIBRARY_PATH=" + shlex.quote(str(prefix / "lib"))
               + "\nexec " + shlex.quote(str(prefix / "bin/krun")) + ' "$@"\n')
    if wrapper.exists() and wrapper.read_text() != content:
        raise RuntimeError(f"Staged runtime wrapper changed: {wrapper}")
    if not wrapper.exists():
        wrapper.write_text(content)
        wrapper.chmod(0o755)
    sources = {}
    for value in args.source:
        name, path = value.split("=", 1)
        sources[name] = str(Path(path).expanduser().resolve(strict=True))
    data = "image = " + json.dumps(image) + "\n\n[podman]\nbinary = \"podman\"\n\n"
    for name in ("native", "candidate", "candidate-strict"):
        data += "[stacks." + name + "]\n"
        data += "backend = " + json.dumps("native" if name == "native" else "krun") + "\n"
        data += "runtime = " + json.dumps(str(prefix / ("bin/crun" if name == "native" else "bin/krun-runtime"))) + "\n"
        if name != "native":
            data += "guest_kernel_prefix = " + json.dumps(args.guest_kernel_prefix) + "\n"
            data += "[stacks." + name + ".libraries]\n"
            for label, path in {"libkrun": "libkrun.so.2", "init": "libkrun_init.so.0.1.0",
                                "firmware": "libkrunfw.so.6.0.0"}.items():
                data += label + " = " + json.dumps(str(prefix / "lib" / path)) + "\n"
        if name == "candidate-strict":
            data += '[stacks.candidate-strict.annotations]\n"krun.tsi_tcp_publication_strict" = "1"\n'
        data += "[stacks." + name + ".executables]\ncrun = " + json.dumps(str(prefix / "bin/crun")) + "\n"
        data += "[stacks." + name + ".sources]\n"
        for label, path in sources.items():
            data += json.dumps(label) + " = " + json.dumps(path) + "\n"
        data += "\n"
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(data)
    print(f"Configuration: {args.output}\nRuntime artifacts: {prefix}\nImage: {image}")


if __name__ == "__main__":
    main()
