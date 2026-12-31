"""The to-do board: what a task may hold, how installed jobs tick tasks off, plans, and who may edit."""

from __future__ import annotations

import argparse
import contextlib
import http.client
import io
import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from newedenworks import cmd_dashboard, ledger_db, registry
from newedenworks.tasks import board, cmd_tasks

NOW = datetime(2030, 1, 10, 9, 0, tzinfo=timezone.utc)
UTC = timezone.utc


def at(hours: float) -> str:
    return board.iso(NOW + timedelta(hours=hours))


def job(job_id, *, product="Widget II", who="Alice Builder", runs=10, start=1.0, activity="manufacturing",
        status="active"):
    return {"job_id": job_id, "installer": who, "activity": activity, "product": product, "runs": runs,
            "start": at(start), "end": at(start + 5), "status": status}


class Store(unittest.TestCase):
    """Every test works on a ledger of its own."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "ledger.sqlite3")
        for target in (mock.patch.object(ledger_db, "db_path", lambda create=True: path),
                       mock.patch.object(registry, "_CURRENT", registry.load(registry.builtin_candidates(), enabled=None)),
                       mock.patch.object(cmd_tasks, "planning", lambda: ("UTC", "08-10,20-22")),
                       mock.patch.object(cmd_tasks, "settings", lambda: {"streams": ["Rigs", "Ships"]}),
                       mock.patch.object(cmd_tasks, "_now", lambda: NOW),
                       mock.patch.dict(cmd_tasks._last_check, {"at": None})):
            target.start()
            self.addCleanup(target.stop)
        self.path = path

    def open(self):
        conn = ledger_db.connect(self.path)
        self.addCleanup(conn.close)
        return conn

    def add(self, conn, **fields):
        fields = {"stream": "Rigs", "title": "Widget II", **fields}
        with conn:
            return board.add(conn, fields, UTC, NOW)

    def task(self, conn, task_id):
        return next(t for t in board.rows(conn, NOW) if t["id"] == task_id)


class FieldTests(Store):
    def test_a_count_makes_a_job_and_a_step_has_none(self):
        conn = self.open()
        built = self.task(conn, self.add(conn, runs=10))
        self.assertEqual(("job", 1, "manufacturing"), (built["kind"], built["jobs"], built["activity"]))
        step = self.task(conn, self.add(conn, title="Deliver", kind="step", jobs=3))
        self.assertEqual(("step", None, ""), (step["kind"], step["jobs"], step["activity"]))

    def test_wrong_fields_are_refused_in_words(self):
        for raw, words in (({"title": "x"}, "needs a stream"), ({"stream": "Rigs", "title": " "}, "title cannot be empty"),
                           ({"stream": "Rigs", "title": "x", "jobs": 0}, "jobs must be"),
                           ({"stream": "Rigs", "title": "x", "jobs": True}, "jobs must be"),
                           ({"stream": "Rigs", "title": "x", "runs": "4"}, "runs must be"),
                           ({"stream": "Rigs", "title": "x", "hours_per_run": float("nan")}, "hours_per_run"),
                           ({"stream": "Rigs", "title": "x", "activity": "mining"}, "activity must be one of"),
                           ({"stream": "Rigs", "title": "x" * 201}, "longer than"),
                           ({"stream": "Rigs", "title": "x", "due": "soon"}, "a time is"),
                           ({"stream": "Rigs", "title": "x", "status": "done"}, "unknown task fields: status")):
            with self.assertRaisesRegex(RuntimeError, words):
                board.add(self.open(), raw, UTC, NOW)

    def test_times_are_the_next_local_one_or_iso(self):
        plus2 = timezone(timedelta(hours=2))
        self.assertEqual("2030-01-10T18:00:00Z", board.parse_when("20:00", plus2, NOW))
        self.assertEqual("2030-01-11T06:00:00Z", board.parse_when("08:00", plus2, NOW))
        self.assertEqual("2030-01-12T06:00:00Z", board.parse_when("2030-01-12T08:00", plus2, NOW))
        self.assertEqual("2030-01-12T08:00:00Z", board.parse_when("2030-01-12T08:00:00Z", plus2, NOW))

    def test_the_slots_are_the_next_window_starts(self):
        self.assertEqual(["2030-01-10T20:00:00Z", "2030-01-11T08:00:00Z", "2030-01-11T20:00:00Z"],
                         board.slots("08-10,20-22", UTC, NOW, 3))
        self.assertEqual([], board.slots(None, UTC, NOW))

    def test_an_edit_keeps_what_it_does_not_name(self):
        conn = self.open()
        task_id = self.add(conn, runs=10, jobs=6, who="Alice Builder", due="20:00")
        with conn:
            board.update(conn, task_id, {"runs": 4}, UTC, NOW)
        after = self.task(conn, task_id)
        self.assertEqual((4, 6, "Alice Builder", "2030-01-10T20:00:00Z"),
                         (after["runs"], after["jobs"], after["who"], after["due"]))

    def test_tasks_of_one_time_can_change_places(self):
        conn = self.open()
        first, second = self.add(conn, title="a"), self.add(conn, title="b")
        with conn:
            board.swap(conn, first, second, NOW)
        self.assertEqual([second, first], [t["id"] for t in board.rows(conn, NOW)])


class MatchTests(Store):
    def match(self, conn, *jobs):
        with conn:
            return board.match_jobs(conn, jobs, NOW + timedelta(hours=9))

    def test_a_task_closes_once_every_job_is_installed(self):
        conn = self.open()
        task_id = self.add(conn, who="Alice Builder", runs=10, jobs=2)
        self.assertEqual({"counted": 1, "closed": []}, self.match(conn, job(1)))
        self.assertEqual({"counted": 0, "closed": []}, self.match(conn, job(1)))      # the same job counts once
        self.assertEqual({"counted": 1, "closed": [task_id]}, self.match(conn, job(1), job(2)))
        done = self.task(conn, task_id)
        self.assertEqual(("done", "jobs", 2), (done["status"], done["closed_by"], done["installed"]))

    def test_blueprint_names_and_activities(self):
        conn = self.open()
        invent = self.add(conn, activity="invention", runs=8)
        build = self.add(conn, runs=8)
        self.match(conn, job(1, product="Widget II Blueprint", activity="invention", runs=8))
        self.assertEqual(("done", "open"), (self.task(conn, invent)["status"], self.task(conn, build)["status"]))

    def test_exact_matches_win_before_changed_plans_count(self):
        conn = self.open()
        alice = self.add(conn, who="Alice Builder", runs=10)
        bob = self.add(conn, who="Bob Inventor", runs=4)
        self.match(conn, job(1, who="Bob Inventor", runs=4), job(2, who="Alice Builder", runs=7))
        self.assertEqual([4], [j["runs"] for j in self.task(conn, bob)["installed_jobs"]])
        self.assertEqual([7], [j["runs"] for j in self.task(conn, alice)["installed_jobs"]])    # fewer runs than planned
        carol = self.add(conn, who="Carol Hauler", runs=3)
        self.match(conn, job(3, who="Dave Miner", runs=3))                                     # somebody else did it
        self.assertEqual("Dave Miner", self.task(conn, carol)["installed_jobs"][0]["installer"])
        nobody = self.add(conn, who="Erin Director", runs=5)
        self.match(conn, job(4, who="Dave Miner", runs=6))                          # another character, other runs
        self.assertEqual("open", self.task(conn, nobody)["status"])

    def test_older_and_cancelled_jobs_do_not_count(self):
        conn = self.open()
        self.add(conn, runs=10)
        self.assertEqual(0, self.match(conn, job(1, start=-1), job(2, status="cancelled"))["counted"])
        self.assertEqual(1, self.match(conn, job(3, start=-0.4))["counted"])       # installed while it was written down

    def test_the_sooner_task_takes_the_jobs_first(self):
        conn = self.open()
        later = self.add(conn, runs=10, due=at(20))
        sooner = self.add(conn, runs=10, due=at(1))
        self.match(conn, job(1))
        self.assertEqual((1, 0), (self.task(conn, sooner)["installed"], self.task(conn, later)["installed"]))

    def test_a_task_ticked_by_hand_keeps_its_jobs_from_the_next_one(self):
        conn = self.open()
        now_, tonight = self.add(conn, runs=10), self.add(conn, runs=10, due=at(12))
        with conn:
            board.set_status(conn, [now_], "done", NOW + timedelta(hours=2))
        self.match(conn, job(1, start=1), job(2, start=3))
        self.assertEqual((1, 1), (self.task(conn, now_)["installed"], self.task(conn, tonight)["installed"]))

    def test_reopening_forgets_the_counted_jobs_for_good(self):
        conn = self.open()
        task_id = self.add(conn, runs=10)
        self.match(conn, job(1))
        with conn:
            board.set_status(conn, [task_id], "open", NOW + timedelta(hours=2))
        self.assertEqual(0, self.match(conn, job(1))["counted"])
        self.assertEqual(("open", 0), (self.task(conn, task_id)["status"], self.task(conn, task_id)["installed"]))
        self.assertEqual([task_id], self.match(conn, job(1), job(2, start=4))["closed"])

    def test_lowering_the_count_to_what_is_installed_closes_the_task(self):
        conn = self.open()
        task_id = self.add(conn, runs=10, jobs=3)
        self.match(conn, job(1), job(2))
        with conn:
            board.update(conn, task_id, {"jobs": 2}, UTC, NOW)
        self.assertEqual("done", self.task(conn, task_id)["status"])


class PlanTests(Store):
    def load(self, conn, document, **kw):
        with conn:
            return board.load_plan(conn, document, UTC, NOW, **kw)

    def test_a_plan_shares_its_other_keys_and_replaces_only_earlier_plans(self):
        conn = self.open()
        old = self.load(conn, {"batch": "Monday", "stream": "Rigs",
                               "tasks": [{"title": "Widget II", "runs": 10, "jobs": 2}, {"title": "Gadget II", "runs": 1},
                                         {"title": "Hull", "stream": "Ships"}]})["added"]
        own = self.add(conn, title="Ask about the freight")
        with conn:
            board.match_jobs(conn, [job(1)], NOW)
        result = self.load(conn, {"batch": "Tuesday", "stream": "Rigs", "due": "20:00",
                                  "tasks": [{"title": "Gadget II", "runs": 2}]}, replace=True)
        self.assertEqual([old[1]], result["dropped"])           # partly installed, other stream and own task stay
        still_open = {t["id"]: t for t in board.rows(conn, NOW) if t["status"] == "open"}
        self.assertEqual({old[0], old[2], own, *result["added"]}, set(still_open))
        self.assertEqual(("Tuesday", "2030-01-10T20:00:00Z"),
                         tuple(still_open[result["added"][0]][k] for k in ("batch", "due")))

    def test_a_bad_task_adds_nothing(self):
        conn = self.open()
        with self.assertRaisesRegex(RuntimeError, "task 2: runs must be"):
            self.load(conn, [{"stream": "Rigs", "title": "a"}, {"stream": "Rigs", "title": "b", "runs": -1}])
        self.assertEqual([], board.rows(conn, NOW))
        for bad in ({}, [], {"tasks": []}, "x", [3]):
            with self.assertRaises(RuntimeError):
                self.load(conn, bad)


REPORT = {"warnings": [], "documents": [{"cache": {"last_modified": at(2)}, "jobs": [
    {"installer": "Alice Builder", "activity": "manufacturing", "product": "Widget II", "runs": 10, "count": 2,
     "members": [{"job_id": n, "status": "active", "start": at(0), "end": at(5)} for n in (1, 2)]}]}]}


class CheckTests(Store):
    def test_the_jobs_report_ticks_tasks_off(self):
        conn = self.open()
        self.add(conn, runs=10, jobs=2)
        calls = []

        def runner(*args):
            calls.append(args)
            return REPORT, None
        with mock.patch.object(cmd_tasks, "_jobs_command", lambda since: ("jobs", "--since", since)):
            result = cmd_tasks.check(runner)
            self.assertEqual("checked a moment ago", cmd_tasks.check(runner)["skipped"])
        self.assertEqual((2, 1), (result["counted"], len(result["closed"])))
        self.assertEqual([("jobs", "--since", at(-0.5))], calls)
        self.assertEqual(at(2), cmd_tasks.document()["jobs_as_of"])
        self.assertEqual("no open task waits for jobs", cmd_tasks.check(runner, force=True)["skipped"])

    def test_a_failed_read_changes_nothing_and_is_shown(self):
        conn = self.open()
        self.add(conn, runs=10)
        with mock.patch.object(cmd_tasks, "_jobs_command", lambda since: ("jobs",)):
            cmd_tasks.check(lambda *args: (None, "ESI down"))
        doc = cmd_tasks.document()
        self.assertEqual(("ESI down", None, "open"), (doc["jobs_error"], doc["jobs_as_of"], doc["tasks"][0]["status"]))

    def test_reading_an_empty_board_creates_no_store(self):
        self.assertEqual(([], ["Rigs", "Ships"]), (cmd_tasks.document()["tasks"], cmd_tasks.document()["streams"]))
        self.assertFalse(os.path.exists(self.path))


class CommandTests(Store):
    def run_(self, *argv, stdin=""):
        parser = argparse.ArgumentParser()
        cmd_tasks.configure(parser)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch("sys.stdin", io.StringIO(stdin)):
            code = cmd_tasks.cmd_tasks(parser.parse_args(argv))
        self.assertEqual(0, code)
        return out.getvalue()

    def test_add_import_move_and_close(self):
        self.run_("add", "Widget II", "--stream", "Rigs", "--runs", "10", "--jobs", "2", "--due", "08:30")
        plan = json.dumps([{"stream": "Ships", "title": "Copy the hulls", "waiting": "the originals"}])
        text = self.run_("import", "-", stdin=plan)
        self.assertIn("Widget II: 2 jobs x 10 runs", text)
        self.assertIn("waits: the originals", text)
        self.run_("move", "1", "--to", "none")
        self.run_("edit", "2", "--waiting", "")
        self.run_("done", "2")
        doc = json.loads(self.run_("list", "--json"))
        self.assertEqual([(1, None, "open"), (2, None, "done")], [(t["id"], t["due"], t["status"]) for t in doc["tasks"]])
        self.assertEqual("", doc["tasks"][1]["waiting"])
        self.assertNotIn("Copy the hulls", self.run_())
        self.assertIn("Copy the hulls", self.run_("list", "--closed"))


class ServerTests(Store):
    HEADERS = {"Content-Type": "application/json", cmd_dashboard.EDIT_HEADER: "1"}

    def serve(self, **over):
        args = argparse.Namespace(**{"host": "127.0.0.1", "port": 0, "refresh": 60, "orders_refresh": 20, "no_sync": True,
                                     "no_live": True, "since": None, "orders_char": None, "verbose": False,
                                     "edit_tasks": True, **over})
        with mock.patch.object(cmd_dashboard, "_cache_path", return_value="/nonexistent/dashboard.json"):
            server, _state = cmd_dashboard.make_server(args)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_address[1]

    def ask(self, method, payload=None, **headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        body = None if payload is None else payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        conn.request(method, "/api/tasks", body=body, headers={k.replace("_", "-"): v for k, v in headers.items() if v})
        res = conn.getresponse()
        return res.status, json.loads(res.read())

    ADD = {"action": "add", "task": {"stream": "Rigs", "title": "Deliver"}}

    def test_the_page_can_add_change_and_close(self):
        self.serve()
        code, doc = self.ask("POST", self.ADD, **self.HEADERS)
        self.assertEqual((200, True, "Deliver"), (code, doc["editable"], doc["tasks"][0]["title"]))
        self.assertEqual(200, self.ask("POST", {"action": "update", "id": 1, "task": {"who": "Alice Builder"}},
                                       **self.HEADERS)[0])
        code, doc = self.ask("POST", {"action": "done", "ids": [1]}, **self.HEADERS)
        self.assertEqual(("done", "hand", "Alice Builder"),
                         tuple(doc["tasks"][0][k] for k in ("status", "closed_by", "who")))
        self.assertEqual(doc["tasks"], self.ask("GET")[1]["tasks"])

    def test_bad_edits_are_refused_and_change_nothing(self):
        self.serve()
        self.ask("POST", self.ADD, **self.HEADERS)
        for payload in (b"{", [], {"action": "explode"}, {"action": "done"}, {"action": "done", "ids": [1, 99]},
                        {"action": "update", "id": "1", "task": {}}, {"action": "update", "id": 1, "task": None},
                        {"action": "swap", "id": 1, "with": 2**80}, {"action": "move", "ids": [1], "due": "later"}):
            code, answer = self.ask("POST", payload, **self.HEADERS)
            self.assertEqual(400, code, payload)
            self.assertTrue(answer["error"])
        self.assertEqual("open", self.ask("GET")[1]["tasks"][0]["status"])      # the known id was not closed either

    def test_editing_is_off_by_default(self):
        self.serve(edit_tasks=False)
        self.assertEqual(403, self.ask("POST", self.ADD, **self.HEADERS)[0])
        self.assertFalse(self.ask("GET")[1]["editable"])
        self.assertNotIn("--edit-tasks", cmd_dashboard.serve_argv({}))
        self.assertIn("--edit-tasks", cmd_dashboard.serve_argv({"edit_tasks": True}))

    def test_other_sites_cannot_edit_through_a_browser(self):
        self.serve()
        own = f"127.0.0.1:{self.port}"
        for headers in ({**self.HEADERS, "Origin": "http://evil.example"}, {**self.HEADERS, "Origin": "null"},
                        {**self.HEADERS, "Host": "evil.example", "Origin": "http://evil.example"},    # DNS rebinding
                        {"Content-Type": "application/json"}, {**self.HEADERS, "Content-Type": "text/plain"}):
            self.assertEqual(403, self.ask("POST", self.ADD, **headers)[0], headers)
        self.assertEqual([], self.ask("GET")[1]["tasks"])
        for headers in ({"Origin": f"http://{own}"}, {"Host": "box:8765", "Origin": "http://box:8765"}):
            self.assertEqual(200, self.ask("POST", self.ADD, **self.HEADERS, **headers)[0], headers)

    def test_an_oversized_edit_is_not_read(self):
        self.serve()
        with contextlib.suppress(ConnectionError):          # the server may close before all of it is sent
            self.assertEqual(413, self.ask("POST", b" " * (cmd_dashboard.MAX_EDIT_BYTES + 1), **self.HEADERS)[0])
        self.assertEqual([], self.ask("GET")[1]["tasks"])

    def test_local_names(self):
        for host in ("box", "box:8765", "192.168.1.5:8765", "[::1]:8765", "box.local", "box.lan:80", "localhost"):
            self.assertTrue(cmd_dashboard._local_host(host), host)
        for host in (None, "", "evil.example", "evil.example:8765", "1.2.3.4.evil.example", "[bad"):
            self.assertFalse(cmd_dashboard._local_host(host), host)


if __name__ == "__main__":
    unittest.main()
