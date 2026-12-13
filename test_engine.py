import json, unittest, tempfile
from unittest.mock import Mock, patch
from pathlib import Path
from openpyxl import load_workbook
import brain as b
from catalog import candidate, discover, reserve, Sampler
from research import enqueue, research_round, Claude
from run_pipeline import check, alerts, export, classify, REQUIRED, active_count
from portfolio import comparison


class Fake:
    def read(self, path, params=None, **kwargs):
        if path == "/simulations":
            children = {
                k: {
                    "choices": {
                        "instrumentType": {
                            "EQUITY": {"region": {"CHN": [{"value": v} for v in vs]}}
                        }
                    }
                }
                for k, vs in dict(
                    universe=["TOP2000U"], delay=[0, 1], neutralization=["INDUSTRY"]
                ).items()
            }
            return {"actions": {"POST": {"settings": {"children": children}}}}
        if path == "/operators":
            return [
                dict(name=n)
                for n in (
                    "rank",
                    "ts_mean",
                    "ts_rank",
                    "ts_delta",
                    "ts_std_dev",
                    "vec_avg",
                )
            ]
        if path == "/data-sets":
            return dict(results=[dict(id="ds", multiplier=2)], count=1)
        if path == "/data-fields":
            n = params["offset"]
            return dict(
                results=[dict(id="x" + str(n), type="MATRIX" if n == 0 else "VECTOR")],
                count=2,
            )
        if "recordsets" in path:
            return {"records": [["d", 1]]}
        return {"is": {"checks": passes()}}

    def start(self, payload):
        return "/simulations/a"

    def finish(self, path):
        return "a1"


