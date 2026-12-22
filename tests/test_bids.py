"""`bids`: the advice rules, the owned-stock and need inputs behind it, and the command end to end."""
import json
import unittest
from unittest import mock

from newedenworks import esi, operation
from newedenworks.industry import bids, production_reports as reports, production_store as store
from newedenworks.planetary import needs
from tests import test_production
from tests.test_production import FAC, line, plan, snapshot, facts, job, replay, stamp, RECIPES, INVENTION, T2, T2_BP

HUB = 1040000000009


def advise(**kw):
    base = dict(need=100, held=20, lead_need=0, ours=[], book=[dict(price=100.0, volume=5, order_id=1)], alt=200.0,
                alt_from='haul', fee_pct=0, min_saving=3)
    return bids.advise(**{**base, **kw})


class AdviceTests(unittest.TestCase):
    def test_missing_bid_is_placed_one_tick_over_the_best(self):
        row = advise()
        self.assertEqual(('place', 80, 100.1), (row['action'], row['quantity'], row['bid']))
        self.assertAlmostEqual(49.95, row['saving_pct'])

    def test_top_bid_of_the_right_size_is_left_alone(self):
        self.assertEqual('ok', advise(ours=[dict(price=101.0, volume=80)])['action'])

    def test_top_bid_that_is_too_small_gets_a_second_order_at_our_price(self):
        row = advise(ours=[dict(price=101.0, volume=30)])
        self.assertEqual(('add', 50, 101.0), (row['action'], row['quantity'], row['bid']))

    def test_outbid_is_raised_and_topped_up(self):
        self.assertEqual('raise', advise(ours=[dict(price=99.0, volume=80)])['action'])
        row = advise(ours=[dict(price=99.0, volume=30)])
        self.assertEqual(('raise + add', 50, 100.1), (row['action'], row['quantity'], row['bid']))

    def test_equal_price_is_not_outbid(self):
        self.assertEqual('ok', advise(ours=[dict(price=100.0, volume=80)])['action'])

    def test_fee_counts_against_the_saving(self):
        self.assertEqual('place', advise(alt=104.0)['action'])
        self.assertEqual('buy', advise(alt=104.0, fee_pct=2)['action'])
        self.assertEqual('review', advise(alt=104.0, fee_pct=2, ours=[dict(price=101.0, volume=80)])['action'])

    def test_unknown_stock_or_book_is_never_a_recommendation(self):
        self.assertEqual('refresh', advise(held=None)['action'])
        self.assertEqual('refresh', advise(book=None)['action'])
        self.assertEqual('no price', advise(alt=None)['action'])

    def test_covered_need_wants_no_order(self):
        self.assertEqual('enough', advise(held=100)['action'])
        self.assertEqual('covered', advise(held=100, ours=[dict(price=1.0, volume=1)])['action'])

    def test_open_bids_do_not_reduce_what_must_be_bought_now(self):
        self.assertEqual(30, advise(lead_need=50, ours=[dict(price=101.0, volume=80)])['buy_now'])

    def test_empty_buy_side_uses_the_source_hub_bid(self):
        self.assertEqual(90.0, advise(book=[], fallback_bid=90.0)['bid'])
        self.assertEqual('no price', advise(book=[])['action'])

    def test_ticks_keep_four_significant_digits(self):
        for price, above in ((5107, 5108), (9783, 9784), (10490, 10500), (463600, 463700), (999900, 1000000),
                             (912.1, 912.2), (1631000, 1632000), (0.05, .06), (10495, 10500)):
            self.assertEqual(above, bids.tick_above(price), price)

    def test_partial_book_is_not_the_cheaper_way_to_buy(self):
        part = dict(filled=1, complete=False, landed_cost=1.0)
        full = dict(filled=10, complete=True, landed_cost=50.0)
        self.assertEqual((5.0, 'haul'), bids.alternative(part, full))
        self.assertEqual((1.0, 'local'), bids.alternative(part, None))
        self.assertEqual((None, None), bids.alternative(None, dict(filled=0, complete=False, landed_cost=0)))


