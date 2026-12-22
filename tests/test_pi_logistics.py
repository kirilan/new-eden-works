"""Tests for planetary launchpad audit (`--pads`), refill planner (`--refill`), and `pi-logistics` skill."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from newedenworks import agent, registry
from newedenworks.planetary import colonies, logistics


def _mini_doc() -> dict:
    """Minimal SDE-shaped planetary_industry document for unit tests."""
    return {
        "structures": {
            "2544": {"name": "Barren Launchpad", "role": "launchpad"},
            "2543": {"name": "Gas Launchpad", "role": "launchpad"},
            "2562": {"name": "Barren Storage Facility", "role": "storage_facility"},
            "2474": {"name": "Barren Advanced Industry Facility", "role": "processor_advanced"},
            "2475": {"name": "Barren High-Tech Production Plant", "role": "processor_high_tech"},
        },
        "commodities": {
            "3645": {"name": "Water", "tier": 1},
            "9828": {"name": "Silicon", "tier": 1},
            "2328": {"name": "Water-Cooled CPU", "tier": 2},
            "9840": {"name": "Transmitter", "tier": 2},
            "3828": {"name": "Construction Blocks", "tier": 2},
            "9842": {"name": "Miniature Electronics", "tier": 2},
            "3725": {"name": "Livestock", "tier": 2},
            "3775": {"name": "Viral Agent", "tier": 2},
            "9834": {"name": "Guidance Systems", "tier": 3},
            "2351": {"name": "Smartfab Units", "tier": 3},
            "28974": {"name": "Vaccines", "tier": 3},
            "2875": {"name": "Sterile Conduits", "tier": 4},
        },
        "schematics": {
            "101": {"name": "Guidance Systems", "cycle": 3600, "in": {"2328": 10, "9840": 10}, "out": {"9834": 3}},
            "102": {"name": "Smartfab Units", "cycle": 3600, "in": {"3828": 10, "9842": 10}, "out": {"2351": 3}},
            "103": {"name": "Vaccines", "cycle": 3600, "in": {"3725": 10, "3775": 10}, "out": {"28974": 3}},
            "113": {"name": "Sterile Conduits", "cycle": 3600, "in": {"2351": 6, "28974": 6, "3645": 40}, "out": {"2875": 1}},
        },
    }


def _p3_colony(char_id: int, char_name: str, planet_id: int, contents_per_lp: list[tuple[tuple[int, int], ...]]) -> colonies.Colony:
    """Build a 3-LP + 15-Adv Guidance Systems colony (5 facs per LP)."""
    storage = []
    facs = []
    routes = []
    fid = 1000
    for idx, cont in enumerate(contents_per_lp):
        lpid = 100 + idx
        storage.append(colonies.StoragePin(lpid, 2544, cont))
        for _ in range(5):
            fid += 1
            facs.append(colonies.Facility(fid, 2474, 101, "2026-12-12T10:00:00Z"))
            routes.append(colonies.Route(lpid, fid, 2328, 10))
            routes.append(colonies.Route(lpid, fid, 9840, 10))
            routes.append(colonies.Route(fid, lpid, 9834, 3))
    layout = colonies.Layout(planet_id, (), tuple(facs), (2544, 2544, 2544), 18, tuple(storage), tuple(routes))
    return colonies.Colony(char_id, char_name, planet_id, "barren", 30000001, char_id, 4, 18, "2026-12-12T10:00:00Z", layout)


def _sterile_conduits_colony(char_id: int, char_name: str, planet_id: int,
                             lpa_cont: tuple[tuple[int, int], ...],
                             lpb_cont: tuple[tuple[int, int], ...]) -> colonies.Colony:
    """Build a single-planet P2->P4 Sterile Conduits colony (12 Adv + 3 HT + 2 LP, 40/80 Water split)."""
    lpa, lpb = 201, 202
    storage = (colonies.StoragePin(lpa, 2544, lpa_cont), colonies.StoragePin(lpb, 2544, lpb_cont))
    facs = []
    routes = []
    fid = 2000
    # 6 Smartfab on LP-A
    for _ in range(6):
        fid += 1
        facs.append(colonies.Facility(fid, 2474, 102, "2026-12-12T10:00:00Z"))
        routes.append(colonies.Route(lpa, fid, 3828, 10))
        routes.append(colonies.Route(lpa, fid, 9842, 10))
        routes.append(colonies.Route(fid, lpa, 2351, 3))
    # 6 Vaccines on LP-B
    for _ in range(6):
        fid += 1
        facs.append(colonies.Facility(fid, 2474, 103, "2026-12-12T10:00:00Z"))
        routes.append(colonies.Route(lpb, fid, 3725, 10))
        routes.append(colonies.Route(lpb, fid, 3775, 10))
        routes.append(colonies.Route(fid, lpb, 28974, 3))
    # 3 HT Plants: HT1 Water from LP-A -> out LP-A; HT2 Water from LP-B -> out LP-A; HT3 Water from LP-B -> out LP-B
    for water_lp, out_lp in [(lpa, lpa), (lpb, lpa), (lpb, lpb)]:
        fid += 1
        facs.append(colonies.Facility(fid, 2475, 113, "2026-12-12T10:00:00Z"))
        routes.append(colonies.Route(lpa, fid, 2351, 6))
        routes.append(colonies.Route(lpb, fid, 28974, 6))
        routes.append(colonies.Route(water_lp, fid, 3645, 40))
        routes.append(colonies.Route(fid, out_lp, 2875, 1))
    layout = colonies.Layout(planet_id, (), tuple(facs), (2544, 2544), 17, storage, tuple(routes))
    return colonies.Colony(char_id, char_name, planet_id, "barren", 30000001, char_id, 4, 17, "2026-12-12T10:00:00Z", layout)


class PiLogisticsTests(unittest.TestCase):
    def setUp(self):
        self.doc = _mini_doc()
        self.names = {30000001: "SYS-TEST"}

    def test_p3_pad_audit_ok_empty_and_wrong_item(self):
        col = _p3_colony(1, "Pilot A", 40001, [
            ((2328, 6000), (9840, 6000)),        # 120h OK
            (),                                   # EMPTY
            ((2328, 6000), (3645, 500)),          # WRONG_ITEM (Water in Guidance LP)
        ])
        audit = logistics.analyze_colony(col, self.doc, self.names)
        self.assertEqual(audit.kind, "factory")
        self.assertEqual(audit.products, ("Guidance Systems",))
        self.assertEqual(audit.pads[0].status, "OK")
        self.assertEqual(audit.pads[0].runway_hours, 120.0)
        self.assertEqual(audit.pads[1].status, "EMPTY")
        self.assertEqual(audit.pads[1].runway_hours, 0.0)
        self.assertEqual(audit.pads[2].status, "WRONG_ITEM")
        self.assertIn(3645, audit.pads[2].unexpected)
        self.assertEqual(len(audit.warnings), 2)

    def test_sterile_conduits_intermediates_and_95h_refill(self):
        c1 = _sterile_conduits_colony(
            2, "Pilot B", 40010,
            ((3828, 5700), (9842, 5700), (3645, 3800)),
            ((3725, 5700), (3775, 5700), (3645, 7600)),
        )
        c2 = _sterile_conduits_colony(
            2, "Pilot B", 40011,
            ((3828, 5700), (9842, 5700), (3645, 3800)),
            ((3725, 5700), (3775, 5700), (3645, 7600)),
        )
        c3 = _sterile_conduits_colony(
            2, "Pilot B", 40012,
            ((3828, 5700), (9842, 5700), (3645, 3800)),
            ((3725, 5700), (3775, 5700), (3645, 7600)),
        )
        audits = [logistics.analyze_colony(c, self.doc, self.names) for c in (c1, c2, c3)]
        for a in audits:
            self.assertEqual(a.products, ("Sterile Conduits",))
            # Smartfab (2351) and Vaccines (28974) are internal intermediates, not external inputs.
            self.assertNotIn(2351, a.pads[0].in_rates_hr)
            self.assertNotIn(28974, a.pads[1].in_rates_hr)
            self.assertEqual(a.pads[0].status, "OK")
            self.assertEqual(a.pads[1].status, "OK")
            self.assertAlmostEqual(a.min_runway_hours, 95.0, places=1)

        report = logistics.plan_refill(audits, self.doc, hold_m3=58_500.0)
        self.assertEqual(len(report.colony_plans), 3)
        # Auto-fit picks 95h so LP-B (9,994 m3) stays <= 10,000 m3.
        self.assertEqual(report.colony_plans[0].cycle_hours, 95)
        self.assertEqual(report.colony_plans[0].pads[0].drop_m3, 9272.0)
        self.assertEqual(report.colony_plans[0].pads[1].drop_m3, 9994.0)
        # All 3 Sterile Conduits colonies pack into 1 GalH 3 Epithal undock (57,798 <= 58,500 m3).
        self.assertEqual(len(report.undocks), 1)
        self.assertEqual(report.undocks[0].load_m3, 57_798.0)
        self.assertTrue(report.undocks[0].fits_hold)
        self.assertTrue(report.undocks[0].drop_before_export_fits)

    def test_p3_undock_packing_and_json_render(self):
        cols = [
            _p3_colony(1, "Pilot A", 40001 + i, [((2328, 6000), (9840, 6000))] * 3)
            for i in range(3)
        ]
        audits = [logistics.analyze_colony(c, self.doc, self.names) for c in cols]
        report = logistics.plan_refill(audits, self.doc, hold_m3=58_500.0)
        # 3 P3 colonies (27k m3 each) -> 2 undocks (54k + 27k).
        self.assertEqual(len(report.undocks), 2)
        self.assertEqual([u.load_m3 for u in report.undocks], [54_000.0, 27_000.0])
        doc = logistics.refill_doc(report, self.names, self.doc, datetime(2026, 12, 12, tzinfo=timezone.utc), [], [], [])
        self.assertEqual(doc["summary"]["factory_colonies"], 3)
        self.assertEqual(doc["summary"]["undocks"], 2)
        txt = logistics.render_refill(report, self.names, self.doc)
        self.assertIn("Undock #1", txt)
        self.assertIn("Guidance Systems", txt)

    def test_runway_is_counted_down_from_the_last_update(self):
        full = ((2328, 6000), (9840, 6000))            # 120 h, reported 2026-12-12T10:00Z
        col = _p3_colony(1, "Pilot A", 40001, [full, full, ()])
        for now, hours, status in ((datetime(2026, 12, 14, 10, tzinfo=timezone.utc), 72.0, "OK"),
                                   (datetime(2026, 12, 17, 0, tzinfo=timezone.utc), 10.0, "LOW"),
                                   (datetime(2026, 12, 18, 0, tzinfo=timezone.utc), 0.0, "DRY")):
            pad = logistics.analyze_colony(col, self.doc, self.names, now).pads[0]
            self.assertEqual((hours, status, 120.0), (pad.runway_hours, pad.status, pad.runway_at_update_hours))
        audit = logistics.analyze_colony(col, self.doc, self.names, datetime(2026, 12, 18, tzinfo=timezone.utc))
        self.assertEqual("EMPTY", audit.pads[2].status)       # what ESI itself reported stays EMPTY
        self.assertEqual(134.0, audit.hours_since_update)
        self.assertTrue(any(w.startswith("LP-1, LP-2: should have run dry") for w in audit.warnings))
        text = logistics.render_pads([audit], self.names, self.doc)
        self.assertIn("0h (DRY)", text)
        self.assertIn("estimated now", text)

    def test_extracted_material_is_not_an_import(self):
        # Extractor -> pad -> basic factory -> pad: the raw material passes the pad but nobody hauls it in.
        self.doc["schematics"]["1"] = {"name": "Silicon", "cycle": 1800, "in": {"2307": 3000}, "out": {"9828": 20}}
        self.doc["resources"] = {"2307": {"name": "Felsic Magma"}}
        layout = colonies.Layout(
            40100, (colonies.Extractor(1, 3060, 2307, 1000, 3600, 5, "2026-12-14T00:00:00Z"),),
            (colonies.Facility(2, 2470, 1, "2026-12-12T10:00:00Z"),), (2544,), 3,
            (colonies.StoragePin(3, 2544, ((9828, 45_000),)),),
            (colonies.Route(1, 3, 2307, 1000), colonies.Route(3, 2, 2307, 3000), colonies.Route(2, 3, 9828, 20)))
        col = colonies.Colony(1, "Pilot A", 40100, "lava", 30000001, 1, 4, 3, "2026-12-12T10:00:00Z", layout)
        audit = logistics.analyze_colony(col, self.doc, self.names, datetime(2026, 12, 13, tzinfo=timezone.utc))
        self.assertEqual(("extraction", {}, "FULL", {9828: 45_000}),
                         (audit.kind, audit.pads[0].in_rates_hr, audit.pads[0].status, audit.export_items))
        self.assertIsNone(logistics.plan_colony_refill(audit, self.doc))
        self.assertEqual((), audit.warnings)
        late = logistics.analyze_colony(col, self.doc, self.names, datetime(2026, 12, 15, tzinfo=timezone.utc))
        self.assertIn("1 of 1 extractor(s) have expired", late.warnings[0])

    def test_pi_logistics_skill_discovered(self):
        names = [s.name for s in agent.skills(registry.current())]
        self.assertIn("pi-logistics", names)


if __name__ == "__main__":
    unittest.main()
