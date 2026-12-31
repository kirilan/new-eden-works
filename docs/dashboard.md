# Dashboard

`dashboard` serves a local web page with profit over time, by product and by market, planetary industry,
the stockpile and industry slots.

```bash
neworks dashboard serve                         # http://<this machine>:8765/, rebuilt every 60 minutes
neworks dashboard serve --host 127.0.0.1 --port 9000 --since 2026-09-19
neworks dashboard build --out dashboard.json    # the same data once, as JSON
```

`serve` runs a small web server (standard library only) and one refresh thread. Every `--refresh` minutes
(default 60) it runs `ledger sync` when the last sync is that old (`--no-sync` leaves syncing to someone
else), replays the ledger, and runs the panels' live reports: `industry status --corp` for slots and jobs,
`colonies --detail` for extractor timers (`--no-live` skips them). A plugin's quick panel, if one is
loaded, refreshes more often, every `--orders-refresh` minutes (default 20; 0 turns it off). The page polls for new data every 5
minutes and has a *Refresh now* button, accepted at most once per 5 minutes.

The page shows net profit and its parts for the last 7 days, 30 days or since `--since` (default the
cutover); gross profit per day or ISO week and the running net profit; profit per product (invention lines
and other builds) and per market station, each with a table view; and industry slots per character with
jobs ready to deliver and running jobs by end time. The figures are `ledger pnl`'s: disposal is left out
and the assumptions block is printed underneath.

The **planetary industry** panel is `ledger planetary` for the same period: the colonies' own profit (never
part of the net profit above) with revenue, customs, construction, tax and fees, units of output and the
value of what the newest poll found held; planetary profit per day or week; output and sales per product;
and every colony from `colonies --detail` with the soonest extraction to end first (*ended*, *ends soon*
inside 12 hours, *running*), what leaves the planet, the extractors' heads and when ESI last saw it opened.
Under it, each planet's charges and the planetary commodities held.

The **stockpile** part answers two questions about the *current* lines: products with a manufacturing or
invention job that started or was still running in the last 7 days. Stock of any other product is listed
apart under *Old lines* (to sell down, not a line), and an input only old lines used is left out. *Is a
line piling up?* Per finished good: units held and listed
(live, from `ledger inventory`), units built and sold per day over the last 14 days (or since the line's
first job, if newer), and days of stock (on hand / sold per day): over 14 days or nothing sold is *piling
up*, 7-14 is *slow*. *Are we running out of an input?* Per item jobs consume (materials, data cores,
decryptors, T1 modules): units held, units the current lines' jobs used per day (from the ledger's recipes),
and days of cover: none left is *out*, under 3 days *low*, under 7 *watch*, and *short* when an idle copy of
a current line cannot start one job at the factory for want of it (from `industry status`). History comes from
two places: the ledger reconstructs finished goods on hand day by day from jobs and sales, back to the
cutover; and every refresh stores the measured stock per type in the ledger (`stock_snapshots`, schema v4),
so hangars and materials have a measured history from the first refresh on.

## The to-do board

The **To-do** panel (`tasks.board`) lists planned work per stream (rigs, modules, ships, planetary, ...),
and the same board is on the command line as `neworks tasks`. A plan stays there until it is done:

- A **job** task names a product, an activity, a number of jobs and the runs of each. Every job installed
  after the task was written counts for it (read with the quick panels, by *Re-plan*, and every 5 minutes
  while the board is open), and the task closes itself once all are in.
  Fewer runs than planned, or another character with the planned runs, counts too and is said on the task.
  Hours per run (`jobs --times`) show when the job would end if it started *now*, and whether that falls in
  one of the operation's finish windows, so a late start does not leave an old schedule on the page.
- A **step** is anything else (deliver, haul, buy). It is ticked by hand, or by a re-plan when it says what
  ends it (*Done when*): the character's finished jobs are **delivered**; its items are in **stock** at its
  place ("A to B" means B); the factory colonies of the character, or of the products named in the title,
  are **refilled** and none runs dry within a day of the planned time.
- *Waits for* marks a task that cannot be done yet, with the reason.

Tasks past their planned time stay, marked, and one click moves them all to the next finish window. The
list groups by stream, by character (with each one's free slots and jobs to deliver, as of the page's last
refresh) or by time. Click a task to change it, reorder it or drop it. Reopening a closed job task forgets
the jobs counted for it.

**Re-plan** (`neworks tasks review`) reads the site's jobs, skills, blueprints and stock once, ticks off what
is finished and works out better numbers for the open jobs. It runs with every full refresh too. A number is
never changed by itself: it appears under the task as a suggestion with its reason, to accept or to ignore
(an ignored one is not offered again). It suggests

- other **runs** when the job would end outside the finish windows, if its length is free: a build from an
  original, a reaction, an invention within the copy's runs; at most 40% away from the plan, and more runs only when
  the stock list has the materials;
