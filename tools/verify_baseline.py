"""Fresh Windows verification with a fixed inventory, including the two legacy tools."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.baseline_report import BASE, CHAIN, EXTRA, FAULT, inventory, publish, report, require
from tools.verify_network import environment


def external_temp(path):
    path = path.resolve()
    require(not path.is_relative_to(BASE), "TEMP must be outside the program directory")
    return {key: str(path) for key in ("TMPDIR", "TMP", "TEMP")}


def diagnosis(log):
    # Never upload raw logs, credentials, SQL or captured request/response data.
    for line in log.splitlines():
        if re.match(
            r"^(?:FAILED |ERROR |E +(?:initdb:|pg_ctl:|FATAL:)|E +[a-zA-Z0-9_.]+(?:Error|Exception):|E +assert |[a-zA-Z0-9_.]+Error:|tests[\\/][^ ]+:[0-9]+:)",
            line,
        ):
            if re.search(
                r"(?i)authorization|password|secret|api.key|token|cookie|://|bearer|@|-----BEGIN", line
            ):
                continue
            line = re.sub(r"[A-Za-z]:[\\/][^ ]*", "<path>", line)
            yield re.sub(r"[a-zA-Z0-9_-]{28,}", "<id>", line)[:180]


def run(root, label, argv, env, timeout=3600):
    print("START", label, flush=True)
    log = root / (label + ".log")
    with log.open("x", encoding="utf-8") as stream:
        process = subprocess.run(
            argv, cwd=BASE, env=env, stdout=stream, stderr=subprocess.STDOUT, timeout=timeout
        )
    if process.returncode:
        excerpts = list(dict.fromkeys(diagnosis(log.read_text(encoding="utf8", errors="replace"))))
        for line in excerpts[:18]:
            print("Failure detail |", line, flush=True)
    require(process.returncode == 0, f"{label} failed ({process.returncode}). Inspect {log}")
    print("PASS", label, flush=True)


def settings():
    env = environment()
    for key in list(env):
        if key.startswith(("SHIP_", "CHAIN_", "PYTEST_", "PG", "GH_", "GITHUB_TOKEN")) or key in (
            "DEEPSEEK_API_KEY",
            "P1_URL",
            "P1_SESSION",
            "PYTHONPATH",
            "PYTHONOPTIMIZE",
            "NODE_OPTIONS",
        ):
            env.pop(key)
    env.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    for key, path in (
        ("P1_PG_BIN", "node_modules/@embedded-postgres/windows-x64/native/bin"),
        ("P1_FFPROBE", "node_modules/@ffprobe-installer/win32-x64/ffprobe.exe"),
        ("NODE_PATH", ".local/node_modules"),
    ):
        env.setdefault(key, str(BASE / path))
    return env


PY = [sys.executable, "-B", "-u", "-m"]


def extras(root, name, env, scratch):
    dest = root / name
    dest.mkdir()
    args = [*PY, "pytest", "-q", "-p", "no:cacheprovider", "-W", "error", "--tb=short"]
    opts = {}
    if name == "pair":
        # Keep the original directory component in the JUnit class name.
        args.extend(["--rootdir=tests/baseline", "tests/baseline/WH1-双工位试运行/test_pair.py"])
    elif name in ("warehouse", "rc"):
        args.extend(sorted(f.as_posix() for f in Path("tests").glob(name + "_*.py")))
        if name == "warehouse":
            opts["WH_REPORT"] = str(dest)
    elif name == "chain":
        args.extend(["tests/chain_queue.py", "tests/intake_process.py", "tests/unified_hub.py"])
    elif name == "chain_network":
        args.append("tests/chain_network.py")
        opts["CHAIN_PAIR_REPORT"] = str(dest / "receipt.json")
    else:
        raise ValueError(name)
    run(
        root,
        name,
        [*args, "--basetemp=" + str(scratch / name), "--junitxml=" + str(dest / (name + ".xml"))],
        {**env, **opts},
    )
    if name == "warehouse":
        run(root, "warehouse-probe", [*PY, "tools.warehouse_probe", str(dest / "probes.json")], env)


def installed(root, installer, env, scratch):
    from tools.delivery_trial import Trial, digest

    require(digest(installer) == inventory()["exe_sha256"], "Expected original WH1 1.2.0 installer")
    user = scratch / "user"
    user.mkdir()
    trial = Trial(user)
    trial.env.update(external_temp(scratch))
    trial.run("clean-install", installer, "--silent")
    require(trial.channel()["current"] == "1.2.0", "Version mismatch")
    require(trial.cli("environment", "check")["ok"], "Environment check")
    require(trial.cli("deployment", "deploy")["role"] == "desk", "Unexpected role")
    slot = trial.slot()
    trial.env.update(CHAIN_REPORT=str(root), NODE_PATH=env["NODE_PATH"])
    for key in ("USERPROFILE", "LOCALAPPDATA", "APPDATA", "PATH", "TEMP", "TMP"):
        trial.env["CHAIN_BROWSER_" + key] = env[key]
    node = shutil.which("node.exe")
    require(node, "Node.js is required")
    cmd = [
        slot / "runtime/python.exe",
        "-E",
        "-s",
        "-B",
        "-X",
        "utf8",
        BASE / "tools/chain_walk.py",
        BASE / "tests/chain-ui.cjs",
        node,
    ]
    with (root / "installed.log").open("x", encoding="utf8") as stream:
        subprocess.run(
            cmd, cwd=slot, env=trial.env, check=True, stdout=stream, stderr=subprocess.STDOUT, timeout=1200
        )
    trial.run("post-walk-integrity", trial.exe, "--verify")
    (root / "installation.json").write_text(
        json.dumps(
            {
                "version": "1.2.0",
                "sha256": digest(installer),
                "verified": True,
            }
        ),
        encoding="utf-8",
    )


def browsers(root, env, keys, installer, scratch):
    if any(k.startswith("legacy/") for k in keys):
        old = dict(env, WORKBENCH_REPORT=str(root / "legacy"), IDENTITY_REPORT=str(root / "legacy"))
        for case in ["floor", "cases", "manage", "handoff", "layout"]:
            run(root, "legacy-" + case, [*PY, "pilot", "--workbench-test", case], old)
        run(root, "legacy-identity", [*PY, "pilot", "--identity-test"], old)
        for case in ["floor", "cases", "control", "login"]:
            run(root, "walk-" + case, [*PY, "tools.warehouse_walk", case, str(root / "walk")], env)
        run(root, "walk-manifest", ["node", "tests/warehouse-manifest.cjs", str(root / "walk")], env)
        run(
            root,
            "network-ui",
            [*PY, "pilot", "--network-test"],
            dict(env, NETWORK_REPORT=str(root / "network"), DR_BROWSER="1"),
        )
    if CHAIN in keys:
        if installer:
            installed(root, installer, env, scratch)
        else:
            run(root, "chain-ui", [*PY, "tools.chain_walk"], dict(env, CHAIN_REPORT=str(root)))
    if FAULT in keys:
        sample = BASE / "docs/evidence30/reconnect.mp4"
        run(
            root,
            "mock-ui",
            ["node", "tests/chain-ui.cjs"],
            dict(env, CHAIN_MOCK_VIDEO=str(sample), CHAIN_REPORT=str(root)),
        )


def main():
    ref = inventory()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["full", "ui", "fast", "automated", "chain-ui"], default="full")
    parser.add_argument("--suite", choices=sorted(ref["suites"]))
    parser.add_argument(
        "--installer", type=Path, help="Run the 63 integrated UI checks in the pinned installer"
    )
    parser.add_argument("--reports", type=Path)
    args = parser.parse_args()
    require(Path.cwd().resolve() == BASE, "Start from the repository root")
    suites = list(ref["suites"])
    ui = list(ref["browsers"])
    if args.suite:
        require(args.mode == "full", "Do not combine --suite with --mode")
        suites, ui = [args.suite], []
    elif args.mode in ("ui", "chain-ui"):
        suites = []
        if args.mode == "chain-ui":
            ui = [CHAIN, FAULT]
    elif args.mode == "fast":
        suites, ui = ["warehouse", "pair", "chain", "chain_network"], [CHAIN, FAULT]
    elif args.mode == "automated":
        ui = []
    if args.installer:
        require(
            CHAIN in ui and args.installer.is_file(), "--installer requires a browser run and installer"
        )
    start = datetime.now(timezone.utc)
    root = (args.reports or (Path("artifacts") / start.strftime("wh1-%Y%m%d-%H%M%S-%f"))).resolve()
    root.mkdir(exist_ok=False, parents=True)
    env = settings()
    # TEMP inherited from the old network helper may be inside the source tree.
    # Windows deployment checks require the data and program roots to be separate.
    tmp_parent = Path(os.environ["LOCALAPPDATA"]) / "Temp"
    if os.environ.get("GITHUB_ACTIONS") == "true":
        tmp_parent = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
    tmp_parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="wh1-", dir=tmp_parent) as tmp:
        scratch = Path(tmp)
        env.update(external_temp(scratch))
        for name in suites:
            if name in EXTRA:
                extras(root, name, env, scratch)
            else:
                run(
                    root, name, [*PY, "tools.verify_delivery", "--reports", str(root), "--suite", name], env
                )
        browsers(root, env, ui, args.installer, scratch)
    result = report(root, suites, ui, "installer" if args.installer else "source")
    result.update(started=start.isoformat(), finished=datetime.now(timezone.utc).isoformat())
    publish(root, result)
    print(json.dumps(result, ensure_ascii=True), flush=True)


if __name__ == "__main__":
    main()
