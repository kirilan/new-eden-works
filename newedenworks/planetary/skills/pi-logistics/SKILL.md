---
name: pi-logistics
description: Plan and audit Planetary Industry (PI) factory loading, unloading, hauler undocks, and restocks using New Eden Works - inspect launchpad runway and empty/wrong-item alerts, calculate exact per-launchpad drop quantities and Epithal undock packs, compute character handout splits, plan outbound exports, and verify a completed load. Use when the user asks "check my colonies", "plan the PI refill", "how do I load/unload my planets", "calculate PI splits", "check if I loaded everything correctly", or "what PI inputs do I need to restock".
---

# PI logistics: loading, unloading, and auditing factory colonies

Commands are written `neworks ...` (`new-eden-works` is the same command; in a source checkout,
`.venv/bin/python -m newedenworks ...` from the repository root). Through the MCP server each command
below is a tool of the same name (`neworks colonies --pads` is `colonies_pads`, `neworks colonies
--refill` is `colonies_refill`), and the playbook is the resource `newedenworks://playbook/pi-logistics`.

## 0. This installation first

```bash
neworks operation show                    # sites, hubs, freight routes, pool holder
neworks operation playbook pi-logistics   # this installation's own PI rules
```

**Playbook rules win over this skill's defaults.** With no playbook, use the defaults below and state
which choices you assumed (hauler PI hold, cycle horizon, hub vs. local market, outbound courier cap).

## 1. Audit live launchpads and runway

```bash
neworks colonies --pads [--system SYSTEM] [--char CHAR] [--json]
```

This reads every colony's pins, launchpad/storage contents, and routes from ESI, computes each pad's
hourly external input burn and final output rate from the local SDE schematics, and reports:
- **Fill % and m3** against each pad's capacity (`10,000 m3` launchpad, `12,000 m3` storage).
- **Runway remaining (hours)** across all external inputs routed out of each factory pad.
- **Status & alerts:**
  - `DRY` — ESI's last snapshot had stock, but the routed burn rate has used it up since: an estimate, because
    ESI recalculates a colony only when it is opened. Runway is always counted down from the last update;
    fill and contents are not. If the user says they refilled it, believe them and ask them to open the colony.
  - `EMPTY` — a factory pad is missing one or more required inputs (`0h` runway).
  - `WRONG_ITEM` — a commodity sits in a pad that matches none of its routes (e.g., swapped launchpads
    on a 2-LP P2→P4 colony).
  - `LOW` — under 24 hours of input runway remaining.
  - `FULL` — an extraction or output pad is `>= 80%` full and needs exporting before it caps.
- **Exportable finished goods** (`export_items`, `export_m3`) currently sitting in launchpads.

### ESI freshness caveat (always state this)
- Planet detail endpoints cache for **10 minutes** (`600s`), and CCP only updates `last_update` when
  the character opens the planet in-game. POCO imports/exports update launchpad `contents` right away,
  but a drop made within the last few minutes may still show as `EMPTY` until the 10-minute cache
  expires. Never assume a just-dropped pad was missed without noting the cache window.

## 2. Plan loading, unloading, and handout splits

```bash
neworks colonies --refill [--system SYSTEM] [--char CHAR] [--hold M3] [--days N] [--json]
```

`--refill` derives the exact cycle length and drop quantities directly from each colony's live routes:
- **Auto cycle length** (omit `--days`): picks the largest integer number of hours (up to `120h` / 5d)
  where both the input drop AND the cycle's finished output fit inside every launchpad's `10,000 m3`
  cap (automatically handling asymmetric water splits on single-planet P2→P4 layouts without hardcoding).
- **Epithal undock packing:** bin-packs each character's colonies (by system) into `--hold M3`
  (default `58,500 m3`, Epithal at Gallente Hauler 3; pass `67,500` for Gallente Hauler 5).
- **Drop-before-export rule:** Because factory chains compress volume (`P2→P3` −40%, `P2+P1→P4` −26%),
  an undock that fits the inbound load also fits the return export as long as you **import inputs first,
  then export finished goods** at each planet.
- **Per-character splits:** Compare `per_character[char].cycle_inputs` (or the playbook's multi-day
  buffer) against what each character and the hub pool holder currently hold in station hangars:

```bash
neworks inventory --char HOLDER --items --json
```

Report exact 0-ISK item-exchange handout quantities from the pool holder to each factory pilot, leaving
any local buy-order surpluses with the pool holder as a head start on the next restock.

## 3. Outbound exports and next hub restock

1. **Outbound exports:** Use `summary.cycle_outputs` / `summary.weekly_outputs` (units and m3) to split
   finished goods between the local structure market (per the playbook's local-first list) and outbound
   courier contracts (respecting the playbook's outbound m3 cap — never use station containers or plastic
   wrap when the courier service forbids them).
2. **Next restock:** Multiply `summary.weekly_inputs` by the restock horizon (minus current station
   hangar stock across the pool holder and factory pilots), check local standing buy-order fills and
   local asks (`neworks market TYPE --hub LOCAL --depth 3`) against hub landed cost, and produce a
   Multibuy paste block plus inbound courier splits.
3. **Unfilled buy orders are never stock:** If a required local input (such as Water for P4) has not
   filled on standing bids before a refill trip, quote the live local sell price and immediate gap
   quantity so the colony does not stall.

## 4. Verifying a completed load

When the user says "check if I loaded everything correctly":
1. Run `neworks colonies --pads [--system SYSTEM] --json`.
2. Verify every factory pad shows `OK` (no `EMPTY`, `DRY` or `WRONG_ITEM`) and all expected inputs are present
   in matching ratios.
3. If any pad still shows `EMPTY`, flag the exact character, planet, and pad — and note the 10-minute
   ESI planet cache if they just finished dropping.
4. Once confirmed running, log the launch/refill timestamp and next refill/restock dates in the ledger
   (`neworks ledger note add ...`) if the operation uses one.

## 5. Reply format

1. **Audit / status line:** colonies checked, any `EMPTY` / `WRONG_ITEM` / `LOW` / `FULL` alerts, and
   ESI freshness caveat.
2. **Handout splits table** (when distributing stock from a pool holder) + any immediate local gap buy.
3. **Undock-by-undock loading checklist** per character (PI hold m3 vs cap, exact items to load, exact
   per-launchpad drops for each planet, and drop-before-export reminder).
4. **Next dates:** next refill timestamps (by cycle length) and next restock order deadline.

## Where new rules go

Something true for any operation (how `--pads` / `--refill` work, EVE PI mechanics, ESI cache caveats)
belongs in this skill through a pull request and must pass the private-terms check. This installation's
roster, systems, courier caps, local-first sell rules, and standing bids go into its playbook:
`neworks operation playbook pi-logistics --path`.
