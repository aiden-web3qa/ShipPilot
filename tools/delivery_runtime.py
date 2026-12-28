"""Build the isolated Windows runtime from this project's locked offline environment.

Run with the project's 3.12 x64 virtual environment including pyserial==3.5.
The installation does not need pip, npm, Python, or access to the build host.
"""

import argparse
import base64
import hashlib
import importlib.metadata as metadata
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
STD = Path("runtime")
LIB = STD / "Lib/site-packages"
PG = "@embedded-postgres/windows-x64"
PROBE = "@ffprobe-installer/win32-x64"
DEV = {
    "mypy",
    "ruff",
    "pytest",
    "iniconfig",
    "pluggy",
    "mypy-extensions",
    "librt",
    "ast-serialize",
    "pathspec",
}
# Keep the application and private runtime reachable even if the caller is
# in an unrelated directory. No ambient PATH, user-site or executable .pth.
SEARCH = b"Lib\r\nDLLs\r\nLib\\site-packages\r\n..\r\n"
BLOCK = {"__pycache__", "site-packages", "test", "tests", "ensurepip", "idlelib", "venv", "turtledemo"}
IGNORE = {
    ".pyc",
    ".pyo",
    ".pyi",
    ".pxd",
    ".pxi",
    ".pyx",
    ".hpp",
    ".h",
    ".c",
    ".cpp",
    ".cc",
    ".a",
    ".lib",
    ".pdb",
    ".exp",
    ".obj",
    ".pth",
}
SKIP_META = {"RECORD", "INSTALLER", "REQUESTED", "direct_url.json"}
PRECHECK = """
import os, pathlib, sys, tkinter, ssl
root = pathlib.Path(sys.executable).resolve().parents[1]
if not sys.flags.isolated or not all(pathlib.Path(p).resolve().is_relative_to(root) for p in sys.path):
    raise SystemExit("Not isolated")
if not pathlib.Path(tkinter.Tcl().eval("info library")).resolve().is_relative_to(root):
    raise SystemExit("Tcl not local")
import fastapi, uvicorn, psycopg, cryptography, rfc8785, jwt, av, PIL, zxingcpp
import celery, redis, networkx, websockets, fakeredis, lightgbm, sklearn, onnx
import onnxruntime, asn1crypto, serial, httpx, jsonschema, sqlite3, psycopg_pool, numpy
from sklearn.ensemble import IsolationForest
from sklearn.linear_model import LogisticRegression
from PIL import Image
from serial.tools.list_ports import comports
import importlib.metadata as im
if im.version("pyserial") != "3.5": raise SystemExit("Missing serial support")
print("PASS isolated python and drivers", sys.version.split()[0], tkinter.TkVersion, flush=True)
"""


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def normalize(name):
    return re.sub("[-_.]+", "-", name).lower()


def locked(requirements):
    result = {}
    for row in requirements.splitlines():
        if not row or row.startswith("#"):
            continue
        require(
            re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*==[A-Za-z0-9][A-Za-z0-9.+!-]*", row),
            "Expected exact requirement",
        )
        name, version = row.split("==")
        name = normalize(name)
        require(name not in result, "Duplicate requirement")
        result[name] = version
    require(result.setdefault("pyserial", "3.5") == "3.5", "pyserial version")
    return {k: v for k, v in result.items() if k not in DEV}


def safe(path):
    require(
        bool(path.parts)
        and not path.anchor
        and ".." not in path.parts
        and not any(
            re.search(r'[<>:"|?*\x00-\x1f]', part) or part.endswith((" ", ".")) or Path(part).is_reserved()
            for part in path.parts
        ),
        "Unsafe path " + str(path),
    )


def private_tokens():
    return tuple(
        value.lower().encode(encoding)
        for base in {Path.home(), PROJECT, Path(sys.prefix), Path(sys.base_prefix)}
        for value in {str(base), base.as_posix(), str(base).replace("\\", "\\\\")}
        for encoding in ["utf8", "utf-16-le"]
    )


def inspect_bytes(data, path, expected, forbidden):
    if expected:
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
        require(digest == expected, "Wheel changed: " + path.as_posix())
    lower = data.lower()
    require(not any(t in lower for t in forbidden), "Build path in " + path.as_posix())
    require(
        not re.search(
            rb"-----begin (?:rsa |ec |openssh |encrypted )?private key-----\s+[a-z0-9/+]{24}", lower
        ),
        "Key in " + path.as_posix(),
    )


