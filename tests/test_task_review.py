"""The to-do board's review: what ends a step, what a job needs, and which numbers are suggested."""

from __future__ import annotations

import types
import unittest
from unittest import mock

from newedenworks import operation
from newedenworks.industry import recipes
from newedenworks.industry.production_data import Snapshot
from newedenworks.tasks import board, cmd_tasks, review, stacks, world as world_mod
from tests.test_tasks import NOW, UTC, Store, at

ALICE, BOB, CARL = 11, 12, 13
YARD, LAB, MARKET = 1_000_000_000_001, 1_000_000_000_002, 60_000_001
ORE, CORE, WIDGET, WIDGET2, GOO = 34, 40, 100, 200, 300
WIDGET_BP, WIDGET2_BP, GOO_BP = 101, 201, 301
MASS, ADVANCED, LABS, REACTIONS = 3387, 24625, 3406, 45748
NAMES = {ORE: "Ore", CORE: "Datacore", WIDGET: "Widget I", WIDGET2: "Widget II", GOO: "Goo", WIDGET_BP: "Widget I Blueprint",
         MASS: "Mass Production", 900: "Patient Decryptor"}
MATERIALS = {
    str(WIDGET_BP): {"manufacturing": {"m": {str(ORE): 10}, "p": [WIDGET, 1], "t": 3600, "l": 300}},
    str(WIDGET2_BP): {"manufacturing": {"m": {str(ORE): 5, str(WIDGET): 1}, "p": [WIDGET2, 1], "t": 7200, "l": 10}},
    str(GOO_BP): {"reaction": {"m": {str(ORE): 100}, "p": [GOO, 200], "t": 5400, "l": 0}},
}
INVENTION = {"blueprints": {str(WIDGET_BP): {"m": {str(CORE): 2}, "p": [[WIDGET2_BP, 1, 0.3]], "t": 3600, "s": {str(LABS): 3}}},
             "decryptors": {"900": {"name": "Patient Decryptor", "runs": 2}}}


def recipe(blueprint, activity, product, units, materials, limit=0):
    return recipes.Recipe(blueprint_id=blueprint, activity=activity, product_id=product, product_qty=units, time=3600,
                          max_runs=limit, materials=materials, alternatives=(), skills={MASS: 1} if activity != "reaction" else {})


RECIPES = [recipe(WIDGET_BP, "manufacturing", WIDGET, 1, {ORE: 10}, 300),
           recipe(WIDGET2_BP, "manufacturing", WIDGET2, 1, {ORE: 5, WIDGET: 1}, 10),
           recipe(GOO_BP, "reaction", GOO, 200, {ORE: 100})]
OPERATION = operation.parse({
    "version": 1, "default_site": "home",
    "facilities": {"yard": {"system": "Jita", "label": "Jita - Big Yard", "location_id": YARD, "me_pct": 0, "te_pct": 0},
                   "lab": {"system": "Jita", "label": "Jita - Quiet Lab", "location_id": LAB, "me_pct": 0, "te_pct": 0}},
    "sites": {"home": {"owner": "personal", "facility": "yard", "characters": ["Alice Builder", "Bob Builder"],
                       "facilities": {"invention": "lab", "copying": "lab"}}}})


def installed(job_id=1, *, who=ALICE, activity=1, blueprint=WIDGET_BP, product=WIDGET, runs=1, start=-10.0, end=5.0,
              place=YARD, status="active", completed=None, bp_id=None):
    return {"job_id": job_id, "installer_id": who, "activity_id": activity, "blueprint_type_id": blueprint, "blueprint_id": bp_id,
            "product_type_id": product, "runs": runs, "start_date": at(start), "end_date": at(end), "facility_id": place,
            "status": status, "completed_date": at(completed) if completed is not None else None}


def copy_of(item, blueprint=WIDGET2_BP, runs=10, *, me=0, place=YARD, owner=ALICE):
    return {"item_id": item, "type_id": blueprint, "runs": runs, "quantity": -2 if runs > 0 else -1, "material_efficiency": me,
            "owner": f"char:{owner}", "root": place}


def pile(type_id, units, *, place=YARD, owner=ALICE, usable=True):
    return {"type_id": type_id, "quantity": units, "root": place, "owner": f"char:{owner}", "usable": usable}