class HubStockTests(unittest.TestCase):
    def forecast(self, at_hub, *, local=HUB, usage=None, facilities=(FAC,)):
        snap = snapshot(10)
        snap.assets.append(dict(root=HUB, type_id=34, quantity=at_hub, owner='char:2', usable=True))
        return reports.forecast(snap, usage or {(FAC, 34): 70}, days=14, history_days=7, lead_days=2,
                                facilities=set(facilities), local=local)['items']

    def test_stock_at_the_local_hub_is_not_bought_again(self):
        row = self.forecast(100)[0]                       # needs 140, holds 10 on site
        self.assertEqual((30, 100, 100, 140), (row['buy'], row['held_at_hub'], row['move_from_hub'], row['need']))
        self.assertEqual(0, row['bridge_buy'])
        # On site it still runs out on day 2; a purchase is only due once the hub stock is gone too.
        self.assertEqual('2030-01-05T08:00:00Z', row['depletion'])
        self.assertGreater(row['order_by'], row['depletion'])

    def test_without_a_local_hub_nothing_changes(self):
        row = self.forecast(100, local=None)[0]
        self.assertEqual((130, 0, 0), (row['buy'], row['held_at_hub'], row['move_from_hub']))

    def test_hub_stock_is_allocated_once_across_facilities(self):
        rows = self.forecast(100, usage={(FAC, 34): 50, (FAC + 1, 34): 50}, facilities=(FAC, FAC + 1))
        self.assertEqual(100, sum(r['move_from_hub'] for r in rows))
        self.assertEqual(200 - 10 - 100, sum(r['buy'] for r in rows))


class PausedLineTests(unittest.TestCase):
    def test_a_paused_line_is_not_future_use(self):
        f = facts(jobs=[job(1, 1, blueprint_type=T2_BP, product=T2, runs=2, start=stamp(1), end=stamp(2))])
        used = lambda skip: reports.historical_use(f, replay(f), RECIPES, INVENTION, {f.jobs[0]['facility_id']}, '2000', skip)
        self.assertTrue(used(frozenset()))
        self.assertFalse(used({T2_BP}))


class NeedsTests(unittest.TestCase):
    def test_refills_due_counts_whole_loads(self):
        self.assertEqual(3, needs.refills_due(0, 120, 336))
        self.assertEqual(2, needs.refills_due(120, 120, 336))
        self.assertEqual(0, needs.refills_due(400, 120, 336))
        self.assertEqual(1, needs.refills_due(0, 120, 120))


class PagedReadTests(unittest.TestCase):
    def read(self, workers, fail=None, pages=5):
        client = esi.Esi('test')

        def get_meta(path, token=None):
            n = int(path.rsplit('=', 1)[1])
            if n == fail:
                raise esi.EsiError('HTTP 504')
            return [n * 10, n * 10 + 1], esi.Meta(last_modified=1000.0 - n, expires=2000.0, pages=pages)
        with mock.patch.object(client, 'get_meta', side_effect=get_meta) as calls:
            rows, meta = client.get_all_meta('/x', workers=workers)
        return rows, meta.last_modified, calls.call_count

    def test_parallel_pages_equal_sequential_pages(self):
        for pages in (1, 2, 3, 5):
            self.assertEqual(self.read(1, pages=pages), self.read(4, pages=pages))

    def test_one_failed_page_fails_the_read(self):
        with self.assertRaises(esi.EsiError):
            self.read(4, fail=4)


