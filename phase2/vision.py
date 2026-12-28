"""Scoped exact two-baseline search for isolated phase-two demonstrations."""

import base64
from collections import defaultdict
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from statistics import median
from time import perf_counter
from uuid import uuid4

from psycopg.types.json import Jsonb

from core.common import digest, require, utc
from phase2.vision_features import BOX as BOX
from phase2.vision_features import SPACE as SPACE
from phase2.vision_features import (
    SPEC,
    checksum,
    quality,
)
from phase2.vision_features import cosine as cosine
from phase2.vision_features import decode as decode
from phase2.vision_features import demo_photo as demo_photo
from phase2.vision_features import encode as encode
from phase2.vision_features import flat_photo as flat_photo
from phase2.vision_features import normalize as normalize
from phase2.vision_features import photo as photo
from phase2.vision_features import strata as strata

SKU = "SIM-CITRUS"
BATCH = "SIM-LOT-A"
PACK = "OPEN"
LAB_TIME = datetime(2025, 11, 1, 9, 0, tzinfo=UTC)
# This mapping is fixed in the lab. No shipping image is claimed to have come from a real customer.
SEEDS = {"S1": 11, "S2": 12, "S3": 13, "B1": 20, "B2": 21, "B3": 22}
DIM = 512


def synthetic_rows(tenant, shop, rid):
    rows = []
    query = encode(decode(demo_photo()), BOX)
    for i, (sample, seed) in enumerate(SEEDS.items()):
        kind = "shipment" if sample.startswith("S") else "batch"
        raw = photo(seed)
        im = decode(raw)
        captured = LAB_TIME + timedelta(minutes=2 * i)
        vector = encode(im, BOX)
        rows.append(
            dict(
                kind=kind,
                tenant_id=tenant,
                shop_id=shop,
                source_return=None,
                sample_id=sample,
                source_scope=f"shipment/{rid}" if kind == "shipment" else f"batch/{BATCH}",
                asset_sha=checksum(raw),
                roi_digest=digest(BOX),
                space_id=SPACE,
                sku=SKU,
                batch_id=BATCH,
                packaging=PACK,
                quality=quality(im, BOX),
                quality_rank=1 - i / 100,
                authorized=True,
                captured_at=captured,
                available_at=captured + timedelta(minutes=1),
                embedding=vector,
                meta=dict(box=BOX, view="top", version=1, calibration="SIM-CARD-01", seed=seed),
                cosine=cosine(query, vector),
            )
        )
    return rows


def _empty(reason):
    return dict(cosine=None, score=None, count=0, reason=reason, samples=[])


def _route(groups, minimum, failure):
    samples = []
    values = []
    for sid, group in groups.items():
        value = median([a["cosine"] for a in group])
        values.append(value)
        samples.append(
            dict(
                sample_id=sid,
                cosine=round(value, 7),
                views=len(group),
                sources=[
                    dict(
                        asset_sha=a["asset_sha"],
                        region=a["meta"]["box"],
                        version=a["meta"]["version"],
                        captured_at=utc(a["captured_at"]),
                        view=a["meta"]["view"],
                        quality_rank=a["quality_rank"],
                    )
                    for a in group
                ],
            )
        )
    out = _empty(failure)
    out.update(count=len(samples), samples=samples)
    if len(values) >= minimum:
        center = max(-1.0, min(1.0, median(values)))
        out.update(cosine=round(center, 7), score=round((center + 1) / 2, 7), reason=None)
    return out