class Review(unittest.TestCase):
    """Alice has 3 build slots, 2 lab slots and 1 reaction slot; it is 09:00, windows are 08-10 and 20-22."""

    def world(self, *, jobs=(), blueprints=(), assets=(), assets_read=0.0, blueprints_read=0.0, colonies=None, windows=((480, 600), (1200, 1320))):
        snap = Snapshot(at(0), assets=list(assets), blueprints=list(blueprints), jobs=list(jobs),
                        skills={ALICE: {MASS: 2, LABS: 1}, BOB: {MASS: 2, LABS: 3}, CARL: {}},
                        characters={ALICE: "Alice Builder", BOB: "Bob Builder", CARL: "Carl Seller"},
                        documents=[{"section": name, "owner": f"char:{ALICE}", "available": True, "as_of": at(hours)} for name, hours in
                                   (("jobs", 0), ("assets", assets_read), ("blueprints", blueprints_read), ("skills", 0))])
        return world_mod.World(
            now=NOW, tz=UTC, windows=list(windows), snap=snap, op=OPERATION, site=OPERATION.site(None), names=NAMES,
            recipes={r.product_id: r for r in RECIPES}, by_blueprint={r.blueprint_id: r for r in RECIPES}, invention=INVENTION,
            places={YARD: ("Jita - Big Yard", "yard"), LAB: ("Jita - Quiet Lab", "lab"), MARKET: ("Jita IV - Market Hall",)},
            pool_owners=frozenset({f"char:{ALICE}", f"char:{BOB}"}), colonies=colonies,
            characters={"alice builder": ALICE, "bob builder": BOB, "carl seller": CARL})

    def task(self, task_id=1, **fields):
        kind = fields.pop("kind", "job")
        base = {"id": task_id, "stream": "Rigs", "kind": kind, "title": "Widget II", "who": "Alice Builder", "place": "", "details": "",
                "activity": "manufacturing" if kind == "job" else "", "runs": 10, "jobs": 1, "hours_per_run": None, "waiting": "",
                "due": None, "position": task_id, "status": "open", "installed": 0, "created_at": at(-1), "done_when": "",
                "needs": "", "blocked": False}
        return {**base, **fields}

    def one(self, world, **fields):
        return review.review([self.task(**fields)], world)[1]


class LengthTests(Review):
    ORIGINAL = copy_of(1, WIDGET_BP, -1)

    def test_a_build_from_an_original_gets_the_nearest_runs_that_end_in_a_window(self):
        world = self.world(blueprints=[self.ORIGINAL], assets=[pile(ORE, 10_000)])
        found = self.one(world, title="Widget I", runs=80, hours_per_run=0.28, due=at(2))      # 11:00 + 22.4 h = 09:24
        self.assertEqual({}, found.changes)
        found = self.one(world, title="Widget I", runs=80, hours_per_run=0.28, due=at(4))      # 13:00 -> 11:24
        self.assertEqual({"runs": 74}, found.changes)
        self.assertIn("ends Fri 09:43, in a finish window; with 80 runs Fri 11:24", found.reasons[0])

    def test_more_runs_only_when_the_stock_has_them(self):
        fields = {"title": "Widget I", "runs": 80, "hours_per_run": 0.28, "due": at(11)}        # 20:00 -> 18:24, 86 runs 20:04
        rich = self.world(blueprints=[self.ORIGINAL], assets=[pile(ORE, 860)])
        self.assertEqual({"runs": 86}, self.one(rich, **fields).changes)
        poor = self.world(blueprints=[self.ORIGINAL], assets=[pile(ORE, 859)])
        self.assertEqual({"runs": 49}, self.one(poor, **fields).changes)

    def test_a_copy_sets_the_length_and_only_the_start_moves(self):
        world = self.world(blueprints=[copy_of(1)], assets=[pile(ORE, 50), pile(WIDGET, 10)])
        found = self.one(world, hours_per_run=2.25, due=at(12.25))                               # 21:15 + 22.5 h = 19:45
        self.assertEqual({"due": at(12.5)}, found.changes)                                       # 21:30 -> 20:00
        self.assertEqual({}, self.one(world, hours_per_run=0.5, due=at(12.25)).changes)          # too short to reach one

    def test_no_window_no_opinion_on_length(self):
        world = self.world(blueprints=[self.ORIGINAL], assets=[pile(ORE, 10_000)], windows=())
        self.assertEqual({}, self.one(world, title="Widget I", runs=80, hours_per_run=0.28, due=at(4)).changes)

    def test_measured_hours_replace_a_guess_when_they_differ(self):
        done = [installed(n, runs=10, start=-60 - n, end=-40 - n, status="delivered", completed=-30) for n in range(1, 4)]
        world = self.world(jobs=done, blueprints=[self.ORIGINAL], assets=[pile(ORE, 10_000)], windows=())
        self.assertEqual({"hours_per_run": 2.0}, self.one(world, title="Widget I", runs=5, hours_per_run=1.5).changes)
        self.assertEqual({"hours_per_run": 2.0}, self.one(world, title="Widget I", runs=5).changes)
        self.assertEqual({}, self.one(world, title="Widget I", runs=5, hours_per_run=1.95).changes)
        self.assertEqual({}, self.one(world, title="Widget I", runs=5, hours_per_run=1.5, who="Bob Builder").changes)

    def test_an_invention_never_gets_more_attempts_than_its_copy(self):
        stock = [pile(CORE, 1000, place=LAB)]
        fields = {"activity": "invention", "runs": 13, "hours_per_run": 1.82, "due": at(4), "who": "Bob Builder"}
        world = self.world(blueprints=[copy_of(1, WIDGET_BP, 16, place=LAB)], assets=stock)
        self.assertEqual({"runs": 11}, self.one(world, **fields).changes)                        # 13:00 -> 09:01
        world = self.world(blueprints=[copy_of(1, WIDGET_BP, 9, place=LAB)], assets=stock)
        self.assertEqual(9, self.one(world, **fields, ).changes["runs"])


