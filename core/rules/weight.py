from decimal import Decimal


def compare(*, outbound, returned, hours, category, band, ice, scope, clock, complete, rules):
    result: dict = dict(
        delta=None, signed=None, threshold=None, points=0, outcome="MISSING", reason="缺少可复核净重"
    )

    def finish(reason, outcome="MISSING"):
        return dict(result, reason=reason, outcome=outcome)

    if scope != "FULL":
        return finish("仅退款无退件" if scope == "REFUND_ONLY" else "范围不同，按行核查", "NOT_APPLICABLE")
    if outbound is None or returned is None:
        return result
    src = Decimal(str(outbound))
    dest = Decimal(str(returned))
    diff = src - dest
    result.update(signed=float(diff), delta=float(max(Decimal(0), diff)))
    if min(src, dest) <= 0:
        return finish("空箱或无效净重，请核实")
    if not clock or hours is None or hours < 0:
        return finish("锁重时间不可比")
    if band is None or category is None or ice is None:
        return finish("缺少温区、品类或冰袋记录")
    groups = [
        r
        for r in rules
        if r["category"] == category
        and r["temp_band"] == band
        and r["outbound_ice"] == ice
        and r["hours_lower_incl"] <= hours < r["hours_upper_excl"]
    ]
    if len(groups) != 1 or groups[0].get("approved") is not True:
        return finish("没有唯一获准的分组", "UNAPPROVED")
    if not complete:
        return finish("必要影像缺失，只展示差额")
    r = groups[0]
    share = Decimal(str(r["share"]))
    margin = Decimal(str(r["combined_uncertainty_g"]))
    if not 0 <= share <= 1 or margin < 0:
        return finish("无效分组", "UNAPPROVED")
    threshold = src * share + margin
    result.update(threshold=float(threshold), points=25 if diff > threshold else 0)
    return finish(
        "减少量超过阈值"
        if diff > threshold
        else ("退回净重增加，请核实原因" if diff < 0 else "未超过阈值"),
        "CHECKED",
    )
