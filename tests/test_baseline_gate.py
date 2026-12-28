"""Negative and positive controls for the 1.2.0 regression gate."""

import json
import os
from xml.etree import ElementTree as ET

import pytest

from tools import baseline_report as gate
from tools.verify_baseline import external_temp


def test_baseline():
    source = gate.inventory()
    assert len(source["suites"]) == 28
    assert sum(map(len, source["suites"].values())) == 3316
    assert sum(map(len, source["browsers"].values())) == 390 + 63 + 66


@pytest.mark.parametrize("problem", ["", "duplicate", "renamed", "failure", "skipped", "error", "count"])
def test_junit_gate(tmp_path, problem):
    f = tmp_path / "tests.xml"
    suite = ET.Element(
        "testsuite", errors="0", failures="0", skipped="0", tests="3" if problem == "count" else "2"
    )
    ET.SubElement(suite, "testcase", classname="bin", name="a")
    b = ET.SubElement(suite, "testcase", classname="bin", name="b")
    if problem in ("error", "failure", "skipped"):
        ET.SubElement(b, problem)
    if problem in ("duplicate", "renamed"):
        b.set("name", "a" if problem == "duplicate" else "x")
    ET.ElementTree(suite).write(f)
    expected = [["bin", "b"], ["bin", "a"]]
    if problem:
        with pytest.raises(ValueError):
            gate.junit(f, expected)
    else:
        assert gate.junit(f, expected) == 2


@pytest.mark.parametrize(
    "problem", ["", "http", "errors", "simulated", "backend", "overflow", "missing", "wrong", "failed"]
)
def test_ui_gate(tmp_path, problem):
    folder = tmp_path / "chain-ui"
    folder.mkdir()
    file = folder / "checks.json"
    data = {
        "passed": True,
        "simulated": True,
        "backend": "local-server",
        "group": "chain-ui",
        "notes": ["a", "b"],
        "http": [],
        "errors": [],
        "layouts": [
            {"name": s, "width": w, "overflow": 0}
            for s in ("central", "return-review", "ship-review")
            for w in (320, 360, 768, 1024, 1360)
        ],
    }
    if problem in ("errors", "http"):
        data[problem].append(500)
    if problem == "failed":
        data["passed"] = False
    if problem == "simulated":
        data["simulated"] = False
    if problem == "backend":
        data["backend"] = "browser-fixture"
    if problem == "missing":
        data["layouts"].pop()
    if problem == "overflow":
        data["layouts"][0]["overflow"] = 5
    if problem == "wrong":
        data["notes"][1] = "a"
    file.write_text(json.dumps(data), encoding="utf-8")
    if problem:
        with pytest.raises(ValueError):
            gate.browser(file, gate.CHAIN, ["a", "b"])
    else:
        assert gate.browser(file, gate.CHAIN, ["a", "b"]) == 2


def test_temp_separate():
    with pytest.raises(ValueError):
        external_temp(gate.BASE / ".qa-hidden" / "test")
    env = external_temp(gate.BASE.parent / "private")
    assert set(env) == {"TEMP", "TMP", "TMPDIR"} and len(set(env.values())) == 1


@pytest.mark.parametrize("case", ["", "repeated", "files", "weight", "unverified", "station", "parcel"])
def test_pair_receipt(tmp_path, case):
    f = tmp_path / "receipt.json"
    a = {
        "station": "ST-03",
        "attempt": "a",
        "receipt": "one",
        "parcel": "QA-0001",
        "offline": "NET_OFFLINE",
        "central_files": 14,
        "matched_files": 13,
        "net_g": 1800,
    }
    b = dict(a, station="RC-02", attempt="b", receipt="two", central_files=27, matched_files=26)
    updates = {
        "station": {"station": "ST-03"},
        "files": {"matched_files": 13},
        "repeated": {"receipt": "one"},
        "weight": {"net_g": 1700},
        "parcel": {"parcel": "QA-0002"},
    }
    b.update(updates.get(case, {}))
    f.write_text(
        json.dumps(
            dict(transport="TLS-loopback", hardware="SIMULATED", verified=case != "unverified", rows=[a, b])
        ),
        encoding="utf-8",
    )
    if case:
        with pytest.raises(ValueError):
            gate.receipt(f)
    else:
        assert gate.receipt(f) == 39


