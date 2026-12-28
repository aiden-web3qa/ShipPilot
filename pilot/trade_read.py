"""Bounded, role-specific views of synthetic commerce and the existing WH1 order book."""

import re
from datetime import timedelta

from psycopg.rows import dict_row

from core.common import now, require
from pilot import trade_schema
from pilot.trade_write import SCENARIOS, SHANGHAI, valid

SIZE = 20
STATES = ("WAIT", "SHIPPED", "SIGNED", "AFTER", "PENDING", "MANUAL")


def rows(c, query, values=()):
    with c.cursor(row_factory=dict_row) as cur:
        return cur.execute(query, values).fetchall()


def summary(c, money, manager):
    count = c.execute("""select count(*) from ship_p1.sale_order
        where tenant_id='DEMO' and shop_id='SHOP-A'""").fetchone()[0]
    result = dict(
        ready=trade_schema.exists(c), desk=count, day=now().astimezone(SHANGHAI).date() - timedelta(days=1)
    )
    if not result["ready"]:
        return result
    result.update(
        rows(
            c,
            """select seed,end_day,volume,(select count(*) from trade_case) cases,
      (select count(*) from trade_order) orders,(select count(*) from trade_buyer) buyers,
      (select count(*) from trade_staff) staff,
      (select count(*) from trade_case where state<>'REVIEWED') pending from trade_config""",
        )[0]
    )
    result["shops"] = rows(
        c,
        """select s.id,s.name,count(o.id) orders,sum(o.cents) cents
        from trade_shop s join trade_order o on o.shop=s.id group by s.id order by s.id""",
    )
    result["skus"] = rows(c, "select * from trade_sku order by id")
    if not money:
        for item in result["skus"] + result["shops"]:
            item.pop("cents")
    if manager:
        result["audit"] = rows(
            c, "select stamp,actor,action,oid,cid from trade_event order by stamp desc limit 20"
        )
    return result


def search(query, money):
    page = query.get("page", "1")
    valid(re.fullmatch("[1-9][0-9]{0,5}", page))
    phrase = query.get("q", "").strip()
    valid(len(phrase) <= 100 and phrase.isprintable() or not phrase)
    return phrase, int(page)


def number(v):
    valid(re.fullmatch("[0-9]{1,8}", v))
    return int(v)


def evidence_match(c, source, phrase):
    from pilot import dossier_store

    if not re.fullmatch(
        r"(?:(?:SHP|RET)-[a-fA-F0-9]{20}|[a-fA-F0-9-]{32,36})", phrase, re.I
    ) or not dossier_store.exists(c):
        return None
    row = c.execute(
        """select oid from ship_dossier.dossier_event where source=%s and
        ((action='prepare' and body->>'parcel'=%s) or
         (action='seal' and (body->>'attempt'=%s or body->>'receipt'=%s))) limit 1""",
        (source, phrase.upper(), phrase.lower(), phrase.lower()),
    ).fetchone()
    return row[0] if row else None