def passes():
    return [
        dict(name=k, result="PASS")
        for k in REQUIRED | {"LOW_2Y_SHARPE", "D0_SUBMISSION"}
    ]


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)
        self.db = b.Ledger(self.out)
        self.cats, self.ops = discover(Fake(), self.out, {"CHN-D0": 3})
        self.s = Sampler(self.cats)
        self.r = reserve(self.s, self.ops)

    def tearDown(self):
        self.db.db.close()
        self.tmp.cleanup()

    def idea(self, x="rank(x0)"):
        return candidate(
            "TOP2000U-D1",
            dict(expression=x, description="a", neutralization="INDUSTRY"),
            self.cats,
            self.ops,
            "claude",
        )

    def test_scope(self):
        self.assertEqual(self.cats["TOP2000U-D0"]["fields"]["x1"]["weight"], 6)
        self.assertEqual(self.r["payload"]["settings"]["region"], "CHN")

    def test_screen(self):
        for x in ["rank(unknown)", "fake(x0)", "x0.attr", "rank(x0);foo"]:
            with self.assertRaises((ValueError, SyntaxError)):
                self.idea(x)

    def test_priority_and_dedupe(self):
        enqueue(self.db, self.r)
        p = self.idea()
        enqueue(self.db, p)
        self.assertFalse(enqueue(self.db, p))
        self.assertEqual(b.claim_work(self.db, "launch", set(), {}, 8)["key"], p["key"])
        self.assertEqual(
            b.claim_work(self.db, "launch", {p["key"]}, {}, 8)["key"], self.r["key"]
        )

    def test_checks(self):
        self.assertEqual(classify(passes(), passes()), "READY")
        self.assertEqual(classify(passes(), passes()[:-1]), "PENDING")
        self.assertEqual(
            classify(passes(), passes() + [dict(name="extra", result="PENDING")]),
            "PENDING",
        )
        self.assertEqual(
            classify(passes(), passes() + [dict(name="extra", result="FAIL")]), "REPAIR"
        )

    def test_restart(self):
        b.simulate(Fake(), self.db, self.r, launch_only=True)
        db = b.Ledger(self.out)
        r = b.claim_work(db, "simulate", set(), {}, 8)
        with patch.object(Fake, "start", side_effect=AssertionError):
            b.simulate(Fake(), db, r)
        self.assertEqual(r["state"], "Checking")
        db.db.close()

    def test_ambiguous(self):
        with patch.object(Fake, "start", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                b.simulate(Fake(), self.db, self.r)
        self.assertEqual(active_count(self.db), 1)
        self.assertIsNone(b.claim_work(self.db, "launch", set(), {}, 8))

    def test_ceiling(self):
        p = b.LaunchPacer(8)
        self.assertFalse(p.available(8))
        self.assertTrue(p.available(7))
        p.limited(3, 20)
        self.assertFalse(p.available(2))

    def test_alert_export(self):
        self.r["description"] = "=2+2"
        b.simulate(Fake(), self.db, self.r)
        check(Fake(), self.db, self.r, self.out)
        self.db.db.execute("CREATE TABLE alerted(key TEXT PRIMARY KEY)")
        with patch.object(b, "notify") as msg:
            alerts(self.db, {})
            alerts(self.db, {})
            msg.assert_called_once()
        export(self.db, self.out)
        book = load_workbook(self.out / "alpha_results_china.xlsx")
        self.assertEqual(book["READY"]["J2"].data_type, "s")
        book.close()

    def test_repair(self):
        self.r.update(state="Rejected", status="REPAIR")
        self.db.save(self.r)
        c = Mock()
        c.ask.return_value = json.dumps(
            dict(
                reviews=[dict(id=self.r["key"][:16], action="REPAIR", reason="scale")],
                ideas=[
                    dict(
                        expression="rank(x0)",
                        description="new",
                        parent=self.r["key"][:16],
                        neutralization="INDUSTRY",
                    )
                ],
            )
        )
        self.assertEqual(research_round(c, self.db, self.s, self.ops, ""), 1)
        self.assertEqual(self.db.rows()[self.r["key"]]["decision"], "REPAIR")

    def test_incomplete_reply(self):
        from research import ReplyError

        self.r.update(state="Checked", status="REPAIR")
        self.db.save(self.r)
        c = Mock()
        c.ask.side_effect = ["no braces", '{"reviews":[']
        with self.assertRaises(ReplyError):
            research_round(c, self.db, self.s, self.ops, "")
        self.assertEqual(c.ask.call_count, 2)
        self.assertNotIn("decision", self.db.rows()[self.r["key"]])

    def test_structured_recovery(self):
        batch = dict(
            reviews=[],
            ideas=[
                dict(
                    expression="rank(x0)", description="test", neutralization="INDUSTRY"
                )
            ],
        )
        for failure in [
            dict(stop_reason="max_tokens"),
            RuntimeError("Anthropic HTTP 400"),
        ]:
            c = Claude.__new__(Claude)
            c.models = {"sonnet": "test"}
            c.request = Mock(
                side_effect=[
                    failure,
                    dict(
                        content=[
                            dict(type="tool_use", name="record_batch", input=batch)
                        ]
                        if isinstance(failure, RuntimeError)
                        else [dict(type="text", text=json.dumps(batch))]
                    ),
                ]
            )
            self.assertEqual(research_round(c, self.db, self.s, self.ops, ""), 1)
            self.assertIn("output_config", c.request.call_args_list[0].args[1])
            if isinstance(failure, RuntimeError):
                self.assertIn("tool_choice", c.request.call_args.args[1])
            self.db.db.execute("DELETE FROM runs")

    def test_near_miss_priority(self):
        from research import feedback

        other = self.idea()
        other.update(state="Checked", status="REPAIR", checks=[dict(result="FAIL")] * 5)
        self.db.save(other)
        self.r.update(state="Checked", status="REPAIR", checks=[dict(result="FAIL")])
        self.db.save(self.r)
        self.assertEqual(feedback(self.db)[0]["key"], self.r["key"])

    def test_signatures(self):
        self.ops.update(
            to_nan="to_nan(x, value=0, reverse=false)",
            add="add(x,y,filter=false)",
            ts_zscore="ts_zscore(x,d)",
        )
        for x in [
            "ts_mean(x0)",
            "rank(x0,x0)",
            "to_nan(vec_avg(x1), -1)",
            "rank(x0, foo=2)",
            "vec_avg(x1,x1)",
            "rank(x0,rate=1,rate=2)",
        ]:
            with self.assertRaises(ValueError):
                self.idea(x)
        self.idea("-rank(ts_zscore(to_nan(vec_avg(x1), value=-1), 20))")
        self.idea("add(x0,x0,x0,filter=true)")

    def test_china_checks(self):
        for missing in [
            "LOW_ROBUST_UNIVERSE_SHARPE.WITH_RATIO",
            "LOW_ROBUST_UNIVERSE_RETURNS",
            "LOW_RETURNS",
            "DATA_DIVERSITY",
            "LOW_2Y_SHARPE",
            "D0_SUBMISSION",
        ]:
            subset = [x for x in passes() if x["name"] != missing]
            self.assertEqual(classify(subset, subset, 0), "PENDING")
        d1 = [
            x for x in passes() if x["name"] not in ("D0_SUBMISSION", "LOW_2Y_SHARPE")
        ]
        d1.append(dict(name="IS_LADDER_SHARPE", result="PASS"))
        self.assertEqual(classify(d1, d1, 1), "READY")
        self.assertEqual(classify(d1, d1, 0), "PENDING")

    def test_old_ready(self):
        from run_pipeline import revalidate

        self.r.update(
            status="READY",
            state="Checked",
            alpha="test",
            saved_checks=passes(),
            checks=[],
        )
        self.db.save(self.r)
        revalidate(self.db)
        self.assertEqual(self.db.rows()[self.r["key"]]["state"], "Pending checks")

    def test_rotation(self):
        from research import ReplyError, feedback

        for i in range(10):
            a = self.idea(f"ts_mean(x0,{i + 1})")
            a.update(state="Checked", status="REPAIR")
            self.db.save(a)
        before = {r["key"] for r in feedback(self.db)}
        c = Mock()
        c.ask.return_value = "partial"
        with self.assertRaises(ReplyError):
            research_round(c, self.db, self.s, self.ops, "")
        after = {r["key"] for r in feedback(self.db)}
        self.assertEqual(len(after), 2)
        self.assertFalse(before & after)

    def test_orphan_and_rejection(self):
        from research import recover_repairs, feedback

        a = self.idea()
        a.update(state="Checked", decision="REPAIR", status="REPAIR")
        self.db.save(a)
        recover_repairs(self.db)
        self.assertEqual(feedback(self.db)[0]["key"], a["key"])
        b = self.idea("-rank(x0)")
        b.update(state="Rejected", parent=a["key"][:16])
        self.db.save(b)
        a["repair_child"] = b["key"]
        self.db.save(a)
        recover_repairs(self.db)
        self.assertNotIn("decision", self.db.rows()[a["key"]])

    def test_no_lost_repairs(self):
        from research import feedback

        for expr in ("rank(x0)", "ts_mean(x0)"):
            a = self.idea()
            a.update(status="REPAIR", state="Checked")
            self.db.save(a)
            c = Mock()
            c.ask.return_value = json.dumps(
                dict(
                    reviews=[dict(id=a["key"][:16], action="REPAIR")],
                    ideas=[
                        dict(
                            expression=expr,
                            description="try",
                            neutralization="INDUSTRY",
                            parent=a["key"][:16],
                        )
                    ],
                )
            )
            self.assertEqual(research_round(c, self.db, self.s, self.ops, ""), 0)
            self.assertNotIn("decision", self.db.rows()[a["key"]])
            with patch("research.time.time", return_value=10**10):
                self.assertEqual(len(feedback(self.db)), 1)

    def test_scope_memory(self):
        from research import feedback, search_memory

        for i in range(12):
            row = self.idea(f"ts_mean(x0,{i + 1})")
            row.update(
                state="Checked",
                decision="DISCARD",
                fields=["special" if not i else "common"],
            )
            self.db.save(row)
        best = search_memory(self.db, "TOP2000U-D1", fields=["special"], limit=1)
        self.assertEqual(best[0]["payload"]["regular"], "ts_mean(x0,1)")
        self.assertFalse(search_memory(self.db, "TOP2000U-D0"))
        for tag in self.cats:
            row = candidate(
                tag,
                dict(expression="rank(x0)", description="x", neutralization="INDUSTRY"),
                self.cats,
                self.ops,
                "claude",
            )
            row.update(state="Checked", status="REPAIR")
            self.db.save(row)
        self.assertEqual(len(feedback(self.db)), 1)

    def test_specialist_routing(self):
        for failure, role in [
            ("PROD_CORRELATION", "correlation"),
            ("LOW_ROBUST_UNIVERSE_RETURNS", "robust"),
        ]:
            parent = self.idea("rank(x0)" if role == "robust" else "ts_mean(x0,10)")
            parent.update(
                status="REPAIR",
                state="Checked",
                decision="REPAIR",
                checks=[dict(name=failure, result="FAIL", value=0.75, limit=0.7)],
            )
            self.db.save(parent)
            rid = parent["key"][:16]
            client = Mock()
            client.ask.return_value = json.dumps(
                dict(
                    reviews=[dict(id=rid, action="REPAIR")],
                    ideas=[
                        dict(
                            expression="ts_mean(x0,30)"
                            if role == "robust"
                            else "ts_mean(x0,40)",
                            parent=rid,
                            neutralization="INDUSTRY",
                            description="test",
                        )
                    ],
                )
            )
            self.assertEqual(
                research_round(client, self.db, self.s, self.ops, "", role), 1
            )
            self.assertEqual(client.ask.call_args.args[0], "opus")
            self.assertIn(role, client.ask.call_args.args[1])
            records = self.db.rows()
            visit = records[parent["key"]]["specialists"][role]
            self.assertTrue(visit["done"])
            self.assertEqual(records[visit["children"][0]]["agent"], role)
            self.assertEqual(records[visit["children"][0]]["tag"], parent["tag"])

    def test_missing_or_pending(self):
        import strategy as st

        p = dict(
            checks=[dict(name="PROD_CORRELATION", result="FAIL", value=0.82, limit=0.7)]
        )
        for result in ("PENDING", "WARNING"):
            self.assertEqual(
                st.outcome(
                    p,
                    dict(checks=[dict(name="PROD_CORRELATION", result=result)]),
                    "correlation",
                ),
                "unknown",
            )
        self.assertEqual(
            st.outcome(
                p,
                dict(checks=[dict(name="PROD_CORRELATION", result="FAIL", limit=0.7)]),
                "correlation",
            ),
            "unknown",
        )

    def test_learning(self):
        import strategy as st

        p = self.idea()
        p.update(
            status="REPAIR",
            state="Checked",
            checks=[
                dict(name="PROD_CORRELATION", result="FAIL", limit=0.7, value=0.83)
            ],
        )
        self.db.save(p)
        for expr, val in [
            ("ts_mean(x0,10)", 0.76),
            ("ts_rank(x0,20)", 0.91),
            ("ts_mean(x0,35)", 0.80),
        ]:
            c = self.idea(expr)
            c.update(
                status="REPAIR",
                state="Checked",
                parent=p["key"][:16],
                checks=[
                    dict(name="PROD_CORRELATION", result="FAIL", limit=0.7, value=val)
                ],
            )
            self.db.save(c)
        records = st.history(self.db, p["tag"])
        stats = st.evidence(records, "correlation")
        self.assertEqual(stats["expression"]["better"], 2)
        self.assertEqual(stats["expression"]["worse"], 1)
        self.assertGreater(stats["expression"]["score"], 0)
        self.assertEqual(st.evidence(records, "robust"), {})
        self.assertEqual(st.history(self.db, "TOP2000U-D0"), {})

    def test_specialist_reopen(self):
        import strategy as st

        a = self.idea()
        a.update(
            status="REPAIR",
            state="Checked",
            checks=[dict(name="PROD_CORRELATION", result="FAIL")],
        )
        child = self.idea("-rank(x0)")
        child.update(state="Rejected")
        st.remember_specialist(a, "correlation", dict(action="REPAIR"), [child["key"]])
        self.db.save(a)
        self.db.save(child)
        st.reopen_rejected(self.db)
        self.assertFalse(self.db.rows()[a["key"]]["specialists"]["correlation"]["done"])

    def test_discovery(self):
        import strategy as st

        c = Mock()
        c.ask.return_value = json.dumps(
            dict(
                reviews=[],
                ideas=[
                    dict(
                        expression=x,
                        neutralization="INDUSTRY",
                        parent="",
                        description="new",
                    )
                    for x in ("ts_mean(x0,20)", "ts_mean(x0,60)", "rank(x0)")
                ],
            )
        )
        self.assertEqual(
            research_round(c, self.db, self.s, self.ops, "", "discovery"), 2
        )
        self.assertEqual(c.ask.call_args.args[0], "sonnet")
        self.assertEqual(st.ROLES.count("discovery") / len(st.ROLES), 0.25)
        self.assertTrue(
            all(
                r["agent"] == "discovery" and not r["parent"]
                for r in self.db.rows().values()
            )
        )

    def test_specialist_priority(self):
        import strategy as st

        for d in (11, 12, 13):
            p = self.idea(f"ts_mean(x0,{d})")
            p.update(
                status="REPAIR",
                state="Checked",
                decision="KEEP",
                checks=[
                    dict(
                        name="PROD_CORRELATION",
                        result="FAIL",
                        value=0.7 + 0.01 * d,
                        limit=0.7,
                    )
                ],
            )
            self.db.save(p)
        self.assertEqual(
            st.eligible(self.db, "correlation", self.cats)[0]["payload"]["regular"],
            "ts_mean(x0,11)",
        )

    def test_general_bypasses_specialist_backlog(self):
        from research import feedback

        for i in range(10):
            r = self.idea(f"ts_mean(x0,{i + 3})")
            r.update(
                state="Checked",
                status="REPAIR",
                checks=[dict(name="PROD_CORRELATION", result="FAIL")],
            )
            self.db.save(r)
        r = self.idea()
        r.update(
            state="Checked",
            status="REPAIR",
            checks=[dict(name="LOW_SHARPE", result="FAIL")],
        )
        self.db.save(r)
        self.assertEqual(
            [a["key"] for a in feedback(self.db, self.cats, True)], [r["key"]]
        )

    def test_outage(self):
        with patch.object(Claude, "request", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                Claude("sk-ant-api-test")
        for _ in range(12):
            enqueue(self.db, reserve(self.s, self.ops))
        self.assertGreaterEqual(self.db.count_state("Ready"), 8)

    def test_portfolio(self):
        a = [[i, i % 4] for i in range(100)]
        self.assertAlmostEqual(comparison(a, [dict(a)])["max_abs_corr"], 1)

    def test_key(self):
        with patch.object(Claude, "request") as request:
            with self.assertRaises(ValueError):
                Claude("other")
            request.assert_not_called()

    def test_live_scheduler_offline(self):
        import threading
        from run_pipeline import run

        stop = threading.Event()
        full = threading.Event()
        release = threading.Event()
        launched = []
        priority = self.idea()

        class Service(Fake):
            def __init__(self, session):
                pass

            def start(self, payload):
                launched.append(payload["regular"])
                if len(launched) == 8:
                    full.set()
                if len(launched) == 9:
                    stop.set()
                return "/simulations/" + str(len(launched))

            def finish(self, path):
                release.wait(20)
                return path.split("/")[-1]

        def inject():
            if full.wait(15):
                db = b.Ledger(self.out)
                enqueue(db, priority)
                db.db.close()
            release.set()

        import sqlite3

        connections = []
        connect = sqlite3.connect

        class Tracked(sqlite3.Connection):
            closed = False

            def close(self):
                super().close()
                self.closed = True

        def tracked_connect(*args, **kwargs):
            conn = connect(*args, **kwargs, factory=Tracked)
            connections.append(conn)
            return conn

        timer = threading.Timer(25, stop.set)
        t = threading.Thread(target=inject)
        t.start()
        timer.start()
        try:
            with (
                patch.object(sqlite3, "connect", tracked_connect),
                patch.object(b, "Brain", Service),
                patch.object(b, "notify"),
                patch("run_pipeline.references", return_value=[]),
            ):
                run(
                    {},
                    Mock(expires=0),
                    self.out,
                    self.cats,
                    self.ops,
                    None,
                    False,
                    stop,
                )
        finally:
            timer.cancel()
            t.join()
        self.assertTrue(connections and all(c.closed for c in connections))
        self.assertTrue(full.is_set())
        self.assertEqual(len(launched), 9)
        self.assertEqual(launched[8], "rank(x0)")

    def test_user_api_key(self):
        with patch.object(
            Claude, "request", return_value={"data": [{"id": "claude-sonnet-test"}]}
        ) as req:
            client = Claude("sk-ant-usr-test")
            self.assertEqual(client.headers["x-api-key"], "sk-ant-usr-test")
            req.assert_called_once_with("models?limit=100")
            with self.assertRaises(ValueError):
                Claude("sk-ant-oat-test")


class RelayTests(unittest.TestCase):
    cfg = {"relay_host": "100.64.1.1", "relay_phone": "100.64.1.2"}

    def test_rebind_link(self):
        server = Mock()
        server.server_address = ("100.64.1.3", 8765)
        from contextlib import nullcontext

        state = {"BackendState": "Running", "Self": {"TailscaleIPs": ["100.64.1.3"]}}
        with (
            patch.object(
                b,
                "ThreadingHTTPServer",
                side_effect=[OSError(10049, "bind"), nullcontext(server)],
            ) as bind,
            patch.object(b.subprocess, "check_output", return_value=json.dumps(state)),
        ):
            with b.phone_relay(self.cfg) as (link, _):
                self.assertTrue(link.startswith("http://100.64.1.3:8765/"))
                self.assertEqual(bind.call_args.args[0], server.server_address)
        self.assertEqual(self.cfg["relay_host"], "100.64.1.1")

    def test_offline(self):
        with (
            patch.object(
                b, "ThreadingHTTPServer", side_effect=OSError(10049, "bind")
            ) as bind,
            patch.object(
                b.subprocess, "check_output", return_value='{"BackendState":"Stopped"}'
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "Connect Tailscale"):
                b.relay_server(self.cfg, Mock())
            self.assertEqual(bind.call_count, 1)

    def test_busy_port(self):
        with (
            patch.object(b, "ThreadingHTTPServer", side_effect=OSError(10048, "busy")),
            patch.object(b.subprocess, "check_output") as cli,
        ):
            with self.assertRaises(OSError):
                b.relay_server(self.cfg, Mock())
            cli.assert_not_called()


class CredentialTests(unittest.TestCase):
    def setUp(self):
        from run_pipeline import resolve_key

        self.resolve = resolve_key
        self.vault = Mock()
        self.key = "sk-ant-usr-test"
        self.vault.get_password.return_value = None
        self.addCleanup(patch.stopall)
        patch.dict("os.environ", {"ANTHROPIC_API_KEY": ""}).start()
        patch("run_pipeline.windows_vault", return_value=self.vault).start()
        self.prompt = patch(
            "run_pipeline.getpass.getpass", return_value=self.key
        ).start()
        self.verify = patch("run_pipeline.Claude").start()

    def test_save_once(self):
        self.vault.get_password.side_effect = [None, self.key, self.key]
        self.resolve("models")
        self.assertEqual(self.resolve("run"), self.key)
        self.prompt.assert_called_once()
        self.verify.assert_called_once_with(self.key)
        self.vault.set_password.assert_called_once()

    def test_direct_launch(self):
        self.vault.get_password.side_effect = [None, self.key]
        self.assertEqual(self.resolve("run"), self.key)
        self.vault.set_password.assert_called_once()

    def test_rejected_replacement(self):
        self.verify.side_effect = RuntimeError("Anthropic HTTP 401")
        with self.assertRaises(SystemExit):
            self.resolve("set-key")
        self.vault.set_password.assert_not_called()

    def test_remove(self):
        self.vault.get_password.return_value = self.key
        self.resolve("forget-key")
        self.vault.delete_password.assert_called_once()
        self.prompt.assert_not_called()

    def test_env(self):
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": self.key}):
            self.assertEqual(self.resolve("run"), self.key)
        self.prompt.assert_not_called()
        self.vault.set_password.assert_not_called()


class OneNotificationTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        patch("builtins.input", return_value="user").start()
        patch("brain.getpass.getpass", return_value="password").start()
        self.login = b.Login(dict(phone_links=True))
        self.login.version = 1
        self.notify = patch.object(b, "notify").start()
        self.session = (
            patch.object(b.requests, "Session")
            .start()
            .return_value.__enter__.return_value
        )
        self.session.cookies = []
        self.challenge = Mock(
            status_code=401,
            url=b.API + "/authentication",
            headers={"WWW-Authenticate": "persona", "Location": "/verify"},
        )
        self.clock = 0
        patch.object(b.time, "monotonic", side_effect=lambda: self.clock).start()

        def advance(seconds):
            self.clock += seconds

        self.login.stop.wait = advance

    def workers(self):
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(8) as pool:
            return [
                f.exception()
                for f in [pool.submit(self.login.renew, 1) for _ in range(8)]
            ]

    def test_timeout_stops_all_workers(self):
        self.session.post.side_effect = [self.challenge] + [Mock(status_code=202)] * 120
        errors = self.workers()
        self.assertTrue(all(isinstance(e, b.LoginStopped) for e in errors))
        self.assertTrue(self.login.stop.is_set())
        self.assertEqual(self.clock, 600)
        self.notify.assert_called_once()
        with patch.object(b.requests, "request") as req:
            with self.assertRaises(b.LoginStopped):
                b.BrainSession(self.login).request("GET", b.API + "/operators")
            req.assert_not_called()

    def test_success_then_new_expiry(self):
        success = Mock(status_code=201)
        success.json.return_value = {"token": {"expiry": 3600}}
        self.session.post.side_effect = [
            self.challenge,
            Mock(status_code=202),
            success,
            self.challenge,
            success,
        ]
        self.assertEqual(self.workers(), [None] * 8)
        self.notify.assert_called_once()
        self.assertEqual(self.login.version, 2)
        self.assertFalse(self.login.stop.is_set())
        self.clock += 3600
        self.login.renew(2)
        self.assertEqual(self.notify.call_count, 2)

    def test_retry_after_does_not_extend_deadline(self):
        self.session.post.side_effect = [
            self.challenge,
            Mock(status_code=429, headers={"Retry-After": "1800"}),
        ]
        with self.assertRaises(b.LoginStopped):
            self.login.renew(1)
        self.assertEqual(self.clock, 600)
        self.notify.assert_called_once()

    def test_no_claude_requests_after_shutdown(self):
        client = Claude.__new__(Claude)
        client.stop = self.login.stop
        client.verifying = self.login.verifying
        client.stop.set()
        with patch("research.requests.request") as req:
            with self.assertRaises(RuntimeError):
                client.request("messages", {})
            req.assert_not_called()


    def test_login_limit_stops_all_workers(self):
        self.session.post.return_value = Mock(status_code=429, headers={"Retry-After":"900"})
        errors = self.workers()
        self.session.post.assert_called_once()
        self.assertTrue(all(isinstance(e,b.LoginStopped) for e in errors))
        self.assertTrue(any("900s" in str(e) for e in errors))
        self.assertTrue(self.login.stop.is_set())
        self.notify.assert_not_called()

    def test_no_assumed_cooldown(self):
        self.session.post.return_value = Mock(status_code=429, headers={})
        with self.assertRaisesRegex(b.LoginStopped, "no usable retry time"):
            self.login.renew(1)
        self.session.post.assert_called_once()

    def test_invalid_credentials_stop_workers(self):
        self.session.post.return_value = Mock(status_code=401, headers={})
        self.workers()
        self.session.post.assert_called_once()
        self.assertTrue(self.login.stop.is_set())

    def test_rapid_reauthentication_blocked(self):
        self.login.last_success = 0
        self.clock = 10
        self.workers()
        self.session.post.assert_not_called()
        self.assertTrue(self.login.stop.is_set())
