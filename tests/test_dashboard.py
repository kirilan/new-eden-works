"""The dashboard: the document it assembles from a ledger replay, and the read-only web server.

The document tests reuse the synthetic industry of `test_ledger`; the server tests run the real
handler on a free local port with a canned document, so no ESI and no refresh thread are involved.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import date, datetime, timezone
from unittest import mock

from newedenworks import cmd_dashboard, dashboard, ledger_db, panels, registry
from newedenworks.plugin import API_VERSION, Panel, Plugin
from newedenworks.ledger import engine as ledger, panels as ledger_panels

from .test_ledger import (CHAR, MINERAL, P2_GOOD, PART, PERSONAL, PLANET, T1_BP, T2_BP, T2_ITEM, copy, facts, job,
                          journal, pi_replay, poll, replay, stamp, tx)

HEADER = {"cutover": "2026-09-01", "last_sync": stamp(8), "warnings": [], "notes": ["an assumption"]}


def book() -> ledger.Book:
    return replay(facts(
        transactions=[tx(1, PART, 50, 10.0, buy=True), tx(8, T2_ITEM, 10, 200.0, buy=False),
                      tx(8, MINERAL, 10, 5.0, buy=False)],
        jobs=[job(1, ledger.INVENTION, blueprint_type=T1_BP, product=T2_BP, runs=1, start=stamp(2),
                  end=stamp(3), successes=1, cost=10.0),
              job(2, ledger.MANUFACTURING, blueprint_type=T2_BP, product=T2_ITEM, runs=10, start=stamp(4),
                  end=stamp(5), cost=0.0)],
        entries=[journal(1, "office_rental_fee", -100.0)],
        blueprints=[copy(1, T2_BP, 2, 4, seen=stamp(4))], opening={MINERAL: 3.0}))


STATUS = {"owners": [{
    "warnings": [],
    "documents": {"jobs": {"last_modified": stamp(9)}},
    "characters": [{"character_name": "Builder", "slots": {
        "manufacturing": {"used": 10, "ready": 2, "free": 0, "max": 10, "next_end": stamp(9, 14)},
        "science": {"used": 1, "ready": 0, "free": 9, "max": 10, "next_end": None}}}],
    "jobs": {"ready": [{"installer_name": "Builder", "activity": "manufacturing", "product": "Widget II",
                        "runs": "10 x1", "count": 2, "end_start": stamp(9), "end_end": stamp(9)}],
             "running": [{"installer_name": "Builder", "activity": "invention", "product": "Widget II Blueprint",
                          "runs": "14 x100", "count": 1, "end_start": stamp(10), "end_end": stamp(10)},
                         {"installer_name": "Builder", "activity": "manufacturing", "product": "Widget II",
                          "runs": "10 x1", "count": 8, "end_start": stamp(9, 14), "end_end": stamp(9, 15)}]},
}]}

ORDERS = {"generated": stamp(9), "orders": [
    {"order_id": 1, "owner_name": "Seller", "is_buy": False, "type_name": "Widget II", "state": "open",
     "location_name": "Jita IV - Moon 4 - Caldari Navy Assembly Plant", "region_name": "The Forge",
     "price": 210.0, "volume_total": 10, "volume_remain": 4,
     "check": {"status": "undercut", "best_other": 205.0, "units_ahead": 30, "days_ahead": 0.5, "suggest": 204.0}},
    {"order_id": 2, "owner_name": "Seller", "is_buy": False, "type_name": "Old", "state": "expired",
     "price": 1.0, "volume_total": 1, "volume_remain": 1},
]}


class DocumentTests(unittest.TestCase):
    def doc(self, **live):
        return dashboard.document(book(), HEADER, since="2026-09-01", now=stamp(9), today=date(2026, 9, 9),
                                  names=lambda ids: {T2_ITEM: "Widget II", 60003760: "Jita IV - Moon 4"},
                                  refresh_minutes=60, **live)

    def test_ranges_never_start_before_the_operation(self):
        starts = dashboard.range_starts(date(2026, 9, 9), "2026-09-05")
        self.assertEqual({"7d": "2026-09-05", "30d": "2026-09-05", "all": "2026-09-05"}, starts)
        self.assertEqual("2026-09-03", dashboard.range_starts(date(2026, 9, 9), "2026-08-01")["7d"])

    def test_figures_match_the_ledger_and_leave_disposal_out(self):
        doc = self.doc()
        whole = doc["ranges"]["all"]
        (row,) = ledger.pnl(book(), since="2026-09-01")
        self.assertAlmostEqual(row["net_profit"], whole["summary"]["net_profit"])
        self.assertEqual(10, whole["summary"]["units_sold"])
        self.assertEqual(["Widget II"], [p["name"] for p in whole["products"]])      # no MINERAL: disposal
        (market,) = whole["markets"]
        self.assertEqual("Jita IV - Moon 4", market["name"])
        self.assertAlmostEqual(whole["summary"]["gross_profit"], market["profit"])
        self.assertEqual(["an assumption"], doc["assumptions"])

    def test_the_timeline_has_every_day_and_a_running_total(self):
        days = self.doc()["days"]
        self.assertEqual(9, len(days))                       # 1st..9th, quiet days included
        self.assertEqual("2026-09-01", days[0]["period"])
        self.assertAlmostEqual(-100.0, days[0]["net_profit"])   # rent
        self.assertAlmostEqual(sum(d["net_profit"] for d in days), days[-1]["cumulative_net"])
        weeks = self.doc()["weeks"]
        self.assertEqual(["2026-W36", "2026-W37"], [w["period"] for w in weeks])

    def test_live_sections_are_reduced_and_errors_kept(self):
        doc = self.doc(status=STATUS, orders=ORDERS)
        jobs = doc["jobs"]
        self.assertIsNone(jobs["error"])
        self.assertEqual(stamp(9), jobs["as_of"])
        self.assertEqual(2, jobs["characters"][0]["manufacturing"]["ready"])
        self.assertEqual([stamp(9, 14), stamp(10)], [j["end_start"] for j in jobs["running"]])  # by end
        (only,) = doc["orders"]["orders"]                       # the expired one is dropped
        self.assertEqual(("sell", "undercut", 204.0), (only["side"], only["status"], only["suggest"]))
        failed = self.doc(status_error="ESI down", orders_error="no consent")
        self.assertEqual(("ESI down", []), (failed["jobs"]["error"], failed["jobs"]["characters"]))
        self.assertEqual("no consent", failed["orders"]["error"])

    def test_orders_say_when_esi_generated_them_not_only_when_we_asked(self):
        orders = {**ORDERS, "owners": [
            {"owner_name": "Seller", "as_of": stamp(8, 40), "expires": stamp(9, 0)},
            {"owner_name": "Other", "as_of": stamp(8, 45), "expires": stamp(9, 5)},
            {"owner_name": "Refused"}]}
        section = self.doc(orders=orders)["orders"]
        self.assertEqual(stamp(9), section["as_of"])                 # when the check ran
        self.assertEqual((stamp(8, 40), stamp(9, 0)), (section["esi_as_of"], section["esi_expires"]))
        self.assertIsNone(self.doc(orders=ORDERS)["orders"]["esi_as_of"])   # an older report: unknown

    def test_a_freshness_issue_is_one_sentence_however_often_the_report_lists_it(self):
        issue = {"owner_id": 98000111, "subject": "asset", "delivered_jobs": 13}
        status = {**STATUS, "warnings": [issue, {**issue, "subject": "blueprint"}],
                  "owners": [{**STATUS["owners"][0], "warnings": [issue, {**issue, "subject": "blueprint"}]}]}
        warnings = self.doc(status=status)["jobs"]["warnings"]
        self.assertEqual(2, len(warnings))
        self.assertTrue(warnings[0].startswith("13 jobs delivered after ESI's asset snapshot"))
        self.assertIn("blueprint snapshot", warnings[1])

    def test_the_stock_section_is_passed_through_with_names_filled_in(self):
        stock = {"error": None, "goods": [{"type_id": T2_ITEM, "name": None, "status": "slow"}],
                 "materials": [{"type_id": PART, "name": "Part", "status": "low"}]}
        doc = self.doc(stock=stock)
        self.assertEqual("Widget II", doc["stockpile"]["goods"][0]["name"])
        self.assertEqual("Part", doc["stockpile"]["materials"][0]["name"])
        self.assertEqual("no stock analysis", self.doc()["stockpile"]["error"])

COLONIES = {"generated": stamp(9), "warnings": [], "hints": [], "characters": [{"colonies": [
    {"character_name": "Farmer", "system_name": "Enderailen", "planet_id": PLANET, "planet_type_name": "Ice",
     "upgrade_level": 4, "last_update": stamp(8), "stale": False,
     "extractors": [{"product_name": "Noble Gas", "heads": 6, "expiry_time": stamp(12), "expired": False},
                    {"product_name": "Planktic Colonies", "heads": 5, "expiry_time": stamp(12), "expired": False}],
     "facilities": [
         {"schematic": {"inputs": [{"type_id": 2310}], "outputs": [{"type_id": 3683, "name": "Oxygen"}]}},
         {"schematic": {"inputs": [{"type_id": 2286}], "outputs": [{"type_id": 2073, "name": "Biomass"}]}},
         {"schematic": {"inputs": [{"type_id": 3683}, {"type_id": 2073}],
                        "outputs": [{"type_id": 2312, "name": "Supertensile Plastics"}]}}]},
    {"character_name": "Farmer", "system_name": "Rens", "planet_id": PLANET + 1, "planet_type_name": "Barren",
     "upgrade_level": 4, "last_update": stamp(1), "stale": True,
     "extractors": [{"product_name": "Noble Metals", "heads": 10, "expiry_time": stamp(5), "expired": True}],
     "facilities": []}]}]}


class PlanetaryPanelTests(unittest.TestCase):
    def book(self):
        return pi_replay(facts(
            transactions=[tx(4, P2_GOOD, 10, 12_000.0, buy=False, wallet=PERSONAL)],
            entries=[journal(3, "planetary_export_tax", -720.0, context=PLANET, context_type="planet_id",
                             wallet=PERSONAL)],
            polls=[poll(1, {}), poll(3, {P2_GOOD: 10})]))

    def test_the_panel_has_its_own_profit_and_the_main_figures_leave_it_out(self):
        book = self.book()
        planetary = {"all": {**ledger.planetary(book, since="2026-09-01"), "held": [], "held_value": 0.0,
                             "held_at": stamp(3)}}
        doc = dashboard.document(book, HEADER, since="2026-09-01", now=stamp(9), today=date(2026, 9, 9),
                                 names=lambda ids: {}, planetary=planetary, colonies=COLONIES,
                                 planet_names={PLANET: "Enderailen VIII"})
        whole = doc["ranges"]["all"]
        self.assertEqual([], whole["products"])                       # no colony product among the jobs'
        self.assertAlmostEqual(0.0, whole["summary"]["revenue"])
        self.assertAlmostEqual(120_000.0 - 720.0, whole["planetary"]["profit"])
        self.assertEqual([(P2_GOOD, 10.0, 10.0)],
                         [(r["type_id"], r["output"], r["sold"]) for r in whole["planetary"]["products"]])
        self.assertEqual(-720.0, whole["planetary"]["planets"][0]["export_tax"])
        self.assertAlmostEqual(120_000.0 - 720.0, sum(d["planetary_profit"] for d in doc["days"]))
        self.assertEqual(stamp(1), doc["planetary"]["tracking_since"])

    def test_colonies_list_the_soonest_ending_first_with_what_leaves_each(self):
        section = dashboard.colonies_section(COLONIES, planet_names={PLANET: "Enderailen VIII"})
        first, second = section["colonies"]
        self.assertEqual((PLANET + 1, stamp(5), True), (first["planet_id"], first["next_expiry"], first["stale"]))
        self.assertEqual(("Enderailen VIII", ["Supertensile Plastics"]), (second["planet"], second["makes"]))
        self.assertEqual("ESI down", dashboard.colonies_section(None, "ESI down")["error"])


class LiveCommandTests(unittest.TestCase):
    """The live sections re-run this tool; the frozen Windows build has no interpreter to pass -m to."""

    def run_live(self, frozen):
        done = mock.Mock(returncode=0, stdout='{"ok": true}', stderr="")
        with mock.patch.object(panels.sys, "executable", "/x/runner"), \
                mock.patch.object(panels.sys, "frozen", frozen, create=True), \
                mock.patch.object(panels.subprocess, "run", return_value=done) as run:
            self.assertEqual(({"ok": True}, None), panels.live_report("orders", "--check"))
        return run.call_args.args[0]

    def test_an_installed_package_runs_the_module(self):
        self.assertEqual(["/x/runner", "-m", "newedenworks", "orders", "--check", "--json"], self.run_live(False))

    def test_a_frozen_executable_runs_itself(self):
        self.assertEqual(["/x/runner", "orders", "--check", "--json"], self.run_live(True))


def demo_plugin(*panel_list, name="demo"):
    return registry.Candidate("entry point (test 1.0)", f"{name}:plugin", lambda: lambda: Plugin(
        name=name, version="1.0", api=API_VERSION, panels=tuple(panel_list)))


def _args(**over):
    base = dict(host="127.0.0.1", port=0, refresh=60, orders_refresh=20, no_sync=True, no_live=True,
                since=None, orders_char=None, verbose=False)
    return argparse.Namespace(**{**base, **over})


class ServerTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(cmd_dashboard, "_cache_path", return_value="/nonexistent/dashboard.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.server, self.state = cmd_dashboard.make_server(_args())
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        host, port = self.server.server_address[:2]
        self.base = f"http://{host}:{port}"

    def get(self, path, method="GET"):
        req = urllib.request.Request(self.base + path, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as res:
                return res.status, res.headers.get("Content-Type"), res.read()
        except urllib.error.HTTPError as err:
            with err:
                return err.code, err.headers.get("Content-Type"), err.read()

    def test_the_page_is_served(self):
        code, kind, body = self.get("/")
        self.assertEqual((200, "text/html; charset=utf-8"), (code, kind))
        self.assertIn(b"api/dashboard", body)

    def test_the_document_is_503_until_the_first_build_then_served(self):
        code, _kind, body = self.get("/api/dashboard")
        self.assertEqual(503, code)
        self.assertTrue(json.loads(body)["building"])
        self.state.body = b'{"ok": true}'
        self.assertEqual((200, b'{"ok": true}'), self.get("/api/dashboard")[::2])

    def test_unknown_paths_are_404_and_nothing_else_is_read(self):
        for path in ("/../../etc/passwd", "/data/dashboard.html", "/api/refresh"):
            self.assertEqual(404, self.get(path)[0], path)
        self.assertEqual(404, self.get("/api/dashboard", method="POST")[0])

    def test_a_quick_refresh_replaces_only_the_quick_panels(self):
        calls = {"slow": 0}

        def slow(ctx):
            calls["slow"] += 1
            return {"jobs": {"x": calls["slow"]}}

        answers = iter([{"orders": {"orders": [1]}}, {"orders": {"orders": [2]}}, panels.PanelSkip("ESI down")])

        def fast(ctx):
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return answer

        loaded = registry.load([demo_plugin(Panel("demo.slow", "Slow", "page", data=slow),
                                            Panel("demo.fast", "Fast", "page", data=fast, quick=True))], enabled=None)
        ctx_args = {"now": datetime(2026, 9, 9, 9, tzinfo=timezone.utc), "client": None, "since": None,
                    "live": False, "orders_char": None, "record": False, "refresh_minutes": 60}
        with mock.patch.object(registry, "current", return_value=loaded), \
                mock.patch.object(cmd_dashboard, "_layout", side_effect=lambda reg: panels.layout(reg, None)), \
                mock.patch.object(cmd_dashboard, "_ctx_args", side_effect=lambda **kw: dict(ctx_args)), \
                mock.patch.object(cmd_dashboard.storage, "atomic_write"):
            self.state.refresh()
            first = json.loads(self.state.body)
            self.state.refresh_orders()
            doc = json.loads(self.state.body)
            self.assertEqual((first["generated"], {"x": 1}, [2]), (doc["generated"], doc["jobs"], doc["orders"]["orders"]))
            self.assertEqual(1, calls["slow"])                   # the slow panel was not read again
            # A failed quick read keeps the rows it had; their ESI stamp already says how old they are.
            self.state.refresh_orders()
        self.assertEqual([2], json.loads(self.state.body)["orders"]["orders"])
        self.assertFalse(self.state.status()["refreshing"])

    def test_a_manual_refresh_works_right_after_boot(self):
        # time.monotonic() counts from boot: a fresh machine must not read "no refresh yet" as "just now"
        with mock.patch.object(cmd_dashboard.time, "monotonic", return_value=12.0):
            self.assertEqual(202, self.get("/api/refresh", method="POST")[0])

    def test_a_manual_refresh_is_rate_limited(self):
        code, _kind, body = self.get("/api/refresh", method="POST")
        self.assertEqual(202, code)
        self.assertTrue(self.state.wake.is_set())
        self.state.last_attempt = cmd_dashboard.time.monotonic()      # as the thread does when it starts
        self.assertEqual(429, self.get("/api/refresh", method="POST")[0])

    def test_configured_static_subpages_are_served_by_allowlisted_slug(self):
        with tempfile.TemporaryDirectory() as tmp:
            html_file = os.path.join(tmp, "tracker.html")
            with open(html_file, "wb") as fh:
                fh.write(b"<!doctype html><title>Tracker</title><h1>Todo Tracker</h1>")
            missing_file = os.path.join(tmp, "missing.html")
            pages_map = {"my-tracker": html_file, "gone": missing_file}
            with mock.patch.object(cmd_dashboard, "_static_pages", return_value=pages_map):
                code, kind, body = self.get("/pages/my-tracker")
                self.assertEqual((200, "text/html; charset=utf-8"), (code, kind))
                self.assertIn(b"Todo Tracker", body)
                self.assertEqual(404, self.get("/pages/unknown")[0])
                self.assertEqual(404, self.get("/pages/gone")[0])
                self.assertEqual(404, self.get("/pages/my-tracker/extra")[0])
                self.assertEqual(404, self.get("/pages/../etc/passwd")[0])


if __name__ == "__main__":
    unittest.main()


class PanelTests(unittest.TestCase):
    def ctx_args(self):
        return {"now": datetime(2026, 9, 9, 9, tzinfo=timezone.utc), "client": None, "since": None,
                "live": False, "orders_char": None, "record": False, "refresh_minutes": 60}

    def test_builtin_panels_in_the_order_of_the_page(self):
        loaded = registry.load(enabled=None)
        pages, notes = panels.layout(loaded, None)
        ids = [e["id"] for e in pages[0]["panels"]]
        offered = {panel.id for panel, _ in loaded.panels()}
        self.assertEqual(ids, [p for p in panels.DEFAULT_ORDER if p in offered])
        self.assertEqual(notes, [])
        self.assertEqual({p.id: owner for p, owner in loaded.panels()}.get("industry.slots"), "industry")

    def test_disabling_a_plugin_drops_its_panels(self):
        loaded = registry.load(registry.builtin_candidates(), enabled=["legacy", "planetary", "industry"])
        self.assertEqual([p.id for p, _ in loaded.panels()], ["planetary.colonies", "industry.slots"])

    def test_configured_pages_skip_what_no_plugin_offers(self):
        loaded = registry.load([demo_plugin(Panel("demo.a", "A", "kpi", data=lambda ctx: {}))], enabled=None)
        pages, notes = panels.layout(loaded, {"pages": [{"title": "One", "panels": ["demo.a", {"panel": "x.y"}]},
                                                        {"title": "Two", "panels": [{"panel": "demo.a", "n": 3}]}]})
        self.assertEqual(pages, [{"title": "One", "panels": [{"id": "demo.a", "settings": {}}]},
                                 {"title": "Two", "panels": [{"id": "demo.a", "settings": {"n": 3}}]}])
        self.assertEqual(notes, ["panel x.y is not offered by any loaded plugin; skipped"])

    def test_pages_are_validated_for_doctor(self):
        self.assertEqual(panels.validate({}), [])
        self.assertEqual(panels.validate({"pages": [{"title": "x", "panels": ["a.b", {"panel": "c.d"}]}]}), [])
        self.assertEqual(len(panels.validate({"pages": "all"})), 1)
        self.assertEqual(len(panels.validate({"pages": [{"panels": [3]}]})), 1)
        self.assertEqual(cmd_dashboard._validate({"pages": [], "port": True}), ["dashboard.port must be a string or a number"])
        self.assertEqual(cmd_dashboard.serve_argv({"pages": [], "port": 9}), ["dashboard", "serve", "--port", "9"])

    def test_a_failing_panel_keeps_its_last_part_and_says_why(self):
        state = {"fail": False}

        def flaky(ctx):
            if state["fail"]:
                raise RuntimeError("ESI down")
            return {"tiles": [{"label": "n", "value": 1}]}

        loaded = registry.load([demo_plugin(Panel("demo.flaky", "Flaky", "kpi", data=flaky, settings={"n": 1}),
                                            Panel("demo.page", "Page", "page", data=lambda ctx: {"jobs": {"a": {"b": 1}}}),
                                            Panel("demo.more", "More", "page", data=lambda ctx: {"jobs": {"a": {"c": 2}}}))],
                               enabled=None)
        pages, notes = panels.layout(loaded, None)
        builds = panels.build(self.ctx_args(), loaded, pages, {})
        state["fail"] = True
        logged = []
        builds = panels.build(self.ctx_args(), loaded, pages, builds, log=logged.append)
        doc = panels.document(loaded, pages, notes, builds, generated="now", refresh_minutes=60)
        self.assertEqual(doc["generic"]["demo.flaky"], {"tiles": [{"label": "n", "value": 1}]})
        self.assertEqual(doc["layout"]["panels"]["demo.flaky"]["error"], "RuntimeError: ESI down")
        self.assertEqual(doc["jobs"], {"a": {"b": 1, "c": 2}})          # page fragments merge
        self.assertIn("demo.flaky failed: RuntimeError: ESI down", logged)
        self.assertEqual(doc["layout"]["pages"], [{"title": "Operation", "panels": ["demo.flaky", "demo.page", "demo.more"]}])

    def test_reports_are_started_once_and_shared(self):
        runs = []

        def runner(*args):
            runs.append(args)
            return {"ok": args}, None

        ctx = panels.PanelContext(registry=None, runner=runner, **self.ctx_args())
        ctx.start("a", "b")
        ctx.start("a", "b")
        self.assertEqual(ctx.report("a", "b"), ({"ok": ("a", "b")}, None))
        self.assertEqual(ctx.once("k", lambda: 1), 1)
        self.assertEqual(ctx.once("k", lambda: 2), 1)
        ctx.close()
        self.assertEqual(runs, [("a", "b")])

    def test_the_registry_refuses_badly_named_or_unknown_kinds(self):
        for panel in (Panel("other.x", "X", "kpi", data=print), Panel("demo.x", "X", "pie", data=print)):
            loaded = registry.load([demo_plugin(panel)], enabled=None)
            self.assertIsNone(loaded.plugin("demo"), panel)

    def test_the_dashboard_is_its_own_plugin(self):
        loaded = registry.load(registry.builtin_candidates(), enabled=None)
        self.assertEqual(loaded.provider(("dashboard",)), "dashboard")
        self.assertEqual(loaded.job("dashboard")[1], "dashboard")
        self.assertEqual(loaded.hook("ledger.sync_if_due").__name__, "sync_if_due")

    def test_static_subpages_validate_layout_and_never_leak_paths(self):
        loaded = registry.load([demo_plugin(Panel("demo.a", "A", "kpi", data=lambda ctx: {}))], enabled=None)
        abs_page = os.path.abspath(os.path.join(tempfile.gettempdir(), "rollout.html"))
        cfg = {"pages": [
            {"title": "Main", "panels": ["demo.a"]},
            {"title": "Rollout Tracker", "file": abs_page},
            {"title": "Notes Page", "slug": "custom_slug", "file": "pages/notes.html"},
        ]}
        self.assertEqual([], panels.validate(cfg))
        pages, notes = panels.layout(loaded, cfg)
        self.assertEqual([], notes)
        self.assertEqual("rollout-tracker", pages[1]["slug"])
        self.assertEqual("custom_slug", pages[2]["slug"])
        doc = panels.document(loaded, pages, notes, {}, generated="now", refresh_minutes=60)
        self.assertEqual([
            {"title": "Main", "panels": ["demo.a"]},
            {"title": "Rollout Tracker", "panels": [], "slug": "rollout-tracker", "url": "pages/rollout-tracker"},
            {"title": "Notes Page", "panels": [], "slug": "custom_slug", "url": "pages/custom_slug"},
        ], doc["layout"]["pages"])
        # json.dumps escapes backslashes, so search for the path as JSON would spell it.
        self.assertNotIn(json.dumps(abs_page)[1:-1], json.dumps(doc))
        static_map = panels.static_pages(cfg)
        self.assertEqual(os.path.normpath(abs_page), static_map["rollout-tracker"])
        self.assertTrue(static_map["custom_slug"].endswith(os.path.join("pages", "notes.html")))
        # Validation errors: both panels and file, bad slug, duplicate slug
        self.assertEqual(1, len(panels.validate({"pages": [{"title": "x", "panels": ["a.b"], "file": "/a.html"}]})))
        self.assertEqual(1, len(panels.validate({"pages": [{"title": "x", "slug": "../bad", "file": "/a.html"}]})))
        self.assertEqual(1, len(panels.validate({"pages": [
            {"title": "Same", "file": "/a.html"}, {"title": "Same", "file": "/b.html"}]})))

    def test_ledger_notes_panel_returns_counts_sources_todos_and_notes(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "ledger.sqlite3")
            conn = ledger_db.connect(db)
            with conn:
                ledger_db.set_meta(conn, "cutover", "2026-09-01")
                ledger_db.set_meta(conn, "last_sync", stamp(9))
                ledger_db.log_sync(conn, "char:1:jobs", stamp(9), 10, 2, stamp(1), stamp(9))
                todo_open = ledger_db.add_note(conn, stamp(8), "todo", "Open task", "Do step 1")
                todo_done = ledger_db.add_note(conn, stamp(7), "todo", "Closed task", "Done")
                ledger_db.close_note(conn, todo_done, stamp(8))
                ledger_db.add_note(conn, stamp(9), "decision", "Pick strategy", "Details here")
            conn.close()
            ctx = panels.PanelContext(registry=None, **self.ctx_args())
            with mock.patch.object(ledger_panels.cmd_ledger, "_open", side_effect=lambda: ledger_db.connect(db)):
                frag = ledger_panels.notes_data(ctx)
            lo = frag["ledger_overview"]
            self.assertEqual(("2026-09-01", stamp(9)), (lo["cutover"], lo["last_sync"]))
            self.assertEqual((3, 1), (lo["counts"]["notes"], lo["counts"]["open_todos"]))
            self.assertEqual([todo_open], [t["id"] for t in lo["open_todos"]])
            self.assertEqual(["Pick strategy", "Open task", "Closed task"], [n["title"] for n in lo["notes"]])
            self.assertEqual("char:1:jobs", lo["sources"][0]["source"])

