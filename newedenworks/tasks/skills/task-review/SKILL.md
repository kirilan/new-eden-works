---
name: task-review
description: Review the to-do board of an EVE Online operation run with New Eden Works - tick off what is finished, recalculate the open tasks (runs, number of jobs, start times, missing materials) from live slots, blueprints and stock, and decide what a formula cannot - what to drop, what to do first after a missed session, what to put in empty slots. Use when the user asks "review my tasks", "update the to-do list", "I missed the last session, what now", "re-plan the board", "is the plan still right", or "what should I do first".
---

# Task review: make the board match the game again

The board (`neworks tasks`, the dashboard's To-do page) holds the agreed plan. This skill brings it up to
date and keeps the user's decisions: numbers follow from data, priorities and new work are proposed.

Commands are written `neworks ...` (`new-eden-works` is the same command; in a source checkout,
`.venv/bin/python -m newedenworks ...` from the repository root). Through the MCP server `tasks_list`
shows the board; the playbook is the resource `newedenworks://playbook/task-review`.

## 0. This installation first

```bash
neworks operation show                      # sites, facilities, planning.timezone and finish_windows
neworks operation playbook task-review      # this installation's own rules
neworks operation playbook industry-jobs    # its rules for lines, stock limits and builders
```

**Playbook rules win over this skill's defaults.** With no playbook, use the defaults below and say which
choices you guessed.

## 1. Let the tool do the arithmetic

```bash
neworks tasks review --json
```

One read of the site's jobs, skills, blueprints and stock (the page's **Re-plan** button does the same). It

- closes job tasks whose jobs are installed, and steps whose condition holds (`done_when`: `delivered`,
  `stock`, `refilled`);
- clears *waits for* when inputs it had seen missing are there;
- stores a `suggestion` per task (`changes`, `reasons`) and `notes`. It never changes a plan by itself.

Read `result` (what closed and cleared), then every open task's `suggestion`, `notes` and `waiting`. `stacks`
says who holds the materials and blueprints at each place: start the install order there, and have a stack that
is `parked` (Deliveries or a container) moved to the item hangar first.

What to know before trusting a number:

- **Stock and blueprints are cached for up to an hour** (`stock_as_of`), jobs for 5 minutes. After an install
  or delivery at a place, a shortage there is not judged until stock is read again; the note says so.
- A build from an invented copy lasts what the copy lasts: only its number of jobs and its start can move.
  Runs move for builds from an original, reactions, and inventions up to the copy's runs.
- Materials at a facility the operation file does not list are counted without its rig bonus, so a
  shortage there reads a few percent high.
- `hours_per_run` is the median of that character's jobs at that facility in the last 14 days.

## 2. Decide what the tool cannot

Go through the open tasks in this order:

1. **Missed time.** For each overdue task: is it still worth doing in the next session, or did something
   else take its slots or copies? Move the ones that stay to a session that fits (`tasks move`), all jobs of
   one hand-over together, and keep the order in which goods pass from one task to the next.
2. **Suggestions that touch each other.** A shorter first job can free the slot the next task was moved
   for. After accepting some, review again before accepting the rest.
3. **Suggestions not to take.** Refuse one that leaves a useless remnant on a copy, breaks a batch size the
   user chose, or moves a job past the time its product is needed (`tasks ignore`).
4. **Waiting tasks.** Is there a task that brings what they wait for (a purchase, haul, copy or skill)? If
   not, propose one: a step with `--done-when stock --needs` ends by itself.
5. **Tasks to drop.** Price or stock changed: check `neworks prices signal` and the stock limit of the
   line (industry-jobs). A task nobody touched in several sessions is a question to the user, not a deletion.
6. **Empty slots.** `neworks job-board` shows slots no task uses. Fill them with lines the playbook allows,
   planned with the **industry-jobs** skill; PI steps with **pi-logistics**, purchases with **supply-run**.

## 3. Apply

Numbers that follow from data may be taken over when the user asked for an update: `tasks accept ID...`
(or `--all` when every one is sound). **Ask first** before dropping a task, adding new work, changing who does
it, or overriding a number the user set on the page.

```bash
neworks tasks accept 12 14            # or --all
neworks tasks ignore 15
neworks tasks edit 16 --jobs 4 --waiting "1,200 Megacyte"
neworks tasks move 17 18 --to 20:00
neworks tasks add "Buy the Megacyte" --stream Trade --place "Jita to Home Yard" --done-when stock --needs "1200 Megacyte"
neworks tasks import plan.json --replace      # a whole new plan; read the open tasks first and carry them over
```

Finish with `neworks tasks review` once more: nothing should be left that contradicts what you applied.

## 4. Reply format

1. One line: how many tasks closed, how many are open, the next thing to do and when.
2. **Changed**: task, old number, new number, why (one line each).
3. **Your decision**: drops, new work, purchases, each with a recommendation.
4. **Blocked**: what is missing, how much, where it can come from.
5. Data times (jobs, stock) and every assumption.

If the installation keeps a ledger, record decisions as a note (`neworks ledger note add`), not the board's
state: the board is the record of that.

## Where new rules go

Something true for any operation belongs in this skill, through a pull request; it must pass the
private-terms check. This installation's characters, streams, session times and dated decisions go into its
playbook: `neworks operation playbook task-review --path`.