- another **start** when no slot is free then, or when a job of fixed length would end just outside a window;
- fewer **jobs** when there are fewer copies, and the **runs** the copies have;
- **waits for** when not even one job's materials or blueprint are there; and that the wait is over when
  they are. A wait goes by itself only when an earlier re-plan saw the inputs missing;
- the **hours per run** measured in the last 14 days, when the task has none or is more than 5% off.

Tasks are looked at in the order they would start, and share one account of slots, copies and stock. Stock and
blueprints are cached for up to an hour, and characters' lists are read at different times. After an install or
a delivery at a place, a shortage there is therefore not judged until stock is read again; the task says so.
Materials at a structure the operation file does not list (no `location_id`) are counted without its bonuses.

**Who holds the stack** shows, per place the site works at (and per place an open job names), which character
has the materials and idle blueprints there, when that character's stock was read, and whether they sit in
Deliveries or a container, where a job cannot use them. It comes from the same read as a re-plan. When the stack
was just handed over it can show at two characters; the list read later counts. An install there by somebody
else after the read is named, because that character had the stack by then. Grouped by character, the holder's
heading says so too.

```bash
neworks tasks                                              # open tasks per stream
neworks tasks add "Widget II" --stream Modules --who "Alice Builder" --jobs 6 --runs 10 --due 20:00
neworks tasks import plan.json --replace                   # a new plan; open tasks of the old one are dropped
neworks tasks edit 12 --runs 8
neworks tasks move 12 13 --to 08:00
neworks tasks check                                        # count installed jobs now
neworks tasks review                                       # re-plan: tick off, suggest numbers
neworks tasks accept 12                                    # or --all; tasks ignore 12 turns one down
neworks tasks add "Buy ore" --stream Trade --place "Jita to Home Yard" --done-when stock --needs "5000 Tritanium"
```

```json
{"batch": "Evening round", "stream": "Modules", "due": "2030-01-31T20:00",
 "tasks": [{"title": "Deliver every finished job"},
           {"title": "Widget II", "who": "Alice Builder", "jobs": 6, "runs": 10, "hours_per_run": 1.2},
           {"title": "Widget II", "stream": "Ships", "activity": "invention", "runs": 8, "waiting": "datacores"}]}
```

The keys next to `tasks` are defaults for every task. `--replace` drops the open tasks of earlier plans in
the streams the new plan has tasks for; tasks added by hand and partly installed ones stay. Give the streams
and their order as `"tasks": {"streams": ["Rigs", "Ships"]}` in config.json (`"site"` there names the
operation-file site whose jobs count, default the default site).

The page can change the board only when `"edit_tasks": true` is in the `dashboard` section (or with
`--edit-tasks`). There is no login, so then anyone who can open the page can edit the board, and nothing
else: no orders, jobs or notes. Edits are accepted only from the dashboard's own page, opened by an IP
address, a plain machine name or a `.local`, `.lan`, `.internal` or `.home.arpa` name.

**Panels and pages.** Each part of the page is a **panel** offered by a plugin: `ledger.profit` (net
profit, the charts, products and markets), `ledger.planetary` (the planetary industry panel, and the
charges and holdings under the colonies), `planetary.colonies`, `ledger.stockpile`, `industry.slots`
and `tasks.board`, plus whatever other plugins offer. A panel from a plugin that is not loaded is not on the page, and
`plugins` lists each plugin's panels. Each panel is read on its own: one
that fails keeps its last good data with a note saying why, and the other panels still refresh. The
default is every panel on one page in the order above; config.json's `dashboard.pages` chooses the
pages, and which panels appear on each and in what order (a page tab appears when there are several):

```json
"dashboard": {"pages": [
  {"title": "Operation", "panels": ["ledger.profit", "ledger.planetary", "planetary.colonies", "ledger.stockpile"]},
  {"title": "Industry", "panels": ["industry.slots"]}
]}
```

A panel named there that no loaded plugin offers is skipped with a note at the top of the page. A plugin's
own panel can be of kind `kpi`, `table`, `list` or `timeseries`, which the page draws from its data alone.

It listens on every interface (`--host 0.0.0.0`) so other machines on the local network can open it. There
is no login: anyone who can reach the port sees the figures and character names, can ask for an early
refresh, and with `edit_tasks` on can change the to-do board. Keep it behind your router or bind it to `127.0.0.1`. The last document is cached in the cache
root (`dashboard.json`), so a restarted server shows data at once.

**Running it continuously.** The service's `dashboard` job runs `dashboard serve` and restarts it 30 s
after a crash; turn it on in config.json as [service](automation.md#service-and-run--every-scheduled-job-in-one-process)
shows. A refresh that fails (ESI down, a report erroring) is logged and the page keeps the last good data,
showing the error. A service running from a source checkout runs whichever branch is checked out there and
picks up new code (and a new page) only when restarted. The ledger refuses to be opened by code older than
its schema ("written by a newer version"), so switching such a checkout to an older branch stops the jobs
until it is switched back.
