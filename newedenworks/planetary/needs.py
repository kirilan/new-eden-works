"""What the factory colonies will still import over a horizon: the `planetary.factory_inputs` hook.

`bids` (industry plugin) sizes standing buy orders with it. Quantities are whole refills, because that is
how a launchpad is loaded: every refill due before the horizon counts in full."""

from __future__ import annotations

import math
from concurrent.futures import ThreadPoolExecutor

from .. import esi as esi_mod, sso
from . import colonies as cmd_colonies, logistics


def refills_due(runway_hours: float | None, cycle_hours: float, hours: float) -> int:
    """Refills falling due within `hours` for a colony with this much runway left."""
    return max(0, math.ceil((hours - (runway_hours or 0.0)) / cycle_hours - 1e-9)) if cycle_hours > 0 else 0


def factory_inputs(client: esi_mod.Esi, character_ids, *, days: float, lead_days: float = 0.0) -> dict:
    """Inputs the named characters' factory colonies need imported within `days`.

    Returns `items` ({type id: need, lead_need, daily_use}), the number of `colonies`, how many
    are estimated `dry`, and `warnings`. A character that cannot be read is a warning, never a zero."""
    document = cmd_colonies._document()
    warnings: list[str] = []
    found, tokens = [], []
    for cid in character_ids:       # tokens one at a time: a refresh rewrites the token store
        try:
            tok = sso.get_access_token(int(cid))
        except (RuntimeError, KeyError, OSError) as err:
            warnings.append(f"{cid}: {err}; their colonies are not counted")
            continue
        if sso.has_scope(tok, cmd_colonies.SCOPE):
            tokens.append(tok)
        else:
            warnings.append(f"{tok.get('character_name') or cid}: no {cmd_colonies.FEATURE} consent; "
                            f"their colonies are not counted")

    def read(tok):
        try:
            return cmd_colonies.character_colonies(client, tok, detail=True)
        except (esi_mod.EsiError, RuntimeError) as err:
            return f"{tok.get('character_name')}: colonies unavailable ({err}); their colonies are not counted"

    if tokens:
        with ThreadPoolExecutor(max_workers=min(6, len(tokens))) as pool:
            for report in pool.map(read, tokens):
                if isinstance(report, str):
                    warnings.append(report)
                else:
                    warnings += report.warnings
                    found += report.colonies
    now = client.now()
    items: dict[int, dict] = {}
    colonies = dry = 0
    for colony in found:
        audit = logistics.analyze_colony(colony, document, {}, now)
        plan = logistics.plan_colony_refill(audit, document)
        if plan is None:
            continue
        colonies += 1
        dry += any(p.status in ("DRY", "EMPTY") for p in audit.pads)
        runway = audit.min_runway_hours
        within = refills_due(runway, plan.cycle_hours, days * 24)
        soon = refills_due(runway, plan.cycle_hours, lead_days * 24)
        for tid, qty in plan.total_in.items():
            row = items.setdefault(tid, dict(need=0, lead_need=0, daily_use=0.0))
            row["need"] += qty * within
            row["lead_need"] += qty * soon
            row["daily_use"] += qty * 24.0 / plan.cycle_hours
    return dict(items=items, colonies=colonies, dry=dry, warnings=warnings)