class InputTests(Review):
    STOCK = [pile(ORE, 1000), pile(WIDGET, 100)]

    def test_no_copy_at_all_and_fewer_copies_than_jobs(self):
        found = self.one(self.world(assets=self.STOCK), jobs=3)
        self.assertEqual({"waiting": "a Widget II blueprint"}, found.changes)
        self.assertTrue(found.blocked)
        found = self.one(self.world(assets=self.STOCK, blueprints=[copy_of(1), copy_of(2)]), jobs=4, installed=1)
        self.assertEqual({"jobs": 3}, found.changes)

    def test_two_tasks_never_count_the_same_copy_or_stack(self):
        world = self.world(assets=[pile(ORE, 100), pile(WIDGET, 20)], blueprints=[copy_of(1), copy_of(2), copy_of(3)])
        found = review.review([self.task(1, due=at(2)), self.task(2, due=at(1), jobs=2, who="Bob Builder")], world)
        self.assertEqual({}, found[2].changes)                       # starts first
        self.assertEqual({"waiting": "50 Ore, 10 Widget I"}, {**found[1].changes, "waiting": ", ".join(
            sorted(found[1].changes["waiting"].split(", "), reverse=True))})

    def test_copies_being_made_or_elsewhere_are_a_note(self):
        inventing = installed(5, activity=8, product=WIDGET2_BP, end=3, place=LAB)
        found = self.one(self.world(assets=self.STOCK, jobs=[inventing]))
        self.assertEqual({}, found.changes)
        self.assertIn("ready from Thu 12:00", found.notes[0])
        found = self.one(self.world(assets=self.STOCK, blueprints=[copy_of(1, place=LAB)]))
        self.assertEqual((["0 of 1 blueprints are there; 1 at Jita - Quiet Lab"], {}), (found.notes, found.changes))

    def test_shorter_copies_set_the_runs(self):
        found = self.one(self.world(assets=self.STOCK, blueprints=[copy_of(1, runs=4)]))
        self.assertEqual({"runs": 4}, found.changes)

    def test_an_original_in_use_is_named_with_its_end(self):
        busy = installed(5, bp_id=1, end=30, who=BOB)
        found = self.one(self.world(assets=self.STOCK, blueprints=[copy_of(1, WIDGET_BP, -1)], jobs=[busy]), title="Widget I", runs=5)
        self.assertEqual(["0 of 1 blueprints are there; the next is in use until Fri 15:00"], found.notes)
        self.assertEqual({}, found.changes)

    def test_what_running_jobs_deliver_before_the_start_counts(self):
        building = installed(5, runs=10, end=2)                       # 10 Widget I at 11:00
        copies = [copy_of(1)]
        world = self.world(assets=[pile(ORE, 1000)], blueprints=copies, jobs=[building])
        self.assertEqual({}, self.one(world, due=at(3)).changes)
        self.assertEqual({"waiting": "10 Widget I"}, self.one(world, due=at(1)).changes)

    def test_stock_read_before_the_last_install_is_not_judged(self):
        world = self.world(blueprints=[copy_of(1)], assets_read=-1.0, jobs=[installed(5, start=-0.5, who=BOB)])
        found = self.one(world)
        self.assertEqual({}, found.changes)
        self.assertIn("stock was read Thu 08:00, before the last installs there", found.notes[0])

    def test_a_wait_clears_by_itself_only_when_the_inputs_were_seen_missing(self):
        there = self.world(assets=self.STOCK, blueprints=[copy_of(1)])
        gone = self.world(blueprints=[copy_of(1)])
        found = self.one(gone, waiting="the ore")
        self.assertEqual((True, {}, False), (found.blocked, found.changes, found.clear))
        found = self.one(there, waiting="the ore", blocked=True)
        self.assertEqual((True, {}), (found.clear, found.changes))
        found = self.one(there, waiting="Bob's word")
        self.assertEqual((False, {"waiting": ""}), (found.clear, found.changes))

    def test_part_of_the_materials_keeps_a_wait(self):
        world = self.world(assets=[pile(ORE, 1000), pile(WIDGET, 15)], blueprints=[copy_of(1), copy_of(2)])
        found = self.one(world, jobs=2, waiting="Widget I", blocked=True)
        self.assertEqual((False, True, {}), (found.clear, found.blocked, found.changes))
        self.assertEqual({}, self.one(world, jobs=2).changes)
        self.assertIn("materials for 1 of 2 jobs; short 5 Widget I", self.one(world, jobs=2).notes[0])

    def test_material_efficiency_and_the_decryptor_named_in_the_details_count(self):
        world = self.world(assets=[pile(ORE, 45), pile(WIDGET, 10)], blueprints=[copy_of(1, me=10)])
        self.assertEqual({}, self.one(world).changes)
        world = self.world(assets=[pile(CORE, 100, place=LAB)], blueprints=[copy_of(1, WIDGET_BP, 10, place=LAB)])
        fields = {"activity": "invention", "who": "Bob Builder"}
        self.assertEqual({}, self.one(world, **fields).changes)
        self.assertEqual({"waiting": "10 Patient Decryptor"}, self.one(world, **fields, details="Patient Decryptor.").changes)

    def test_a_reaction_written_down_as_a_build_is_put_right(self):
        world = self.world(assets=self.STOCK, blueprints=[copy_of(1, GOO_BP, -1)])
        self.assertEqual({"activity": "reaction"}, self.one(world, title="Goo", runs=8).changes)

    def test_missing_skills_unknown_names_and_places_are_said(self):
        world = self.world(assets=self.STOCK, blueprints=[copy_of(1)])
        self.assertIn("no recipe is known", self.one(world, title="Gadget").notes[0])
        self.assertIn("Zed is not a stored character", " ".join(self.one(world, who="Zed").notes))
        self.assertIn("is not a place I can match", self.one(world, place="Nowhere").notes[0])
        lab = self.world(assets=[pile(CORE, 100, place=LAB)], blueprints=[copy_of(1, WIDGET_BP, 10, place=LAB)])
        self.assertIn("Alice Builder lacks type 3406 3", self.one(lab, activity="invention").notes[0])

    def test_inputs_in_a_container_have_to_be_moved(self):
        world = self.world(assets=[pile(ORE, 1000, usable=False), pile(WIDGET, 100)], blueprints=[copy_of(1)])
        self.assertIn("in the Deliveries of Alice Builder or in a container there", self.one(world).notes[0])
        world = self.world(assets=[pile(ORE, 1000, usable=False), pile(WIDGET, 100)], blueprints=[copy_of(1), copy_of(2)])
        found = review.review([self.task(1), self.task(2, who="Bob Builder")], world)
        self.assertEqual((1, []), (len(found[1].notes), found[2].notes))         # one stack is mentioned once