def listing(c, q, money):
    valid(set(q) <= {"source", "page", "q", "shop", "state", "scenario", "sku", "begin", "end"})
    phrase, page = search(q, money)
    values = []
    clauses = ["true"]
    for name, column, ceiling in (("shop", "o.shop", 5), ("sku", "l.sku", 200)):
        if q.get(name):
            n = number(q[name])
            valid(1 <= n <= ceiling)
            values.append(n)
            clauses.append(
                column + "=%s"
                if name == "shop"
                else "exists(select from trade_line l where l.oid=o.id and l.sku=%s)"
            )
    state = q.get("state")
    if state:
        valid(state in STATES)
        if state == "MANUAL":
            clauses.append("o.manual")
        elif state not in ("AFTER", "PENDING"):
            clauses.append("o.state=%s")
            values.append(state)
    if q.get("scenario") or state in ("PENDING", "AFTER"):
        filters = ["a.oid=o.id"]
        if state == "PENDING":
            filters.append("a.state<>'REVIEWED'")
        if q.get("scenario"):
            valid(q["scenario"] in SCENARIOS)
            filters.append("a.scenario=%s")
            values.append(q["scenario"])
        clauses.append("exists(select from trade_case a where " + " and ".join(filters) + ")")
    for k, condition in (("begin", "o.ordered >= %s::date"), ("end", "o.ordered < %s::date + 1")):
        if q.get(k):
            from datetime import date

            valid(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", q[k]))
            values.append(date.fromisoformat(q[k]))
            clauses.append(condition)
    valid(not (q.get("begin") and q.get("end")) or q["begin"] <= q["end"])
    if phrase:
        phrase = evidence_match(c, "SIM", phrase) or phrase
        mark = re.fullmatch(r"(MO-|MC-|MA-|SKU-|SIM-S|SIM-R)?([0-9]{1,8})", phrase.upper())
        if mark:
            prefix, num = mark.groups()
            if prefix == "MC-":
                require(money, 403, "ORDER_DENIED")
            clauses.append(
                {
                    None: "o.id=%s",
                    "MO-": "o.id=%s",
                    "MC-": "o.buyer=%s",
                    "MA-": "o.id in(select oid from trade_case where id=%s)",
                    "SKU-": "o.id in(select oid from trade_line where sku=%s)",
                    "SIM-S": "o.id in(select oid from trade_shipment where tracking=%s)",
                    "SIM-R": "o.id in(select oid from trade_case join trade_intake on id=cid where tracking=%s)",
                }[prefix]
            )
            values.append(phrase.upper() if prefix in ("SIM-R", "SIM-S") else int(num))
        else:
            clauses.append("""o.id in(select oid from trade_line l join trade_sku s on s.id=l.sku
                        where strpos(s.name,%s)>0 or l.batch=%s)""")
            values.extend([phrase, phrase.upper()])
    base = " from trade_order o where " + " and ".join(clauses)
    total = c.execute("select count(*)" + base, values).fetchone()[0]
    results = rows(
        c,
        """select o.id,o.shop,o.state,o.manual,o.ordered,o.cents,
        (select s.name from trade_line l join trade_sku s on l.sku=s.id
        where l.oid=o.id order by l.sku limit 1) product,
        (select sum(quantity) from trade_line where oid=o.id) units,
        (select scenario from trade_case where oid=o.id order by id desc limit 1) reason"""
        + base
        + " order by o.ordered desc,o.id desc limit 20 offset %s",
        [*values, (page - 1) * SIZE],
    )
    if not money:
        for item in results:
            del item["cents"]
    return dict(total=total, items=results, page=page, size=SIZE)


def detail(c, oid, money, manager):
    found = rows(
        c,
        """select o.*,b.region,p.carrier,p.sent,p.signed,p.net,p.wrap,p.ice,p.tracking,
        s.badge as packer from trade_order o join trade_buyer b on b.id=o.buyer
        left join trade_shipment p on o.id=p.oid left join trade_staff s on p.staff=s.id
        where o.id=%s""",
        (oid,),
    )
    require(found, 404, "ORDER_MISSING")
    doc = found[0]
    doc["lines"] = rows(
        c,
        """select l.sku,l.batch,l.quantity,s.grams,s.name,s.origin,s.cents
         from trade_line l join trade_sku s on l.sku=s.id where l.oid=%s order by l.sku""",
        (oid,),
    )
    doc["cases"] = rows(
        c,
        """select a.id,a.scenario,a.cents,a.kind,a.state,a.opened,a.reviewed,
         i.tracking,i.net,i.wrap,i.other,i.condition,i.arrived,
         f.badge agent,r.badge receiver,v.badge reviewer
         from trade_case a join trade_staff f on f.id=a.staff left join trade_staff v on v.id=a.reviewer
         left join trade_intake i on a.id=i.cid left join trade_staff r on r.id=i.staff
         where a.oid=%s order by a.id""",
        (oid,),
    )
    if manager:
        doc["events"] = rows(
            c,
            "select stamp,actor,action,cid from trade_event where oid=%s order by stamp desc limit 50",
            (oid,),
        )
    if money:
        doc["history"] = rows(
            c,
            """select a.oid,a.id,a.opened,a.cents,a.scenario from trade_order o
            join trade_case a on a.oid=o.id where o.buyer=%s and o.id<>%s
            order by a.opened desc,a.id desc limit 10""",
            (doc["buyer"], oid),
        )
        doc["remaining"] = doc["cents"] - sum(a["cents"] for a in doc["cases"])
    else:
        doc.pop("buyer")
        doc.pop("region")
        for item in [doc, *doc["lines"], *doc["cases"]]:
            item.pop("cents")
    return doc


def existing(c, q, one):
    # Real desk activity is read from the existing tables. No copying, invented prices or buyer profiles.
    base = " from ship_p1.sale_order o where o.tenant_id='DEMO' and o.shop_id='SHOP-A'"
    if one:
        valid(set(q) == {"source", "id"} and 1 <= len(q["id"]) <= 128 and q["id"].isprintable())
        oid = q["id"]
        hit = rows(
            c,
            "select order_id id,event_at ordered,source_version revision" + base + " and order_id=%s",
            (oid,),
        )
        require(hit, 404, "ORDER_MISSING")
        order = hit[0]
        order["lines"] = rows(
            c,
            """select p.package_id,p.carrier,right(p.tracking_no,4) tail,
            l.sku_id sku,l.category name,l.batch_id batch,l.qty quantity
            from ship_p1.parcel p left join ship_p1.parcel_line l using(tenant_id,order_id,package_id)
            where p.tenant_id='DEMO' and p.order_id=%s order by p.package_id,l.package_line_id""",
            (oid,),
        )
        order["cases"] = rows(
            c,
            """select return_id id,kind,status state from ship_p1.return_case
            where tenant_id='DEMO' and shop_id='SHOP-A' and order_id=%s order by return_id""",
            (oid,),
        )
        order["evidence"] = rows(
            c,
            """select e.station_id station,e.integrity,e.completeness
            from ship_p1.binding b join ship_p1.evidence e using(tenant_id,evidence_id)
            where b.tenant_id='DEMO' and b.order_id=%s and b.ended_at is null order by b.started_at""",
            (oid,),
        )
        return order
    valid(set(q) <= {"source", "q", "page"})
    phrase, page = search(q, False)
    match = evidence_match(c, "DESK", phrase)
    values = []
    if match:
        base += " and o.order_id=%s"
        values = [match]
    elif phrase:
        base += """ and (o.order_id=%s or o.external_order_no=%s or exists(select from ship_p1.parcel p
              where p.tenant_id=o.tenant_id and p.order_id=o.order_id and p.tracking_no=%s)
              or exists(select from ship_p1.return_case a where a.tenant_id=o.tenant_id
                and a.order_id=o.order_id and a.return_id=%s))"""
        values = [phrase] * 4
    total = c.execute("select count(*)" + base, values).fetchone()[0]
    items = rows(
        c,
        "select order_id id,event_at ordered"
        + base
        + " order by o.event_at desc,o.order_id desc limit 20 offset %s",
        [*values, (page - 1) * SIZE],
    )
    return dict(page=page, size=SIZE, total=total, items=items)