def tree(src):
    require(src.is_dir() and not src.is_junction() and not src.is_symlink(), "Invalid runtime input")
    for folder, dirs, names in os.walk(src, onerror=fail_walk):
        dirs[:] = sorted(d for d in dirs if d not in BLOCK)
        for directory in dirs:
            require(
                not (Path(folder) / directory).is_junction()
                and not (Path(folder) / directory).is_symlink(),
                "Linked runtime input",
            )
        for name in sorted(names):
            file = Path(folder) / name
            if file.suffix.lower() not in IGNORE:
                yield file.relative_to(src)


def fail_walk(error):
    raise error


def selected(package_path):
    p = Path(package_path)
    if set(p.parts) & BLOCK or p.suffix.lower() in IGNORE or p.name in SKIP_META:
        return False
    # Wheel command wrappers include an absolute build interpreter. We ship
    # neither those wrappers nor the virtual environment configuration.
    if ".." in p.parts:
        require(
            p.parts[:3] == ("..", "..", "Scripts") and len(p.parts) == 4, "Unexpected wheel destination"
        )
        return False
    safe(p)
    return True


class Payload:
    def __init__(self):
        self.sources: dict[Path, tuple[Path | bytes, str | None]] = {}
        self.notices = []

    def add(self, name, src, expected=None):
        dest = Path(name)
        safe(dest)
        require(dest not in self.sources, "Duplicate output: " + str(dest))
        self.sources[dest] = (src, expected)

    def standard(self, base):
        for name in (
            "python.exe",
            "pythonw.exe",
            "python3.dll",
            "python312.dll",
            "vcruntime140.dll",
            "vcruntime140_1.dll",
            "LICENSE.txt",
        ):
            self.add(STD / name, base / name)
        for folder in ("DLLs", "Lib", "tcl/tcl8.6", "tcl/tk8.6", "tcl/tcl8"):
            for relative in tree(base / folder):
                if "demos" not in relative.parts and not relative.name.startswith(
                    ("_test", "_ctypes_test")
                ):
                    self.add(STD / folder / relative, base / folder / relative)
        self.add(STD / "python312._pth", SEARCH)
        self.notices.append(
            dict(
                name="CPython",
                version=platform.python_version(),
                notices=["runtime/LICENSE.txt", "runtime/tcl/tk8.6/license.terms"],
                license="PSF-2.0 and bundled terms",
                source="https://www.python.org/downloads/",
            )
        )

    def wheels(self, site, requirements):
        for name, version in sorted(locked(requirements).items()):
            dist = metadata.distribution(name)
            require(
                dist.version == version and normalize(dist.name) == name,
                "Install pinned " + name + "==" + version,
            )
            require(Path(str(dist.locate_file(""))).resolve() == site.resolve(), "Foreign package " + name)
            files = dist.files
            if not files:
                raise ValueError("Missing RECORD " + name)
            notices = []
            for item in files:
                if not selected(item):
                    continue
                if item.hash is None or item.hash.mode != "sha256":
                    raise ValueError("Missing SHA-256: " + str(item))
                self.add(LIB / item, site / item, item.hash.value)
                if re.search(r"LICENSE|COPYING|NOTICE", item.name, re.I):
                    notices.append((LIB / item).as_posix())
            if name == "pyserial":
                notices.append("licenses/pyserial-BSD-3-Clause.txt")
            require(notices, "Missing notice: " + name)
            license_text = (
                dist.metadata.get("License-Expression") or dist.metadata.get("License") or "See notices"
            )
            if len(license_text) > 180:
                license_text = "See notices"
            self.notices.append(
                dict(
                    name=dist.name,
                    version=version,
                    license=license_text,
                    notices=sorted(notices),
                    source=f"https://pypi.org/project/{name}/{version}/",
                )
            )

    def native(self, base, lock):
        for name in (
            PG,
            PROBE,
            "vue",
            "@vue/runtime-dom",
            "@vue/runtime-core",
            "@vue/reactivity",
            "@vue/shared",
        ):
            where = Path("node_modules") / name
            source = base / where
            pkg = json.loads((source / "package.json").read_bytes())
            expected = lock["packages"][where.as_posix()]
            require(
                pkg["name"] == name
                and pkg["version"] == expected["version"]
                and expected["integrity"].startswith("sha512-"),
                "npm package version " + name,
            )
            if name in {PG, PROBE}:
                self.add(where / "package.json", source / "package.json")
                if name == PG:
                    notices = [(where / "LICENSE.md").as_posix(), "licenses/PostgreSQL.txt"]
                    self.add(where / "LICENSE.md", source / "LICENSE.md")
                    require(
                        json.loads((source / "native/pg-symlinks.json").read_bytes()) == [],
                        "Linked postgres payload",
                    )
                    for item in tree(source / "native"):
                        self.add(where / "native" / item, source / "native" / item)
                else:
                    self.add(where / "ffprobe.exe", source / "ffprobe.exe")
                    notices = ["licenses/GPL-3.0.txt", "licenses/ffprobe.txt"]
            else:
                path = "licenses/" + name.replace("/", "-") + "-LICENSE.txt"
                self.add(path, source / "LICENSE")
                notices = [path]
            self.notices.append(
                dict(
                    name=name,
                    version=pkg["version"],
                    license=pkg["license"],
                    source=expected["resolved"],
                    npm_integrity=expected["integrity"],
                    notices=notices,
                )
            )

    def copy(self, out):
        # Output is exclusively created. Nothing in a previous installation
        # will be overwritten on an interrupted or failed build.
        safe_roots = {"runtime", "node_modules", "licenses"}
        require({p.parts[0] for p in self.sources} == safe_roots, "Payload scope")
        require(
            all(Path(n) in self.sources for row in self.notices for n in row["notices"]),
            "Missing notice file",
        )
        out.mkdir(parents=True, exist_ok=False)
        for folder in sorted({p.parent for p in self.sources}):
            (out / folder).mkdir(parents=True, exist_ok=True)
        forbidden = private_tokens()

        def worker(name):
            source, expected = self.sources[name]
            if isinstance(source, bytes):
                data = source
            else:
                require(
                    not source.is_symlink() and source.resolve(strict=True) == source.absolute(),
                    "Linked input " + name.as_posix(),
                )
                data = source.read_bytes()
            inspect_bytes(data, name, expected, forbidden)
            with (out / name).open("xb") as stream:
                stream.write(data)
            return len(data)

        with ThreadPoolExecutor(6) as pool:
            total = sum(pool.map(worker, self.sources))
        return dict(
            files=len(self.sources),
            bytes=total,
            max_relative=max(len(str(p)) for p in self.sources),
            components=len(self.notices),
        )

    def licenses(self, site):
        # The locked NumPy distribution includes the complete GPL under
        # its GCC Runtime Library Exception notices.
        raw = next(site.glob("numpy-*.dist-info/licenses/LICENSE.txt")).read_bytes()
        gpl = raw[raw.index(b"                    GNU GENERAL PUBLIC LICENSE") :]
        require(b"END OF TERMS AND CONDITIONS" in gpl and b"Version 3, 29 June 2007" in gpl, "GPL notice")
        self.add("licenses/GPL-3.0.txt", gpl)
        self.add("licenses/pyserial-BSD-3-Clause.txt", SERIAL_LICENSE.encode("utf8"))
        self.add("licenses/PostgreSQL.txt", PG_LICENSE.encode("utf8"))
        self.add("licenses/ffprobe.txt", FFPROBE_NOTICE.encode("utf8"))
        self.add(
            "licenses/components.json",
            (
                json.dumps(
                    dict(
                        profile="windows-x64-local-pilot",
                        components=self.notices,
                        excluded="Build tools, test suites, headers, pip, npm, virtual environment wrappers",
                        redistribution_review_complete=False,
                        pending_review=[
                            "Corresponding sources and distribution terms for ffprobe, codecs, database and other native libraries",
                            "VC runtime redistribution and final signing",
                        ],
                    ),
                    indent=2,
                    sort_keys=True,
                )
                + "\n"
            ).encode("utf8"),
        )


