# pi-logistics: this operation's rules

<!-- Copy this file to the path printed by `neworks operation playbook pi-logistics --path`
     and replace the placeholders with your own operation's details. -->

## Roster & roles

- **Factory characters:** Character A (GalH 3, 58,500 m3 hold), Character B (GalH 3, 58,500 m3 hold)
- **Local hub pool holder:** Holder Char (holds incoming couriers, runs local buy orders, hands out shares)
- **Trade hub buyer/seller:** Hub Char (buys Multibuy at trade hub, posts inbound couriers, lists outbound goods)

## Systems & colonies

- **Factory system:** `SYSTEM-1` (0% POCO tax, 0 jumps from staging structure)
- **Extraction system (if any):** `SYSTEM-2` (export when pads hit >= 80% full)
- **Templates folder (if kept locally):** `local/industry/pi-templates/`

## Freight & market rules

- **Inbound courier:** `Hub -> Staging` — max `350,000 m3` per contract, no containers/plastic wrap.
- **Outbound courier:** `Staging -> Hub` — max `140,000 m3` per contract, no containers/plastic wrap.
- **Local-first buys:** list inputs bought via standing local bids (e.g., Water, bulky P2s) and their fallback sell threshold.
- **Local-first sells:** list finished outputs sold locally before shipping overflow to the main hub.
- **Restock cadence:** order next inbound shipment ~2 days before the hangar buffer runs out.
