import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cube_cost import (
    Listing,
    decide_card,
    index_listings,
    mainboard_counts,
    pick_listing,
    proxy_unit_price,
    summarize,
)


def listing(**overrides) -> Listing:
    base = dict(
        name="Soldier of the Grey Host",
        set_code="LTR",
        number="13",
        scryfall_id="sid",
        price_cents=15,
        available=10,
        url="https://manapool.com/card/ltr/13/soldier-of-the-grey-host",
    )
    base.update(overrides)
    return Listing(**base)


class ProxyTierTests(unittest.TestCase):
    def test_tiers(self) -> None:
        self.assertEqual(proxy_unit_price(1), 2.00)
        self.assertEqual(proxy_unit_price(10), 1.50)
        self.assertEqual(proxy_unit_price(50), 1.00)
        self.assertEqual(proxy_unit_price(200), 0.75)
        self.assertEqual(proxy_unit_price(360), 0.75)


class DecideCardTests(unittest.TestCase):
    def test_under_a_dollar_is_manapool(self) -> None:
        row = decide_card("X", 1, listing(price_cents=99), "cheapest_lotr_printing")
        self.assertEqual(row.destination, "manapool")
        self.assertEqual(row.reason, "under_$1")

    def test_exactly_a_dollar_is_proxy(self) -> None:
        row = decide_card("X", 1, listing(price_cents=100), "cheapest_lotr_printing")
        self.assertEqual(row.destination, "proxy")
        self.assertEqual(row.reason, "at_or_over_$1")

    def test_missing_price_is_proxy(self) -> None:
        row = decide_card("X", 2, None, "no_manapool_listing")
        self.assertEqual(row.destination, "proxy")
        self.assertEqual(row.quantity, 2)


class PickListingTests(unittest.TestCase):
    def test_prefers_cheapest_lotr_printing(self) -> None:
        by_name = index_listings(
            [
                {
                    "name": "Sol Ring",
                    "set_code": "C21",
                    "number": "1",
                    "price_cents": 50,
                    "available_quantity": 5,
                    "url": "u1",
                },
                {
                    "name": "Sol Ring",
                    "set_code": "LTC",
                    "number": "284",
                    "price_cents": 250,
                    "available_quantity": 5,
                    "url": "u2",
                },
                {
                    "name": "Sol Ring",
                    "set_code": "LTR",
                    "number": "0",
                    "price_cents": 400,
                    "available_quantity": 5,
                    "url": "u3",
                },
            ]
        )
        chosen, reason = pick_listing("Sol Ring", by_name)
        self.assertIsNotNone(chosen)
        assert chosen is not None
        self.assertEqual(chosen.set_code, "LTC")
        self.assertEqual(chosen.price_cents, 250)
        self.assertEqual(reason, "cheapest_lotr_printing")

    def test_falls_back_when_lotr_is_missing(self) -> None:
        by_name = index_listings(
            [
                {
                    "name": "Mystery Card",
                    "set_code": "MH2",
                    "number": "1",
                    "price_cents": 80,
                    "available_quantity": 3,
                    "url": "u",
                }
            ]
        )
        chosen, reason = pick_listing("Mystery Card", by_name)
        self.assertEqual(reason, "fallback_cheapest_any_printing")
        assert chosen is not None
        self.assertEqual(chosen.set_code, "MH2")

    def test_prefers_nonfoil_over_cheaper_foil(self) -> None:
        by_name = index_listings(
            [
                {
                    "name": "The One Ring",
                    "set_code": "LTR",
                    "number": "246",
                    "price_cents": 11398,
                    "price_cents_foil": 12504,
                    "available_quantity": 5,
                    "url": "u246",
                },
                {
                    "name": "The One Ring",
                    "set_code": "LTR",
                    "number": "451",
                    "price_cents": 12504,
                    "price_cents_foil": 10410,
                    "available_quantity": 5,
                    "url": "u451",
                },
            ]
        )
        chosen, _reason = pick_listing("The One Ring", by_name)
        assert chosen is not None
        self.assertEqual(chosen.number, "246")
        self.assertEqual(chosen.price_cents, 11398)
        self.assertEqual(chosen.finish, "NF")

    def test_skips_out_of_stock(self) -> None:
        by_name = index_listings(
            [
                {
                    "name": "Rare",
                    "set_code": "LTR",
                    "number": "1",
                    "price_cents": 500,
                    "available_quantity": 0,
                    "url": "u",
                }
            ]
        )
        chosen, reason = pick_listing("Rare", by_name)
        self.assertIsNone(chosen)
        self.assertEqual(reason, "no_manapool_listing")


class CubeParseTests(unittest.TestCase):
    def test_counts_mainboard_only(self) -> None:
        cube = {
            "cards": {
                "mainboard": [
                    {"details": {"name": "Nazgûl"}},
                    {"details": {"name": "Nazgûl"}},
                    {"details": {"name": "Shire Terrace"}},
                ],
                "maybeboard": [{"details": {"name": "Should Ignore"}}],
            }
        }
        counts = mainboard_counts(cube)
        self.assertEqual(counts["Nazgûl"], 2)
        self.assertEqual(counts["Shire Terrace"], 1)
        self.assertNotIn("Should Ignore", counts)


class SummaryTests(unittest.TestCase):
    def test_totals(self) -> None:
        decisions = [
            decide_card("Cheap", 3, listing(name="Cheap", price_cents=25), "cheapest_lotr_printing"),
            decide_card("Spike", 1, listing(name="Spike", price_cents=1500), "cheapest_lotr_printing"),
        ]
        stats = summarize(decisions)
        self.assertEqual(stats["proxy_cards"], 1)
        self.assertEqual(stats["manapool_cards"], 3)
        self.assertEqual(stats["manapool_usd"], 0.75)


if __name__ == "__main__":
    unittest.main()
