"""Planetary colony pad audit (`--pads`) and factory refill/unload planner (`--refill`).

Everything here is derived directly from live ESI colony layouts (`pins`, `contents`, `routes`)
and the local SDE planetary-industry document (`schematics`, `commodities`, `structures`). No
colony recipes, character names, or systems are hardcoded.

Caveat inherited from ESI: CCP recalculates a colony's pin contents only when a character opens
that colony in the game client (though POCO imports/exports update launchpad contents right away
and cache for ~10 minutes). Reports always surface each colony's `last_update` timestamp so stale
snapshots are never mistaken for live stock, and with `now` the runway is what should be left of it:
the snapshot's runway minus the hours since. Contents and fill stay as ESI last reported them.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .. import render

# EVE Online planetary commodity volumes (m3 per unit) by tier.
# P0 raw materials are 0.01 m3, P1 basic 0.19 m3, P2 refined 0.75 m3, P3 specialized 3.0 m3,
# P4 advanced 50.0 m3.
TIER_VOLUME_M3: dict[int, float] = {
    0: 0.01,
    1: 0.19,
    2: 0.75,
    3: 3.00,
    4: 50.00,
}

# Pin storage capacities (m3) by structure role in `planet_industry()["structures"]`.
ROLE_CAPACITY_M3: dict[str, float] = {
    "launchpad": 10_000.0,
    "storage_facility": 12_000.0,
}

# Default Epithal Planetary Industry hold at Gallente Hauler 3 (45,000 * 1.30).
DEFAULT_HOLD_M3 = 58_500.0
DEFAULT_MAX_CYCLE_HOURS = 120       # 5 days
LOW_RUNWAY_HOURS = 24.0
FULL_PAD_PCT = 80.0


def commodity_volume(type_id: int, document: dict | None) -> float:
    """Volume in m3 for one planetary commodity from its SDE tier (0.0 if unknown)."""
    if not document:
        return 0.0
    row = (document.get("commodities") or {}).get(str(type_id))
    if isinstance(row, dict):
        tier = row.get("tier")
        if tier in TIER_VOLUME_M3:
            return TIER_VOLUME_M3[tier]
    if str(type_id) in (document.get("resources") or {}):
        return TIER_VOLUME_M3[0]
    return 0.0


def structure_role(type_id: int | None, document: dict | None) -> str | None:
    """Structure role from the local SDE document (`launchpad`, `storage_facility`, ...)."""
    if type_id is None or not document:
        return None
    row = (document.get("structures") or {}).get(str(type_id))
    return row.get("role") if isinstance(row, dict) else None


def pin_capacity_m3(type_id: int | None, document: dict | None) -> float:
    """Storage capacity in m3 for a launchpad (10,000) or storage facility (12,000)."""
    role = structure_role(type_id, document)
    if role in ROLE_CAPACITY_M3:
        return ROLE_CAPACITY_M3[role]
    return 10_000.0


def _commodity_name(type_id: int, names: dict[int, str], document: dict | None) -> str:
    if type_id in names:
        return names[type_id]
    if document:
        for bucket in ("commodities", "resources"):
            row = (document.get(bucket) or {}).get(str(type_id))
            if isinstance(row, dict) and row.get("name"):
                return row["name"]
    return f"type {type_id}"


# ---------------------------------------------------------------------------
# per-pad and per-colony analysis
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PadStatus:
    """One launchpad or storage facility's live stock, hourly flows, and health."""

    pin_id: int
    label: str                          # e.g. "LP-1", "Storage-1"
    role: str                           # "launchpad" or "storage_facility"
    capacity_m3: float
    used_m3: float
    fill_pct: float
    in_rates_hr: dict[int, float]       # external input type_id -> units/hour
    out_rates_hr: dict[int, float]      # final output type_id -> units/hour
    intermediates: frozenset[int]       # commodities both produced into and consumed from this pad
    contents: dict[int, int]            # raw ESI contents: type_id -> quantity
    unexpected: dict[int, int]          # items sitting in this pad that match no route
    runway_hours: float | None          # estimated now; None if not a factory input pad
    status: str                         # "OK", "LOW", "DRY", "EMPTY", "FULL", "WRONG_ITEM"
    runway_at_update_hours: float | None = None   # what the reported contents were good for


