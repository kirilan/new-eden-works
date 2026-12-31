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
REVIEW = ("tasks", "review")
_check_lock = threading.Lock()
_review_lock = threading.Lock()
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
                "activities": list(board.ACTIVITIES), "jobs_as_of": None, "jobs_error": None, "reviewed_at": None,
                "stock_as_of": None, "review_error": None, "stacks": [], "tasks": []}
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


# -- the review ------------------------------------------------------------------------------------

def review() -> dict:
    """Read the site once, tick off what is installed or finished, and suggest better numbers for the rest.

    The slow read holds no connection; the board is read again afterwards, so an edit made meanwhile
    is what gets reviewed."""
    from . import review as review_mod, stacks as stacks_mod, world as world_mod
    with contextlib.closing(ledger_db.connect()) as conn:
        tasks = board.rows(conn, _now())
    if not any(t["status"] == "open" for t in tasks):
        return {"skipped": "no open tasks"}
    zone, windows = planning()
    world = world_mod.gather(tasks, site_name=settings().get("site"), now=_now, timezone_name=zone, windows=windows,
                             runner=panels.live_report)
    snap, now = world.snap, _now()
    with contextlib.closing(ledger_db.connect()) as conn, conn:
        installed = board.match_jobs(conn, world_mod.job_rows(world), now)
        tasks = board.rows(conn, now)
        result = board.store_review(conn, review_mod.review(tasks, world), now)
        ledger_db.set_meta(conn, "tasks.stacks", json.dumps(stacks_mod.stacks(world, tasks)))
        ledger_db.set_meta(conn, "tasks.reviewed_at", board.iso(now))
        ledger_db.set_meta(conn, "tasks.stock_as_of", snap.as_of("assets") or "")
        ledger_db.set_meta(conn, "tasks.review_error", "")
        if snap.as_of("jobs"):
            ledger_db.set_meta(conn, "tasks.jobs_as_of", snap.as_of("jobs"))
        ledger_db.set_meta(conn, "tasks.jobs_error", "; ".join(snap.warnings))
        return {"counted": installed["counted"], "closed": installed["closed"] + result["closed"],
                "cleared": result["cleared"], "suggested": sorted(board.suggested(conn))}


def review_apart(runner=None) -> str | None:
    """Run the review in a process of its own (the dashboard's way to read ESI): the problem, or None."""
    with _review_lock:
        return _reviewed((runner or panels.live_report)(*REVIEW))


def _reviewed(answer: tuple[dict | None, str | None]) -> str | None:
    doc, error = answer
    if doc is not None:
        return None
    if ledger_db.exists():
        with contextlib.closing(ledger_db.connect()) as conn, conn:
            ledger_db.set_meta(conn, "tasks.review_error", error or "no answer")
    return error or "no answer"


# -- the dashboard ---------------------------------------------------------------------------------

def _full(ctx) -> bool:
    """A full rebuild reviews the board; between them only the installed jobs are read."""
    return ctx.live and not ctx.quick and any(t["status"] == "open" for t in document()["tasks"])


def prefetch(ctx) -> None:
    if _full(ctx):
        ctx.start(*REVIEW)


def panel_data(ctx) -> dict:
    if _full(ctx):
        problem = _reviewed(ctx.report(*REVIEW))
        if problem:
            check(ctx.runner)
    elif ctx.live:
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
    if action == "review":
        problem = review_apart()
        if problem:
            raise RuntimeError(problem)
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
            elif action == "accept":
                board.accept(conn, _ids(payload), tz, now)
            elif action == "ignore":
                board.ignore(conn, _ids(payload))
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
    advice = _advice(doc, tz)
    if doc["review_error"]:
        head += f"\nwarning: last review: {doc['review_error']}"
    return "\n\n".join([head, *(blocks or ["no open tasks"]), *([advice] if advice else [])])


def _change(task: dict, name: str, value: Any, tz) -> str:
    """One suggested change in words: "runs 80 -> 74"."""
    if name == "waiting":
        return f"waits for {value}" if value else f"no longer waits for {task['waiting']}"
    def show(v):
        if v is None or isinstance(v, str) and name != "due":
            return v or "-"
        return board.parse_iso(v).astimezone(tz).strftime("%a %H:%M") if name == "due" else f"{v:g}"
    label = {"due": "planned", "hours_per_run": "hours per run"}.get(name, name)
    return f"{label} {show(task[name])} -> {show(value)}"