SERIAL_LICENSE = """pySerial 3.5
Copyright (c) 2001-2020 Chris Liechti <cliechti@gmx.net>
All rights reserved.

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:

1. Redistributions of source code must retain the above copyright notice,
   this list of conditions and the following disclaimer.
2. Redistributions in binary form must reproduce the above copyright notice,
   this list of conditions and the following disclaimer in the documentation
   and/or other materials provided with the distribution.
3. Neither the name of the copyright holder nor the names of its contributors
   may be used to endorse or promote products derived from this software
   without specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
"""

PG_LICENSE = """PostgreSQL Database Management System
(formerly known as Postgres, then as Postgres95)

Copyright (c) 1996-2026, PostgreSQL Global Development Group
Copyright (c) 1994, The Regents of the University of California

Permission to use, copy, modify, and distribute this software and its
documentation for any purpose, without fee, and without a written agreement
is hereby granted, provided that the above copyright notice and this
paragraph and the following two paragraphs appear in all copies.

IN NO EVENT SHALL THE UNIVERSITY OF CALIFORNIA BE LIABLE TO ANY PARTY FOR
DIRECT, INDIRECT, SPECIAL, INCIDENTAL, OR CONSEQUENTIAL DAMAGES, INCLUDING LOST
PROFITS, ARISING OUT OF THE USE OF THIS SOFTWARE AND ITS DOCUMENTATION, EVEN
IF THE UNIVERSITY OF CALIFORNIA HAS BEEN ADVISED OF THE POSSIBILITY OF SUCH
DAMAGE.

THE UNIVERSITY OF CALIFORNIA SPECIFICALLY DISCLAIMS ANY WARRANTIES,
INCLUDING, BUT NOT LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND
FITNESS FOR A PARTICULAR PURPOSE. THE SOFTWARE PROVIDED HEREUNDER IS ON AN
"AS IS" BASIS, AND THE UNIVERSITY OF CALIFORNIA HAS NO OBLIGATIONS TO
PROVIDE MAINTENANCE, SUPPORT, UPDATES, ENHANCEMENTS, OR MODIFICATIONS.
"""