class SlotTests(Review):
    def full(self, *ends):
        return self.world(jobs=[installed(n, end=end) for n, end in enumerate(ends, 1)], blueprints=[copy_of(n) for n in range(1, 9)],
                          assets=[pile(ORE, 9999), pile(WIDGET, 999)])

    def test_no_slot_moves_the_start_to_the_next_session(self):
        self.assertEqual({"due": at(11)}, self.one(self.full(5, 6, 7)).changes)                  # free 14:00, somebody there 20:00
        self.assertEqual({"due": at(0.5)}, self.one(self.full(0.5, 6, 7)).changes)               # free 09:30: still there
        self.assertEqual({"due": at(11)}, self.one(self.full(0.2, 0.3, 7), jobs=3).changes)      # all three fit then

    def test_some_slots_are_a_note(self):
        found = self.one(self.full(5, 6), jobs=2)
        self.assertEqual({}, found.changes)
        self.assertEqual(["1 of 2 jobs fit in the manufacturing slots; the next is free Thu 14:00"], found.notes)

    def test_jobs_done_by_the_start_and_other_characters_do_not_count(self):
        self.assertEqual({}, self.one(self.full(5, 6, 7), due=at(5)).changes)
        self.assertEqual({}, self.one(self.full(5, 6, 7), who="Bob Builder").changes)

    def test_planned_jobs_hold_slots_for_the_tasks_after_them(self):
        world = self.full(30)
        tasks = [self.task(1, jobs=2, hours_per_run=1.0), self.task(2, position=9, due=at(1))]
        self.assertEqual({"due": at(11)}, review.review(tasks, world)[2].changes)                # both end 19:00


