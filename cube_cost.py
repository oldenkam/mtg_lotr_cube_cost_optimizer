#!/usr/bin/env python3
"""Split a CubeCobra list into ManaPool buys vs Printing Proxies.

Default mode packs ManaPool sellers against proxy print tiers so shipping
does not erase the savings from cheap singles. `--mode threshold` keeps the
old under-$1 / $1+ split.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
import urllib.request
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unicodedata import normalize

CUBE_ID_DEFAULT = "lotrcube"
CUBE_JSON_URL = "https://cubecobra.com/cube/api/cubeJSON/{cube_id}"
MANAPOOL_SINGLES_URL = "https://manapool.com/api/v1/prices/singles"
USER_AGENT = "LOTRCubeCostOptimizer/1.0 (local; CubeCobra lotrcube)"

# Paper LOTR card sets. Skip tokens, art cards, scene boxes, and minigames.
LOTR_SET_CODES = frozenset({"LTR", "LTC", "PLTR", "PLTC"})
PROXY_THRESHOLD_CENTS = 100  # used only by --mode threshold
REQUEST_TIMEOUT_S = 120
NF_PRICE_KEYS = ("price_cents", "price_cents_nm")
FOIL_PRICE_KEYS = ("price_cents_foil", "price_cents_nm_foil", "price_cents_etched")

# printingproxies.com published card tiers (USD, excluding shipping).
PROXY_TIERS = (
    (200, 0.75),
    (50, 1.00),
    (10, 1.50),
    (1, 2.00),
)


@dataclass(frozen=True)
class Listing:
    name: str
    set_code: str
    number: str
    scryfall_id: str | None
    price_cents: int | None
    available: int
    url: str
    finish: str = "NF"

    @property
    def is_lotr(self) -> bool:
        return self.set_code.upper() in LOTR_SET_CODES

    @property
    def buyable(self) -> bool:
        return self.price_cents is not None and self.price_cents > 0 and self.available > 0


@dataclass(frozen=True)
class Decision:
    name: str
    quantity: int
    destination: str  # "manapool" | "proxy"
    unit_price_cents: int | None
    listing: Listing | None
    reason: str
    seller_id: str = ""
    seller_name: str = ""


def nfc(value: str) -> str:
    return normalize("NFC", value).strip()


def proxy_unit_price(card_count: int) -> float:
    for minimum, price in PROXY_TIERS:
        if card_count >= minimum:
            return price
    return PROXY_TIERS[-1][1]


def parse_listing(row: dict[str, Any]) -> Listing | None:
    name = row.get("name")
    if not name:
        return None
    available = row.get("available_quantity") or 0
    try:
        available_i = int(available)
    except (TypeError, ValueError):
        available_i = 0
    def collect(keys: tuple[str, ...]) -> list[int]:
        found: list[int] = []
        for key in keys:
            raw_price = row.get(key)
            if raw_price is None:
                continue
            try:
                cents = int(raw_price)
            except (TypeError, ValueError):
                continue
            if cents > 0:
                found.append(cents)
        return found

    nf_prices = collect(NF_PRICE_KEYS)
    foil_prices = collect(FOIL_PRICE_KEYS)
    if nf_prices:
        price_i = min(nf_prices)
        finish = "NF"
    elif foil_prices:
        price_i = min(foil_prices)
        finish = "FO"
    else:
        price_i = None
        finish = "NF"
    return Listing(
        name=nfc(str(name)),
        set_code=str(row.get("set_code") or "").upper(),
        number=str(row.get("number") or ""),
        scryfall_id=row.get("scryfall_id"),
        price_cents=price_i,
        available=available_i,
        url=str(row.get("url") or ""),
        finish=finish,
    )


def cheapest_listing(listings: list[Listing], prefer_nf: bool = True) -> Listing | None:
    buyable = [row for row in listings if row.buyable]
    if not buyable:
        return None
    if prefer_nf:
        nonfoil = [row for row in buyable if row.finish == "NF"]
        if nonfoil:
            buyable = nonfoil
    return min(
        buyable,
        key=lambda row: (row.price_cents or 10**12, -row.available, row.set_code, row.number),
    )


def pick_listing(name: str, by_name: dict[str, list[Listing]]) -> tuple[Listing | None, str]:
    """Prefer the cheapest LOTR-set printing; otherwise the cheapest printing of that name."""
    rows = by_name.get(nfc(name), [])
    lotr = cheapest_listing([row for row in rows if row.is_lotr])
    if lotr:
        return lotr, "cheapest_lotr_printing"
    any_printing = cheapest_listing(rows)
    if any_printing:
        return any_printing, "fallback_cheapest_any_printing"
    return None, "no_manapool_listing"


def decide_card(name: str, quantity: int, listing: Listing | None, reason: str) -> Decision:
    if listing is None or listing.price_cents is None:
        return Decision(name, quantity, "proxy", None, listing, reason)
    if listing.price_cents < PROXY_THRESHOLD_CENTS:
        return Decision(name, quantity, "manapool", listing.price_cents, listing, "under_$1")
    return Decision(name, quantity, "proxy", listing.price_cents, listing, "at_or_over_$1")


def mainboard_counts(cube: dict[str, Any]) -> Counter[str]:
    cards = cube.get("cards") or {}
    mainboard = cards.get("mainboard") or []
    counts: Counter[str] = Counter()
    for card in mainboard:
        details = card.get("details") or {}
        name = details.get("name") or card.get("cardName")
        if not name:
            continue
        counts[nfc(name)] += 1
    return counts


def index_listings(rows: list[dict[str, Any]]) -> dict[str, list[Listing]]:
    by_name: dict[str, list[Listing]] = {}
    for raw in rows:
        listing = parse_listing(raw)
        if listing is None:
            continue
        by_name.setdefault(listing.name, []).append(listing)
    return by_name


def http_get_json(url: str, dest: Path | None = None) -> Any:
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_S) as response:
        payload = response.read()
    if dest is not None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payload)
    return json.loads(payload.decode("utf-8"))


def load_json_cached(url: str, cache_path: Path, refresh: bool) -> Any:
    if cache_path.exists() and not refresh:
        return json.loads(cache_path.read_text(encoding="utf-8"))
    return http_get_json(url, dest=cache_path)


def write_proxy_list(path: Path, decisions: list[Decision]) -> None:
    lines = [
        f"{row.quantity} {row.name}"
        for row in sorted(decisions, key=lambda item: item.name.casefold())
        if row.destination == "proxy"
    ]
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def write_manapool_txt(path: Path, decisions: list[Decision]) -> None:
    lines = []
    for row in sorted(decisions, key=lambda item: item.name.casefold()):
        if row.destination != "manapool" or row.listing is None:
            continue
        listing = row.listing
        lines.append(f"{row.quantity} {row.name} ({listing.set_code}) {listing.number}")
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def write_manapool_csv(path: Path, decisions: list[Decision]) -> None:
    fieldnames = [
        "quantity",
        "name",
        "set",
        "collector_number",
        "unit_price_usd",
        "line_total_usd",
        "available_quantity",
        "manapool_url",
        "seller_id",
        "seller_name",
        "reason",
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in sorted(
            decisions, key=lambda item: (-(item.unit_price_cents or 0), item.name.casefold())
        ):
            if row.destination != "manapool" or row.listing is None:
                continue
            unit = (row.unit_price_cents or 0) / 100
            writer.writerow(
                {
                    "quantity": row.quantity,
                    "name": row.name,
                    "set": row.listing.set_code,
                    "collector_number": row.listing.number,
                    "unit_price_usd": f"{unit:.2f}",
                    "line_total_usd": f"{unit * row.quantity:.2f}",
                    "available_quantity": row.listing.available,
                    "manapool_url": row.listing.url,
                    "seller_id": row.seller_id,
                    "seller_name": row.seller_name,
                    "reason": row.reason,
                }
            )


def write_decisions_csv(path: Path, decisions: list[Decision]) -> None:
    fieldnames = [
        "name",
        "quantity",
        "destination",
        "unit_price_usd",
        "set",
        "collector_number",
        "manapool_url",
        "seller_id",
        "seller_name",
        "reason",
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in sorted(decisions, key=lambda item: item.name.casefold()):
            unit = "" if row.unit_price_cents is None else f"{row.unit_price_cents / 100:.2f}"
            listing = row.listing
            writer.writerow(
                {
                    "name": row.name,
                    "quantity": row.quantity,
                    "destination": row.destination,
                    "unit_price_usd": unit,
                    "set": listing.set_code if listing else "",
                    "collector_number": listing.number if listing else "",
                    "manapool_url": listing.url if listing else "",
                    "seller_id": row.seller_id,
                    "seller_name": row.seller_name,
                    "reason": row.reason,
                }
            )


def summarize(decisions: list[Decision]) -> dict[str, Any]:
    manapool = [row for row in decisions if row.destination == "manapool"]
    proxies = [row for row in decisions if row.destination == "proxy"]
    manapool_cards = sum(row.quantity for row in manapool)
    proxy_cards = sum(row.quantity for row in proxies)
    manapool_usd = sum((row.unit_price_cents or 0) * row.quantity for row in manapool) / 100
    proxy_if_bought_usd = (
        sum((row.unit_price_cents or 0) * row.quantity for row in proxies if row.unit_price_cents)
        / 100
    )
    unpriced = sum(row.quantity for row in proxies if row.unit_price_cents is None)
    proxy_each = proxy_unit_price(proxy_cards) if proxy_cards else 0.0
    fallback = sum(row.quantity for row in decisions if row.reason == "fallback_cheapest_any_printing")
    sellers = sorted({row.seller_id for row in manapool if row.seller_id})
    return {
        "unique_names": len(decisions),
        "total_cards": sum(row.quantity for row in decisions),
        "manapool_unique": len(manapool),
        "manapool_cards": manapool_cards,
        "manapool_usd": round(manapool_usd, 2),
        "manapool_sellers": len(sellers),
        "proxy_unique": len(proxies),
        "proxy_cards": proxy_cards,
        "proxy_unit_usd": proxy_each,
        "proxy_print_usd": round(proxy_each * proxy_cards, 2),
        "proxy_manapool_value_usd": round(proxy_if_bought_usd, 2),
        "unpriced_cards": unpriced,
        "non_lotr_fallback_cards": fallback,
        "proxy_all_usd": round(proxy_unit_price(sum(row.quantity for row in decisions)) * sum(row.quantity for row in decisions), 2),
    }


def print_summary(stats: dict[str, Any], output_dir: Path) -> None:
    print(f"Cube cards: {stats['total_cards']} ({stats['unique_names']} unique names)")
    print(
        f"ManaPool buy: {stats['manapool_cards']} cards / {stats['manapool_unique']} names  "
        f"${stats['manapool_usd']:.2f} (singles; shipping quoted separately)"
    )
    if stats.get("manapool_sellers"):
        print(f"ManaPool sellers in plan: {stats['manapool_sellers']}")
    print(
        f"Printing Proxies: {stats['proxy_cards']} cards / {stats['proxy_unique']} names  "
        f"~${stats['proxy_print_usd']:.2f} at ${stats['proxy_unit_usd']:.2f}/card "
        f"(200+ tier if {stats['proxy_cards']:,} >= 200; shipping extra)"
    )
    if stats["unpriced_cards"]:
        print(f"Unpriced / no in-stock listing → proxy: {stats['unpriced_cards']} cards")
    if stats["non_lotr_fallback_cards"]:
        print(f"Fell back to a non-LOTR printing: {stats['non_lotr_fallback_cards']} cards")
    if stats.get("estimated_total_usd") is not None:
        print(
            f"Estimated all-in: ${stats['estimated_total_usd']:.2f}  "
            f"(ManaPool cards+ship+fees ${stats.get('manapool_landed_usd', stats['manapool_usd']):.2f} "
            f"+ proxies ${stats['proxy_print_usd']:.2f}; "
            f"proxy-all would be ${stats['proxy_all_usd']:.2f})"
        )
    print(f"Wrote lists to {output_dir}/")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cube-id", default=CUBE_ID_DEFAULT, help="CubeCobra short id or UUID")
    parser.add_argument("--output-dir", type=Path, default=Path("output"))
    parser.add_argument("--cache-dir", type=Path, default=Path(".cache"))
    parser.add_argument("--refresh", action="store_true", help="Ignore cached CubeCobra / ManaPool JSON")
    parser.add_argument(
        "--mode",
        choices=("shipping", "threshold"),
        default="shipping",
        help="shipping: pack sellers vs proxy tiers (default). threshold: old under-$1 split.",
    )
    parser.add_argument(
        "--threshold-usd",
        type=float,
        default=PROXY_THRESHOLD_CENTS / 100,
        help="Only for --mode threshold: proxy at or above this USD (default: 1.00)",
    )
    parser.add_argument("--refresh-pages", action="store_true", help="Re-download ManaPool card pages")
    parser.add_argument("--skip-optimizer", action="store_true", help="Do not quote the buyer optimizer")
    return parser.parse_args(argv)


def run(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    threshold_cents = int(round(args.threshold_usd * 100))
    global PROXY_THRESHOLD_CENTS
    PROXY_THRESHOLD_CENTS = threshold_cents

    cache_dir: Path = args.cache_dir
    cache_dir.mkdir(parents=True, exist_ok=True)
    output_dir: Path = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)

    cube_url = CUBE_JSON_URL.format(cube_id=args.cube_id)
    print(f"Fetching CubeCobra {args.cube_id} …")
    cube = load_json_cached(cube_url, cache_dir / f"cube-{args.cube_id}.json", args.refresh)
    counts = mainboard_counts(cube)
    if not counts:
        print("No mainboard cards found.", file=sys.stderr)
        return 1

    print("Fetching ManaPool singles prices …")
    started = time.time()
    prices = load_json_cached(MANAPOOL_SINGLES_URL, cache_dir / "manapool-singles.json", args.refresh)
    elapsed = time.time() - started
    rows = prices.get("data") if isinstance(prices, dict) else prices
    if not isinstance(rows, list):
        print("Unexpected ManaPool price payload.", file=sys.stderr)
        return 1
    print(f"Loaded {len(rows):,} ManaPool rows in {elapsed:.1f}s")

    by_name = index_listings(rows)
    listings: dict[str, Listing] = {}
    pick_reasons: dict[str, str] = {}
    for name in counts:
        listing, reason = pick_listing(name, by_name)
        pick_reasons[name] = reason
        if listing is not None:
            listings[name] = listing

    if args.mode == "threshold":
        decisions = [
            decide_card(name, quantity, listings.get(name), pick_reasons[name])
            for name, quantity in sorted(counts.items(), key=lambda item: item[0].casefold())
        ]
        plan_payload = None
    else:
        from shipping_opt import build_shipping_plan

        plan, decisions = build_shipping_plan(
            dict(counts),
            listings,
            pick_reasons,
            cache_dir,
            args.refresh_pages or args.refresh,
            not args.skip_optimizer,
        )
        plan_payload = {
            "estimated_total_usd": plan.estimated_total_usd,
            "manapool_cards_usd": round(plan.estimated_card_cents / 100, 2),
            "manapool_ship_usd": round(plan.estimated_ship_cents / 100, 2),
            "manapool_fee_usd": round(plan.estimated_fee_cents / 100, 2),
            "proxy_print_usd": plan.proxy_print_usd,
            "proxy_unit_usd": plan.proxy_unit_usd,
            "sellers": plan.sellers,
            "notes": plan.notes,
            "optimizer": plan.optimizer,
            "buy_names": [row.card_name for row in plan.buys],
            "proxy_names": plan.proxy_names,
        }

    write_proxy_list(output_dir / "proxy_buylist.txt", decisions)
    write_manapool_txt(output_dir / "manapool_buylist.txt", decisions)
    write_manapool_csv(output_dir / "manapool_buylist.csv", decisions)
    write_decisions_csv(output_dir / "all_decisions.csv", decisions)
    stats = summarize(decisions)
    if plan_payload is not None:
        stats["estimated_total_usd"] = plan_payload["estimated_total_usd"]
        stats["manapool_landed_usd"] = round(
            plan_payload["manapool_cards_usd"]
            + plan_payload["manapool_ship_usd"]
            + plan_payload["manapool_fee_usd"],
            2,
        )
        stats["manapool_ship_usd"] = plan_payload["manapool_ship_usd"]
        stats["notes"] = plan_payload["notes"]
        (output_dir / "shipping_plan.json").write_text(
            json.dumps(plan_payload, indent=2) + "\n", encoding="utf-8"
        )
    (output_dir / "summary.json").write_text(json.dumps(stats, indent=2) + "\n", encoding="utf-8")
    print_summary(stats, output_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
