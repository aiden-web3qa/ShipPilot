"""Real loopback gateway, isolated rooms and two simulated original stations."""

import base64
import hashlib
import io
import json
from contextlib import ExitStack
from uuid import uuid4
from zipfile import ZipFile

import httpx
import psycopg
import pytest
from PIL import Image

from lab.server import serve
from pilot.persist_service import Repository, locked
from pilot.trade_write import generate
from tests.trade_center import action, detail
from tools.trade_walk import team

SHIP = "ST-03"
RETURN = "RC-02"
START = "/dossier/"
NOTE = "根据模拟包裹双路原片逐项核对"
ROLES = ("shipping", "returns", "service", "risk", "manage", "ops")


def photo(fmt="PNG"):
    out = io.BytesIO()
    Image.new("RGB", (32, 32), "orange").save(out, format=fmt)
    return base64.b64encode(out.getvalue()).decode()


class Session:
    def __init__(self, env, url, stack, users):
        self.repo = env.repo
        self.c = {}
        for role, record in users.items():
            client = stack.enter_context(
                httpx.Client(
                    base_url=url,
                    trust_env=False,
                    timeout=300,
                    headers={
                        "X-Workbench": "1",
                        "Origin": url,
                        "Sec-Fetch-Site": "same-origin",
                        "Connection": "close",
                    },
                )
            )
            assert client.post("/identity/login", json=record).status_code == 200
            client.headers["X-User"] = record["username"]
            self.c[role] = client
        self.oid = 1

    def state(self, role="manage", oid=None, source="SIM", status=200):
        r = self.c[role].get(START + "state", params={"source": source, "oid": str(oid or self.oid)})
        assert r.status_code == status, r.text[:160]
        return r.json()

    def post(
        self,
        role,
        op,
        cid="",
        *,
        oid=None,
        source="SIM",
        status=200,
        cmd=None,
        version=None,
        revision=None,
        **extra,
    ):
        s = self.state(oid=oid, source=source)
        body = dict(
            source=source,
            oid=s["oid"],
            version=s["version"] if version is None else version,
            revision=s["revision"] if revision is None else revision,
            action=op,
            cid=str(cid),
            command_id=cmd or str(uuid4()),
            **extra,
        )
        return self.send(role, body, status)

    def send(self, role, body, status):
        r = self.c[role].post(START + "actions", json=body, headers={"Idempotency-Key": body["command_id"]})
        assert r.status_code == status, (role, body["action"], r.status_code, r.text[:300])
        return r.json()

    def file(self, role, version, name, status=200, oid=None):
        r = self.c[role].get(
            START + "file", params=dict(source="SIM", oid=str(oid or self.oid), version=version, name=name)
        )
        assert r.status_code == status, (
            name,
            r.status_code,
            r.text[:150] if r.status_code != 200 else "unexpected success",
        )
        return r.content

    def chain(self, station, op, **kw):
        who = "shipping" if station == SHIP else "returns"
        key = str(uuid4())
        r = self.c[who].post(
            "/chain/actions",
            headers={"Idempotency-Key": key},
            json=dict(action=op, station=station, command_id=key, **kw),
        )
        assert r.status_code == 200, r.text[:160]

    def collect(self, cid=""):
        station = RETURN if cid else SHIP
        who = "returns" if cid else "shipping"
        self.post(who, "prepare", cid)
        parcel = self.state()["events"][-1]["parcel"]
        assert self.post(who, "seal", cid, status=409)["code"] == "DOSSIER_NOT_READY"
        self.chain(station, "capture", parcel=parcel, mode="SIMULATED")
        q = self.repo.chain

        def wait(state):
            def ready():
                row = q.rows(station, parcel)[0]
                assert row["state"] not in ("BLOCKED", "INTERRUPTED"), row["issue"]
                return row if row["state"] == state else None

            with q.lock:
                row = q.lock.wait_for(ready, timeout=260)
                assert row and row["parcel"] == parcel
                return row

        values = dict(condition="", note="")
        if cid:
            values = dict(condition="SHORT", note=NOTE)
            self.chain(
                station,
                "inspect",
                attempt=wait("CAPTURED")["attempt"],
                ice_present=True,
                other_present=False,
                **values,
            )
        row = wait("REVIEW")
        self.chain(station, "approve", attempt=row["attempt"], **values)
        original = wait("SYNCED")
        self.post(who, "seal", cid)
        saved = self.state()["events"][-1]
        assert saved["receipt"] == original["receipt"] and saved["digest"] == original["digest"]
        assert sorted(f["name"] for f in saved["files"]) == sorted(
            [f["name"] for f in row["files"]] + ["chain.json"]
        )
        return saved