@dataclass(frozen=True)
class ColonyAudit:
    """All storage pads and factory summary for one colony."""

    character_id: int
    character_name: str
    solar_system_id: int | None
    system_name: str
    planet_id: int
    planet_type: str
    last_update: str | None
    kind: str                           # "factory", "extraction", "mixed", "idle"
    products: tuple[str, ...]           # final product names made on this colony
    facilities_total: int
    facilities_started: int
    pads: tuple[PadStatus, ...]
    min_runway_hours: float | None
    export_items: dict[int, int]        # current final outputs held across pads
    export_m3: float
    warnings: tuple[str, ...]
    hours_since_update: float | None = None      # None when not projected to a moment
    dry_at: str | None = None           # when the first pad's reported inputs run (or ran) out


def _parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def analyze_colony(colony, document: dict | None, names: dict[int, str],
                   now: datetime | None = None) -> ColonyAudit:
    """Inspect a colony's launchpads/storage pins, routes, contents, and runway.

    ESI reports contents as of `last_update`, so a pad filled five days ago still reads as full. With
    `now`, the hours since then are taken off the runway, and a pad whose reported inputs must be used
    up by now is `DRY` (an estimate) rather than `OK`; `EMPTY` stays what ESI itself reported."""
    updated = _parse_utc(colony.last_update)
    elapsed = max(0.0, (now - updated).total_seconds() / 3600.0) if now is not None and updated else None
    layout = colony.layout
    sys_name = names.get(colony.solar_system_id) if colony.solar_system_id else None
    sys_name = sys_name or (f"system {colony.solar_system_id}" if colony.solar_system_id else "-")
    if layout is None:
        return ColonyAudit(
            character_id=colony.character_id, character_name=colony.character_name,
            solar_system_id=colony.solar_system_id, system_name=sys_name,
            planet_id=colony.planet_id, planet_type=colony.planet_type,
            last_update=colony.last_update, kind="unknown", products=(),
            facilities_total=0, facilities_started=0, pads=(),
            min_runway_hours=None, export_items={}, export_m3=0.0,
            warnings=("layout not fetched",),
        )

    recipes = (document or {}).get("schematics") or {}
    fac_by_id = {f.pin_id: f for f in layout.facilities}
    ext_by_id = {e.pin_id: e for e in layout.extractors}

    def cycle_hours_for(pin_id: int) -> float:
        fac = fac_by_id.get(pin_id)
        if fac and fac.schematic_id is not None:
            row = recipes.get(str(fac.schematic_id))
            if isinstance(row, dict) and row.get("cycle"):
                return float(row["cycle"]) / 3600.0
        ext = ext_by_id.get(pin_id)
        if ext and ext.cycle_time:
            return float(ext.cycle_time) / 3600.0
        return 1.0

    # Filter storage_pins to actual launchpads and storage facilities (drop command centers, etc.)
    storage_pins = []
    for sp in layout.storage_pins:
        role = structure_role(sp.type_id, document)
        if role in ROLE_CAPACITY_M3:
            storage_pins.append((sp, role))
        elif role is None and (sp.contents or any(r.source_pin_id == sp.pin_id or r.destination_pin_id == sp.pin_id for r in layout.routes)):
            storage_pins.append((sp, "launchpad"))

    # Stable ordering by pin_id so LP-1, LP-2, ... never shuffle between runs.
    storage_pins.sort(key=lambda pair: (0 if pair[1] == "launchpad" else 1, pair[0].pin_id))

    # Accumulate outgoing and incoming hourly rates per storage pin from routes.
    out_hr: dict[int, dict[int, float]] = {}
    in_hr: dict[int, dict[int, float]] = {}
    for r in layout.routes:
        # Outgoing from storage -> facility: rate is driven by destination facility's cycle.
        if r.destination_pin_id in fac_by_id:
            ch = cycle_hours_for(r.destination_pin_id)
            out_hr.setdefault(r.source_pin_id, {})
            out_hr[r.source_pin_id][r.content_type_id] = out_hr[r.source_pin_id].get(r.content_type_id, 0.0) + (r.quantity / ch)
        # Incoming into storage <- facility or extractor: rate is driven by source pin's cycle.
        if r.source_pin_id in fac_by_id or r.source_pin_id in ext_by_id:
            ch = cycle_hours_for(r.source_pin_id)
            in_hr.setdefault(r.destination_pin_id, {})
            in_hr[r.destination_pin_id][r.content_type_id] = in_hr[r.destination_pin_id].get(r.content_type_id, 0.0) + (r.quantity / ch)

    # Also track colony-wide intermediates: a commodity produced by a facility on this colony AND
    # consumed by another facility on this colony (even across two LPs, e.g. Smartfab LP-A -> HT -> LP-B).
    colony_produced: set[int] = set()
    colony_consumed: set[int] = set()
    for f in layout.facilities:
        row = recipes.get(str(f.schematic_id)) if f.schematic_id is not None else None
        if isinstance(row, dict):
            colony_produced.update(int(k) for k in (row.get("out") or {}))
            colony_consumed.update(int(k) for k in (row.get("in") or {}))
    # What this colony extracts and refines itself is not an import either, however it passes the pads.
    colony_produced.update(e.product_type_id for e in layout.extractors if e.product_type_id)
    colony_intermediates = colony_produced & colony_consumed
    final_outputs = colony_produced - colony_consumed

    pads: list[PadStatus] = []
    warnings: list[str] = []
    dry: list[str] = []
    export_items: dict[int, int] = {}
    lp_num = 0
    st_num = 0
    for sp, role in storage_pins:
        if role == "launchpad":
            lp_num += 1
            label = f"LP-{lp_num}"
        else:
            st_num += 1
            label = f"Storage-{st_num}"
        cap = pin_capacity_m3(sp.type_id, document)
        cont = dict(sp.contents)
        used = sum(qty * commodity_volume(tid, document) for tid, qty in cont.items())
        fill_pct = (used / cap * 100.0) if cap > 0 else 0.0

        pad_out = out_hr.get(sp.pin_id, {})
        pad_in = in_hr.get(sp.pin_id, {})
        # External inputs required in this pad: routed out to factories, not produced internally.
        ext_inputs = {tid: rate for tid, rate in pad_out.items()
                      if tid not in colony_intermediates and rate > 0}
        # Final outputs landing in this pad: routed in from factories/extractors, not consumed internally.
        pad_final_out = {tid: rate for tid, rate in pad_in.items()
                         if tid not in colony_intermediates and rate > 0}
        pad_inter = frozenset((set(pad_out) | set(pad_in)) & colony_intermediates)

        expected_tids = set(ext_inputs) | set(pad_final_out) | set(pad_inter)
        unexpected = {tid: qty for tid, qty in cont.items() if expected_tids and tid not in expected_tids}

        # Runway in hours across all external inputs expected in this pad.
        runway: float | None = None
        if ext_inputs:
            runway = min(cont.get(tid, 0) / rate for tid, rate in ext_inputs.items())
        reported = runway
        if runway is not None and elapsed is not None:
            runway = max(0.0, runway - elapsed)

        # Collect exportable finished goods currently sitting in this pad.
        for tid in pad_final_out:
            if cont.get(tid, 0) > 0:
                export_items[tid] = export_items.get(tid, 0) + cont[tid]
        # On extraction colonies without routes into storage (or raw outputs), count any final_outputs held.
        if not ext_inputs and not pad_final_out:
            for tid, qty in cont.items():
                if qty > 0:
                    export_items[tid] = export_items.get(tid, 0) + qty

        if unexpected:
            status = "WRONG_ITEM"
            bad = ", ".join(f"{_commodity_name(t, names, document)} x{q:,}" for t, q in unexpected.items())
            warnings.append(f"{label}: unexpected item(s) {bad}")
        elif reported is not None and reported <= 0.0:
            status = "EMPTY"
            warnings.append(f"{label}: missing required input(s)")
        elif runway is not None and runway <= 0.0:
            status = "DRY"
            dry.append(label)
        elif fill_pct >= FULL_PAD_PCT and not ext_inputs:
            status = "FULL"
        elif runway is not None and runway < LOW_RUNWAY_HOURS:
            status = "LOW"
        else:
            status = "OK"

        pads.append(PadStatus(
            pin_id=sp.pin_id, label=label, role=role, capacity_m3=cap,
            used_m3=round(used, 1), fill_pct=round(fill_pct, 1),
            in_rates_hr=ext_inputs, out_rates_hr=pad_final_out,
            intermediates=pad_inter, contents=cont, unexpected=unexpected,
            runway_hours=round(runway, 1) if runway is not None else None,
            status=status,
            runway_at_update_hours=round(reported, 1) if reported is not None else None,
        ))

    has_ext = bool(layout.extractors)
    has_fac = bool(layout.facilities)
    has_ext_inputs = any(p.in_rates_hr for p in pads)
    if has_ext and has_ext_inputs:
        kind = "mixed"
    elif has_ext:
        kind = "extraction"
    elif has_fac:
        kind = "factory"
    else:
        kind = "idle"

    reported_runways = [p.runway_at_update_hours for p in pads if p.runway_at_update_hours is not None]
    dry_at = (_iso(updated + timedelta(hours=min(reported_runways)))
              if updated and reported_runways else None)
    ended = [e for e in layout.extractors if (end := _parse_utc(e.expiry_time)) and now is not None and end <= now]
    if ended:
        warnings.append(f"{len(ended)} of {len(layout.extractors)} extractor(s) have expired: restart them in-game")
    if dry:
        warnings.append(f"{', '.join(dry)}: should have run dry (first about {dry_at}); estimated from the "
                        f"contents ESI reported at {_iso(updated)}")
    runways = [p.runway_hours for p in pads if p.runway_hours is not None]
    min_runway = min(runways) if runways else None
    export_m3 = round(sum(q * commodity_volume(t, document) for t, q in export_items.items()), 1)
    prod_names = tuple(sorted(_commodity_name(t, names, document) for t in final_outputs))
    started = sum(1 for f in layout.facilities if f.last_cycle_start)

    return ColonyAudit(
        character_id=colony.character_id, character_name=colony.character_name,
        solar_system_id=colony.solar_system_id, system_name=sys_name,
        planet_id=colony.planet_id, planet_type=colony.planet_type,
        last_update=colony.last_update, kind=kind, products=prod_names,
        facilities_total=len(layout.facilities), facilities_started=started,
        pads=tuple(pads), min_runway_hours=min_runway,
        export_items=export_items, export_m3=export_m3,
        warnings=tuple(warnings),
        hours_since_update=round(elapsed, 1) if elapsed is not None else None, dry_at=dry_at,
    )


