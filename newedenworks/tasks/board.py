"""The to-do board: tasks per stream, tweaked as they are done, and ticked off by installed jobs.

A task is a *step* ("deliver everything", "haul the salvage") or a *job*: a product, an activity, how
many jobs and how many runs each. A job task counts the industry jobs that appear for it
(`match_jobs`) and closes itself when all are installed, so a plan does not need ticking by hand.
Planned times are only hints: a task whose time has passed stays open until it is done, dropped or
moved to another time.

A step may also say what ends it (`done_when`): the character's finished jobs are delivered, the items
it `needs` are at its place, or the factory colonies are refilled. `review` checks those and works out
new numbers for the open jobs; they are kept beside the task as a suggestion until they are accepted,
ignored, or the task changes.

Tables: `tasks`; `task_jobs`, one row per industry job already counted for a task (a job counts once);
`task_reviews`, the last review's suggestion and notes per open task. Nothing here talks to ESI;
`cmd_tasks` and `world` bring the facts.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Iterable, Mapping

from .. import ledger_db, localtime

TASKS_V1 = """
CREATE TABLE IF NOT EXISTS tasks (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    stream        TEXT NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('step', 'job')),
    title         TEXT NOT NULL,          -- a job's product name, exactly as in game
    who           TEXT NOT NULL DEFAULT '',
    place         TEXT NOT NULL DEFAULT '',
    activity      TEXT NOT NULL DEFAULT '',
    runs          INTEGER,
    jobs          INTEGER,
    hours_per_run REAL,
    details       TEXT NOT NULL DEFAULT '',
    waiting       TEXT NOT NULL DEFAULT '',   -- what it waits for; empty when it can be done now
    due           TEXT,
    position      REAL NOT NULL,
    batch         TEXT NOT NULL DEFAULT '',   -- the plan it was imported with; empty when added by hand
    status        TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done', 'dropped')),
    closed_by     TEXT NOT NULL DEFAULT '',   -- 'hand', 'jobs' or 'replaced'
    created_at    TEXT NOT NULL,
    counts_from   TEXT NOT NULL,              -- jobs installed from here on can count for it
    updated_at    TEXT NOT NULL,
    closed_at     TEXT
);

CREATE INDEX IF NOT EXISTS tasks_status ON tasks (status);

