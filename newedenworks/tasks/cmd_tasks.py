"""The `tasks` command, the board's dashboard panel and the page's edits.

The page and the CLI go through the same functions (`board`), so an edit in one shows in the other.
`dashboard` calls the `tasks.board` and `tasks.edit` hooks; the server decides who may edit."""

from __future__ import annotations

import contextlib
import json
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Any

from .. import config, ledger_db, localtime, panels, registry as registry_mod, render
from . import board

CHECK_AGAIN_SECONDS = 60        # ESI caches a character's jobs for five minutes; do not start more reads
_check_lock = threading.Lock()
_last_check = {"at": None}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def settings() -> dict:
    return config.section(registry_mod.current().plugin("tasks"))


def planning() -> tuple[str | None, str | None]:
    """(time zone, finish windows) of the operation file."""
    from .. import operation
    plan = operation.load().planning
    return plan.timezone, plan.finish_windows


def _tz():
    return localtime.zone(planning()[0])


def validate(section: dict) -> list[str]:
    streams = section.get("streams")
    if not isinstance(streams, list) or not all(isinstance(s, str) and s.strip() for s in streams):
        return ["tasks.streams must be a list of names"]
    if section.get("site") is not None and not isinstance(section["site"], str):
        return ["tasks.site must be a site of the operation file"]
    return []


def document(conn=None) -> dict:
    """The board; an empty one when nothing was ever stored (reading never creates the store)."""
    zone, windows = planning()
    streams = settings().get("streams") or board.DEFAULT_STREAMS
    if conn is not None:
        return board.document(conn, _now(), streams=streams, timezone_name=zone, windows=windows)
    if not ledger_db.exists():
        return {"generated": board.iso(_now()), "timezone": zone or "UTC", "finish_windows": windows,
                "slots": board.slots(windows, localtime.zone(zone), _now()), "streams": list(streams),
                "activities": list(board.ACTIVITIES), "jobs_as_of": None, "jobs_error": None, "tasks": []}
    with contextlib.closing(ledger_db.connect()) as opened:
        return document(opened)


# -- installed jobs --------------------------------------------------------------------------------

def _jobs_command(since: str) -> tuple[str, ...]:
    from .. import operation
    site = operation.load().site(settings().get("site"))
    return ("jobs", "--since", since, *(("--site", site.name) if site else ()))


def read_jobs(since: str, runner=None) -> tuple[list[dict] | None, str | None, str | None]:
    """(jobs, oldest ESI time, problem) from `jobs --since`. None: nothing could be read at all."""
    doc, error = (runner or panels.live_report)(*_jobs_command(since))
    if doc is None:
        return None, None, error or "no answer"
    found, stamps = [], []
    for owner in doc.get("documents") or []:
        stamp = (owner.get("cache") or {}).get("last_modified")
        if stamp:
            stamps.append(stamp)
        for group in owner.get("jobs") or []:
            for job in group.get("members") or []:
                found.append({"installer": group.get("installer"), "activity": group.get("activity"),
                              "product": group.get("product"), "runs": group.get("runs"), **job})
    return found, min(stamps) if stamps else None, "; ".join(doc.get("warnings") or []) or None


def check(runner=None, *, force: bool = False) -> dict:
    """Read the industry jobs and count them for the open tasks. One read at a time."""
    with _check_lock:
        last = _last_check["at"]
        if not force and last is not None and time.monotonic() - last < CHECK_AGAIN_SECONDS:
            return {"counted": 0, "closed": [], "skipped": "checked a moment ago"}
        if not ledger_db.exists():
            return {"counted": 0, "closed": [], "skipped": "no tasks yet"}
        with contextlib.closing(ledger_db.connect()) as conn:
            since = board.claims_since(conn, _now())
        if since is None:
            return {"counted": 0, "closed": [], "skipped": "no open task waits for jobs"}
        _last_check["at"] = time.monotonic()
        jobs, as_of, problem = read_jobs(since, runner)      # no connection held while ESI answers
        with contextlib.closing(ledger_db.connect()) as conn, conn:
            result = board.match_jobs(conn, jobs, _now()) if jobs is not None else {"counted": 0, "closed": []}
            if as_of:
                ledger_db.set_meta(conn, "tasks.jobs_as_of", as_of)
            ledger_db.set_meta(conn, "tasks.jobs_error", problem or "")
        return {**result, "problem": problem}


