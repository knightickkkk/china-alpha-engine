"""Read-only CHN portfolio estimates. Never infer competition eligibility from a date alone."""

import statistics as stats
from math import sqrt

from catalog import pages


def submitted(client):
    ids = []
    try:
        for a in pages(
            client,
            "/users/self/alphas",
            {"status": "ACTIVE", "order": "-dateSubmitted", "settings.region": "CHN"},
        ):
            if (
                a.get("settings", {}).get("region") != "CHN"
                or a.get("type") != "REGULAR"
            ):
                continue
            when = (a.get("dateSubmitted") or "")[:10]
            if "2026-12-07" <= when <= "2027-01-03":
                ids.append(a["id"])
    except Exception as e:
        print("Submitted CHN history unavailable", type(e).__name__)
    return ids


def series(records):
    return {r[0]: float(r[1]) for r in records if len(r) >= 2 and r[1] is not None}


def references(client, out):
    override = out / "competition_ids.txt"
    ids = override.read_text().split() if override.exists() else submitted(client)
    result = []
    for aid in set(ids):
        if not aid.isalnum():
            continue
        try:
            records = client.read("/alphas/" + aid + "/recordsets/daily-pnl")["records"]
            if records:
                result.append(series(records))
        except Exception as e:
            print("Reference PnL unavailable", type(e).__name__)
    print("CHN comparison series", len(result))
    return result


def comparison(records, refs):
    if not refs:
        return {}
    x = series(records)
    days = sorted(set(x).intersection(*refs))
    if len(days) < 60:
        return {}
    aligned = [[r[d] for d in days] for r in [x] + refs]
    if any(not stats.pstdev(a) for a in aligned):
        return {}
    scaled = []
    for a in aligned:
        vol = stats.pstdev(a)
        scaled.append([v / vol for v in a])

    def sharpe(series_list):
        port = list(map(stats.mean, zip(*series_list)))
        sigma = stats.pstdev(port)
        return round(sqrt(252) * stats.mean(port) / sigma, 4) if sigma else None

    return dict(
        overlap=len(days),
        max_abs_corr=max(abs(stats.correlation(aligned[0], a)) for a in aligned[1:]),
        gross_equal_risk_before=sharpe(scaled[1:]),
        gross_equal_risk_after=sharpe(scaled),
    )