class StepTests(Review):
    def step(self, world, **fields):
        return self.one(world, kind="step", title=fields.pop("title", "Do it"), runs=None, jobs=None, **fields)

    def test_deliveries(self):
        ended, later = installed(1, end=-1), installed(2, end=5)
        gone = installed(3, end=-2, status="delivered", completed=-0.5)
        fields = {"done_when": "delivered"}
        found = self.step(self.world(jobs=[ended, later]), **fields)
        self.assertEqual((False, ["1 finished job to deliver"]), (found.close, found.notes))
        self.assertTrue(self.step(self.world(jobs=[gone, later]), **fields).close)
        self.assertTrue(self.step(self.world(jobs=[ended]), **fields, who="Bob Builder").close)
        # Planned for tonight: the job that ends by then is still to come, and nothing done yet is not done.
        self.assertFalse(self.step(self.world(jobs=[gone, later]), **fields, due=at(6)).close)
        self.assertTrue(self.step(self.world(jobs=[gone, later]), **fields, due=at(4)).close)
        self.assertFalse(self.step(self.world(jobs=[later]), **fields, due=at(4)).close)

    def test_items_at_their_place(self):
        fields = {"done_when": "stock", "needs": "100 Ore\n5 Widget I", "place": "Market Hall to the Quiet Lab", "who": ""}
        some = [pile(ORE, 60, place=LAB), pile(ORE, 60, place=LAB, owner=BOB), pile(WIDGET, 5, place=MARKET)]
        found = self.step(self.world(assets=some), **fields)
        self.assertEqual((False, ["not there yet: 5 Widget I"]), (found.close, found.notes))
        self.assertTrue(self.step(self.world(assets=[*some, pile(WIDGET, 5, place=LAB)]), **fields).close)
        self.assertFalse(self.step(self.world(assets=[*some, pile(WIDGET, 5, place=LAB, owner=CARL)]), **fields).close)
        self.assertTrue(self.step(self.world(assets=[pile(ORE, 1, place=MARKET, owner=CARL)]), done_when="stock", needs="1 Ore",
                                  place="Market Hall", who="Carl Seller").close)
        self.assertIn("is not an item name", self.step(self.world(), **{**fields, "needs": "1 Gravel"}).notes[0])
        self.assertIn("no known place", self.step(self.world(), **{**fields, "place": "Nowhere"}).notes[0])

    def test_refills(self):
        def colony(dry, who="Alice Builder", product="Robotics", kind="factory"):
            return {"character_name": who, "products": [product], "kind": kind, "dry_at": at(dry) if dry is not None else None}
        fields = {"done_when": "refilled", "title": "Refill the factories", "due": at(11)}
        rows = [colony(30), colony(90, product="Coolant"), colony(1, who="Bob Builder"), colony(None, kind="extraction")]
        found = self.step(self.world(colonies=rows), **fields)
        self.assertEqual((False, {}, ["2 colonies; the first runs dry Fri 15:00"]), (found.close, found.changes, found.notes))
        self.assertTrue(self.step(self.world(colonies=rows), **{**fields, "title": "Refill Coolant"}).close)
        self.assertEqual({"due": at(23)}, self.step(self.world(colonies=rows), **{**fields, "due": at(40)}).changes)
        self.assertIn("has run dry", self.step(self.world(colonies=[colony(-1)]), **fields).notes[0])
        self.assertIn("could not be read", self.step(self.world(), **fields).notes[0])