# ---------------------------------------------------------------------------
# factory refill & Epithal undock planner
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PadDrop:
    """Exact quantities to import into one launchpad for a refill cycle."""

    pin_id: int
    label: str
    items: dict[int, int]               # type_id -> qty to drop
    drop_m3: float
    expected_export: dict[int, int]     # type_id -> qty produced over the cycle
    export_m3: float


@dataclass(frozen=True)
class ColonyRefillPlan:
    """One factory colony's cycle length, per-LP drop list, and total m3."""

    character_id: int
    character_name: str
    system_name: str
    planet_id: int
    planet_type: str
    products: tuple[str, ...]
    cycle_hours: int
    pads: tuple[PadDrop, ...]
    total_in: dict[int, int]
    total_in_m3: float
    total_out: dict[int, int]
    total_out_m3: float
    current_runway_hours: float | None


@dataclass(frozen=True)
class UndockBatch:
    """One Epithal undock carrying inputs for 1+ colonies in the same system."""

    character_name: str
    system_name: str
    index: int
    colonies: tuple[ColonyRefillPlan, ...]
    load_items: dict[int, int]
    load_m3: float
    hold_m3: float
    export_m3: float
    fits_hold: bool
    drop_before_export_fits: bool


@dataclass(frozen=True)
class RefillReport:
    """Full refill & unload plan across all selected characters."""

    hold_m3: float
    target_days: float | None
    colony_plans: tuple[ColonyRefillPlan, ...]
    undocks: tuple[UndockBatch, ...]
    per_char_in: dict[str, dict[int, int]]
    per_char_out: dict[str, dict[int, int]]
    total_in: dict[int, int]
    total_in_m3: float
    total_out: dict[int, int]
    total_out_m3: float
    weekly_in: dict[int, int]
    weekly_in_m3: float
    weekly_out: dict[int, int]
    weekly_out_m3: float
    extraction_alerts: tuple[ColonyAudit, ...]


