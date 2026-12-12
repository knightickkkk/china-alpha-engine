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
    return [dict(name=k, result="PASS") for k in REQUIRED]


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
