"""`bids`: which standing buy orders a site is missing at its local market, and which need attention.

One table per input the site consumes (its own jobs, plus what the factory colonies import when the
planetary plugin is loaded): what the horizon needs, what is owned, what is already bid for, and
whether bidding beats buying outright. It reads and advises; it never places or changes an order.

The decision itself (`advise`) is a pure function over plain numbers, so its rules can be tested
without ESI."""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import contextlib
import json
import math

from .. import esi, market, registry, render, sso, universe
from ..ledger import ledger_query
from . import cmd_production, production, production_data, production_reports as reports

HELP = ('standing buy orders at the site\'s local market: missing, too small, outbid, or not worth it, '
        'sized from the forecast and priced against buying outright')

MIN_SAVING_PCT = 3.0
# An open bid within this share of the gap is big enough: topping it up is not worth another order.
CLOSE_ENOUGH = 0.05
# A bid this far under what the region actually paid probably does not fill soon.
LOW_BID_PCT = 15.0
HISTORY_DAYS = 30

ORDER = ('place', 'raise', 'raise + add', 'add', 'buy', 'review', 'refresh', 'no price', 'ok', 'covered', 'enough')


def configure(p):
    p.add_argument('--site', metavar='NAME', help='site of the operation file (default: its default site)')
    p.add_argument('--hub', help="market to bid at (default: the site's hub)")
    p.add_argument('--input-hub', default='jita', help='market a purchase would otherwise be hauled from (default jita)')
    p.add_argument('--days', type=float, default=14, metavar='N', help='days of use to cover (default 14)')
    p.add_argument('--history-days', type=float, default=7, metavar='N',
                   help='days of recent jobs the use per day is measured from (default 7)')
    p.add_argument('--lead-days', type=float, default=2, metavar='N',
                   help='what is needed within N days is listed as buy now: a bid may not fill in time (default 2)')
    cmd_production.add_skip(p)
    p.add_argument('--min-saving', type=float, default=MIN_SAVING_PCT, metavar='PCT',
                   help=f'least saving against buying outright that is worth a bid (default {MIN_SAVING_PCT:g})')
    p.add_argument('--buyer', metavar='CHAR', help="who places the orders, for the broker fee (default: the site's seller)")
    p.add_argument('--broker-pct', type=float, metavar='PCT',
                   help='total fee for placing an order there, percent; default: worked out by the trade plugin, else 0 with a warning')
    p.add_argument('--no-planetary', action='store_true', help='leave out what the factory colonies import')
    p.add_argument('--all', action='store_true', help='also list inputs that need no order')
    p.add_argument('--json', action='store_true', help='machine-readable output (every input)')


def tick_above(price: float) -> float:
    """The next valid price over `price`: EVE prices carry at most four significant digits."""
    step = max(0.01, 10 ** (math.floor(math.log10(price)) - 3)) if price > 0 else 0.01
    # Whole steps, so a price that is itself off the grid still lands on it.
    return round((math.floor(price / step + 1e-6) + 1) * step, 2)


def alternative(local: dict | None, remote: dict | None) -> tuple[float | None, str | None]:
    """(ISK per unit, 'local' or 'haul') of the cheapest way to buy the quantity outright today.

    A book that cannot fill the quantity is only used when no other can: its average is a price for
    part of it."""
    offers = []
    for where, quote in (('local', local), ('haul', remote)):
        if quote and quote.get('filled') and quote.get('landed_cost') is not None:
            offers.append((not quote['complete'], quote['landed_cost'] / quote['filled'], where))
    if not offers:
        return None, None
    _, unit, where = min(offers)
    return unit, where