-- task_id is NULL for a job that no longer counts: its task was reopened or its record cleared.
CREATE TABLE IF NOT EXISTS task_jobs (
    job_id    INTEGER PRIMARY KEY,
    task_id   INTEGER REFERENCES tasks(id),
    installer TEXT NOT NULL,
    runs      INTEGER,
    start     TEXT NOT NULL,
    end       TEXT
);
"""
REVIEWS = """
-- The last review of each open task. `blocked`: its inputs were seen missing, so when they arrive the
-- text in tasks.waiting may go without asking. `ignored`: the changes turned down, not offered again.
CREATE TABLE IF NOT EXISTS task_reviews (
    task_id INTEGER PRIMARY KEY REFERENCES tasks(id),
    changes TEXT NOT NULL DEFAULT '{}',
    reasons TEXT NOT NULL DEFAULT '[]',
    notes   TEXT NOT NULL DEFAULT '[]',
    blocked INTEGER NOT NULL DEFAULT 0,
    ignored TEXT NOT NULL DEFAULT '{}'
);
"""


def tasks_v2(conn: sqlite3.Connection) -> None:
    """What ends a step (`done_when`, `needs`: one "quantity name" a line) and the reviews."""
    have = {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}
    for column in ("done_when", "needs"):
        if column not in have:                  # a step interrupted half way runs again
            conn.execute(f"ALTER TABLE tasks ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
    conn.executescript(REVIEWS)


TABLES = ("tasks", "task_jobs", "task_reviews")

ACTIVITIES = ("manufacturing", "invention", "copying", "reaction", "material efficiency research",
              "time efficiency research")
DEFAULT_STREAMS = ("Rigs", "Modules", "Ships", "Reactions", "Planetary", "Trade", "Hauling")
# What ends a step besides a tick by hand.
DONE_WHEN = ("delivered", "stock", "refilled")
TEXT_LIMITS = {"stream": 40, "title": 200, "who": 80, "place": 120, "activity": 40, "details": 4000,
               "waiting": 200, "batch": 120, "done_when": 20, "needs": 4000}
FIELDS = (*TEXT_LIMITS, "kind", "runs", "jobs", "hours_per_run", "due")
MAX_IMPORT = 500
DONE_DAYS = 3                    # how long closed tasks stay on the board
CLAIM_DAYS = 7                   # how long a job task ticked by hand still claims its jobs
# A job installed a little before the task was written down still counts for it.
CLAIM_BEFORE = timedelta(minutes=30)
LOST = {"cancelled", "reverted"}


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def parse_when(spec: str, tz: tzinfo, now: datetime) -> str:
    """HH:MM = the next such local time; otherwise an ISO date and time, read in `tz` without an offset."""
    text = str(spec).strip()
    try:
        if len(text) <= 5 and ":" in text:
            hours, minutes = (int(part) for part in text.split(":"))
            local = now.astimezone(tz)
            moment = local.replace(hour=hours, minute=minutes, second=0, microsecond=0)
            if moment <= local:
                moment += timedelta(days=1)
        else:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=tz)
        return iso(moment)
    except (ValueError, OverflowError):
        raise RuntimeError(f"a time is HH:MM or an ISO date and time such as 2030-01-31T20:00, got {spec!r}") from None


# -- checking what comes in ------------------------------------------------------------------------

_NUMBER = r"\d{1,3}(?:[,.' ]\d{3})+|\d+"
_NEED = (re.compile(rf"^(?P<count>{_NUMBER})\s*(?:x\s+|\s)\s*(?P<item>\D.*|\d.*\D.*)$"),
         re.compile(rf"^(?P<item>.*\D)\s+x?\s*(?P<count>{_NUMBER})$"))


def parse_needs(text: str) -> list[tuple[str, int]]:
    """[(item, quantity)] from lines such as "651,000 Pyerite" or a pasted "Pyerite<TAB>651000"."""
    out = []
    for line in text.splitlines():
        line = " ".join(line.split())
        if not line:
            continue
        match = _NEED[0].match(line) or _NEED[1].match(line)
        count = int(re.sub(r"\D", "", match["count"])) if match else 0
        if not count:
            raise RuntimeError(f"needs is one item per line with its quantity, e.g. 1000 Tritanium; got '{line}'")
        out.append((match["item"].strip(), count))
    return out


def _count(name: str, value: Any, most: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= most:
        raise RuntimeError(f"{name} must be a whole number from 1 to {most}")
    return value


def clean(raw: Mapping[str, Any], tz: tzinfo, now: datetime) -> dict[str, Any]:
    """The given task fields checked and normalised; RuntimeError says what is wrong."""
    if not isinstance(raw, Mapping):
        raise RuntimeError("a task must be an object")
    unknown = set(raw) - set(FIELDS)
    if unknown:
        raise RuntimeError(f"unknown task fields: {', '.join(sorted(map(str, unknown)))} (known: {', '.join(FIELDS)})")
    out: dict[str, Any] = {}
    for name, value in raw.items():
        if name in TEXT_LIMITS:
            text = "" if value is None else value
            if not isinstance(text, str):
                raise RuntimeError(f"{name} must be text")
            text = text.strip()
            if len(text) > TEXT_LIMITS[name]:
                raise RuntimeError(f"{name} is longer than {TEXT_LIMITS[name]} characters")
            if name in ("stream", "title") and not text:
                raise RuntimeError(f"{name} cannot be empty")
            if name == "activity" and text and text not in ACTIVITIES:
                raise RuntimeError(f"activity must be one of {', '.join(ACTIVITIES)}")
            if name == "done_when" and text and text not in DONE_WHEN:
                raise RuntimeError(f"done_when must be empty or one of {', '.join(DONE_WHEN)}")
            if name == "needs":
                text = "\n".join(f"{count} {item}" for item, count in parse_needs(text))
            out[name] = text
        elif name == "kind":
            if value not in ("step", "job"):
                raise RuntimeError("kind must be step or job")
            out[name] = value
        elif name == "due":
            if value in (None, ""):
                out[name] = None
            elif isinstance(value, str):
                out[name] = parse_when(value, tz, now)
            else:
                raise RuntimeError("due must be a time")
        elif value is None:
            out[name] = None
        elif name == "hours_per_run":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
                    or not 0 < value <= 10_000:
                raise RuntimeError("hours_per_run must be a number of hours above 0")
            out[name] = float(value)
        else:
            out[name] = _count(name, value, 1_000_000 if name == "runs" else 1000)
    return out


def _complete(task: dict[str, Any]) -> dict[str, Any]:
    """A whole task's rules: a job needs a count and an activity, a step has neither."""
    if task["kind"] == "job":
        task["jobs"] = task.get("jobs") or 1
        task["activity"] = task.get("activity") or "manufacturing"
        task.update(done_when="", needs="")          # its jobs end it, and its recipe says what it needs
    else:
        task.update(jobs=None, runs=None, hours_per_run=None, activity="")
        if task.get("done_when") == "stock" and not task.get("needs"):
            raise RuntimeError("a task that is done when its items are there needs the items (needs)")
    return task


