"""Build the offline Windows x64 setup. Keep the DPAPI signing key off the release media."""

import argparse
import base64
import os
import subprocess
import tempfile
from hashlib import sha256
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from pilot.delivery_install import FORMAT, number

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "deploy/product"
MODULES = "adapters core db edge phase2 phase3 worker gateway lab ops pilot templates public config contracts tests/fixtures".split()
REFERENCES = [
    "System.Security",
    "System.IO.Compression",
    "System.Web.Extensions",
    "System.Windows.Forms",
    "System.Drawing",
]
EXTRA = [
    "docs/evidence-p3/runtime.json",
    "docs/evidence-p3/upgrade-recovery.json",
    "docs/evidence-p3/upgrade-success.json",
    "docs/evidence-pilot/restart/first-order.json",
    "docs/evidence-shift/chain.json",
]


def ensure(ok, message):
    if not ok:
        raise RuntimeError(message)


def compiler(out, src, resources=None, setup=False):
    csc = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    args = [str(csc), "/nologo", "/platform:x64", "/optimize+", "/codepage:65001", "/out:" + out.name]
    args.extend("/r:" + ref + ".dll" for ref in REFERENCES)
    if resources:
        args.extend(["/target:winexe", "/win32manifest:" + str(SRC / "app.manifest")])
        args.extend("/resource:" + name + "," + name for name in resources)
    if setup:
        args.append("/define:SETUP")
    subprocess.run([*args, str(SRC / src)], cwd=out.parent, check=True)


def inputs(runtime):
    seen = set()
    checked = set()
    for folder in [*(ROOT / x for x in MODULES), runtime]:
        ensure(folder.is_dir(), str(folder))
        for base, dirs, files in os.walk(folder):
            dirs[:] = [d for d in dirs if d not in ("__pycache__", ".pytest_cache")]
            for p in (Path(base), *Path(base).parents):
                if p not in checked:
                    ensure(not p.is_junction() and not p.is_symlink(), str(p))
                    checked.add(p)
            for filename in files:
                f = Path(base) / filename
                name = f.relative_to(runtime if folder == runtime else ROOT).as_posix()
                ensure(
                    name.lower() not in seen and not f.is_symlink(),
                    name,
                )
                ensure(
                    f.suffix.lower() not in (".pyc", ".pyo", ".key", ".pem", ".pfx", ".sqlite3", ".tmp")
                    or name.startswith("runtime/"),
                    name,
                )
                seen.add(name.lower())
                yield name, f
    for name in EXTRA:
        yield name, ROOT / name


def archive(runtime, dest):
    result = []
    with ZipFile(dest, "x", ZIP_DEFLATED, compresslevel=2) as z:
        for name, path in sorted(inputs(runtime)):
            raw = path.read_bytes()
            z.writestr(name, raw)
            result.append(sha256(raw).hexdigest() + " " + name + "\n")
    return "".join(result)


def build(runtime, key, out, releases):
    out.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=out) as scratch:
        t = Path(scratch)
        signer = t / "Signer.exe"
        compiler(signer, "Signer.cs")
        pub = subprocess.check_output([str(signer), "public", str(key)])
        (t / "trust").write_bytes(base64.b64decode(pub))
        compiler(t / "Runner.exe", "Package.cs", ["trust"])
        (t / "Runner.exe").rename(t / "runner")
        subprocess.check_output([str(signer), "sign", str(key), str(t / "runner"), str(t / "runnerSig")])
        print("Signing identity", sha256((t / "trust").read_bytes()).hexdigest(), flush=True)
        rows = archive(runtime, t / "payload")
        print("Payload files", rows.count("\n"), flush=True)
        for version in releases:
            number(version)
            target = out / ("ShipPilot-" + version + "-x64.exe")
            ensure(not target.exists(), "Use a new output directory")
            (t / "listing").write_bytes((version + " " + FORMAT + "\n" + rows).encode())
            subprocess.check_output(
                [str(signer), "sign", str(key), str(t / "listing"), str(t / "signature")]
            )
            compiler(
                t / "Setup.exe",
                "Package.cs",
                ["trust", "runner", "runnerSig", "listing", "signature", "payload"],
                True,
            )
            (t / "Setup.exe").rename(target)
            target.with_suffix(".lst").write_bytes((t / "listing").read_bytes())
            target.with_suffix(".sig").write_bytes((t / "signature").read_bytes())
            digest = sha256(target.read_bytes()).hexdigest()
            target.with_suffix(".exe.sha256").write_text(digest + "  " + target.name + "\n", "utf8")
            print(target.name, target.stat().st_size, digest, flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--key", type=Path, required=True)
    p.add_argument("--init-key", action="store_true")
    p.add_argument("--runtime", type=Path)
    p.add_argument("--version", action="append")
    p.add_argument("--out", type=Path)
    opts = p.parse_args()
    key = opts.key.resolve()
    ensure(not key.is_relative_to(ROOT), "Store protected keys outside the source tree")
    if opts.init_key:
        with tempfile.TemporaryDirectory(dir=key.parent) as tmp:
            target = Path(tmp) / "Signer.exe"
            compiler(target, "Signer.cs")
            subprocess.check_output([str(target), "create", str(key)])
            return
    if not (opts.version and opts.out and opts.runtime):
        p.error("Specify version, runtime and out")
    ensure(
        not key.is_relative_to(opts.runtime.resolve()) and not key.is_relative_to(opts.out.resolve()),
        "Keep keys separate",
    )
    build(opts.runtime.resolve(), key, opts.out.resolve(), opts.version)


if __name__ == "__main__":
    main()