def test_diagnostic_summary_only():
    from tools.verify_baseline import diagnosis

    output = list(
        diagnosis(
            "FAILED tests/example.py::test_one\nE   ValueError: no storage\nE  ValueError: password=private\nE   ValueError: https://private/\nraw body"
        )
    )
    assert output == ["FAILED tests/example.py::test_one", "E   ValueError: no storage"]


@pytest.mark.parametrize("terminal", ["BLOCKED", "INTERRUPTED"])
def test_network_terminal_fails_promptly(terminal):
    from types import SimpleNamespace

    from tests.chain_network import wait

    class Lock:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def wait_for(self, condition, timeout):
            if not condition():
                pytest.fail("A stopped station must not wait until the 240-second timeout")
            return True

    def rows(station):
        return [{"state": terminal, "issue": "BIND_FAILED"}]

    repo = SimpleNamespace(node_station="RC-02", chain=SimpleNamespace(lock=Lock(), rows=rows))
    with pytest.raises(AssertionError, match="BIND_FAILED"):
        wait(repo, "CAPTURED")


@pytest.mark.skipif(os.name != "nt", reason="Windows runner ACL")
@pytest.mark.parametrize("case", ["local", "nonempty", "outside", "wrong_sid", "fresh"])
def test_private_runner_directory(monkeypatch, tmp_path, case):
    from lab import cluster

    allowed = tmp_path / "runner"
    allowed.mkdir()
    target = (tmp_path if case == "outside" else allowed) / "cluster"
    target.mkdir()
    if case == "nonempty":
        (target / "existing").touch()
    monkeypatch.setenv("RUNNER_TEMP", str(allowed))
    monkeypatch.setenv("GITHUB_ACTIONS", "false" if case == "local" else "true")
    monkeypatch.setenv("RUNNER_OS", "Windows")
    monkeypatch.setattr(cluster.tempfile, "gettempdir", lambda: str(allowed))
    sid = "S-1-5-32-544" if case == "wrong_sid" else "S-1-5-21-111-222-333-1001"
    calls = []
    monkeypatch.setattr(cluster.subprocess, "check_output", lambda *a, **kw: f'"runner","{sid}"'.encode())
    monkeypatch.setattr(cluster.subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw)))
    if case in ("nonempty", "wrong_sid", "outside"):
        with pytest.raises(RuntimeError):
            cluster.runner_access(target)
    else:
        cluster.runner_access(target)
    if case == "fresh":
        ((cmd, kwargs),) = calls
        assert cmd[0].name == "icacls.exe"
        assert cmd[1:] == [target.resolve(), "/grant:r", "*" + sid + ":(OI)(CI)M"]
        assert kwargs["check"] is True
    else:
        assert not calls


@pytest.mark.parametrize("case", ["developer", "runner", "existing"])
def test_persistent_database_leaf(monkeypatch, tmp_path, case):
    from pathlib import Path

    from pilot import persist_pg

    base = tmp_path / "pg"
    base.mkdir()
    data = base / "data"
    seen = []

    def access(folder):
        assert not any(folder.iterdir())
        seen.append(folder)
        return case == "runner"

    def simulate(command, flag, directory, *args):
        assert (command, flag, directory) == ("initdb", "-D", data)
        assert data.is_dir() == (case == "runner")
        data.mkdir(exist_ok=True)
        assert not any(data.iterdir())
        assert Path(args[args.index("--pwfile") + 1]).exists()

    monkeypatch.setattr(persist_pg, "runner_access", access)
    monkeypatch.setattr(persist_pg, "run", simulate)
    if case == "existing":
        data.mkdir()
        with pytest.raises(RuntimeError, match="PG_CLUSTER_INCOMPLETE"):
            persist_pg._init(base, data, "fixture")
        assert not seen
        return
    persist_pg._init(base, data, "fixture")
    assert (data in seen) == (case == "runner")
    assert not seen[-1].exists()
    assert "fsync=on" in (data / "postgresql.conf").read_text(encoding="utf8")
