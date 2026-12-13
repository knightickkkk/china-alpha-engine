import argparse
import getpass
import json
import os
import statistics
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from filelock import FileLock
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

import brain as b
from catalog import Sampler, discover, reserve
from portfolio import comparison, references
from research import API_PREFIXES, Claude, enqueue, researcher

REQUIRED = set(
    "LOW_RETURNS LOW_ROBUST_UNIVERSE_RETURNS LOW_ROBUST_UNIVERSE_SHARPE.WITH_RATIO DATA_DIVERSITY LOW_SHARPE LOW_FITNESS LOW_TURNOVER HIGH_TURNOVER CONCENTRATED_WEIGHT LOW_SUB_UNIVERSE_SHARPE SELF_CORRELATION PROD_CORRELATION REGULAR_SUBMISSION".split()
)


HORIZONS = {"LOW_2Y_SHARPE", "IS_LADDER_SHARPE"}


def classify(saved, checks, delay=1):
    if any(c.get("result") == "FAIL" for c in saved + checks):
        return "REPAIR"
    passed = {c.get("name") for c in checks if c.get("result") == "PASS"}
    if (
        not saved
        or not REQUIRED <= passed
        or not HORIZONS & passed
        or (delay == 0 and "D0_SUBMISSION" not in passed)
        or any(
            c.get("name") in REQUIRED | HORIZONS | {"D0_SUBMISSION"}
            and c.get("result") != "PASS"
            for c in checks
        )
        or not {c.get("name") for c in saved} <= {c.get("name") for c in checks}
    ):
        return "PENDING"
    if any(
        not c.get("name") or c.get("result") not in ("PASS", "WARNING") for c in checks
    ):
        return "PENDING"
    return "READY"


def enrich(brain, row, path, out, refs):
    if row.get("enriched"):
        return
    for name in ["yearly-stats", "daily-pnl"]:
        try:
            obj = brain.read(path + "/recordsets/" + name)
            if name == "yearly-stats":
                row["yearly"] = obj
            else:
                records = obj["records"]
                pnl = [float(x[1]) for x in records if x[1] is not None]
                if pnl:
                    row["pnl_summary"] = dict(
                        days=len(pnl),
                        **comparison(records, refs),
                        mean=statistics.mean(pnl),
                        sd=statistics.pstdev(pnl),
                        last60=sum(pnl[-60:]),
                    )
                    (out / (row["key"] + ".json")).write_text(json.dumps(records))
        except Exception as exc:
            print(name, "unavailable", type(exc).__name__)
    row["enriched"] = True


def check(brain, db, row, out, refs=()):
    path = "/alphas/" + row["alpha"]
    stats = brain.read(path).get("is") or {}
    saved = stats.get("checks") or []
    row.update(
        metrics={k: v for k, v in stats.items() if not isinstance(v, (dict, list))},
        saved_checks=saved,
    )
    row["checks"] = (
        saved
        if any(c.get("result") == "FAIL" for c in saved)
        else (brain.read(path + "/check").get("is") or {}).get("checks") or []
    )
    status = classify(saved, row["checks"], row["payload"]["settings"]["delay"])
    row.update(
        status=status,
        state="Pending checks" if status == "PENDING" else "Checked",
        poll_after=time.time() + 180 if status == "PENDING" else 0,
    )
    enrich(brain, row, path, out, refs)
    db.save(row)
    print(row["alpha"], status, flush=True)


def revalidate(db):
    """Recheck previously accepted rows before enabling notifications."""
    for (raw,) in db.db.execute(
        "SELECT record FROM runs WHERE json_extract(record,'$.status')='READY'"
    ).fetchall():
        row = json.loads(raw)
        if (
            classify(
                row.get("saved_checks") or [],
                row.get("checks") or [],
                row["payload"]["settings"]["delay"],
            )
            != "READY"
        ):
            row.update(status="PENDING", state="Pending checks", poll_after=0)
            db.save(row)