@pytest.fixture(scope="module")
def env_home(tmp_path_factory):
    # Keep initdb's native Windows path independent of the runner's ANSI code page.
    # Exercise Chinese paths at the user-facing backup and package boundaries below.
    return tmp_path_factory.mktemp("dossier")


@pytest.fixture(scope="module")
def lab(env_home):
    with locked(env_home), Repository(env_home).live() as env, serve(env.app) as url, ExitStack() as stack:
        users = team(env)
        with env.freeze, psycopg.connect(env.owner) as c:
            generate(c, 773, "2026-06-01", 1000)
            env.repo.change()
        yield Session(env, url, stack, users)


@pytest.fixture(scope="module")
def ready(lab):
    service = lab.c["service"]
    created = action(service, "create", shop=2, buyer=17, lines=[dict(sku=1, quantity=1)])
    lab.oid = created["oid"]
    print("ST-03 capture", flush=True)
    lab.ship = lab.collect()
    assert detail(service, lab.oid)["state"] == "SHIPPED"
    action(lab.c["shipping"], "sign", oid=lab.oid, revision=2)
    lab.cid = action(service, "claim", oid=lab.oid, revision=3, cents=100, scenario="SHORT")["cid"]
    print("RC-02 capture", flush=True)
    lab.ret = lab.collect(lab.cid)
    d = detail(service, lab.oid)
    assert d["cases"][0]["state"] == "RECEIVED" and d["cases"][0]["net"] == lab.ret["net_g"]
    print("Review", flush=True)
    lab.post("risk", "judge", lab.cid, status=409, note=NOTE, confirmed=True, decision="AGREE")
    lab.post("service", "submit", lab.cid, note=NOTE, image=photo())
    assert lab.state()["cases"][0]["warnings"]
    lab.post("risk", "judge", lab.cid, status=409, note=NOTE, confirmed=False, decision="DISPUTE")
    lab.post("risk", "judge", lab.cid, note=NOTE, confirmed=True, decision="DISPUTE")
    assert detail(service, lab.oid)["cases"][0]["state"] == "REVIEWED"
    lab.post("manage", "request", lab.cid, note=NOTE)
    assert lab.post("manage", "approve", lab.cid, status=403, note=NOTE)["code"] == "SAME_OPERATOR"
    lab.post("service", "submit", lab.cid, note=NOTE, image="")
    lab.post("manage", "approve", lab.cid, status=409, note=NOTE)
    lab.post("risk", "judge", lab.cid, note=NOTE, confirmed=True, decision="DISPUTE")
    lab.post("service", "request", lab.cid, note=NOTE)
    lab.post("manage", "reject", lab.cid, note=NOTE)
    assert lab.state()["cases"][0]["stage"] == "REWORK"
    lab.post("risk", "judge", lab.cid, note=NOTE, confirmed=True, decision="DISPUTE")
    lab.post("service", "request", lab.cid, note=NOTE)
    lab.post("manage", "approve", lab.cid, note=NOTE)
    lab.post("manage", "export", lab.cid)
    lab.result = lab.state()["events"][-1]
    lab.package = lab.file("manage", lab.result["version"], "dossier.zip")
    return lab


def test_cross_role_full_flow(ready):
    d = ready.state()
    assert d["cases"][0]["stage"] == "APPROVED"
    assert len({e["receipt"] for e in d["events"] if e["action"] == "seal"}) == 2
    assert ready.result["sha256"] == hashlib.sha256(ready.package).hexdigest()
    with ZipFile(io.BytesIO(ready.package)) as z:
        assert all(
            name in z.namelist()
            for name in (
                "case.json",
                "manifest.json",
                "review.txt",
                "proof.json",
                "shipping/clips/top.ts",
                "return/intake/side.ts",
                "return/intake/result.json",
                "shipping/evidence/receipt.json",
            )
        )
        assert "建议申诉" in z.read("review.txt").decode("utf-8-sig")
        assert json.loads(z.read("case.json"))["cid"] == str(ready.cid)