def compare(rows, rid, asset_sha, at, space_id):
    """Preselect without looking at the similarity scores. Group physical samples before angles."""
    excluded = []
    seen = set()
    shipment: dict[str, list] = {}
    batch = defaultdict(list)

    def exclude(row, reason):
        excluded.append(
            dict(sample_id=row["sample_id"], asset_sha=row["asset_sha"], kind=row["kind"], reason=reason)
        )

    for row in sorted(rows, key=lambda a: (-a["quality_rank"], a["captured_at"], a["asset_sha"])):
        reason = None
        kind = row["kind"]
        sample = row["sample_id"]
        if not row["authorized"]:
            reason = "来源未获授权"
        elif row["space_id"] != space_id:
            reason = "向量版本不同"
        elif row["sku"] != SKU or row["batch_id"] != BATCH:
            reason = "商品或批次不符"
        elif row["packaging"] != PACK or row["meta"]["view"] != "top":
            reason = "包装状态或视角不符"
        elif row["captured_at"] >= at or row["available_at"] >= at:
            reason = "当时尚不可用"
        elif row["asset_sha"] == asset_sha or row["source_return"] == rid:
            reason = "待核退件自身"
        elif row["quality"]:
            reason = row["quality"]
        elif row["asset_sha"] in seen:
            reason = "素材重复"
        elif kind == "shipment" and (sample in shipment or len(shipment) >= 3):
            reason = "帧重复或超出三个预选帧"
        elif kind not in ("shipment", "batch"):
            reason = "来源类别不符"
        if reason:
            exclude(row, reason)
            continue
        seen.add(row["asset_sha"])
        if kind == "shipment":
            shipment[sample] = [row]
        else:
            batch[sample].append(row)
    problems = sorted({r["reason"] for r in excluded if r["kind"] == "shipment"})
    return dict(
        shipment=_route(shipment, 1, "无可用的原单画面" + ("，" + "、".join(problems) if problems else "")),
        batch=_route(batch, 3, f"独立留样不足，当前 {len(batch)} 份，至少需 3 份"),
        excluded=excluded,
    )


def lock_scope(c, tenant, shop):
    # Serialize a small lab reference set against withdrawals. No other store shares this lock.
    c.execute(
        "select pg_advisory_xact_lock(hashtextextended(%s,0))", ("vision:" + digest([tenant, shop, BATCH]),)
    )


def coverage(c, tenant, shop, rid, candidate):
    """Read-only backfill audit. The same reference is encoded separately in each space."""
    require(isinstance(candidate, str) and candidate.strip(), 422, "VISION_SPACE")
    lock_scope(c, tenant, shop)
    # A single snapshot prevents two counts from observing different backfill states.
    rows = c.execute(
        """select v.kind,v.source_scope,v.sample_id,v.asset_sha,v.roi_digest,v.space_id,
                  v.meta,v.embedding
           from p2_vector v
           where v.tenant_id=%s and v.shop_id=%s and v.sku=%s and v.batch_id=%s and v.packaging=%s
             and v.space_id in (%s,%s) and v.authorized and v.quality is null
             and v.captured_at<statement_timestamp() and v.available_at<statement_timestamp()
             and v.meta->>'view'='top' and v.source_return is distinct from %s
             and ((v.kind='shipment' and v.source_scope=%s) or (v.kind='batch' and v.source_scope=%s))
             and not exists (select 1 from p2_sample_withdrawal d where d.tenant_id=v.tenant_id
                 and d.shop_id=v.shop_id and d.batch_id=v.batch_id and d.sample_id=v.sample_id)
             and not exists (select 1 from p2_vector r where r.tenant_id=v.tenant_id
                 and r.shop_id=v.shop_id and r.kind='return' and r.source_return=%s
                 and r.asset_sha=v.asset_sha)""",
        (tenant, shop, SKU, BATCH, PACK, SPACE, candidate, rid, f"shipment/{rid}", f"batch/{BATCH}", rid),
    )
    active: dict[tuple, list] = {}
    rebuilt: dict[tuple, list] = {}
    for row in rows:
        meta = row["meta"]
        version, box = meta.get("version"), meta.get("box")
        if (
            type(version) is not int
            or version < 1
            or not isinstance(box, list)
            or len(box) != 4
            or not all(type(x) in (int, float) and 0 <= x <= 1 for x in box)
            or box[0] >= box[2]
            or box[1] >= box[3]
            or digest(box) != row["roi_digest"]
        ):
            continue
        key = (
            row["kind"],
            row["source_scope"],
            row["sample_id"],
            row["asset_sha"],
            version,
            row["roi_digest"],
        )
        space = active if row["space_id"] == SPACE else rebuilt
        space[key] = row["embedding"]

    shared = active.keys() & rebuilt.keys()
    required, covered = len(active), len(shared)
    # A fixed, score-independent probe avoids using the current return as a reference.
    # Never compare the old probe vector to a candidate embedding, even for the same image.
    probe = min((key for key in active if key[0] == "shipment"), default=None)

    def exact(vectors):
        if probe is None or probe not in vectors:
            return []
        ranked = sorted(
            (cosine(vectors[probe], vectors[k]), k)
            for k in active.keys() & vectors.keys()
            if k[3] != probe[3]
        )
        return [
            dict(unit=digest(k), sample_id=k[2], cosine=round(score, 7)) for score, k in reversed(ranked)
        ]

    baseline = exact(active)
    trial = exact(rebuilt)
    return dict(
        active_space=SPACE,
        candidate_space=candidate,
        required=required,
        covered=covered,
        coverage=covered / required if required else None,
        eligible_for_review=bool(baseline and covered == required and len(trial) == len(baseline)),
        exact=dict(probe=digest(probe) if probe else None, active=baseline, candidate=trial),
        missing=[digest(k) for k in sorted(active.keys() - shared)],
    )