def _max_cycle_hours_for_colony(audit: ColonyAudit, document: dict | None,
                                target_hours: int | None, max_hours: int) -> int:
    """Largest integer hours that fits both input drop and cycle output inside every pad."""
    cap_hours = target_hours if target_hours is not None else max_hours
    limit = float(cap_hours)
    for pad in audit.pads:
        in_m3_hr = sum(rate * commodity_volume(tid, document) for tid, rate in pad.in_rates_hr.items())
        out_m3_hr = sum(rate * commodity_volume(tid, document) for tid, rate in pad.out_rates_hr.items())
        if in_m3_hr > 0:
            limit = min(limit, pad.capacity_m3 / in_m3_hr)
        if out_m3_hr > 0:
            limit = min(limit, pad.capacity_m3 / out_m3_hr)
    return max(1, int(math.floor(limit + 1e-9)))


def plan_colony_refill(audit: ColonyAudit, document: dict | None,
                       target_hours: int | None = None,
                       max_hours: int = DEFAULT_MAX_CYCLE_HOURS) -> ColonyRefillPlan | None:
    """Compute exact per-launchpad drop quantities for one factory colony."""
    if audit.kind not in ("factory", "mixed"):
        return None
    if not any(p.in_rates_hr for p in audit.pads):
        return None

    hours = _max_cycle_hours_for_colony(audit, document, target_hours, max_hours)
    pad_drops: list[PadDrop] = []
    total_in: dict[int, int] = {}
    total_out: dict[int, int] = {}

    for pad in audit.pads:
        items = {tid: int(round(rate * hours)) for tid, rate in pad.in_rates_hr.items() if rate > 0}
        drop_m3 = round(sum(qty * commodity_volume(tid, document) for tid, qty in items.items()), 1)
        exp = {tid: int(round(rate * hours)) for tid, rate in pad.out_rates_hr.items() if rate > 0}
        exp_m3 = round(sum(qty * commodity_volume(tid, document) for tid, qty in exp.items()), 1)
        for tid, qty in items.items():
            total_in[tid] = total_in.get(tid, 0) + qty
        for tid, qty in exp.items():
            total_out[tid] = total_out.get(tid, 0) + qty
        pad_drops.append(PadDrop(
            pin_id=pad.pin_id, label=pad.label, items=items, drop_m3=drop_m3,
            expected_export=exp, export_m3=exp_m3,
        ))

    in_m3 = round(sum(q * commodity_volume(t, document) for t, q in total_in.items()), 1)
    out_m3 = round(sum(q * commodity_volume(t, document) for t, q in total_out.items()), 1)
    return ColonyRefillPlan(
        character_id=audit.character_id, character_name=audit.character_name,
        system_name=audit.system_name, planet_id=audit.planet_id,
        planet_type=audit.planet_type, products=audit.products,
        cycle_hours=hours, pads=tuple(pad_drops),
        total_in=total_in, total_in_m3=in_m3,
        total_out=total_out, total_out_m3=out_m3,
        current_runway_hours=audit.min_runway_hours,
    )