# -- writing ---------------------------------------------------------------------------------------

def _row(conn: sqlite3.Connection, task_id: Any) -> dict[str, Any]:
    row = None
    if isinstance(task_id, int) and not isinstance(task_id, bool):
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise RuntimeError(f"no task {task_id}")
    return dict(row)


def add(conn: sqlite3.Connection, raw: Mapping[str, Any], tz: tzinfo, now: datetime) -> int:
    fields = clean(raw, tz, now)
    for name in ("stream", "title"):
        if name not in fields:
            raise RuntimeError(f"a task needs a {name}")
    # A count, runs or an activity can only mean a job.
    fields.setdefault("kind", "job" if any(fields.get(k) for k in ("jobs", "runs", "activity")) else "step")
    if fields.get("needs"):
        fields.setdefault("done_when", "stock")
    fields = _complete(fields)
    last = conn.execute("SELECT COALESCE(MAX(position), 0) FROM tasks").fetchone()[0]
    fields.update(position=last + 1, created_at=iso(now), counts_from=iso(now),
                  updated_at=iso(now))
    names = list(fields)
    cur = conn.execute(f"INSERT INTO tasks ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
                       [fields[n] for n in names])
    return int(cur.lastrowid)


def update(conn: sqlite3.Connection, task_id: int, raw: Mapping[str, Any], tz: tzinfo, now: datetime) -> None:
    current = _row(conn, task_id)
    changed = clean(raw, tz, now)
    whole = _complete({name: current[name] for name in FIELDS} | changed)
    conn.execute(f"UPDATE tasks SET {', '.join(f'{n} = ?' for n in FIELDS)}, updated_at = ? WHERE id = ?",
                 [*(whole[n] for n in FIELDS), iso(now), task_id])
    _outdate(conn, task_id)
    _close_installed(conn, now)


def _outdate(conn: sqlite3.Connection, task_id: int) -> None:
    """The task changed, so what the last review said about it no longer applies."""
    conn.execute("UPDATE task_reviews SET changes = '{}', reasons = '[]', notes = '[]' WHERE task_id = ?", (task_id,))


def set_status(conn: sqlite3.Connection, ids: Iterable[int], status: str, now: datetime, *, by: str = "hand") -> None:
    for task_id in ids:
        row = _row(conn, task_id)
        if row["status"] == status:
            continue
        if status == "open":
            # Reopened means "not really done": what was counted no longer counts, for this or any task.
            conn.execute("UPDATE task_jobs SET task_id = NULL WHERE task_id = ?", (task_id,))
            conn.execute("UPDATE tasks SET status = 'open', closed_by = '', closed_at = NULL, counts_from = ?, "
                         "updated_at = ? WHERE id = ?", (iso(now), iso(now), task_id))
        else:
            conn.execute("UPDATE tasks SET status = ?, closed_by = ?, closed_at = ?, updated_at = ? WHERE id = ?",
                         (status, by, iso(now), iso(now), task_id))


def move(conn: sqlite3.Connection, ids: Iterable[int], due: str | None, tz: tzinfo, now: datetime) -> None:
    """Give tasks another planned time (None: no time)."""
    moment = parse_when(due, tz, now) if due else None
    for task_id in ids:
        _row(conn, task_id)
        conn.execute("UPDATE tasks SET due = ?, updated_at = ? WHERE id = ?", (moment, iso(now), task_id))
        _outdate(conn, task_id)