@pytest.mark.parametrize(
    "role,op,cid",
    [
        ("shipping", "approve", "1"),
        ("service", "judge", "1"),
        ("risk", "submit", "1"),
        ("ops", "prepare", ""),
        ("service", "prepare", ""),
        ("risk", "prepare", "1"),
        ("shipping", "prepare", "1"),
        ("returns", "prepare", ""),
        ("manage", "seal", "1"),
        ("service", "export", "1"),
        ("risk", "approve", "1"),
        ("returns", "withdraw", "1"),
    ],
)
def test_write_boundary(lab, role, op, cid):
    from pilot.dossier_actions import OPTIONS

    extra = {k: "" for k in OPTIONS[op]}
    assert lab.post(role, op, cid, oid=1, status=403, **extra)["code"] == "DOSSIER_DENIED"


@pytest.mark.parametrize("role", ["shipping", "returns", "risk", "service", "ops"])
def test_export_boundary(ready, role):
    ready.file(role, ready.result["version"], "dossier.zip", 403)


@pytest.mark.parametrize(
    "role,station",
    [
        ("service", SHIP),
        ("risk", SHIP),
        ("risk", RETURN),
        ("service", RETURN),
        ("shipping", RETURN),
        ("returns", SHIP),
    ],
)
def test_originals_scope(ready, role, station):
    saved = ready.ship if station == SHIP else ready.ret
    ready.file(role, saved["version"], "clips/top.ts", 403)
    assert not any(e.get("files") and e.get("station") == station for e in ready.state(role)["events"])


@pytest.mark.parametrize(
    "role,name,ref",
    [
        ("shipping", "clips/top.ts", "ship"),
        ("shipping", "evidence/lock.png", "ship"),
        ("manage", "evidence/receipt.json", "ret"),
        ("returns", "intake/inspection.png", "ret"),
        ("returns", "intake/result.json", "ret"),
        ("manage", "intake/side.ts", "ret"),
        ("manage", "evidence/manifest.json", "ship"),
        ("returns", "intake/product.png", "ret"),
        ("manage", "clips/side.ts", "ship"),
    ],
)
def test_original_bytes_match_central(ready, role, name, ref):
    from pilot import unified_hub

    saved = getattr(ready, ref)
    raw = ready.file(role, saved["version"], name)
    assert raw == unified_hub.read(ready.repo.chain.home, saved["attempt"], name)
    assert hashlib.sha256(raw).hexdigest() == next(f["sha256"] for f in saved["files"] if f["name"] == name)


@pytest.mark.parametrize(
    "name", ["../chain.json", "unknown.png", "intake/inspection.png", "dossier.zip", ""]
)
def test_file_allowlist(ready, name):
    ready.file("manage", ready.ship["version"], name, 404)


@pytest.mark.parametrize("uid", ["0", "-2", "1.0", "00000001", " 1", "100000000", "今天", ""])
def test_reject_aliases(lab, uid):
    r = lab.c["risk"].get(START + "state", params={"source": "SIM", "oid": uid})
    assert r.status_code == 422


def test_untrusted_session(lab):
    with httpx.Client(base_url=lab.c["shipping"].base_url, trust_env=False) as cli:
        assert cli.get(START + "state?source=SIM&oid=1").status_code == 401
    assert lab.state("ops", status=403)["code"] == "DOSSIER_DENIED"
    assert lab.c["service"].get(START + "state?source=SIM&oid=1&oid=2").status_code == 422
    assert (
        lab.c["returns"].get(START + "state?source=SIM&oid=1", headers={"X-User": "other"}).status_code
        == 401
    )


@pytest.mark.parametrize("source", ["DESK2", "sim", "", "BETA"])
def test_unknown_source(lab, source):
    lab.state(oid=1, source=source, status=422)


@pytest.mark.parametrize("description", ["", "短", "   ", "a" * 241, "abc\ndef", "发货\r信息"])
def test_notes(lab, description):
    lab.post("service", "submit", 1, oid=1, status=422, note=description, image="")