def _pack_undocks(plans: list[ColonyRefillPlan], hold_m3: float) -> list[UndockBatch]:
    """First-fit decreasing bin-pack of colonies per (character, system) into Epithal undocks."""
    grouped: dict[tuple[str, str], list[ColonyRefillPlan]] = {}
    for p in plans:
        grouped.setdefault((p.character_name, p.system_name), []).append(p)

    batches: list[UndockBatch] = []
    for (char_name, sys_name), group in sorted(grouped.items(), key=lambda kv: (kv[0][0].lower(), kv[0][1].lower())):
        # Group identical products together while packing largest first.
        items_sorted = sorted(group, key=lambda p: (-p.total_in_m3, p.products, p.planet_id))
        bins: list[list[ColonyRefillPlan]] = []
        bin_loads: list[float] = []
        for p in items_sorted:
            placed = False
            for i, used in enumerate(bin_loads):
                if used + p.total_in_m3 <= hold_m3 + 1e-6:
                    bins[i].append(p)
                    bin_loads[i] += p.total_in_m3
                    placed = True
                    break
            if not placed:
                bins.append([p])
                bin_loads.append(p.total_in_m3)

        for idx, b in enumerate(bins, 1):
            b_sorted = sorted(b, key=lambda p: p.planet_id)
            load_items: dict[int, int] = {}
            for p in b_sorted:
                for tid, qty in p.total_in.items():
                    load_items[tid] = load_items.get(tid, 0) + qty
            load_m3 = round(sum(p.total_in_m3 for p in b_sorted), 1)
            export_m3 = round(sum(p.total_out_m3 for p in b_sorted), 1)
            # Check peak hold during the trip if you drop before exporting at each planet.
            running = load_m3
            peak = running
            for p in b_sorted:
                running = running - p.total_in_m3 + p.total_out_m3
                peak = max(peak, running)
            batches.append(UndockBatch(
                character_name=char_name, system_name=sys_name, index=idx,
                colonies=tuple(b_sorted), load_items=load_items,
                load_m3=load_m3, hold_m3=hold_m3, export_m3=export_m3,
                fits_hold=load_m3 <= hold_m3 + 1e-6,
                drop_before_export_fits=peak <= hold_m3 + 1e-6,
            ))
    return batches