def advise(*, need: float, held: float | None, lead_need: float, ours: list[dict], book: list[dict] | None,
           alt: float | None, alt_from: str | None, fee_pct: float, min_saving: float,
           fallback_bid: float | None = None) -> dict:
    """What to do about one input's bid.

    `ours` are our open buy orders there (`price`, `volume`), `book` everybody else's buy side, best first
    (None: not read), `alt` the unit cost of buying outright. `fallback_bid` prices a bid where nobody
    else has one."""
    bidding = sum(o['volume'] for o in ours)
    our_price = max((o['price'] for o in ours), default=None)
    row = dict(gap=None, bidding=bidding, our_price=our_price, best_other=None, bid=None, quantity=0,
               saving_pct=None, saving_isk=None, buy_now=None)
    if held is None:
        return dict(row, action='refresh')
    gap = max(0, math.ceil(need - held))
    row.update(gap=gap, buy_now=max(0, math.ceil(lead_need - held)))
    if not gap:
        return dict(row, action='covered' if bidding else 'enough')
    if book is None:
        return dict(row, action='refresh')
    best = book[0]['price'] if book else None
    outbid = our_price is not None and best is not None and best > our_price
    if our_price is not None and not outbid:
        bid = our_price
    elif best is not None:
        bid = tick_above(best)
    else:
        bid = fallback_bid
    row.update(best_other=best, bid=bid)
    if bid is None or alt is None:
        return dict(row, action='no price', quantity=max(0, gap - bidding))
    saving = 1 - bid * (1 + fee_pct / 100) / alt
    row.update(saving_pct=saving * 100, saving_isk=saving * alt * gap)
    if saving * 100 < min_saving:
        return dict(row, action='review' if bidding else 'buy', quantity=gap, buy_from=alt_from)
    short = gap - bidding
    small = short > gap * CLOSE_ENOUGH
    action = ('place' if not bidding else 'raise + add' if outbid and small else 'raise' if outbid
              else 'add' if small else 'ok')
    return dict(row, action=action, quantity=short if action in ('place', 'add', 'raise + add') else 0)


def _history(client, region_id, type_ids):
    """{type id: HistoryStats or None}; a type whose history could not be read is left out."""
    def one(tid):
        try:
            return tid, market.history_stats(client, region_id, tid, HISTORY_DAYS, client.now().timestamp()), True
        except (esi.EsiError, RuntimeError):
            return tid, None, False
    with ThreadPoolExecutor(max_workers=8) as pool:
        return {tid: stats for tid, stats, ok in pool.map(one, type_ids) if ok}


def _fee(client, args, site, location):
    """(percent, warning or None) an order placed there costs the buyer."""
    if args.broker_pct is not None:
        return args.broker_pct, None
    terms = registry.current().hook('trade.seller_terms')
    fee = terms(client, args.buyer or site.seller, location)[2] if terms else None
    if fee is None:
        return 0.0, 'the fee for placing an order there is unknown and counted as 0; pass --broker-pct'
    return fee, None