def swap(conn: sqlite3.Connection, task_id: int, other_id: int, now: datetime) -> None:
    """Exchange two tasks' places in the order."""
    one, two = _row(conn, task_id), _row(conn, other_id)
    for row, position in ((one, two["position"]), (two, one["position"])):
        conn.execute("UPDATE tasks SET position = ?, updated_at = ? WHERE id = ?", (position, iso(now), row["id"]))


def load_plan(conn: sqlite3.Connection, document: Any, tz: tzinfo, now: datetime, *, replace: bool = False) -> dict:
    """Add a plan's tasks: a list, or {"batch": name, "tasks": [...]} whose other keys are defaults.

    `replace` first drops the open tasks of earlier plans in the streams this one has tasks for. Tasks
    added by hand, tasks of other streams and jobs already partly installed stay."""
    if isinstance(document, list):
        document = {"tasks": document}
    if not isinstance(document, Mapping) or not isinstance(document.get("tasks"), list) or not document["tasks"]:
        raise RuntimeError('a plan is a list of tasks, or {"batch": "name", "tasks": [...]}')
    if len(document["tasks"]) > MAX_IMPORT:
        raise RuntimeError(f"a plan can hold at most {MAX_IMPORT} tasks")
    defaults = {k: v for k, v in document.items() if k != "tasks"}
    defaults.setdefault("batch", f"plan {iso(now)}")
    tasks = []
    for n, raw in enumerate(document["tasks"], 1):
        if not isinstance(raw, Mapping):
            raise RuntimeError(f"task {n}: must be an object")
        tasks.append({**defaults, **raw})
    dropped: list[int] = []
    if replace:
        streams = {str(t.get("stream") or "").strip().casefold() for t in tasks}
        for row in conn.execute("SELECT id, stream FROM tasks WHERE status = 'open' AND batch != '' AND id NOT IN "
                                "(SELECT task_id FROM task_jobs WHERE task_id IS NOT NULL)").fetchall():
            if row["stream"].casefold() in streams:
                dropped.append(row["id"])
        set_status(conn, dropped, "dropped", now, by="replaced")
    added = []
    for n, raw in enumerate(tasks, 1):
        try:
            added.append(add(conn, raw, tz, now))
        except RuntimeError as err:
            raise RuntimeError(f"task {n}: {err}") from None
    return {"added": added, "dropped": dropped}


# -- counting installed jobs -----------------------------------------------------------------------

def _product(name: str | None) -> str:
    """The item a job is about: invention, copying and research jobs name its blueprint."""
    text = (name or "").strip().casefold()
    for suffix in (" blueprint", " reaction formula"):
        text = text.removesuffix(suffix)
    return text


def _close_installed(conn: sqlite3.Connection, now: datetime) -> list[int]:
    ids = [row[0] for row in conn.execute(
        "SELECT t.id FROM tasks t WHERE t.status = 'open' AND t.kind = 'job' AND "
        "(SELECT COUNT(*) FROM task_jobs j WHERE j.task_id = t.id) >= t.jobs")]
    set_status(conn, ids, "done", now, by="jobs")
    return ids


def claims_since(conn: sqlite3.Connection, now: datetime) -> str | None:
    """The earliest install time any task could claim a job from; None when no task waits for jobs."""
    first = conn.execute("SELECT MIN(counts_from) FROM tasks WHERE kind = 'job' AND status = 'open'").fetchone()[0]
    return iso(parse_iso(first) - CLAIM_BEFORE) if first else None