def plan_refill(audits: list[ColonyAudit], document: dict | None,
                hold_m3: float = DEFAULT_HOLD_M3,
                target_days: float | None = None,
                max_hours: int = DEFAULT_MAX_CYCLE_HOURS) -> RefillReport:
    """Build the complete refill, Epithal undock, and weekly rollup report."""
    target_hours = int(round(target_days * 24)) if target_days is not None else None
    plans: list[ColonyRefillPlan] = []
    extraction_alerts: list[ColonyAudit] = []

    for a in audits:
        p = plan_colony_refill(a, document, target_hours=target_hours, max_hours=max_hours)
        if p is not None:
            plans.append(p)
        elif a.kind == "extraction" and any(pad.fill_pct >= FULL_PAD_PCT for pad in a.pads):
            extraction_alerts.append(a)

    undocks = _pack_undocks(plans, hold_m3)

    per_char_in: dict[str, dict[int, int]] = {}
    per_char_out: dict[str, dict[int, int]] = {}
    total_in: dict[int, int] = {}
    total_out: dict[int, int] = {}
    weekly_in_f: dict[int, float] = {}
    weekly_out_f: dict[int, float] = {}

    for p in plans:
        scale = 168.0 / float(p.cycle_hours)
        ci = per_char_in.setdefault(p.character_name, {})
        co = per_char_out.setdefault(p.character_name, {})
        for tid, qty in p.total_in.items():
            ci[tid] = ci.get(tid, 0) + qty
            total_in[tid] = total_in.get(tid, 0) + qty
            weekly_in_f[tid] = weekly_in_f.get(tid, 0.0) + qty * scale
        for tid, qty in p.total_out.items():
            co[tid] = co.get(tid, 0) + qty
            total_out[tid] = total_out.get(tid, 0) + qty
            weekly_out_f[tid] = weekly_out_f.get(tid, 0.0) + qty * scale

    weekly_in = {t: int(round(v)) for t, v in weekly_in_f.items()}
    weekly_out = {t: int(round(v)) for t, v in weekly_out_f.items()}

    return RefillReport(
        hold_m3=hold_m3, target_days=target_days,
        colony_plans=tuple(plans), undocks=tuple(undocks),
        per_char_in=per_char_in, per_char_out=per_char_out,
        total_in=total_in,
        total_in_m3=round(sum(q * commodity_volume(t, document) for t, q in total_in.items()), 1),
        total_out=total_out,
        total_out_m3=round(sum(q * commodity_volume(t, document) for t, q in total_out.items()), 1),
        weekly_in=weekly_in,
        weekly_in_m3=round(sum(q * commodity_volume(t, document) for t, q in weekly_in.items()), 1),
        weekly_out=weekly_out,
        weekly_out_m3=round(sum(q * commodity_volume(t, document) for t, q in weekly_out.items()), 1),
        extraction_alerts=tuple(extraction_alerts),
    )


# ---------------------------------------------------------------------------
# JSON serialization
# ---------------------------------------------------------------------------

def audit_doc(audit: ColonyAudit, names: dict[int, str], document: dict | None) -> dict:
    return {
        "character_id": audit.character_id,
        "character_name": audit.character_name,
        "solar_system_id": audit.solar_system_id,
        "system_name": audit.system_name,
        "planet_id": audit.planet_id,
        "planet_type": audit.planet_type,
        "last_update": audit.last_update,
        "kind": audit.kind,
        "products": list(audit.products),
        "facilities_total": audit.facilities_total,
        "facilities_started": audit.facilities_started,
        "min_runway_hours": audit.min_runway_hours,
        "hours_since_update": audit.hours_since_update,
        "dry_at": audit.dry_at,
        "export_m3": audit.export_m3,
        "export_items": [
            {"type_id": t, "name": _commodity_name(t, names, document), "quantity": q,
             "m3": round(q * commodity_volume(t, document), 1)}
            for t, q in sorted(audit.export_items.items())
        ],
        "warnings": list(audit.warnings),
        "pads": [
            {
                "pin_id": pad.pin_id,
                "label": pad.label,
                "role": pad.role,
                "capacity_m3": pad.capacity_m3,
                "used_m3": pad.used_m3,
                "fill_pct": pad.fill_pct,
                "runway_hours": pad.runway_hours,
                "runway_at_update_hours": pad.runway_at_update_hours,
                "status": pad.status,
                "inputs_per_hour": [
                    {"type_id": t, "name": _commodity_name(t, names, document), "rate": round(r, 2)}
                    for t, r in sorted(pad.in_rates_hr.items())
                ],
                "outputs_per_hour": [
                    {"type_id": t, "name": _commodity_name(t, names, document), "rate": round(r, 2)}
                    for t, r in sorted(pad.out_rates_hr.items())
                ],
                "contents": [
                    {"type_id": t, "name": _commodity_name(t, names, document), "quantity": q,
                     "m3": round(q * commodity_volume(t, document), 1)}
                    for t, q in sorted(pad.contents.items())
                ],
                "unexpected": [
                    {"type_id": t, "name": _commodity_name(t, names, document), "quantity": q}
                    for t, q in sorted(pad.unexpected.items())
                ],
            }
            for pad in audit.pads
        ],
    }


