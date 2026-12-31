"""The to-do board: tasks per stream, tweaked as they are done, and ticked off by installed jobs.

A task is a *step* ("deliver everything", "haul the salvage") or a *job*: a product, an activity, how
many jobs and how many runs each. A job task counts the industry jobs that appear for it
(`match_jobs`) and closes itself when all are installed, so a plan does not need ticking by hand.
Planned times are only hints: a task whose time has passed stays open until it is done, dropped or
moved to another time.

Tables: `tasks`, and `task_jobs`, one row per industry job already counted for a task (a job counts
once). Nothing here talks to ESI; `cmd_tasks.read_jobs` brings the jobs.
"""

from __future__ import annotations

import math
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
TABLES = ("tasks", "task_jobs")

ACTIVITIES = ("manufacturing", "invention", "copying", "reaction", "material efficiency research",
              "time efficiency research")
DEFAULT_STREAMS = ("Rigs", "Modules", "Ships", "Reactions", "Planetary", "Trade", "Hauling")
TEXT_LIMITS = {"stream": 40, "title": 200, "who": 80, "place": 120, "activity": 40, "details": 4000,
               "waiting": 200, "batch": 120}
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
    else:
        task.update(jobs=None, runs=None, hours_per_run=None, activity="")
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
    _close_installed(conn, now)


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
    found = [dict(r) for r in conn.execute("SELECT * FROM tasks WHERE status = 'open' "
                                           "ORDER BY due IS NULL, due, position, id")]
    found += [dict(r) for r in conn.execute("SELECT * FROM tasks WHERE status != 'open' AND closed_at >= ? "
                                            "ORDER BY closed_at DESC, id", (iso(now - timedelta(days=closed_days)),))]
    for task in found:
        task["installed_jobs"] = linked.get(task["id"], [])
        task["installed"] = len(task["installed_jobs"])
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
            "jobs_error": ledger_db.get_meta(conn, "tasks.jobs_error") or None, "tasks": tasks}