def match_jobs(conn: sqlite3.Connection, jobs: Iterable[Mapping[str, Any]], now: datetime) -> dict:
    """Count new industry jobs for the tasks that asked for them, and close the finished tasks.

    `jobs` carry job_id, installer, activity, product, runs, start, end and status. Exact matches come
    first (same character and runs), then the same character with other runs, then somebody else with
    the same runs: plans change while they are carried out. A task ticked by hand still takes its
    jobs, so they do not count for the next task with the same product."""
    known = {row[0] for row in conn.execute("SELECT job_id FROM task_jobs")}
    free = [j for j in sorted(jobs, key=lambda j: (j.get("start") or "", j.get("job_id") or 0))
            if j.get("job_id") and j.get("start") and j["job_id"] not in known and j.get("status") not in LOST]
    waiting = []
    for row in conn.execute(
            "SELECT t.*, (SELECT COUNT(*) FROM task_jobs j WHERE j.task_id = t.id) AS installed FROM tasks t "
            "WHERE t.kind = 'job' AND (t.status = 'open' OR (t.status = 'done' AND t.closed_at >= ?)) "
            "ORDER BY t.status = 'open', t.due IS NULL, t.due, t.position, t.id", (iso(now - timedelta(days=CLAIM_DAYS)),)):
        task = dict(row)
        task["from"] = iso(parse_iso(task["counts_from"]) - CLAIM_BEFORE)
        # What was installed after the task was ticked by hand belongs to the next one.
        task["until"] = task["closed_at"] if task["status"] == "done" else None
        waiting.append(task)
    counted = 0

    def level(task, job, rule) -> bool:
        if task["activity"] != job.get("activity") or _product(task["title"]) != _product(job.get("product")):
            return False
        if job["start"] < task["from"] or (task["until"] and job["start"] > task["until"]):
            return False
        who = not task["who"] or task["who"].casefold() == (job.get("installer") or "").casefold()
        runs = task["runs"] is None or task["runs"] == job.get("runs")
        return (who or rule == "runs") and (runs or rule == "who")

    for rule in ("both", "who", "runs"):
        for task in waiting:
            for job in list(free):
                if task["installed"] >= task["jobs"]:
                    break
                if level(task, job, rule):
                    conn.execute("INSERT INTO task_jobs (job_id, task_id, installer, runs, start, end) "
                                 "VALUES (?, ?, ?, ?, ?, ?)", (job["job_id"], task["id"], job.get("installer") or "",
                                                               job.get("runs"), job["start"], job.get("end")))
                    task["installed"] += 1
                    counted += 1
                    free.remove(job)
    return {"counted": counted, "closed": _close_installed(conn, now)}


# -- the last review --------------------------------------------------------------------------------

def store_review(conn: sqlite3.Connection, findings: Mapping[int, Any], now: datetime) -> dict:
    """Keep a review: close the steps it found finished, clear the waits it saw end, and hold the rest as
    suggestions. `findings` are `review.Finding`s by task id, made from this connection's open tasks."""
    closed = [task_id for task_id, found in findings.items() if found.close]
    set_status(conn, closed, "done", now, by="check")
    cleared = []
    conn.execute("DELETE FROM task_reviews WHERE task_id NOT IN (SELECT id FROM tasks WHERE status = 'open')")
    for task_id, found in findings.items():
        if found.close:
            continue
        row = conn.execute("SELECT ignored FROM task_reviews WHERE task_id = ?", (task_id,)).fetchone()
        ignored = json.loads(row["ignored"]) if row else {}
        if found.clear:
            conn.execute("UPDATE tasks SET waiting = '', updated_at = ? WHERE id = ?", (iso(now), task_id))
            cleared.append(task_id)
        changes = {name: value for name, value in found.changes.items()
                   if name not in ignored or ignored[name] != value}
        conn.execute("INSERT INTO task_reviews (task_id, changes, reasons, notes, blocked, ignored) "
                     "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (task_id) DO UPDATE SET changes = excluded.changes, "
                     "reasons = excluded.reasons, notes = excluded.notes, blocked = excluded.blocked",
                     (task_id, json.dumps(changes), json.dumps(found.reasons if changes else []),
                      json.dumps(found.notes), int(found.blocked), json.dumps(ignored)))
    return {"closed": closed, "cleared": cleared}


def suggested(conn: sqlite3.Connection) -> dict[int, dict]:
    """{task id: suggested changes} of the open tasks."""
    return {row["task_id"]: json.loads(row["changes"]) for row in conn.execute(
        "SELECT r.task_id, r.changes FROM task_reviews r JOIN tasks t ON t.id = r.task_id "
        "WHERE t.status = 'open' AND r.changes != '{}' ORDER BY r.task_id")}