# -- the dashboard ---------------------------------------------------------------------------------

def panel_data(ctx) -> dict:
    if ctx.live:
        check(ctx.runner)
    return {"tasks": document()}


def _ids(payload: dict) -> list[int]:
    ids = payload.get("ids")
    if not isinstance(ids, list) or not 0 < len(ids) <= board.MAX_IMPORT:
        raise RuntimeError("ids must be a list of task numbers")
    return ids


def edit(payload: Any) -> dict:
    """One edit from the page: {"action": ..., ...}. Returns the new board."""
    if not isinstance(payload, dict):
        raise RuntimeError("an edit must be an object")
    action, now, tz = payload.get("action"), _now(), _tz()
    if action == "check":
        check()
        return document()
    with contextlib.closing(ledger_db.connect()) as conn:
        with conn:
            if action == "add":
                board.add(conn, payload.get("task"), tz, now)
            elif action == "update":
                board.update(conn, payload.get("id"), payload.get("task"), tz, now)
            elif action in ("done", "drop", "reopen"):
                board.set_status(conn, _ids(payload), {"done": "done", "drop": "dropped", "reopen": "open"}[action], now)
            elif action == "move":
                board.move(conn, _ids(payload), payload.get("due"), tz, now)
            elif action == "swap":
                board.swap(conn, payload.get("id"), payload.get("with"), now)
            else:
                raise RuntimeError(f"unknown action {action!r}")
        return document(conn)


# -- the command -----------------------------------------------------------------------------------

def _what(task: dict) -> str:
    if task["kind"] == "step":
        return task["title"]
    runs = f" x {task['runs']} runs" if task["runs"] else ""
    verb = "" if task["activity"] == "manufacturing" else f" ({task['activity']})"
    return f"{task['title']}{verb}: {task['jobs']} job{'s' if task['jobs'] != 1 else ''}{runs}"


def _text(doc: dict, *, closed: bool) -> str:
    tz, now = localtime.zone(doc["timezone"]), board.parse_iso(doc["generated"])
    blocks = []
    for stream in doc["streams"]:
        lines = []
        for t in doc["tasks"]:
            if t["stream"].casefold() != stream.casefold() or (t["status"] != "open" and not closed):
                continue
            due = board.parse_iso(t["due"]) if t["due"] else None
            state = (t["status"] if t["status"] != "open" else f"waits: {t['waiting']}" if t["waiting"] else
                     "overdue" if due and due < now else "")
            lines.append([str(t["id"]), due.astimezone(tz).strftime("%a %b %d %H:%M") if due else "-", t["who"] or "-",
                          _what(t), f"{t['installed']}/{t['jobs']}" if t["kind"] == "job" else "", state])
        if lines:
            blocks.append(f"{stream}\n" + render.table(["id", "planned", "who", "task", "installed", ""], lines))
    head = f"times in {doc['timezone']}; jobs read {doc['jobs_as_of'] or 'never'}"
    if doc["jobs_error"]:
        head += f"\nwarning: last job read: {doc['jobs_error']}"
    return "\n\n".join([head, *(blocks or ["no open tasks"])])


def _fields(args) -> dict:
    """The task fields given on the command line."""
    given = {name: getattr(args, name, None) for name in board.FIELDS}
    return {name: value for name, value in given.items() if value is not None}