@pytest.mark.parametrize(
    "image", ["?", base64.b64encode(b"not a picture").decode(), photo("GIF"), "-" * 2800001, 123]
)
def test_bad_photo(lab, image):
    lab.post("service", "submit", 1, oid=1, status=422, note=NOTE, image=image)


def test_shadow_needs_picture(lab):
    lab.post("service", "submit", 7, oid=7, note=NOTE, image="")
    assert "补拍照片" in lab.state(oid=7)["cases"][0]["missing"]
    record = lab.post("service", "submit", 7, oid=7, note=NOTE, image=photo("JPEG"))
    assert "补拍照片" not in lab.state(oid=7)["cases"][0]["missing"]
    picture = lab.file("risk", record["version"], "supplement.png", oid=7)
    assert picture.startswith(b"\x89PNG") and b"Exif" not in picture
    lab.file("returns", record["version"], "supplement.png", 403, oid=7)


def test_more_and_partial_claim_isolation(lab):
    lab.post("risk", "judge", 8, oid=8, note=NOTE, confirmed=False, decision="MORE")
    assert lab.state(oid=8)["cases"][0]["stage"] == "MORE"
    lab.post("service", "submit", 8, oid=8, note=NOTE, image="")
    cases = lab.state(oid=8)["cases"]
    assert [a["cid"] for a in cases] == ["8", "9"]
    assert cases[0]["missing"] == ["发货原片"] and cases[1]["missing"] == ["发货原片", "售后说明"]
    lab.post("service", "submit", 7, oid=8, note=NOTE, image="", status=404)
    assert lab.post("returns", "prepare", 8, oid=8, status=409)["code"] == "DOSSIER_KIND"


def test_control_and_stale_version(lab):
    key = str(uuid4())
    args = dict(oid=12, cmd=key, version=0)
    assert not lab.post("shipping", "prepare", **args)["replayed"]
    assert lab.post("shipping", "prepare", **args)["replayed"]
    assert lab.post("shipping", "prepare", oid=13, cmd=key, status=409)["code"] == "DOSSIER_CONFLICT"
    assert lab.post("shipping", "prepare", oid=12, status=409)["code"] == "DOSSIER_DUPLICATE"
    assert (
        lab.post("shipping", "release", oid=12, note=NOTE, version=0, status=409)["code"]
        == "DOSSIER_CHANGED"
    )
    first = lab.state(oid=12)["events"][0]["parcel"]
    lab.post("shipping", "release", oid=12, note=NOTE)
    lab.post("shipping", "prepare", oid=12)
    assert lab.state(oid=12)["events"][-1]["parcel"] != first


def test_pause_blocks_export_and_writes(ready):
    state = ready.repo.data
    old = state.get("switching")
    state["switching"] = {"paused": ["exports"]}
    try:
        ready.file("manage", ready.result["version"], "dossier.zip", 409)
        assert (
            ready.post("service", "submit", 1, oid=1, note=NOTE, image="", status=409)["code"]
            == "DOSSIER_HOLD"
        )
    finally:
        if old is None:
            state.pop("switching")
        else:
            state["switching"] = old


def test_dossier_concurrent_creation(lab):
    from concurrent.futures import ThreadPoolExecutor

    def perform(role):
        body = dict(
            source="SIM",
            oid="20",
            cid="20",
            revision=1,
            version=0,
            action="submit",
            command_id=str(uuid4()),
            note=NOTE,
            image="",
        )
        return (
            lab.c[role]
            .post(START + "actions", json=body, headers={"Idempotency-Key": body["command_id"]})
            .status_code
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(perform, ["manage", "service"])) == [200, 409]
    assert len(lab.state(oid=20)["events"]) == 1


def test_original_desk_scoping(lab):
    from tests.storage_service import order

    order(lab.c["service"])
    row = lab.c["service"].get("/orders/list?source=DESK").json()["items"][0]
    s = lab.state(oid=row["id"], source="DESK")
    assert len(s["cases"]) == 1
    cid = s["cases"][0]["cid"]
    lab.post("service", "submit", cid, source="DESK", oid=row["id"], note=NOTE, image="")
    assert lab.state(oid=row["id"], source="DESK")["version"] == 1
    with psycopg.connect(lab.repo.env.owner) as c:
        c.execute("insert into ship_p1.sale_order values ('DEMO','OTHER','p','SHOP-B','981',1,now())")
    lab.state(oid="OTHER", source="DESK", status=404)