def report(client, conn, op, site, args) -> dict:
    hub = args.hub or site.hub
    if not hub:
        raise RuntimeError('this site has no local market: set its hub in the operation file, or pass --hub')
    if hub == args.input_hub:
        raise RuntimeError('--hub and --input-hub are the same market: there is nothing to compare a bid with')
    place = market.get_hub(hub)
    snap = production_data.read_site(client, site, market_characters=(site.seller,) if site.seller else (),
                                     with_orders=True)
    skip = cmd_production.skipped_products(client, op, args.skip)
    supply, _ = cmd_production.supply_forecast(conn, client, op, site, snap, days=args.days,
                                               history_days=args.history_days, lead_days=args.lead_days,
                                               hub=hub, input_hub=args.input_hub, skip=skip)
    warnings, assumptions = list(supply['warnings']), []
    needs: dict[int, dict] = {}

    def add(tid, need, lead_need, daily, source):
        row = needs.setdefault(tid, dict(need=0, lead_need=0, daily_use=0.0, sources=[]))
        row['need'] += need
        row['lead_need'] += lead_need
        row['daily_use'] += daily
        if source not in row['sources']:
            row['sources'].append(source)

    for r in supply['items']:
        add(r['type_id'], r['need'], r['lead_need'], r['daily_use'], 'industry')
    colonies = None
    factory_inputs = None if args.no_planetary else registry.current().hook('planetary.factory_inputs')
    if factory_inputs:
        members = [sso.resolve_character(n) for n in site.characters or site.readers]
        try:
            colonies = factory_inputs(client, members, days=args.days, lead_days=args.lead_days)
        except (esi.EsiError, RuntimeError) as err:
            warnings.append(f'planetary inputs left out: {err}')
        else:
            warnings += colonies['warnings']
            for tid, r in colonies['items'].items():
                add(tid, r['need'], r['lead_need'], r['daily_use'], 'planetary')
            if colonies['dry']:
                warnings.append(f"{colonies['dry']} of {colonies['colonies']} factory colonies should have run dry by now "
                                f"(estimated from their last update): see colonies --pads")
            assumptions.append('Planetary needs are whole refills falling due within the horizon, from the estimated runway.')

    # Owned stock counts wherever the site works or the market is; anything further away needs a trip.
    # `forecast` nulls `held` when assets are missing or older than an install: the same doubt holds here.
    places = {op.facility(k).location_id for k in site.facility_keys()} | {place.station_id}
    held = Counter()
    for a in snap.assets:
        if a['root'] in places:
            held[a['type_id']] += max(0, a.get('quantity', 0))
    unsure = {r['type_id'] for r in supply['items'] if r['held'] is None}
    sure = snap.complete('assets')

    short = [t for t, r in needs.items() if r['need'] > held[t]]
    local = market.depths(client, short, market.hub_scope(hub)) if short else {}
    remote = market.depths(client, short, market.hub_scope(args.input_hub)) if short else {}
    infos = universe.type_info(client, short) if short else {}
    history = _history(client, place.region_id, short)
    route = op.freight.get(site.freight_in) if site.freight_in else None
    if short and route is None:
        warnings.append(f'the site has no inbound freight route: {args.input_hub} prices are without freight')
    fee, note = _fee(client, args, site, place.station_id)
    if note:
        warnings.append(note)
    if not snap.complete('orders'):
        warnings.append('open orders could not all be read: a bid that exists may be reported as missing')

    rows = []
    for tid, r in needs.items():
        known = sure and tid not in unsure
        gap = max(0, math.ceil(r['need'] - held[tid]))
        quotes = {}
        for where, source, books, freight in (('local', hub, local, None), ('haul', args.input_hub, remote, route)):
            if gap and tid in books:
                volume = infos[tid].packaged_volume if tid in infos else None
                try:
                    quotes[where] = reports.quote_purchase(client, tid, gap, source, freight=freight, volume=volume,
                                                           book=books[tid])
                except (esi.EsiError, RuntimeError) as err:
                    warnings.append(f'{source} book of {tid}: {err}')
        bids = [dict(price=o['price'], volume=o.get('volume_remain') or 0, order_id=o.get('order_id'))
                for o in cmd_production.open_bids(snap, tid, place.station_id)]
        mine = {b['order_id'] for b in bids}

        def buyers(books):
            entry = books.get(tid)
            return None if entry is None or isinstance(entry, Exception) else entry[0]['buy']
        others = buyers(local)
        others = None if others is None else [b for b in others if b['order_id'] not in mine]
        alt, alt_from = alternative(quotes.get('local'), quotes.get('haul'))
        far = buyers(remote)
        stats = history.get(tid)
        row = dict(type_id=tid, sources=r['sources'], need=math.ceil(r['need']), held=held[tid] if known else None,
                   daily_use=r['daily_use'], days_held=held[tid] / r['daily_use'] if known and r['daily_use'] else None,
                   buy_outright=alt, buy_from=alt_from,
                   buy_outright_complete=quotes[alt_from]['complete'] if alt_from else None,
                   volume_per_day=stats.volume_per_day if stats else (0.0 if tid in history else None),
                   traded_average=stats.average_price if stats else None)
        row.update(advise(need=r['need'], held=held[tid] if known else None, lead_need=r['lead_need'], ours=bids,
                          book=others, alt=alt, alt_from=alt_from, fee_pct=fee, min_saving=args.min_saving,
                          fallback_bid=far[0]['price'] if far else None))
        notes = []
        if row['bid'] and row['traded_average'] and row['action'] in ('place', 'ok', 'raise', 'add', 'raise + add') \
                and row['bid'] < row['traded_average'] * (1 - LOW_BID_PCT / 100):
            notes.append(f"{(1 - row['bid'] / row['traded_average']) * 100:.0f}% under the regional average: may not fill")
        if row['quantity'] and row['volume_per_day'] is not None and row['quantity'] > row['volume_per_day'] * args.days:
            notes.append('more than the region trades in the horizon')
        if row['bid'] and row['best_other'] is None and not bids and row['action'] == 'place':
            notes.append(f"no other bid here: priced at {args.input_hub}'s top bid")
        if row['buy_outright_complete'] is False:
            notes.append('not enough on sale to buy the whole gap outright')
        row['notes'] = notes
        rows.append(row)
    rows.sort(key=lambda r: (ORDER.index(r['action']), -(r['saving_isk'] or 0)))
    fresh = [e[1].last_modified for e in local.values() if not isinstance(e, Exception) and e[1].last_modified]
    return dict(generated=snap.now, site=site.name, hub=hub, input_hub=args.input_hub, days=args.days,
                history_days=args.history_days, lead_days=args.lead_days, min_saving_pct=args.min_saving,
                fee_pct=fee, items=rows, paused=sorted(skip.values()),
                colonies=None if colonies is None else dict(counted=colonies['colonies'], dry=colonies['dry']),
                book_as_of=market.iso_utc(min(fresh)) if fresh else None, orders_as_of=snap.as_of('orders'),
                assets_as_of=snap.as_of('assets'), last_ledger_sync=supply['last_ledger_sync'], documents=snap.documents,
                warnings=warnings,
                assumptions=[f'Use per day is what the last {args.history_days:g} days of jobs consumed: after a heavy or '
                             'unusual week, or for a paused line, lower it (--history-days, --skip).',
                             'Owned stock is everything at the site\'s facilities and at the local market, deliveries included.',
                             'An open bid is not stock: buy_now is what the lead time needs beyond owned stock.',
                             'Savings compare the bid and its fee with the cheaper of the local sell orders and the '
                             'input hub plus freight per unit (contract minimum excluded), if the whole bid fills.',
                             *assumptions,
                             *([f"Left out as paused lines: {', '.join(sorted(skip.values()))}."] if skip else [])])