def _qty_list(items: dict[int, int], names: dict[int, str], document: dict | None) -> list[dict]:
    return [
        {"type_id": t, "name": _commodity_name(t, names, document), "quantity": q,
         "m3": round(q * commodity_volume(t, document), 1)}
        for t, q in sorted(items.items(), key=lambda kv: _commodity_name(kv[0], names, document).lower())
    ]


def refill_doc(report: RefillReport, names: dict[int, str], document: dict | None,
               now: datetime, warnings: list[str], hints: list[str], notices: list[str]) -> dict:
    return {
        "generated": now.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "hold_m3": report.hold_m3,
        "target_days": report.target_days,
        "hints": hints,
        "warnings": warnings,
        "notices": notices,
        "summary": {
            "factory_colonies": len(report.colony_plans),
            "undocks": len(report.undocks),
            "cycle_in_m3": report.total_in_m3,
            "cycle_out_m3": report.total_out_m3,
            "weekly_in_m3": report.weekly_in_m3,
            "weekly_out_m3": report.weekly_out_m3,
            "cycle_inputs": _qty_list(report.total_in, names, document),
            "cycle_outputs": _qty_list(report.total_out, names, document),
            "weekly_inputs": _qty_list(report.weekly_in, names, document),
            "weekly_outputs": _qty_list(report.weekly_out, names, document),
        },
        "per_character": {
            char: {
                "cycle_inputs": _qty_list(report.per_char_in.get(char, {}), names, document),
                "cycle_outputs": _qty_list(report.per_char_out.get(char, {}), names, document),
            }
            for char in sorted(set(report.per_char_in) | set(report.per_char_out), key=str.lower)
        },
        "undocks": [
            {
                "character_name": u.character_name,
                "system_name": u.system_name,
                "index": u.index,
                "load_m3": u.load_m3,
                "hold_m3": u.hold_m3,
                "export_m3": u.export_m3,
                "fits_hold": u.fits_hold,
                "drop_before_export_fits": u.drop_before_export_fits,
                "load_items": _qty_list(u.load_items, names, document),
                "colonies": [
                    {
                        "planet_id": c.planet_id,
                        "planet_type": c.planet_type,
                        "products": list(c.products),
                        "cycle_hours": c.cycle_hours,
                        "current_runway_hours": c.current_runway_hours,
                        "total_in_m3": c.total_in_m3,
                        "total_out_m3": c.total_out_m3,
                        "pads": [
                            {
                                "pin_id": pad.pin_id,
                                "label": pad.label,
                                "drop_m3": pad.drop_m3,
                                "export_m3": pad.export_m3,
                                "items": _qty_list(pad.items, names, document),
                                "expected_export": _qty_list(pad.expected_export, names, document),
                            }
                            for pad in c.pads
                        ],
                    }
                    for c in u.colonies
                ],
            }
            for u in report.undocks
        ],
        "extraction_alerts": [audit_doc(a, names, document) for a in report.extraction_alerts],
    }


# ---------------------------------------------------------------------------
# human-readable rendering
# ---------------------------------------------------------------------------

def _fmt_hours(hours: float | None) -> str:
    if hours is None:
        return "-"
    if hours <= 0:
        return "0h (EMPTY)"
    if hours >= 48:
        return f"{hours / 24:.1f}d ({hours:.0f}h)"
    return f"{hours:.1f}h"


def _fmt_items(items: dict[int, int], names: dict[int, str], document: dict | None) -> str:
    if not items:
        return "-"
    parts = [f"{_commodity_name(t, names, document)} {q:,}"
             for t, q in sorted(items.items(), key=lambda kv: _commodity_name(kv[0], names, document).lower())]
    return ", ".join(parts)


def render_pads(audits: list[ColonyAudit], names: dict[int, str], document: dict | None) -> str:
    """Render a compact, readable launchpad audit table across all colonies."""
    if not audits:
        return "(no colonies)"
    rows = []
    all_warnings: list[str] = []
    for a in audits:
        prod = ", ".join(a.products) if a.products else a.kind
        for pad in a.pads:
            rows.append([
                a.character_name,
                a.system_name,
                f"{a.planet_id} ({a.planet_type})",
                prod,
                pad.label,
                f"{pad.fill_pct:.0f}% ({pad.used_m3:,.0f} m3)",
                "0h (DRY)" if pad.status == "DRY" else _fmt_hours(pad.runway_hours),
                pad.status,
                _fmt_items(pad.contents, names, document),
            ])
        for w in a.warnings:
            all_warnings.append(f"{a.character_name} {a.system_name} {a.planet_id}: {w}")
    out = [render.table(
        ["character", "system", "planet", "makes", "pad", "fill", "runway", "status", "contents"],
        rows,
    )]
    if all_warnings:
        out.append("\nALERTS:\n" + "\n".join(f"  ! {w}" for w in all_warnings))
    if any(a.hours_since_update is not None for a in audits):
        out.append("\n* fill and contents are as of each colony's last update (ESI recalculates one only when "
                   "it is opened in-game); runway and status are estimated now, at the routed burn rate")
    return "\n".join(out)


