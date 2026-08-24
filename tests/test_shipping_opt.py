import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cube_cost import Listing
from shipping_opt import (
    Offer,
    greedy_seller_plan,
    pack_sellers,
    plan_from_buys,
    proxy_cost_cents,
    US_SHIP_CENTS,
)


def listing_for(name: str, price: int = 15) -> Listing:
    return Listing(
        name=name,
        set_code="LTR",
        number="1",
        scryfall_id=None,
        price_cents=price,
        available=10,
        url=f"https://manapool.com/card/ltr/1/{name}",
        finish="NF",
    )


def offer(card: str, seller: str, price: int, available: int = 4) -> Offer:
    return Offer(
        card_name=card,
        seller_id=seller,
        seller_name=seller,
        price_cents=price,
        available=available,
        country="US",
        finish="NF",
        condition="NM",
        inventory_id="inv",
        card_url=f"https://manapool.com/card/ltr/1/{card}",
    )


class ProxyCostTests(unittest.TestCase):
    def test_360_is_seventy_five_cents(self) -> None:
        self.assertEqual(proxy_cost_cents(360), 27000)

    def test_199_jumps_to_a_dollar(self) -> None:
        self.assertEqual(proxy_cost_cents(199), 19900)


class PackSellerTests(unittest.TestCase):
    def test_drops_a_lonely_cheap_card_because_of_shipping(self) -> None:
        counts = {f"C{i}": 1 for i in range(360)}
        listings = {name: listing_for(name) for name in counts}
        coverage = {"s1": {"C0": offer("C0", "s1", 15)}}
        buys, cost = pack_sellers(["s1"], coverage, counts, listings, {"s1": "s1"})
        self.assertEqual(buys, [])
        self.assertEqual(cost, proxy_cost_cents(360))

    def test_keeps_a_bundle_that_beats_proxy_all(self) -> None:
        counts = {f"C{i}": 1 for i in range(360)}
        listings = {name: listing_for(name) for name in counts}
        cheap = {f"C{i}": offer(f"C{i}", "bulk", 15) for i in range(40)}
        coverage = {"bulk": cheap}
        buys, cost = pack_sellers(["bulk"], coverage, counts, listings, {"bulk": "bulk"})
        self.assertEqual(len(buys), 40)
        self.assertLess(cost, proxy_cost_cents(360))
        plan = plan_from_buys(buys, counts, {"bulk": "bulk"}, US_SHIP_CENTS, [])
        self.assertEqual(plan.proxy_cards, 320)
        self.assertEqual(plan.sellers[0]["cards"], 40)

    def test_greedy_prefers_one_dense_seller(self) -> None:
        counts = {f"C{i}": 1 for i in range(360)}
        listings = {name: listing_for(name) for name in counts}
        dense = {f"C{i}": offer(f"C{i}", "dense", 20) for i in range(50)}
        sparse = {f"C{i}": offer(f"C{i}", "sparse", 10) for i in range(3)}
        coverage = {"dense": dense, "sparse": sparse}
        selected, buys, cost = greedy_seller_plan(coverage, counts, listings, {})
        self.assertEqual(selected, ["dense"])
        self.assertEqual(len(buys), 50)
        self.assertLess(cost, proxy_cost_cents(360))


if __name__ == "__main__":
    unittest.main()