def alerts(db, cfg):
    for (
        key,
        data,
    ) in db.db.execute("""SELECT key,record FROM runs WHERE json_extract(record,'$.status')='READY'
      AND NOT EXISTS(SELECT 1 FROM alerted WHERE alerted.key=runs.key)""").fetchall():
        row = json.loads(data)
        b.notify(
            cfg,
            "BRAIN checks passed",
            "CHN " + row["alpha"],
            "https://platform.worldquantbrain.com/alpha/" + row["alpha"],
        )
        with db.db:
            db.db.execute("INSERT OR IGNORE INTO alerted VALUES (?)", (key,))


def export(db, out):
    book = Workbook()
    book.remove(book.active)
    headings = [
        "Status",
        "Alpha",
        "Sharpe",
        "Fitness",
        "Turnover",
        "Delay",
        "Universe",
        "Lane",
        "Expression",
        "Description",
        "Settings",
        "Tests",
        "Decision",
        "Reason",
        "Parent",
        "Key",
        "Datasets",
        "Stage",
        "Metrics",
        "Daily PnL summary",
        "Yearly",
        "Updated",
        "Agent",
        "Mutation",
        "Prior score",
    ]
    sheets = {
        n: book.create_sheet(n)
        for n in ("READY", "PENDING", "REPAIR", "DISCARDED", "Unconfirmed")
    }
    for sheet in sheets.values():
        sheet.append(headings)
        sheet.freeze_panes = "C2"
        for col in "ABCDEFGHIJKL":
            sheet.column_dimensions[col].width = 55 if col in "IJKL" else 17
    for (data,) in db.db.execute(
        "SELECT record FROM runs WHERE json_extract(record,'$.state')!='Ready' ORDER BY rowid DESC"
    ):
        r = json.loads(data)
        p = r["payload"]
        s = p["settings"]
        m = r.get("metrics", {})
        status = "Unconfirmed" if r["state"] == "Launch unconfirmed" else r["status"]
        vals = [
            status,
            r.get("alpha"),
            m.get("sharpe"),
            m.get("fitness"),
            m.get("turnover"),
            s["delay"],
            s["universe"],
            r["lane"],
            p["regular"],
            r["description"],
            s,
            r.get("checks"),
            r.get("decision"),
            r.get("reason") or r.get("note"),
            r["parent"],
            r["key"],
            r["datasets"],
            r["state"],
            m,
            r.get("pnl_summary"),
            r.get("yearly"),
            r.get("updated"),
            r.get("agent", r["lane"]),
            r.get("mutation"),
            r.get("prior_score"),
        ]
        sheet = sheets[status]
        sheet.append(
            [
                ILLEGAL_CHARACTERS_RE.sub("", x)
                if isinstance(x, str)
                else json.dumps(x)
                if isinstance(x, (dict, list))
                else x
                for x in vals
            ]
        )
        for cell in sheet[sheet.max_row]:
            if cell.data_type == "f":
                cell.data_type = "s"
    for sheet in sheets.values():
        sheet.auto_filter.ref = sheet.dimensions
    tmp = out / "latest.tmp.xlsx"
    book.save(tmp)
    tmp.replace(out / "alpha_results_china.xlsx")


def active_count(db):
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat(
        timespec="seconds"
    )
    return (
        db.count_state("Simulating")
        + db.db.execute(
            """SELECT count(*) FROM runs WHERE
        json_extract(record,'$.state')='Launch unconfirmed' AND json_extract(record,'$.updated')>=?""",
            (cutoff,),
        ).fetchone()[0]
    )


def run(cfg, login, out, cats, ops, key, web, stop=None):
    refs = references(b.Brain(b.BrainSession(login)), out)
    db = b.Ledger(out)
    try:
        return _schedule(cfg, login, out, cats, ops, key, web, stop, refs, db)
    finally:
        db.db.close()