def _stack_line(row: dict, tz) -> str:
    """One place's holders in words."""
    def clock(stamp):
        return board.parse_iso(stamp).astimezone(tz).strftime("%a %H:%M") if stamp else "an unknown time"
    def count(n, word):
        return f"{n:,} {word}{'' if n == 1 else 's'}"
    held = "; ".join(f"{h['who']}: {count(h['inputs'], 'material')}, {count(h['blueprints'], 'blueprint')}" + (" in Deliveries or a container" if h["parked"]
                     else "") + f" (read {clock(h['read'])})" for h in row["holders"]) or "nobody, by the last stock lists"
    last, first = row["installed"], row["holders"][0] if row["holders"] else None
    after = (f"; {last['who']} installed there {clock(last['at'])}, later than that"
             if last and (not first or (first["read"] or "") < last["at"] and first["who"] != last["who"]) else "")
    return f"      {row['place']} ({', '.join(row['activities'])}): {held}{after}"


def _advice(doc: dict, tz) -> str:
    """What the last review suggests and noticed."""
    offered, noticed = [], []
    for t in doc["tasks"]:
        if t["status"] != "open":
            continue
        name = f"{t['id']:>4}  {t['title']}" + (f" ({t['who']})" if t["who"] else "")
        if t["suggestion"]:
            changes = ", ".join(_change(t, n, v, tz) for n, v in t["suggestion"]["changes"].items())
            offered.append(f"{name}: {changes}\n        " + "; ".join(t["suggestion"]["reasons"]))
        if t["notes"]:
            noticed.append(f"{name}: " + "; ".join(t["notes"]))
    parts = []
    if offered:
        parts.append("Suggestions (tasks accept ID... or --all, tasks ignore ID...)\n" + "\n".join(offered))
    if noticed:
        parts.append("Notes\n" + "\n".join(noticed))
    held = [_stack_line(row, tz) for row in doc["stacks"]]
    if held:
        parts.append("Who holds the stack\n" + "\n".join(held))
    if parts:
        parts.append(f"reviewed {doc['reviewed_at']}, stock from {doc['stock_as_of'] or 'unknown'}")
    return "\n\n".join(parts)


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
    elif action == "review":
        result = review()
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
            elif action == "accept":
                if not args.ids and not args.all:
                    raise RuntimeError("name the tasks, or --all for every suggestion")
                result = {"accepted": board.accept(conn, sorted(board.suggested(conn)) if args.all else args.ids, tz, now)}
            elif action == "ignore":
                board.ignore(conn, args.ids)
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
        p.add_argument("--done-when", dest="done_when", choices=("", *board.DONE_WHEN),
                       help="what ends a step: delivered (the character's finished jobs are), stock (the items of "
                            "--needs are at --place), refilled (no factory colony of the character, or of the products "
                            "in the title, runs dry soon); '' = by hand")
        p.add_argument("--needs", help="the items of a stock step, one 'quantity name' per line")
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
                       ("reopen", "open tasks again; jobs counted so far no longer count"),
                       ("ignore", "turn suggestions of the last review down; the same ones are not made again")):
        p = sub.add_parser(name, help=text)
        p.add_argument("ids", type=int, nargs="+", metavar="ID")
        json_flag(p)
    p_move = sub.add_parser("move", help="give tasks another planned time")
    p_move.add_argument("ids", type=int, nargs="+", metavar="ID")
    p_move.add_argument("--to", required=True, metavar="WHEN", help="as --due of add, or none")
    json_flag(p_move)
    json_flag(sub.add_parser("check", help="read the industry jobs now and tick off what is installed"))
    json_flag(sub.add_parser("review", help="check every open task against slots, blueprints, stock and colonies: tick "
                                            "off what is finished, suggest runs, jobs and times for the rest"))
    p_accept = sub.add_parser("accept", help="take over the last review's suggestions")
    p_accept.add_argument("ids", type=int, nargs="*", metavar="ID")
    p_accept.add_argument("--all", action="store_true", help="every suggestion")
    json_flag(p_accept)
    parser.set_defaults(json=False)
