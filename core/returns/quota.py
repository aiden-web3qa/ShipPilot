"""Inventory balances are modified only under the same ordered parcel locks."""

from collections import Counter

from core.common import require

ALLOCATION_WORK = "逐行核实履约数量"


def require_no_pending_outcome(c, rid):
    # Current-round settlement writers serialize on the same return_case row.
    # Assignment changes hold the assignment instead and never lock the case here.
    waiting = c.execute(
        """select 1 from outcome_inbox i join return_case r using(tenant_id,return_id,round_no)
           where i.return_id=%s and i.source='PLATFORM' and i.state='PENDING' limit 1""",
        (rid,),
    ).fetchone()
    require(not waiting, 409, "ALLOCATION_PENDING")


def aggregate(lines):
    out: Counter[str] = Counter()
    for row in lines:
        line = row["package_line_id"]
        require(
            line.strip() and len(line) <= 256 and chr(0) not in line and type(row["quantity"]) is int,
            422,
            "BAD_LINE",
        )
        out[line] += row["quantity"]
        require(0 < out[line] <= 2147483647, 422, "BAD_QUANTITY")
    return dict(sorted(out.items()))


def lock(c, oid, lines, active=True):
    rows = c.execute(
        """select package_line_id,unit,active from parcel_line where order_id=%s and package_line_id=any(%s)
       order by package_line_id for update""",
        (oid, list(lines)),
    ).fetchall()
    require(
        len(rows) == len(lines) and all(r["unit"].strip() and (not active or r["active"]) for r in rows),
        409,
        "UNKNOWN_LINE",
    )


def audit(c, oid, lines):
    conflicts = c.execute(
        """select p.package_line_id from parcel_line p left join return_line r
      using(tenant_id,order_id,package_line_id) where p.order_id=%s and p.package_line_id=any(%s)
      group by p.package_line_id,p.reserved,p.consumed
      having coalesce(sum(r.reserved),0)<>p.reserved or coalesce(sum(r.consumed),0)<>p.consumed""",
        (oid, list(lines)),
    ).fetchall()
    require(not conflicts, 409, "QUOTA_MISMATCH")


def reserve(c, t, oid, rid, lines):
    for line, qty in lines.items():
        updated = c.execute(
            """update parcel_line set reserved=reserved+%s where order_id=%s and package_line_id=%s
                             and active and qty-reserved-consumed>=%s""",
            (qty, oid, line, qty),
        )
        require(updated.rowcount == 1, 409, "INSUFFICIENT_QUANTITY")
        c.execute("insert into return_line values(%s,%s,%s,%s,%s,%s,0,0)", (t, rid, oid, line, qty, qty))
    audit(c, oid, lines)


def transfer(c, case, action):
    oid = case["order_id"]
    rid = case["return_id"]
    require_no_pending_outcome(c, rid)
    lines = {
        r["package_line_id"]: r["reserved"] if action == "CANCEL" else r["qty"]
        for r in c.execute("select * from return_line where return_id=%s order by package_line_id", (rid,))
    }
    require(lines, 409, "NO_ALLOCATION")
    lock(c, oid, lines, False)
    for line, n in lines.items():
        r = -n if action != "COMPENSATE" else 0
        u = n if action == "FULFILL" else (-n if action == "COMPENSATE" else 0)
        done = c.execute(
            """update return_line set reserved=reserved+%s,consumed=consumed+%s,released=released+%s
           where return_id=%s and package_line_id=%s and reserved+%s>=0 and consumed+%s>=0""",
            (r, u, -r - u, rid, line, r, u),
        )
        require(done.rowcount == 1, 409, "ALREADY_MOVED")
        done = c.execute(
            """update parcel_line set reserved=reserved+%s,consumed=consumed+%s where
             order_id=%s and package_line_id=%s and reserved+%s>=0 and consumed+%s>=0""",
            (r, u, oid, line, r, u),
        )
        require(done.rowcount == 1, 409, "BAD_BALANCE")
    audit(c, oid, lines)