def test_hash_and_blob_damage(ready):
    from core.common import Problem
    from pilot import dossier_store as ds

    with psycopg.connect(ready.repo.env.owner) as c:
        with pytest.raises(Problem), c.transaction():
            c.execute(
                """update ship_dossier.dossier_event set actor='mutated'
                where oid=%s and version=1""",
                (str(ready.oid),),
            )
            ds.history(c, "SIM", str(ready.oid))
        with pytest.raises(RuntimeError, match="DOSSIER_RECONCILE"), c.transaction():
            c.execute(
                "update ship_dossier.dossier_file set value=substring(value from 2) where name='clips/top.ts'"
            )
            ds.reconcile(c)
        with pytest.raises(RuntimeError, match="DOSSIER_RECONCILE"), c.transaction():
            c.execute("alter table ship_dossier.dossier_event add column extra int")
            ds.reconcile(c)
        ds.reconcile(c)


@pytest.mark.parametrize("key", ["source", "oid", "cid", "pin", "approval", "sha256"])
def test_pack_matches_order_approval_and_archive(ready, key):
    from core.common import Problem
    from pilot import dossier_store

    with psycopg.connect(ready.repo.env.owner) as c:
        record = next(e for e in dossier_store.history(c, "SIM", str(ready.oid)) if e["action"] == "export")
        assert dossier_store.checked_files(c, record)["dossier.zip"] == ready.package
        (record if key in record else record["body"])[key] = "0" * 64
        with pytest.raises(Problem, match="DOSSIER_INTEGRITY"):
            dossier_store.checked_files(c, record)


def test_backup_includes_media_and_events(ready, tmp_path):
    from lab.cluster import temporary
    from pilot import dossier_store, persist_pg

    backup = tmp_path / "隔离演练" / "数据库备份"
    with ready.repo.env.freeze:
        result = persist_pg.dump(ready.repo.env.owner, backup)
    assert result["dossier"]["dossier_file"] >= 42
    with temporary() as owner:
        persist_pg.migrate(owner)
        target = backup / "dossier_file.bin"
        original = target.read_bytes()
        target.write_bytes(original[:-1])
        with pytest.raises(RuntimeError):
            persist_pg.restore(owner, backup)
        with psycopg.connect(owner) as c:
            assert not dossier_store.exists(c)
        target.write_bytes(original)
        assert persist_pg.restore(owner, backup) == result
        with psycopg.connect(owner) as c:
            events = dossier_store.history(c, "SIM", str(ready.oid), True)
            assert dossier_store.checked_files(c, events[-1])["dossier.zip"] == ready.package


def test_offline_check_requires_external_pin(ready, tmp_path):
    from cryptography.exceptions import InvalidSignature

    from core.common import Problem
    from pilot import dossier_pack
    from tools.check_dossier import check

    pin = ready.result["pin"]
    path = tmp_path / "模拟核对单.zip"
    path.write_bytes(ready.package)
    result = check(path, pin, ready.result["sha256"])
    assert result["oid"] == str(ready.oid) and result["cid"] == str(ready.cid)
    assert result["verified"] and result["simulated"] and result["files"] >= 42
    with pytest.raises(ValueError):
        check(path, pin, "0" * 64)
    assert dossier_pack.verify(ready.package, pin)["simulated"]
    with pytest.raises(Problem):
        dossier_pack.verify(ready.package, "0" * 64)
    for changed in ("case.json", "return/intake/side.ts", "manifest.json"):
        out = io.BytesIO()
        with ZipFile(io.BytesIO(ready.package)) as z, ZipFile(out, "w") as target:
            for name in z.namelist():
                target.writestr(name, z.read(name) + (b" " if name == changed else b""))
        with pytest.raises((Problem, InvalidSignature)):
            dossier_pack.verify(out.getvalue(), pin)


