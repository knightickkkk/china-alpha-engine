"""Local routing and empirical mutation memory for CHN research."""

import json
import re
import time
from collections import Counter, defaultdict

ROLES = ("correlation", "robust", "discovery", "general")
SPECIAL = {"correlation", "robust"}
INSTRUCTIONS = {
    "correlation": """You are the production-correlation specialist. For each parent identify likely common exposures from its construction. Test economically distinct residual signals, peer-relative or conditional information, and alternate independent inputs. Preserve returns, stability and fitness. Avoid cosmetic rewrites or adding noise. Measure against the actual PROD_CORRELATION limit. Never infer a pass when correlation is pending.""",
    "robust": """You are the robust-universe specialist. Diagnose why an effect may depend on illiquid stocks, stale or sparse data, or outliers. Test a controlled change to improve robust returns or robust Sharpe, checking the reported thresholds, coverage, rank stability and turnover. Preserve the broader universe signal. Do not just reduce the full-universe denominator.""",
    "discovery": """Generate four independent CHN economic hypotheses, each with a distinct mechanism. Use underexplored fields and diverse operator structures. No repairs or parameter sweeps. Supply empty parents and an empty reviews array. Explain the economic channel and why the effect may persist.""",
    "general": """Review the supplied evidence and repair or retire hypotheses. For novel proposals explain what economic mechanism differs from prior experiments.""",
}


def failures(r):
    return [c for c in r.get("checks") or [] if c.get("result") == "FAIL"]


def target(name):
    if name == "PROD_CORRELATION":
        return "correlation"
    if name.startswith("LOW_ROBUST_UNIVERSE_"):
        return "robust"
    return "general"


def gap(check):
    value, limit = check.get("value"), check.get("limit")
    if not all(isinstance(v, (int, float)) for v in (value, limit)):
        return float("inf")
    return abs(value - limit) / max(abs(limit), 0.000001)


def eligible(db, role, cats, limit=3):
    """Historical Sonnet reviews are independent of each specialist's review."""
    pool = []
    for (
        raw,
    ) in db.db.execute("""SELECT record FROM runs WHERE json_extract(record,'$.state')='Checked'
      AND json_extract(record,'$.status')='REPAIR'"""):
        r = json.loads(raw)
        if r["tag"] not in cats:
            continue
        previous = r.get("specialists", {}).get(role, {})
        if previous.get("done") or previous.get("after", 0) > time.time():
            continue
        fs = failures(r)
        relevant = [c for c in fs if target(c["name"]) == role]
        if not relevant or len(fs) > 2:
            continue
        pool.append(((len(fs), min(map(gap, relevant)), r["key"]), r))
    if not pool:
        return []
    pool.sort(key=lambda x: x[0])
    scope = pool[0][1]["tag"]
    return [r for _, r in pool if r["tag"] == scope][:limit]


def remember_specialist(row, role, review=None, children=()):
    visits = row.setdefault("specialists", {})
    attempt = visits.get(role, {}).get("attempt", 0) + 1
    action = (review or {}).get("action")
    done = bool(children) or action in ("KEEP", "DISCARD")
    visits[role] = dict(
        attempt=attempt,
        done=done,
        children=list(children),
        after=time.time() + min(3600, 300 * 2 ** min(4, attempt - 1)),
        action=action,
        reason=str((review or {}).get("reason", ""))[:700],
    )
    if children:
        row.update(
            decision="REPAIR", repair_child=children[0], reason=visits[role]["reason"]
        )
    elif done:
        row.update(decision=action, reason=visits[role]["reason"])
        if action == "DISCARD":
            row["status"] = "DISCARDED"


def reopen_rejected(db):
    """Retry a specialist when all of its proposed repairs were rejected."""
    rows = db.db.execute("""SELECT key,record FROM runs WHERE json_extract(record,'$.specialists') IS NOT NULL AND
        json_extract(record,'$.status')='REPAIR'""").fetchall()
    with db.db:
        for key, raw in rows:
            r = json.loads(raw)
            for role, visit in list(r["specialists"].items()):
                kids = visit.get("children")
                if kids and all(
                    db.db.execute(
                        "SELECT json_extract(record,'$.state') FROM runs WHERE key=?",
                        (k,),
                    ).fetchone()
                    == ("Rejected",)
                    for k in kids
                ):
                    remember_specialist(r, role)
                    db.db.execute(
                        "UPDATE runs SET record=? WHERE key=?", (json.dumps(r), key)
                    )


def form(expr):
    """Treat whitespace and pure window changes as one discovery family."""
    return re.sub(r"(?<![\w.])\d+(?:\.\d+)?(?!\w)", "#", re.sub(r"\s+", "", expr))