def cmd_tasks(args) -> int:
    action = args.tasks_action or "list"
    now, tz = _now(), _tz()
    result: dict = {}
    if action == "check":
        result = check(force=True)
        if result.get("skipped"):
            print(result["skipped"], file=sys.stderr)
    elif action != "list":
        plan = None
        if action == "import":                   # read before opening the store: a bad file changes nothing
            try:
                if args.file == "-":
                    plan = json.load(sys.stdin)
                else:
                    with open(args.file, encoding="utf-8") as fh:
                        plan = json.load(fh)
            except (OSError, ValueError) as err:
                raise RuntimeError(f"cannot read the plan: {err}") from None
        with contextlib.closing(ledger_db.connect()) as conn, conn:
            if action == "add":
                result = {"added": [board.add(conn, _fields(args), tz, now)]}
            elif action == "import":
                result = board.load_plan(conn, plan, tz, now, replace=args.replace)
            elif action == "edit":
                board.update(conn, args.id, _fields(args), tz, now)
            elif action in ("done", "drop", "reopen"):
                board.set_status(conn, args.ids, {"done": "done", "drop": "dropped", "reopen": "open"}[action], now)
            elif action == "move":
                board.move(conn, args.ids, None if args.to == "none" else args.to, tz, now)
    doc = document()
    if getattr(args, "json", False):
        print(json.dumps({**doc, "result": result}, indent=2))
        return 0
    if result.get("added"):
        print(f"added {len(result['added'])} task(s)" + (f", dropped {len(result['dropped'])} of an earlier plan"
                                                        if result.get("dropped") else "") + "\n")
    print(_text(doc, closed=getattr(args, "closed", False)))
    return 0


def configure(parser) -> None:
    sub = parser.add_subparsers(dest="tasks_action", metavar="ACTION")

    def json_flag(p):
        p.add_argument("--json", action="store_true", help="the whole board as JSON")

    def fields(p, *, title: bool):
        if title:
            p.add_argument("title", help="what to do; for a job the product's exact name")
        else:
            p.add_argument("--title", help="what to do; for a job the product's exact name")
        p.add_argument("--stream", required=title, help="the group it belongs to, e.g. Rigs or Ships")
        p.add_argument("--who", help="the character who does it")
        p.add_argument("--place", help="where")
        p.add_argument("--due", metavar="WHEN", help="planned time: HH:MM (the next one) or an ISO date and time, in "
                                                     "the operation file's planning.timezone")
        p.add_argument("--activity", choices=board.ACTIVITIES, help="makes it a job (default manufacturing)")
        p.add_argument("--jobs", type=int, help="how many jobs; installed ones are counted")
        p.add_argument("--runs", type=int, help="runs per job")
        p.add_argument("--hours-per-run", dest="hours_per_run", type=float, metavar="H",
                       help="measured hours per run (jobs --times): the page then shows when a job started now would end")
        p.add_argument("--details", help="free text")
        p.add_argument("--waiting", help="what it waits for ('' clears it)")
        json_flag(p)

    p_list = sub.add_parser("list", help="open tasks per stream (the default)")
    p_list.add_argument("--closed", action="store_true", help="also tasks closed in the last days")
    json_flag(p_list)
    fields(sub.add_parser("add", help="add one task"), title=True)
    p_edit = sub.add_parser("edit", help="change a task's fields")
    p_edit.add_argument("id", type=int)
    fields(p_edit, title=False)
    p_import = sub.add_parser("import", help="add a plan's tasks from a JSON file")
    p_import.add_argument("file", help="a JSON list of tasks, or {\"batch\": name, \"tasks\": [...]}; - for stdin")
    p_import.add_argument("--replace", action="store_true",
                          help="first drop the open tasks of earlier plans in the same streams (tasks added by "
                               "hand and partly installed ones stay)")
    json_flag(p_import)
    for name, text in (("done", "mark tasks done"), ("drop", "drop tasks that will not be done"),
                       ("reopen", "open tasks again; jobs counted so far no longer count")):
        p = sub.add_parser(name, help=text)
        p.add_argument("ids", type=int, nargs="+", metavar="ID")
        json_flag(p)
    p_move = sub.add_parser("move", help="give tasks another planned time")
    p_move.add_argument("ids", type=int, nargs="+", metavar="ID")
    p_move.add_argument("--to", required=True, metavar="WHEN", help="as --due of add, or none")
    json_flag(p_move)
    json_flag(sub.add_parser("check", help="read the industry jobs now and tick off what is installed"))
    parser.set_defaults(json=False)