def _schedule(cfg, login, out, cats, ops, key, web, stop, refs, db):
    db.db.execute("PRAGMA journal_mode=WAL")
    db.db.execute("CREATE TABLE IF NOT EXISTS alerted(key TEXT PRIMARY KEY)")
    revalidate(db)
    marks = Counter()
    for (data,) in db.db.execute("SELECT record FROM runs"):
        row = json.loads(data)
        marks.update((row["tag"], f) for f in row["fields"])
    sampler = Sampler(cats, marks)
    stop = stop or threading.Event()
    lock = threading.Lock()
    claims = set()
    retry = {}
    pacer = b.LaunchPacer(8)

    def worker(role):
        local = b.Ledger(out)
        try:
            work_loop(role, local)
        finally:
            local.db.close()

    def work_loop(role, local):
        brain = b.Brain(b.BrainSession(login))
        while not stop.is_set():
            held = None
            try:
                if role == "reserve":
                    if local.count_state("Ready") < 128:
                        for _ in range(24):
                            try:
                                enqueue(local, reserve(sampler, ops))
                            except (ValueError, SyntaxError):
                                continue
                    stop.wait(1)
                    continue
                if role == "alert":
                    alerts(local, cfg)
                    stop.wait(15)
                    continue
                with lock:
                    if role == "launch":
                        active = active_count(local)
                    if role != "launch" or pacer.available(active):
                        held = b.claim_work(local, role, claims, retry, 8)
                        if held:
                            claims.add(held["key"])
                if not held:
                    stop.wait(0.5 if role == "launch" else 2)
                    continue
                if role == "check":
                    check(brain, local, held, out, refs)
                else:
                    if role == "launch":
                        from catalog import candidate

                        try:
                            settings = held["payload"]["settings"]
                            candidate(
                                held["tag"],
                                dict(
                                    settings,
                                    expression=held["payload"]["regular"],
                                    description=held["description"],
                                ),
                                cats,
                                ops,
                                held["lane"],
                            )
                        except (KeyError, ValueError, SyntaxError):
                            held.update(
                                state="Rejected",
                                status="REPAIR",
                                note="Stale catalogue",
                            )
                            local.save(held)
                            continue
                    b.simulate(brain, local, held, launch_only=role == "launch")
                    if role == "launch" and held.get("location"):
                        pacer.accepted(active)
            except b.LaunchLimited as exc:
                print("Launch cooldown", pacer.limited(active, exc.delay))
            except Exception as exc:
                print(
                    role,
                    type(exc).__name__,
                    str(exc)[:140] if isinstance(exc, RuntimeError) else "",
                    flush=True,
                )
                if held:
                    with lock:
                        retry[held["key"]] = time.monotonic() + 60
                stop.wait(5)
            finally:
                if held:
                    with lock:
                        claims.discard(held["key"])

    with ThreadPoolExecutor(max_workers=18) as pool:
        jobs = [
            pool.submit(worker, role)
            for role in ["reserve", "alert", "launch", "recover"]
            + ["simulate"] * 8
            + ["check"] * 4
        ]
        if key:
            jobs.append(pool.submit(researcher, key, out, cats, ops, stop, web))
        warned = -1
        last = 0
        try:
            while not stop.wait(15):
                for job in jobs:
                    if job.done():
                        job.result()
                print(
                    "CHN | active",
                    active_count(db),
                    "queued",
                    db.count_state("Ready"),
                    "unconfirmed",
                    db.count_state("Launch unconfirmed"),
                    flush=True,
                )
                if (
                    login.expires
                    and time.time() > login.expires - 600
                    and warned != login.version
                ):
                    try:
                        b.notify(
                            cfg,
                            "BRAIN session nearing expiry",
                            "Keep your phone nearby for a verification request.",
                        )
                        warned = login.version
                    except Exception:
                        print("Expiry alert failed")
                if time.time() - last >= 180:
                    try:
                        export(db, out)
                    except Exception as e:
                        print("Export delayed", type(e).__name__)
                    last = time.time()
        except KeyboardInterrupt:
            print("Stopping launches and saving progress")
        finally:
            stop.set()
    export(db, out)