def mutation(parent, child):
    a, b = parent["payload"], child["payload"]
    changes = []
    if set(parent["fields"]) != set(child["fields"]):
        changes.append("fields")
    if form(a["regular"]) != form(b["regular"]):
        changes.append("expression")
    elif a["regular"] != b["regular"]:
        changes.append("parameters")
    for k in (
        "decay",
        "neutralization",
        "truncation",
        "maxTrade",
        "pasteurization",
        "nanHandling",
    ):
        if a["settings"].get(k, "OFF") != b["settings"].get(k, "OFF"):
            changes.append(k)
    return "+".join(changes) or "unchanged"


def outcome(parent, child, role):
    """Missing tests are never credited as improvements."""
    before = failures(parent)
    after = failures(child)
    if not before or not child.get("checks"):
        return "unknown"
    observed = {
        c["name"]: c for c in child["checks"] if c.get("result") in ("PASS", "FAIL")
    }
    focus = [c for c in before if role == "general" or target(c["name"]) == role]
    if not focus or any(c["name"] not in observed for c in before):
        return "unknown"
    if child.get("status") == "READY":
        return "better"
    if child.get("status") == "PENDING":
        return "unknown"
    if len(after) > len(before):
        return "worse"
    if role in SPECIAL:

        def distance(c):
            return 0 if c["result"] == "PASS" else gap(c)

        old = sum(distance(c) for c in focus)
        new = sum(distance(observed[c["name"]]) for c in focus)
        if float("inf") in (old, new):
            return "unknown"
        if old != new:
            return "better" if new < old else "worse"
    if len(after) < len(before):
        return "better"
    return "same"


def history(db, tag):
    """Load only evaluation and expression data, excluding PnL and yearly arrays."""
    sql = """SELECT key,json_extract(record,'$.parent'),json_extract(record,'$.payload'),
    json_extract(record,'$.fields'),json_extract(record,'$.checks'),json_extract(record,'$.status')
    FROM runs WHERE json_extract(record,'$.tag')=?"""
    return {
        k[:16]: dict(
            parent=p,
            payload=json.loads(a),
            fields=json.loads(f),
            checks=json.loads(c or "[]"),
            status=s,
        )
        for k, p, a, f, c, s in db.db.execute(sql, (tag,))
    }


def evidence(records, role):
    counts = defaultdict(Counter)
    for child in records.values():
        parent = records.get((child.get("parent") or "")[:16])
        if not parent:
            continue
        result = outcome(parent, child, role)
        if result != "unknown":
            counts[mutation(parent, child)][result] += 1
    return {
        k: dict(**v, score=round((v["better"] - v["worse"]) / (sum(v.values()) + 6), 4))
        for k, v in counts.items()
    }


def select(children, records, stats, role):
    """Favor better supported changes while keeping one trial for exploration."""
    if role == "discovery":
        seen = {form(r["payload"]["regular"]) for r in records.values()}
        unique = []
        for child in children:
            name = form(child["payload"]["regular"])
            if name not in seen:
                unique.append(child)
                seen.add(name)
        return unique[:4]
    ranked = []
    existing = {
        (
            r["payload"]["regular"].replace(" ", ""),
            json.dumps(r["payload"]["settings"], sort_keys=True),
        )
        for r in records.values()
    }
    for child in children:
        identity = (
            child["payload"]["regular"].replace(" ", ""),
            json.dumps(child["payload"]["settings"], sort_keys=True),
        )
        if identity in existing:
            continue
        existing.add(identity)
        parent = records.get(child["parent"])
        if parent:
            kind = mutation(parent, child)
            if kind == "unchanged":
                continue
            child["mutation"] = kind
            child["prior_score"] = stats.get(kind, {}).get("score", 0)
        ranked.append(child)
    ranked.sort(key=lambda x: x.get("prior_score", 0), reverse=True)
    if role not in SPECIAL or len(ranked) <= 4:
        return ranked
    # Give each parent a first trial, then exploit until slot four.
    chosen = []
    for r in ranked:
        if not any(x["parent"] == r["parent"] for x in chosen):
            chosen.append(r)
    rest = [x for x in ranked if x not in chosen]
    chosen.extend(rest[: max(0, 3 - len(chosen))])
    rest = [x for x in rest if x not in chosen]
    if rest:
        chosen.append(
            min(
                rest,
                key=lambda x: sum(
                    stats.get(x.get("mutation"), {}).get(k, 0)
                    for k in ("better", "worse", "same")
                ),
            )
        )
    return chosen[:4]