def _insert(c, row):
    c.execute(
        """insert into p2_vector(tenant_id,shop_id,source_scope,kind,sample_id,source_return,
        asset_sha,roi_digest,space_id,sku,batch_id,packaging,captured_at,available_at,authorized,
        quality,quality_rank,meta,embedding)
        values (%(tenant_id)s,%(shop_id)s,%(source_scope)s,%(kind)s,%(sample_id)s,%(source_return)s,
        %(asset_sha)s,%(roi_digest)s,%(space_id)s,%(sku)s,%(batch_id)s,%(packaging)s,%(captured_at)s,
        %(available_at)s,%(authorized)s,%(quality)s,%(quality_rank)s,%(meta)s,%(embedding)s::real[])
        on conflict do nothing""",
        dict(row, meta=Jsonb(row["meta"])),
    )


def _seed(c, tenant, shop, rid):
    removed = {
        row["sample_id"]
        for row in c.execute(
            """
        select sample_id from p2_sample_withdrawal where tenant_id=%s and shop_id=%s and batch_id=%s""",
            (tenant, shop, BATCH),
        )
    }
    for row in synthetic_rows(tenant, shop, rid):
        if row["sample_id"] not in removed:
            _insert(c, row)
    return removed


def _scan(c, tenant, shop, rid, at, query, backend):
    import json

    from psycopg import sql

    # Use a bound value for the query and fixed SQL identifiers. Search only scoped reference partitions.
    pg = backend == "pgvector"
    extra = (
        sql.SQL(",1-(projected OPERATOR(public.<=>) %s::public.vector(512)) as cosine")
        if pg
        else sql.SQL("")
    )
    args = ([json.dumps(query)] if pg else []) + [
        tenant,
        shop,
        SKU,
        BATCH,
        PACK,
        SPACE,
        at,
        at,
        f"shipment/{rid}",
        f"batch/{BATCH}",
    ]
    rows = c.execute(
        sql.SQL("""select tenant_id,shop_id,source_scope,kind,sample_id,source_return,asset_sha,
         roi_digest,space_id,sku,batch_id,packaging,captured_at,available_at,authorized,quality,quality_rank,
         meta,embedding{} from p2_vector v where tenant_id=%s and shop_id=%s and sku=%s and batch_id=%s
         and packaging=%s and space_id=%s and available_at<%s and captured_at<%s and authorized
         and ((kind='shipment' and source_scope=%s) or (kind='batch' and source_scope=%s))
         and not exists (select 1 from p2_sample_withdrawal d where d.tenant_id=v.tenant_id
          and d.shop_id=v.shop_id and d.batch_id=v.batch_id and d.sample_id=v.sample_id)
         order by quality_rank desc,captured_at,asset_sha""").format(extra),
        args,
    ).fetchall()
    for row in rows:
        exact = cosine(query, row["embedding"])
        if pg:
            require(abs(exact - row["cosine"]) <= 1e-5, 503, "VISION_SCAN_MISMATCH")
        else:
            row["cosine"] = exact
    return rows