def test_refund_only_shared_dispatch_no_other_case_data(ready):
    lab = ready
    # Another claim for the same order must not leak earlier inspection or case attachments.
    ticket = action(lab.c["service"], "claim", oid=lab.oid, revision=6, cents=50, scenario="ONLY")
    cid = ticket["cid"]
    lab.post("service", "submit", cid, note=NOTE, image="")
    lab.post("risk", "judge", cid, note=NOTE, confirmed=True, decision="AGREE")
    lab.post("service", "request", cid, note=NOTE)
    lab.post("manage", "approve", cid, note=NOTE)
    v = lab.post("manage", "export", cid)["version"]
    raw = lab.file("manage", v, "dossier.zip")
    with ZipFile(io.BytesIO(raw)) as z:
        assert "shipping/clips/top.ts" in z.namelist()
        assert not any(k.startswith(("return/", "claim/")) for k in z.namelist())
        report = json.loads(z.read("case.json"))
        assert {x["cid"] for x in report["history"]} == {"", str(cid)}
        assert report["order"]["case"]["id"] == cid
    lab.post("manage", "withdraw", cid, note=NOTE)
    lab.file("manage", v, "dossier.zip", 409)
    assert lab.file("manage", lab.result["version"], "dossier.zip") == lab.package


def test_changed_evidence_invalidates_old_authorization(ready):
    ready.post("service", "submit", ready.cid, note=NOTE, image=photo())
    ready.file("manage", ready.result["version"], "dossier.zip", 409)
    assert ready.state()["cases"][0]["stage"] == "READY"
    ready.post("manage", "export", ready.cid, status=409)


@pytest.mark.parametrize("name", ["parcel", "receipt", "attempt"])
def test_lookup_from_central(ready, name):
    for leg in [ready.ship, ready.ret]:
        resp = ready.c["manage"].get("/orders/list", params=dict(source="SIM", q=leg[name]))
        assert resp.status_code == 200 and [e["id"] for e in resp.json()["items"]] == [ready.oid]


def test_block_prepared_bypass(lab):
    m = lab.c["manage"]
    oid = action(m, "create", shop=3, buyer=2, lines=[dict(sku=2, quantity=1)])["oid"]
    lab.post("shipping", "prepare", oid=oid)
    assert action(m, "dispatch", 409, oid=oid, revision=1)["code"] == "DOSSIER_REQUIRED"
    lab.post("shipping", "release", oid=oid, note=NOTE)
    assert action(m, "dispatch", oid=oid, revision=1)["revision"] == 2


def test_guard_review_book(lab):
    m = lab.c["manage"]
    oid = action(m, "create", shop=3, buyer=2, lines=[dict(sku=2, quantity=1)])["oid"]
    action(m, "dispatch", oid=oid, revision=1)
    action(m, "sign", oid=oid, revision=2)
    cid = action(m, "claim", oid=oid, revision=3, cents=1, scenario="SHORT")["cid"]
    lab.post("returns", "prepare", cid, oid=oid)
    assert (
        action(
            m, "receive", 409, oid=oid, revision=4, cid=cid, gross=2000, wrap=220, other=0, condition="完好"
        )["code"]
        == "DOSSIER_REQUIRED"
    )
    lab.post("returns", "release", cid, oid=oid, note=NOTE)
    action(m, "receive", oid=oid, revision=4, cid=cid, gross=2000, wrap=220, other=0, condition="完好")
    lab.post("service", "submit", cid, oid=oid, note=NOTE, image="")
    assert action(m, "review", 409, oid=oid, revision=5, cid=cid)["code"] == "DOSSIER_REQUIRED"


def test_unused_tickets_do_not_lock_legacy_review(lab):
    m = lab.c["manage"]
    oid = action(m, "create", shop=3, buyer=2, lines=[dict(sku=2, quantity=1)])["oid"]
    lab.post("shipping", "prepare", oid=oid)
    lab.post("shipping", "release", oid=oid, note=NOTE)
    action(m, "dispatch", oid=oid, revision=1)
    action(m, "sign", oid=oid, revision=2)
    cid = action(m, "claim", oid=oid, revision=3, cents=5, scenario="SHORT")["cid"]
    lab.post("returns", "prepare", cid, oid=oid)
    lab.post("returns", "release", cid, oid=oid, note=NOTE)
    action(m, "receive", oid=oid, revision=4, cid=cid, gross=2000, wrap=220, other=0, condition="完好")
    assert action(m, "review", oid=oid, revision=5, cid=cid)["revision"] == 6