VAULT_ID = ("ChinaAlphaEngine.Anthropic", "anthropic")


def windows_vault():
    from keyring.backends.Windows import WinVaultKeyring

    return WinVaultKeyring()


def resolve_key(mode):
    if mode not in ("run", "models", "set-key", "forget-key"):
        return None
    env = os.getenv("ANTHROPIC_API_KEY", "").strip()
    vault = None
    saved = None
    try:
        vault = windows_vault()
        saved = vault.get_password(*VAULT_ID)
    except Exception:
        vault = None
        if mode in ("set-key", "forget-key"):
            raise SystemExit("Windows Credential Manager unavailable.") from None
        print("Credential Manager unavailable. Using session-only credentials.")
    if mode == "forget-key":
        if saved:
            vault.delete_password(*VAULT_ID)
        print(
            "No Claude key stored by this runner. Environment variables are unchanged."
        )
        return None
    key = None if mode == "set-key" else env or saved
    typed = not key
    if typed:
        key = getpass.getpass(
            "Anthropic API key (hidden, saved after verification): "
        ).strip()
    if not key:
        if mode == "run":
            print("Reserve only.")
            return None
        raise SystemExit("No key entered. Saved credentials unchanged.")
    if not key.startswith(API_PREFIXES):
        raise SystemExit(
            "Unrecognized key. No key sent. Use set-key to replace a stored key."
        )
    if mode == "models" or typed:
        try:
            Claude(key)
        except Exception as exc:
            reason = (
                str(exc)
                if isinstance(exc, RuntimeError)
                and str(exc).startswith("Anthropic HTTP ")
                else type(exc).__name__
            )
            raise SystemExit(
                f"Claude verification failed ({reason}). Saved credentials unchanged."
            ) from None
    if typed and vault is not None:
        try:
            vault.set_password(*VAULT_ID, key)
            if vault.get_password(*VAULT_ID) != key:
                raise RuntimeError
        except Exception:
            if mode != "run":
                raise SystemExit(
                    "Could not confirm key storage in Credential Manager."
                ) from None
            print("Could not confirm key storage. Continuing this session.")
        else:
            print("Claude key saved in Windows Credential Manager.")
            if env:
                print("ANTHROPIC_API_KEY still overrides this key.")
    return key


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--home", type=Path, default=Path.home() / "Downloads")
    p.add_argument("--no-web", action="store_true")
    p.add_argument(
        "mode", choices=["phone", "models", "catalog", "run", "set-key", "forget-key"]
    )
    args = p.parse_args()
    key = resolve_key(args.mode)
    if args.mode in ("models", "set-key", "forget-key"):
        return
    cfg = json.loads(
        (args.home / "alpha_v5_config.json").read_text(encoding="utf-8-sig")
    )
    if args.mode == "phone":
        if cfg.get("alert_mode") == "free":
            with b.phone_relay(cfg) as (link, opened):
                b.notify(cfg, "China phone test", "Tap with Tailscale connected.", link)
                print("Connected" if opened.wait(90) else "Phone test timed out")
        else:
            b.notify(cfg, "China phone test", "China alerts enabled")
        return
    out = args.home / "results_china"
    out.mkdir(exist_ok=True)
    with FileLock(str(out / "engine.lock"), timeout=0):
        login = b.Login(cfg)
        login.renew(0)
        weights = out / "multipliers.json"
        cats, ops = discover(
            b.Brain(b.BrainSession(login)),
            out,
            json.loads(weights.read_text(encoding="utf-8-sig"))
            if weights.exists()
            else {},
            refresh=args.mode == "catalog",
        )
        if args.mode == "run":
            run(cfg, login, out, cats, ops, key, not args.no_web)


if __name__ == "__main__":
    main()