def _num(value, digits=0):
    return '-' if value is None else f'{value:,.{digits}f}'


def render_report(doc: dict, everything: bool = False) -> str:
    def isk(value):
        return '-' if value is None else f'{value:,.0f}' if abs(value) >= 1000 else render.isk(value)
    quiet = ('enough',)
    shown = [r for r in doc['items'] if everything or r['action'] not in quiet]
    out = [f"Buy orders at {doc['hub']} for {doc['days']:g} days of {doc['site']} ({doc['generated']})"]
    if shown:
        out.append(render.table(
            ['do', 'type', 'units', 'bid', 'saving', 'if filled', 'held', 'days', 'need', 'bidding', 'our price', 'best other',
             'buy outright', 'trades/day'],
            [[r['action'], r['type'], _num(r['quantity'] or None), isk(r['bid']),
              '-' if r['saving_pct'] is None else f"{r['saving_pct']:.1f}%", isk(r['saving_isk']),
              _num(r['held']), _num(r['days_held'], 1), _num(r['need']), _num(r['bidding'] or None), isk(r['our_price']),
              isk(r['best_other']), '-' if r['buy_outright'] is None else f"{isk(r['buy_outright'])} {r['buy_from']}",
              _num(r['volume_per_day'], 0)] for r in shown]))
    else:
        out.append('Nothing to do: owned stock covers every input.')
    urgent = [r for r in doc['items'] if r['buy_now']]
    if urgent:
        out.append(f"Buy now, a bid may not fill within {doc['lead_days']:g} days:\n" + '\n'.join(
            f"  {r['type']} {r['buy_now']:,}" + (f" ({isk(r['buy_outright'])} each, {r['buy_from']})" if r['buy_outright'] else '')
            for r in urgent))
    remarks = [f"  {r['type']}: {'; '.join(r['notes'])}" for r in shown if r['notes']]
    if remarks:
        out.append('Notes:\n' + '\n'.join(remarks))
    enough = [r['type'] for r in doc['items'] if r['action'] == 'enough']
    if enough and not everything:
        out.append('Stock covers: ' + ', '.join(sorted(enough)))
    foot = ['* do: place = no bid yet; add = the open bid is smaller than the gap (a new order: volume cannot be raised); '
            f"raise = outbid; buy = a bid saves under {doc['min_saving_pct']:g}%; review = the same for a bid already open",
            f"* local book {doc['book_as_of'] or 'not read'}, our orders {doc['orders_as_of'] or 'unknown'}, assets "
            f"{doc['assets_as_of'] or 'unknown'}, ledger {doc['last_ledger_sync'] or 'never synced'}; fee {doc['fee_pct']:g}%"]
    foot += ['warning: ' + w for w in doc['warnings']]
    foot += ['* ' + a for a in doc['assumptions']]
    out.append('\n'.join(foot))
    return '\n\n'.join(out)


def run(args):
    for name in ('days', 'history_days'):
        production.positive(getattr(args, name), '--' + name.replace('_', '-'))
    production.positive(args.lead_days, '--lead-days', zero=True)
    production.positive(args.min_saving, '--min-saving', zero=True)
    if args.broker_pct is not None and not 0 <= args.broker_pct <= 100:
        raise RuntimeError('--broker-pct must be 0..100')
    op, site, client = cmd_production._context(args)
    with contextlib.closing(cmd_production._read_ledger()) as conn:
        doc = report(client, conn, op, site, args)
    names = ledger_query._type_names()
    for r in doc['items']:
        r['type'] = names.get(r['type_id'], f"type {r['type_id']}")
    print(json.dumps(doc, indent=2, allow_nan=False) if args.json else render_report(doc, args.all))
