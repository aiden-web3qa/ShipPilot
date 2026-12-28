"""Limited synthetic identity dictionary. Credentials last only for this lab process."""

import hmac
import json
import re
import secrets
import unicodedata
from collections import defaultdict
from hashlib import sha256

import networkx as nx

from core.common import utc

# This dictionary is scoped to the controlled fixture. No inference on real addresses.
DEMO_DISTRICTS = ("模拟市测试区演练路8号",)
STATION = "模拟市测试区公共收件站"
ROOT_KEY = secrets.token_bytes(32)
NAMES = {"address": "核实地址", "phone": "联系号码", "device": "授权设备", "ip": "共享网络"}
SOURCES = {
    "form": "同一收货表单",
    "device": "独立设备登记",
    "carrier": "承运商凭证",
    "station": "公共代收点登记",
}


def normalize(kind, value):
    if not isinstance(value, str) or not 0 < len(value) <= 160:
        return None
    value = "".join(unicodedata.normalize("NFKC", value).split())
    if kind == "phone":
        return value if re.fullmatch(r"1[3-9][0-9]{9}", value) else None
    if kind == "address":
        if value == STATION:
            return STATION
        for prefix in DEMO_DISTRICTS:
            if re.fullmatch(re.escape(prefix) + r"[1-9][0-9]{0,2}栋[1-9][0-9]?单元[0-9]{2,5}室", value):
                return value
    return None


def token(tenant, shop, kind, canonical, key_id):
    key = hmac.digest(ROOT_KEY, json.dumps([tenant, shop, key_id]).encode(), sha256)
    message = json.dumps([kind, "SIM-N1", canonical], ensure_ascii=False, separators=(",", ":")).encode()
    return hmac.digest(key, message, sha256)


def display_id(scope, slot, generation):
    # Unlike the join token, this identifier binds to exactly one read generation and case.
    ref = json.dumps([*scope, slot, generation], separators=(",", ":")).encode()
    return "n" + hmac.digest(ROOT_KEY, b"view-" + ref, sha256).hex()[:20]


def score(pairs, fact, truncated, blocked=False):
    varied = any(k != k2 and g != g2 for k, g in pairs for k2, g2 in pairs)
    if truncated:
        reason = "查询范围不完整，转人工复核"
    elif blocked:
        reason = "已标记同批损耗，请先复查供货和运输"
    elif not varied:
        reason = "缺少两种独立来源，关联仅供复核"
    elif not fact:
        reason = "缺少另一项非图事实，暂不建议调整顺序"
    else:
        reason = "独立依据已齐，仍须人工复核"
    return dict(eligible=bool(varied and fact and not truncated and not blocked), points=0, reason=reason)


def summarize(
    scope, generation, groups, captured, cutoff, history, limits, exceeded, error=None, *, batch=False
):
    """Reduce only the bounded two-hop projection. Do not infer transitive links."""
    node_limit, edge_limit = limits
    nodes = [dict(id="a0", kind="account", label="本案账号", target=True, public=False)]
    accounts = {0: "a0"}
    edges: list[dict] = []
    address_signs = set()
    address_claims = set()
    address_accounts = set()
    sources = defaultdict(list)
    devices = []
    address_seen = False
    reason = error
    for slot, kind, origin, shared, rows in groups:
        if exceeded():
            reason = "TIMEOUT"
            break
        if len(nodes) >= node_limit:
            reason = "NODE_LIMIT"
            break
        if len(edges) >= edge_limit:
            reason = "EDGE_LIMIT"
            break
        nid = display_id(scope, slot, generation)
        label = "公共收件点" if shared and kind == "address" else ("公共节点" if shared else NAMES[kind])
        nodes.append(dict(id=nid, kind=kind, label=label, target=False, public=shared))
        by_account: dict[int, list[dict]] = defaultdict(list)
        by_account[0] = []
        for row in rows:
            if shared and row["account_key"] != 0:
                continue
            by_account[row["account_key"]].append(row)
        devices_here = set()
        for account, data in by_account.items():
            if exceeded():
                reason = "TIMEOUT"
                break
            if len(edges) >= edge_limit:
                reason = "EDGE_LIMIT"
                break
            if account not in accounts:
                if len(nodes) >= node_limit:
                    reason = "NODE_LIMIT"
                    break
                name = "a" + str(len(accounts))
                nodes.append(
                    dict(
                        id=name,
                        kind="account",
                        label=f"关联账号 {len(accounts)}",
                        target=False,
                        public=False,
                    )
                )
                accounts[account] = name
            times = [r["happened_at"] for r in data]
            edges.append(
                dict(
                    source=accounts[account],
                    target=nid,
                    kind=kind,
                    first=utc(min(times)) if times else None,
                    last=utc(max(times)) if times else None,
                    orders=len({r["order_key"] for r in data}),
                    source_group=SOURCES[origin],
                )
            )
            if shared:
                continue
            if account != 0 and data:
                sources[account].append((kind, origin))
            if kind == "address":
                address_seen = True
                for row in data:
                    if row["event_kind"] == "claim":
                        address_accounts.add(account)
                        address_claims.add(row["order_key"])
                    else:
                        address_signs.add(row["order_key"])
            if kind == "device" and data:
                devices_here.add(account)
        if kind == "device" and not shared:
            devices.append((len(devices_here), nid))
        if reason:
            break
    if not reason and exceeded():
        reason = "TIMEOUT"
    # The query never loads a global graph, and a timeout must not spend more work expanding it.
    if reason == "TIMEOUT":
        component = 1
        nodes = nodes[:1]
        edges = []
    else:
        graph = nx.Graph()
        graph.add_node("a0")
        graph.add_edges_from((e["source"], e["target"]) for e in edges)
        component = len(set(accounts.values()) & nx.node_connected_component(graph, "a0"))
        if not reason and exceeded():
            reason = "TIMEOUT"
    known = address_seen and not reason
    numerator = len(address_signs & address_claims)
    denominator = len(address_signs)
    ratio = dict(
        numerator=numerator if known else None,
        denominator=denominator if known else None,
        value=numerator / denominator if known and denominator else None,
    )
    largest = max([x[0] for x in devices], default=None) if not reason else None
    metrics = dict(
        address_accounts=len(address_accounts) if known else None,
        device_accounts=largest,
        device_nodes=[n for count, n in devices if count == largest],
        component_size=component,
        ratio=ratio,
    )
    # Batch flags are checked against all effective changes, independently of displayed history.
    # Two independent source types must support the *same* other account.
    support = next((pair for pair in sources.values() if score(pair, True, False)["eligible"]), [])
    return dict(
        simulated=True,
        generation=generation,
        as_of=cutoff.isoformat(timespec="microseconds").replace("+00:00", "Z"),
        age_s=max(0, int((cutoff - captured).total_seconds())),
        nodes=nodes,
        edges=edges,
        metrics=metrics,
        truncated=bool(reason),
        reason=reason,
        g01=score(support, False, bool(reason), batch),
        batch="同批损耗已登记，转品控核实" if batch else "演练批次 A，先核查同批损耗",
        logistics="演练线路 1，请复查运输条件",
        history=history[-12:],
    )