class StackTests(Review):
    """Who holds the stack at each place."""

    def pile(self, type_id, units, flag="Hangar", **kw):
        return {**pile(type_id, units, usable=flag == "Hangar", **kw), "location_flag": flag}

    def stack(self, owner, share=1.0, flag="Hangar", place=YARD):
        return [self.pile(t, int(units * share), flag, owner=owner, place=place) for t, units in ((ORE, 1000), (WIDGET, 50), (CORE, 80), (900, 10))]

    def rows(self, tasks=(), reads=None, **kw):
        world = self.world(**kw)
        world.snap.documents = [{"section": "assets", "owner": f"char:{owner}", "available": True, "as_of": at(hours)}
                                for owner, hours in (reads or {}).items()]
        return {row["place"]: row for row in stacks.stacks(world, tasks)}

    def test_each_place_names_its_work_its_holder_and_when_that_was_read(self):
        rows = self.rows(assets=[*self.stack(ALICE), self.pile(ORE, 5, owner=BOB), self.pile(ORE, 9, "HiSlot0", owner=BOB),
                                 *self.stack(CARL, place=LAB)],
                         blueprints=[{**copy_of(1), "flag": "Hangar"}, {**copy_of(2, place=LAB, owner=BOB), "flag": "Hangar"}],
                         reads={ALICE: -1, BOB: -0.5})
        yard, lab = rows["Jita - Big Yard"], rows["Jita - Quiet Lab"]
        self.assertEqual(["manufacturing", "reaction", "material efficiency research", "time efficiency research"], yard["activities"])
        self.assertEqual([{"who": "Alice Builder", "inputs": 4, "blueprints": 1, "parked": False, "read": at(-1)}], yard["holders"])
        self.assertEqual([("Bob Builder", 0, 1)], [(h["who"], h["inputs"], h["blueprints"]) for h in lab["holders"]])    # Carl is no builder

    def test_a_task_adds_its_own_place(self):
        rows = self.rows([self.task(place="Market Hall"), self.task(2, place="Nowhere")])
        self.assertEqual((["manufacturing"], []), (rows["Jita IV - Market Hall"]["activities"], rows["Jita IV - Market Hall"]["holders"]))
        self.assertEqual(3, len(rows))

    def test_a_stack_in_deliveries_is_said(self):
        rows = self.rows(assets=self.stack(ALICE, flag="Deliveries"), reads={ALICE: 0})
        self.assertTrue(rows["Jita - Big Yard"]["holders"][0]["parked"])

    def test_after_a_hand_over_the_later_read_counts(self):
        both = [*self.stack(ALICE), *self.stack(BOB, 0.9)]
        self.assertEqual(["Bob Builder"], [h["who"] for h in self.rows(assets=both, reads={ALICE: -1, BOB: 0})["Jita - Big Yard"]["holders"]])
        self.assertEqual(["Alice Builder"], [h["who"] for h in self.rows(assets=both, reads={ALICE: 0, BOB: -1})["Jita - Big Yard"]["holders"]])
        shared = [*self.stack(ALICE), *self.stack(BOB, 0.2)]                    # a different, smaller stock stays
        self.assertEqual(2, len(self.rows(assets=shared, reads={ALICE: -1, BOB: 0})["Jita - Big Yard"]["holders"]))

    def test_blueprints_in_use_are_not_in_the_stack_and_the_last_install_is_named(self):
        rows = self.rows(blueprints=[{**copy_of(1), "flag": "Hangar"}], jobs=[installed(5, bp_id=1, who=BOB, start=-0.2)], reads={ALICE: -1})
        self.assertEqual(([], {"who": "Bob Builder", "at": at(-0.2)}), (rows["Jita - Big Yard"]["holders"], rows["Jita - Big Yard"]["installed"]))

    def test_the_command_says_it_in_words(self):
        row = {"place": "Yard", "activities": ["manufacturing"], "holders": [
            {"who": "Alice Builder", "inputs": 48, "blueprints": 1, "parked": True, "read": at(-1)}], "installed": {"who": "Bob Builder", "at": at(-0.5)}}
        self.assertEqual("Yard (manufacturing): Alice Builder: 48 materials, 1 blueprint in Deliveries or a container (read Thu 08:00)"
                         "; Bob Builder installed there Thu 08:30, later than that", cmd_tasks._stack_line(row, UTC).strip())
        row["installed"]["at"] = at(-2)
        self.assertNotIn("installed there", cmd_tasks._stack_line(row, UTC))
        self.assertIn("nobody, by the last stock lists; Bob", cmd_tasks._stack_line({**row, "holders": []}, UTC))