class BidsCliTests(unittest.TestCase):
    """The real command against the fake ESI: a second hub next to the site, Jita as the source."""
    setUp_live = test_production.LiveCliTests.setUp

    def setUp(self):
        self.setUp_live()
        f = self.f
        self.op = operation.parse({'default_site': 'example', 'sites': {'example': {
            'owner': 'personal', 'facility': 'f', 'characters': ['Ada'], 'seller': 'Ada', 'hub': 'local'}},
            'hubs': {'local': {'label': 'Local market', 'location_id': HUB, 'region_id': 10000002, 'reader': 'Ada'}},
            'facilities': {'f': {'location_id': FAC, 'system': str(f.SYSTEM_FORGE)}}})
        patch = mock.patch('newedenworks.operation.load', return_value=self.op)
        patch.start(); self.addCleanup(patch.stop)
        self.book = [dict(order_id=1, type_id=f.BUILD_GOO, is_buy_order=True, price=2.0, volume_remain=50, location_id=HUB)]
        meta = esi.Meta(last_modified=1000.0, expires=None, pages=1)
        patch = mock.patch('newedenworks.market.structure_book', side_effect=lambda *a, **k: (self.book, meta))
        patch.start(); self.addCleanup(patch.stop)
        self.env.server.get(f'/universe/types/{f.BUILD_GOO}',
                            doc={'name': 'Raw input', 'packaged_volume': 1, 'volume': 1, 'group_id': 1})
        doc = plan([dict(line(), materials={str(f.BUILD_GOO): 100}, start=f.iso(-60),
                         installer_id=f.ADA.character_id, blueprint_type_id=930030, product_id=f.BUILD_CELL)])
        doc['start'] = f.iso(-60)
        store.save_round(self.conn, doc)

    def assets(self, quantity):
        f = self.f
        self.env.server.get(f'/characters/{f.ADA.character_id}/assets', token=f.ADA.token, headers=self.headers, doc=[
            dict(item_id=1001, type_id=f.BUILD_GOO, location_id=HUB, location_flag='Hangar', quantity=quantity)])

    def orders(self, *rows):
        f = self.f
        self.env.server.get(f'/characters/{f.ADA.character_id}/orders', token=f.ADA.token, headers=self.headers, doc=[
            dict(type_id=f.BUILD_GOO, is_buy_order=True, location_id=HUB, **row) for row in rows])

    def row(self, *args):
        code, out, err = self.env.run(['bids', '--no-planetary', '--broker-pct', '0', '--json', *args])
        self.assertEqual(0, code, err)
        self.doc = json.loads(out)
        return next(r for r in self.doc['items'] if r['type_id'] == self.f.BUILD_GOO)

    def test_missing_bid_nets_stock_held_at_the_hub(self):
        self.assets(40)
        row = self.row()
        self.assertEqual(('place', 60, 2.01, 40), (row['action'], row['quantity'], row['bid'], row['held']))
        self.assertEqual(('haul', 5.0), (row['buy_from'], row['buy_outright']))

    def test_own_order_is_not_a_competitor(self):
        self.assets(0)
        self.book.append(dict(order_id=77, type_id=self.f.BUILD_GOO, is_buy_order=True, price=3.0, volume_remain=100, location_id=HUB))
        self.orders(dict(order_id=77, price=3.0, volume_remain=100))
        row = self.row()
        self.assertEqual(('ok', 2.0, 100), (row['action'], row['best_other'], row['bidding']))

    def test_an_order_elsewhere_is_not_a_bid_here(self):
        self.orders(dict(order_id=78, price=3.0, volume_remain=100))
        self.env.server.get(f'/characters/{self.f.ADA.character_id}/orders', token=self.f.ADA.token, headers=self.headers,
                            doc=[dict(order_id=78, type_id=self.f.BUILD_GOO, is_buy_order=True, price=3.0,
                                      volume_remain=100, location_id=self.f.STATION_JITA)])
        self.assertEqual('place', self.row()['action'])

    def test_text_report_and_same_hub_refusal(self):
        code, out, err = self.env.run(['bids', '--no-planetary', '--broker-pct', '0'])
        self.assertEqual(0, code, err)
        self.assertIn('Buy orders at local', out)
        self.assertIn('Buy now', out)
        code, _, err = self.env.run(['bids', '--hub', 'jita'])
        self.assertNotEqual(0, code)
        self.assertIn('same market', err)


if __name__ == '__main__':
    unittest.main()
