"""Exercise signed EXEs in disposable Windows user directories. Never target an existing installation."""

import argparse
import json
import os
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from pilot import dr_archive, net_hub, net_node
from pilot.delivery_install import digest, number
from tools.dr_soak import action, listening, port


def ensure(value, message):
    if not value:
        raise RuntimeError(message)


def output(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf8")


def isolated(user):
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(
            ("P1_", "P2_", "SHIP_", "PYTHON", "TCL_", "TK_", "NODE_", "PG", "CELERY_")
        )
    }
    env.update(
        LOCALAPPDATA=str(user),
        APPDATA=str(user),
        USERPROFILE=str(user),
        PATH=os.environ["WINDIR"] + "\\System32;" + os.environ["WINDIR"],
    )
    return env


class Trial:
    def __init__(self, work):
        self.work = work
        self.app = work / "ShipPilotApp"
        self.exe = self.app / "ShipPilot.exe"
        self.env = isolated(work)
        self.steps = []

    def run(self, label, *args, expect=0):
        start = time.monotonic()
        child = subprocess.run(
            args,
            cwd=self.work,
            capture_output=True,
            timeout=1150,
            env=self.env,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if child.returncode != expect:
            raise RuntimeError(
                label + " " + str(child.returncode) + " " + child.stderr.decode("utf8", "replace")[-780:]
            )
        self.steps.append(
            dict(case=label, code=child.returncode, seconds=round(time.monotonic() - start, 3))
        )
        print("PASS", label, child.returncode, flush=True)
        return child.stdout.decode("utf8").strip()

    def channel(self):
        return json.loads((self.app / "channel.json").read_bytes())

    def slot(self):
        return self.app / "releases" / self.channel()["current"]

    def cli(self, label, *args):
        return json.loads(
            self.run(
                label,
                self.slot() / "runtime/python.exe",
                "-E",
                "-s",
                "-B",
                "-X",
                "utf8",
                "-m",
                "pilot.delivery",
                *args,
            )
        )

    def fresh(self, setup, version):
        self.run("clean-install", setup, "--silent")
        ensure(self.channel()["current"] == version and not self.channel()["previous"], "fresh version")
        self.run("wizard", self.exe, "--self-test")
        ensure(self.cli("environment", "check")["ok"], "preflight")
        ensure(self.cli("desk", "deploy")["role"] == "desk", "first deployment")
        self.run("startup", self.exe, "--smoke")
        ensure(self.cli("persistent-profile", "profile")["version"] == version, "profile")
        self.run("repeat-install", setup, "--silent")
        ensure(self.cli("still-configured", "profile")["role"] == "desk", "idempotent")
        self.run("no-rollback", self.exe, "--rollback", expect=2)
        original = self.slot() / "pilot/delivery.py"
        raw = original.read_bytes()
        try:
            original.write_bytes(raw + b"\n")
            self.run("changed-program", self.exe, "--verify", expect=2)
        finally:
            original.write_bytes(raw)
        signature = self.slot() / "release.sig"
        sig = signature.read_bytes()
        try:
            signature.write_bytes(sig[:-1] + bytes([sig[-1] ^ 1]))
            self.run("changed-signature", self.exe, "--verify", expect=2)
        finally:
            signature.write_bytes(sig)
        self.run("verified-again", self.exe, "--verify")

    def transfer(self, label):
        result = self.run(
            label,
            self.slot() / "runtime/python.exe",
            "-E",
            "-s",
            "-B",
            "-X",
            "utf8",
            "-m",
            "pilot.net_node",
            "once",
            "--home",
            self.work / "ShipPilotDeploy/Station",
        )
        row = json.loads(result)
        ensure(row["pending"] == 0 and row["last_receipt"], "Private client did not sync")
        return row["last_receipt"]

    def seed(self):
        central = self.work / "test-central"
        net_hub.initialize(central, port=port())
        dr_archive.configure(central, self.work / "vault", self.work / "escrow")
        with listening(central):
            ticket = self.work / "pair.json"
            net_hub.issue(central, "ST-03", ticket)
            view = self.cli("enroll", "deploy", "--role", "node", "--bundle", ticket)
            ensure(view["role"] == "node", "enrolled station")
            node = Path(view["node"])
            ensure(node == self.work / "ShipPilotDeploy/Station", "outside isolation")
            with net_node.station(node) as client:
                client.sync()
                action(central, "assign", station="ST-03", parcel="SIM-DP-001")
                ensure(client.sync()["job"], "missing assignment")
                client.act("start")
                client.act("finish")
                ensure(client.status()["pending"] == 2, "no offline items")
        self.steps.append(dict(case="sealed-offline", pending=2))

    def upgrade(self, setup, version):
        old = self.channel()["current"]
        ensure(number(old) < number(version), "needs newer version")
        home = self.work / "ShipPilotDeploy/Station"
        central = self.work / "test-central"
        before = digest(home / "node.sqlite3")
        self.run("upgrade", setup, "--silent")
        current = self.channel()
        ensure(current["current"] == version and current["previous"] == old, "version order")
        snap = self.work / "ShipPilotDeploy/Points" / current["point"]
        info = json.loads((snap / "inventory.json").read_bytes())
        ensure(
            info["pending"] == 2
            and info["files"]["node/node.sqlite3"] == before == digest(home / "node.sqlite3"),
            "pending snapshot",
        )
        ensure(all(digest(snap / k) == v for k, v in info["files"].items()), "snapshot changed")
        self.steps.append(dict(case="snapshot", files=len(info["files"]), pending=2))
        ensure(self.cli("new-profile", "profile")["role"] == "node", "role")
        with listening(central):
            receipt = self.transfer("new-client-sync")
            with net_node.station(home) as client:
                client.sync()
                check = net_hub.board(central)
                for alert in check["alerts"]:
                    if alert["station"] == "ST-03" and not alert["closed"]:
                        ensure(alert["code"] == "OFFLINE" and alert["cleared"], "unexpected active fault")
                        action(central, "claim", alert=alert["id"])
                        action(
                            central, "close", alert=alert["id"], reason="模拟换版后已核对工位心跳与补传回执"
                        )
                        self.steps.append(dict(case="offline-reviewed", cleared=True))
                self.second_job(central, client)
        self.restore_version(home, central, old, receipt, before)

    def second_job(self, central, client):
        client.sync()
        action(central, "assign", station="ST-03", parcel="SIM-DP-002")
        ensure(client.sync()["job"], "second assignment")
        client.act("start")
        client.act("finish")
        ensure(client.status()["pending"] == 2, "expected new events")

    def restore_version(self, home, central, old, receipt, before):
        changed = digest(home / "node.sqlite3")
        ensure(changed != before, "same data")
        self.run("rollback", self.exe, "--rollback")
        ensure(
            self.channel()["current"] == old and digest(home / "node.sqlite3") == changed,
            "rollback touched business data",
        )
        with listening(central):
            with net_node.station(home) as client:
                ensure(client.status()["pending"] == 2, "lost new events")
            another = self.transfer("old-client-sync")
            ensure(another != receipt, "old program unable to sync")
            with net_hub.transaction(central) as c:
                ensure(
                    net_hub.verify(c, receipt)["parcel"] == "SIM-DP-001"
                    and net_hub.verify(c, another)["parcel"] == "SIM-DP-002",
                    "receipt mismatch",
                )
        self.steps.append(dict(case="resumed", pending=0, receipts=2, retained_new=True, previous=old))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--setup", required=True, type=Path)
    parser.add_argument("--version", required=True)
    parser.add_argument("--base", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    number(args.version)
    setup = args.setup.resolve(strict=True)
    report = args.out.resolve()
    ensure(not report.exists(), "choose a new output file")
    report.parent.mkdir(exist_ok=True, parents=True)
    with TemporaryDirectory(prefix="dt-", dir=report.parent) as directory:
        t = Trial(Path(directory))
        if args.base:
            t.run("base", args.base.resolve(strict=True), "--silent")
            t.seed()
            t.upgrade(setup, args.version)
        else:
            t.fresh(setup, args.version)
        output(
            report,
            dict(
                version=args.version,
                sha256=digest(setup),
                simulated=True,
                production_open=False,
                field_signed=False,
                steps=t.steps,
            ),
        )


if __name__ == "__main__":
    main()