class WorldTests(Review):
    def test_places_and_names(self):
        world = self.world()
        self.assertEqual({YARD}, world.places_named("big yard"))
        self.assertEqual({YARD, LAB, MARKET}, world.places_named("Jita"))
        self.assertEqual({LAB}, world.places_named("Jita to Quiet Lab"))
        self.assertEqual([True, True, False, False], [world.spelled_out(t) for t in ("Jita - Big Yard", "Jita to the lab", "Jita", "Mars")])
        self.assertEqual((YARD, LAB, YARD, None), (world.job_place("", "reaction"), world.job_place("", "invention"),
                                                   world.job_place("Jita", "manufacturing"), world.job_place("Mars", "copying")))
        self.assertEqual(("Widget II Blueprint", "type 7"), (world.type_name(WIDGET2_BP), world.type_name(7)))
        self.assertEqual("Widget II Blueprint", world_mod.job_rows(self.world(jobs=[installed(product=WIDGET2_BP, activity=8)]))[0]["product"])


class StoredReviewTests(Store):
    def review(self, conn, **found):
        with conn:
            return board.store_review(conn, {i: f for i, f in ((int(k[1:]), v) for k, v in found.items())}, NOW)

    def test_items_are_read_as_people_write_them(self):
        self.assertEqual([("Ore", 651000), ("50MN Drive II", 3), ("Cap Booster 800", 500), ("Widget I", 12)],
                         board.parse_needs("651,000 Ore\n\n3x 50MN Drive II\n500 Cap Booster 800\nWidget I\t12"))
        for bad in ("Ore", "0 Ore", "lots of ore"):
            with self.assertRaisesRegex(RuntimeError, "one item per line"):
                board.parse_needs(bad)

    def test_items_make_a_stock_step_and_a_job_has_no_condition(self):
        conn = self.open()
        step = self.task(conn, self.add(conn, kind="step", needs="1,000 Ore"))
        self.assertEqual(("stock", "1000 Ore"), (step["done_when"], step["needs"]))
        self.assertEqual("", self.task(conn, self.add(conn, runs=1, done_when="delivered"))["done_when"])
        with self.assertRaisesRegex(RuntimeError, "needs the items"):
            self.add(conn, kind="step", done_when="stock")
        with self.assertRaisesRegex(RuntimeError, "done_when must be"):
            self.add(conn, done_when="someday")

    def test_a_review_closes_clears_and_keeps_the_rest_as_a_suggestion(self):
        conn = self.open()
        for fields in ({"kind": "step"}, {"runs": 5, "waiting": "ore"}, {"runs": 80}):
            self.add(conn, **fields)
        result = self.review(conn, t1=review.Finding(close=True), t2=review.Finding(clear=True, notes=["ok"]),
                             t3=review.Finding(changes={"runs": 74}, reasons=["ends in time"], blocked=True))
        self.assertEqual({"closed": [1], "cleared": [2]}, result)
        one, two, three = (self.task(conn, n) for n in (1, 2, 3))
        self.assertEqual(("done", "check"), (one["status"], one["closed_by"]))
        self.assertEqual(("", ["ok"], None), (two["waiting"], two["notes"], two["suggestion"]))
        self.assertEqual((80, {"changes": {"runs": 74}, "reasons": ["ends in time"]}, True),
                         (three["runs"], three["suggestion"], three["blocked"]))

    def test_accept_ignore_and_an_edit(self):
        conn = self.open()
        for _ in range(3):
            self.add(conn, runs=80)
        offer = {f"t{n}": review.Finding(changes={"runs": 74, "due": at(3)}, reasons=["x"]) for n in (1, 2, 3)}
        self.review(conn, **offer)
        with conn:
            self.assertEqual([1], board.accept(conn, [1], UTC, NOW))
            board.ignore(conn, [2])
            board.move(conn, [3], None, UTC, NOW)
        self.assertEqual((74, at(3), None), tuple(self.task(conn, 1)[k] for k in ("runs", "due", "suggestion")))
        self.assertEqual({}, board.suggested(conn))
        self.review(conn, **offer)
        self.assertEqual([1, 3], sorted(board.suggested(conn)))                  # the ignored one stays away
        self.review(conn, t2=review.Finding(changes={"runs": 70, "due": at(3)}))
        self.assertEqual({"runs": 70}, board.suggested(conn)[2])                 # another number is a new suggestion

    def test_a_board_from_version_one_gains_the_columns_once(self):
        conn = self.open()
        with conn:
            conn.execute("DROP TABLE task_reviews")
            board.tasks_v2(conn)
            board.tasks_v2(conn)
        self.assertEqual("", self.task(conn, self.add(conn))["needs"])