FFPROBE_NOTICE = """FFprobe (GyanD build, https://www.gyan.dev/ffmpeg/builds/)
ffprobe is free software; you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation; either version 3 of the License, or
(at your option) any later version.

ffprobe is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
GNU General Public License for more details.

See GPL-3.0.txt for the full terms. Source project: https://ffmpeg.org/.
This internal test kit does not include the corresponding build sources.
"""


def probe(out):
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "SYSTEMROOT",
            "WINDIR",
            "SYSTEMDRIVE",
            "COMSPEC",
            "TEMP",
            "TMP",
            "NUMBER_OF_PROCESSORS",
            "PROCESSOR_ARCHITECTURE",
            "PROCESSOR_IDENTIFIER",
        }
    }
    with tempfile.TemporaryDirectory() as scratch:
        env.update(LOCALAPPDATA=scratch, USERPROFILE=scratch, APPDATA=scratch)
        env["PATH"] = str(Path(env["SYSTEMROOT"]) / "System32")
        for cmd in (
            [out / "runtime/python.exe", "-E", "-s", "-B", "-X", "utf8", "-c", PRECHECK],
            [
                out / "runtime/pythonw.exe",
                "-E",
                "-s",
                "-B",
                "-X",
                "utf8",
                "-c",
                "import tkinter; tkinter.Tcl()",
            ],
            [out / "node_modules" / PG / "native/bin/postgres.exe", "--version"],
            [out / "node_modules" / PROBE / "ffprobe.exe", "-version"],
        ):
            result = subprocess.run(cmd, env=env, cwd=scratch, capture_output=True, timeout=120)
            if result.returncode != 0:
                raise RuntimeError(
                    str(Path(cmd[0]).name)
                    + " "
                    + str(result.returncode)
                    + " "
                    + result.stderr.decode("utf8", "replace")[-1600:]
                )
            print(
                result.stdout.decode("utf8", "replace").split("\n")[0] or f"PASS {Path(cmd[0]).name}",
                flush=True,
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--probe", action="store_true", help="Check existing image only")
    args = parser.parse_args()
    out = args.destination.resolve()
    if not args.probe:
        require(
            sys.platform == "win32"
            and sys.version_info[:2] == (3, 12)
            and platform.machine().upper() in {"AMD64", "X86_64"}
            and sys.maxsize > 2**32,
            "Use Windows x64 CPython 3.12",
        )
        require(sys.prefix != sys.base_prefix, "Build from a private venv")
        require(
            not out.exists()
            and not out.is_relative_to(PROJECT)
            and not out.is_relative_to(Path(sys.base_prefix)),
            "Use a fresh path outside the project",
        )
        site = Path(sys.prefix) / "Lib/site-packages"
        payload = Payload()
        payload.standard(Path(sys.base_prefix))
        payload.wheels(site, (PROJECT / "requirements.lock").read_text("utf8"))
        payload.native(PROJECT, json.loads((PROJECT / "package-lock.json").read_bytes()))
        payload.licenses(site)
        print("Validated payload list", len(payload.sources), flush=True)
        with tempfile.TemporaryDirectory(dir=out.parent, prefix="runtime-") as workdir:
            image = Path(workdir) / "image"
            result = payload.copy(image)
            probe(image)
            image.rename(out)
            print(result, flush=True)
    else:
        probe(out)


if __name__ == "__main__":
    main()