def accept(conn: sqlite3.Connection, ids: Iterable[int], tz: tzinfo, now: datetime) -> list[int]:
    """Take over the suggested changes of these tasks; the ones without a suggestion are left alone."""
    offered, done = suggested(conn), []
    for task_id in ids:
        _row(conn, task_id)
        if task_id in offered:
            update(conn, task_id, offered[task_id], tz, now)
            done.append(task_id)
    return done


def ignore(conn: sqlite3.Connection, ids: Iterable[int]) -> None:
    """Turn suggestions down: the same changes are not offered again."""
    offered = suggested(conn)
    for task_id in ids:
        _row(conn, task_id)
        if task_id in offered:
            conn.execute("UPDATE task_reviews SET ignored = ?, changes = '{}', reasons = '[]' WHERE task_id = ?",
                         (json.dumps(offered[task_id]), task_id))


# -- reading ---------------------------------------------------------------------------------------

def slots(windows: str | None, tz: tzinfo, now: datetime, count: int = 4) -> list[str]:
    """The next starts of the operation's daily windows: the times a task is usually moved to."""
    if not windows:
        return []
    local, out = now.astimezone(tz), []
    for day in range(count + 1):
        for start, _end in localtime.parse_windows(windows):
            moment = (local + timedelta(days=day)).replace(hour=start // 60 % 24, minute=start % 60, second=0,
                                                          microsecond=0)
            if moment > local:
                out.append(iso(moment))
    return sorted(out)[:count]


def rows(conn: sqlite3.Connection, now: datetime, *, closed_days: float = DONE_DAYS) -> list[dict]:
    """Open tasks in order, then the ones closed in the last `closed_days`, newest first."""
    linked: dict[int, list[dict]] = {}
    for row in conn.execute("SELECT * FROM task_jobs WHERE task_id IS NOT NULL ORDER BY start, job_id"):
        linked.setdefault(row["task_id"], []).append(
            {"installer": row["installer"], "runs": row["runs"], "start": row["start"], "end": row["end"]})
    reviews = {row["task_id"]: row for row in conn.execute("SELECT * FROM task_reviews")}
    found = [dict(r) for r in conn.execute("SELECT * FROM tasks WHERE status = 'open' "
                                           "ORDER BY due IS NULL, due, position, id")]
    found += [dict(r) for r in conn.execute("SELECT * FROM tasks WHERE status != 'open' AND closed_at >= ? "
                                            "ORDER BY closed_at DESC, id", (iso(now - timedelta(days=closed_days)),))]
    for task in found:
        task["installed_jobs"] = linked.get(task["id"], [])
        task["installed"] = len(task["installed_jobs"])
        last = reviews.get(task["id"]) if task["status"] == "open" else None
        task["suggestion"] = ({"changes": json.loads(last["changes"]), "reasons": json.loads(last["reasons"])}
                              if last and last["changes"] != "{}" else None)
        task["notes"] = json.loads(last["notes"]) if last else []
        task["blocked"] = bool(last and last["blocked"])
    return found


def document(conn: sqlite3.Connection, now: datetime, *, streams: Iterable[str], timezone_name: str | None,
             windows: str | None) -> dict:
    """The board as the page and `tasks --json` show it."""
    tz = localtime.zone(timezone_name)
    tasks = rows(conn, now)
    order = {name.casefold(): name for name in streams}
    for task in tasks:
        order.setdefault(task["stream"].casefold(), task["stream"])
    return {"generated": iso(now), "timezone": timezone_name or "UTC", "finish_windows": windows,
            "slots": slots(windows, tz, now), "streams": list(order.values()), "activities": list(ACTIVITIES),
            "jobs_as_of": ledger_db.get_meta(conn, "tasks.jobs_as_of"),
            "jobs_error": ledger_db.get_meta(conn, "tasks.jobs_error") or None,
            "reviewed_at": ledger_db.get_meta(conn, "tasks.reviewed_at"),
            "stock_as_of": ledger_db.get_meta(conn, "tasks.stock_as_of") or None,
            "review_error": ledger_db.get_meta(conn, "tasks.review_error") or None,
            "stacks": json.loads(ledger_db.get_meta(conn, "tasks.stacks") or "[]"), "tasks": tasks}