def _image(kind, sid, raw, box, t, quality_label):
    return dict(
        kind=kind,
        sample_id=sid,
        image="data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii"),
        box=list(box),
        captured_at=utc(t),
        quality=quality_label,
        asset_sha=checksum(raw),
    )


def _frames(rows, comparison, raw, box, t):
    images = []
    # Only whitelisted lab fixtures enter the JSON response. The original customer input
    # stays in private storage and requires a current read grant.
    if raw == demo_photo():
        images.append(_image("return", "R", raw, box, t, "模拟退件"))
    for kind, label in [("shipment", "模拟入箱帧"), ("batch", "模拟独立留样")]:
        samples = comparison[kind]["samples"]
        if not samples or comparison[kind]["reason"]:
            continue
        sid = samples[0]["sample_id"]
        source = next(
            r
            for r in rows
            if r["sample_id"] == sid and r["asset_sha"] == samples[0]["sources"][0]["asset_sha"]
        )
        if sid in SEEDS:
            fixture = photo(SEEDS[sid])
            if checksum(fixture) == source["asset_sha"]:
                images.append(
                    _image(kind, sid, fixture, source["meta"]["box"], source["captured_at"], label)
                )
    return images


def analyze(c, tenant, shop, rid, raw: bytes, version: int, box=None):
    started = perf_counter()
    require(type(version) is int and version >= 1 and tenant and shop and rid, 422, "VISION_INPUT")
    decoded = decode(raw)
    region = box if box is not None else (BOX if raw == demo_photo() else None)
    reason = quality(decoded, region) if region is not None else "待人工框选商品区域"
    input_sha = checksum(raw)
    cmp_id = str(uuid4())
    lock_scope(c, tenant, shop)
    at = c.execute("select clock_timestamp() as t").fetchone()["t"]
    pg = c.execute(
        "select 1 from pg_attribute where attrelid='p2_vector'::regclass and attname='projected' and not attisdropped"
    ).fetchone()
    backend = "pgvector" if pg else "postgres-real-array"
    input_sig = digest([tenant, shop, rid, version, input_sha, region, SPACE])
    result = dict(
        comparison_id=cmp_id,
        space_id=SPACE,
        version=version,
        source="SIMULATED",
        backend=backend,
        sku=SKU,
        batch_id=BATCH,
        images=[],
        withdrawn=False,
        recorded_at=utc(at),
        input_digest=input_sig,
        input_asset_sha=input_sha,
        reference_digest=digest([]),
        encoder=SPEC,
        method="median-per-sample-then-median-v1",
        packaging=PACK,
        candidates=0,
        scan_ms=0,
        excluded=[],
        input_box=list(region) if region is not None else None,
    )
    if reason:
        result.update(shipment=_empty(reason), batch=_empty(reason))
    else:
        query = encode(decoded, region)
        removed = _seed(c, tenant, shop, rid)
        _insert(
            c,
            dict(
                kind="return",
                tenant_id=tenant,
                shop_id=shop,
                source_return=rid,
                sample_id="R",
                source_scope=f"return/{rid}",
                asset_sha=input_sha,
                roi_digest=digest(region),
                space_id=SPACE,
                sku=SKU,
                batch_id=BATCH,
                packaging=PACK,
                quality=None,
                quality_rank=1.0,
                authorized=True,
                captured_at=at,
                available_at=at,
                embedding=query,
                meta=dict(box=region, view="top", version=version, calibration="SIM-CARD-01"),
            ),
        )
        start_scan = perf_counter()
        rows = _scan(c, tenant, shop, rid, at, query, backend)
        result.update(scan_ms=round((perf_counter() - start_scan) * 1000, 3), candidates=len(rows))
        result["reference_digest"] = digest(
            [
                [
                    item["sample_id"],
                    item["asset_sha"],
                    item["roi_digest"],
                    item["space_id"],
                    item["meta"]["version"],
                    item["meta"]["view"],
                    utc(item["available_at"]),
                    item["quality_rank"],
                ]
                for item in rows
            ]
        )
        result.update(compare(rows, rid, input_sha, at, SPACE))
        result["images"] = _frames(rows, result, raw, region, at)
        for sid in sorted(removed):
            result["excluded"].append(dict(kind="batch", sample_id=sid, reason="来源已撤回"))
    result["elapsed_ms"] = round((perf_counter() - started) * 1000, 3)
    ids = [sample["sample_id"] for sample in result["batch"]["samples"]]
    c.execute(
        """insert into p2_comparison(tenant_id,shop_id,return_id,comparison_id,version,recorded_at,
        batch_id,space_id,input_digest,snapshot,uses_samples) values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            tenant,
            shop,
            rid,
            cmp_id,
            version,
            at,
            BATCH,
            SPACE,
            input_sig,
            Jsonb({k: v for k, v in result.items() if k != "images"}),
            ids,
        ),
    )
    # Match the persisted JSON representation for reproducible reads.
    import json

    return json.loads(json.dumps(result, allow_nan=False))


def withdraw(c, tenant, shop, rid, sample_id):
    lock_scope(c, tenant, shop)
    require(
        c.execute(
            """select 1 from p2_comparison where tenant_id=%s and shop_id=%s
        and return_id=%s and batch_id=%s and %s=any(uses_samples)""",
            (tenant, shop, rid, BATCH, sample_id),
        ).fetchone(),
        404,
        "NO_SAMPLE",
    )
    c.execute(
        """insert into p2_sample_withdrawal(tenant_id,shop_id,batch_id,sample_id)
                 values(%s,%s,%s,%s) on conflict do nothing""",
        (tenant, shop, BATCH, sample_id),
    )
    c.execute(
        """delete from p2_vector where tenant_id=%s and shop_id=%s and batch_id=%s
        and sample_id=%s and kind='batch'""",
        (tenant, shop, BATCH, sample_id),
    )
    c.execute(
        """update p2_comparison set invalidated_at=clock_timestamp() where tenant_id=%s and shop_id=%s
        and batch_id=%s and %s=any(uses_samples) and invalidated_at is null""",
        (tenant, shop, BATCH, sample_id),
    )
    return dict(sample_id=sample_id, withdrawn=True)


def visible(c, tenant, shop, rid, result):
    if not result or not result.get("comparison_id"):
        return result
    valid = c.execute(
        """select invalidated_at,input_digest from p2_comparison where tenant_id=%s and shop_id=%s
          and return_id=%s and comparison_id=%s""",
        (tenant, shop, rid, result["comparison_id"]),
    ).fetchone()
    require(valid and valid["input_digest"] == result.get("input_digest"), 404, "NO_COMPARISON")
    if valid["invalidated_at"] is None:
        return result
    out = deepcopy(result)
    out["withdrawn"] = True
    out["batch"] = _empty("来源已撤回，不能复验")
    out["images"] = [frame for frame in out["images"] if frame["kind"] != "batch"]
    out["excluded"] = [row for row in out["excluded"] if row["kind"] != "batch"]
    return out