class CommandTests(Store):
    def setUp(self):
        super().setUp()
        self.addCleanup(mock.patch.stopall)
        base = Review()
        self.world = base.world(jobs=[installed(9, blueprint=WIDGET2_BP, product=WIDGET2, runs=10, start=-0.2, end=20)],
                                blueprints=[copy_of(1, WIDGET_BP, -1)], assets=[pile(ORE, 10_000)])
        self.world.snap.warnings = ["Bob Builder: no consent"]
        self.gather = mock.patch.object(world_mod, "gather", return_value=self.world).start()

    def test_one_read_ticks_off_jobs_and_suggests_numbers(self):
        conn = self.open()
        self.add(conn, who="Alice Builder", runs=10)
        self.add(conn, title="Widget I", who="Alice Builder", runs=80, hours_per_run=0.28, due=at(4))
        result = cmd_tasks.review()
        self.assertEqual({"counted": 1, "closed": [1], "cleared": [], "suggested": [2]}, result)
        doc = cmd_tasks.document()
        self.assertEqual((at(0), at(0), "Bob Builder: no consent"), (doc["reviewed_at"], doc["stock_as_of"], doc["jobs_error"]))
        text = cmd_tasks._text(doc, closed=False)
        self.assertIn("2  Widget I (Alice Builder): runs 80 -> 74", text)
        self.assertEqual(74, next(t for t in cmd_tasks.edit({"action": "accept", "ids": [2]})["tasks"] if t["id"] == 2)["runs"])

    def test_nothing_open_reads_nothing(self):
        self.open()
        self.assertIn("no open tasks", cmd_tasks.review()["skipped"])
        self.gather.assert_not_called()

    def test_a_full_rebuild_reviews_and_a_quick_one_reads_jobs(self):
        conn = self.open()
        self.add(conn, runs=10)
        calls = []
        def ctx(quick, answer=({"tasks": []}, None)):
            def report(*args):
                calls.append(args[:2])
                return answer
            return types.SimpleNamespace(live=True, quick=quick, start=lambda *a: calls.append(("start", *a)), report=report,
                                         runner=lambda *a: (calls.append(a[:1]), ({"documents": []}, None))[1])
        full = ctx(False)
        cmd_tasks.prefetch(full)
        cmd_tasks.panel_data(full)
        self.assertEqual([("start", "tasks", "review"), ("tasks", "review")], calls)
        calls.clear()
        cmd_tasks.prefetch(ctx(True))
        cmd_tasks.panel_data(ctx(True))
        self.assertEqual([("jobs",)], calls)
        calls.clear()
        cmd_tasks._last_check["at"] = None
        board_doc = cmd_tasks.panel_data(ctx(False, (None, "ESI is down")))["tasks"]
        self.assertEqual(([("tasks", "review"), ("jobs",)], "ESI is down"), (calls, board_doc["review_error"]))

    def test_the_page_hears_why_a_review_failed(self):
        self.add(self.open(), runs=10)
        with mock.patch.object(cmd_tasks.panels, "live_report", return_value=(None, "no site")):
            with self.assertRaisesRegex(RuntimeError, "no site"):
                cmd_tasks.edit({"action": "review"})


if __name__ == "__main__":
    unittest.main()