def render_refill(report: RefillReport, names: dict[int, str], document: dict | None) -> str:
    """Render per-character Epithal undocks, per-LP drops, and cycle/weekly totals."""
    if not report.colony_plans:
        return "(no factory colonies with routed external inputs found)"
    blocks: list[str] = []

    # 1. Undock plan per character
    for u in report.undocks:
        fit_note = "OK" if u.fits_hold else "OVER HOLD!"
        ret_note = "" if u.drop_before_export_fits else " (export exceeds hold)"
        hdr = (f"{u.character_name} — {u.system_name} Undock #{u.index}: "
               f"{u.load_m3:,.0f} / {u.hold_m3:,.0f} m3 [{fit_note}] · export {u.export_m3:,.0f} m3{ret_note}")
        lines = [hdr, f"  Load PI hold: {_fmt_items(u.load_items, names, document)}"]
        for c in u.colonies:
            prod = ", ".join(c.products) or "factory"
            lines.append(f"  Planet {c.planet_id} ({c.planet_type}) — {prod} "
                         f"[{c.cycle_hours}h cycle, runway {_fmt_hours(c.current_runway_hours)}]:")
            for pad in c.pads:
                if pad.items:
                    lines.append(f"    {pad.label} ({pad.drop_m3:,.0f} m3): {_fmt_items(pad.items, names, document)}")
        blocks.append("\n".join(lines))

    # 2. Per-character handout summary
    char_rows = []
    for char in sorted(report.per_char_in, key=str.lower):
        for tid, qty in sorted(report.per_char_in[char].items(),
                               key=lambda kv: _commodity_name(kv[0], names, document).lower()):
            m3 = qty * commodity_volume(tid, document)
            char_rows.append([char, _commodity_name(tid, names, document), f"{qty:,}", f"{m3:,.0f}"])
    blocks.append("PER-CHARACTER 1-CYCLE INPUTS\n" +
                  render.table(["character", "commodity", "qty", "m3"], char_rows))

    # 3. Aggregate cycle & weekly inputs / outputs
    in_rows = []
    for tid in sorted(report.total_in, key=lambda t: _commodity_name(t, names, document).lower()):
        cq = report.total_in[tid]
        wq = report.weekly_in.get(tid, 0)
        cm3 = cq * commodity_volume(tid, document)
        wm3 = wq * commodity_volume(tid, document)
        in_rows.append([_commodity_name(tid, names, document), f"{cq:,}", f"{cm3:,.0f}", f"{wq:,}", f"{wm3:,.0f}"])
    blocks.append(
        f"TOTAL INPUTS ({len(report.colony_plans)} factory colonies, {len(report.undocks)} undocks; "
        f"cycle {report.total_in_m3:,.0f} m3, weekly {report.weekly_in_m3:,.0f} m3)\n"
        + render.table(["input", "1-cycle qty", "1-cycle m3", "weekly qty", "weekly m3"], in_rows)
    )

    out_rows = []
    for tid in sorted(report.total_out, key=lambda t: _commodity_name(t, names, document).lower()):
        cq = report.total_out[tid]
        wq = report.weekly_out.get(tid, 0)
        cm3 = cq * commodity_volume(tid, document)
        wm3 = wq * commodity_volume(tid, document)
        out_rows.append([_commodity_name(tid, names, document), f"{cq:,}", f"{cm3:,.0f}", f"{wq:,}", f"{wm3:,.0f}"])
    blocks.append(
        f"EXPECTED OUTPUTS (cycle {report.total_out_m3:,.0f} m3, weekly {report.weekly_out_m3:,.0f} m3)\n"
        + render.table(["output", "1-cycle qty", "1-cycle m3", "weekly qty", "weekly m3"], out_rows)
    )

    if report.extraction_alerts:
        alert_lines = [
            f"  ! {a.character_name} {a.system_name} {a.planet_id} ({a.planet_type}): "
            f"{a.export_m3:,.0f} m3 waiting to export"
            for a in report.extraction_alerts
        ]
        blocks.append("EXTRACTION PADS >= 80% FULL\n" + "\n".join(alert_lines))

    return "\n\n".join(blocks)
