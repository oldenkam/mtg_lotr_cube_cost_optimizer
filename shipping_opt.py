"""Shipping-aware ManaPool vs proxy split.

ManaPool's public price feed has no seller field. Card pages expose per-seller
offers in SvelteKit `__data.json`. We cache those, pack sellers against
Printing Proxies' volume tiers, then optionally quote the winning cart through
the buyer optimizer. This module never creates pending orders or purchases.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

from cube_cost import Decision, Listing, USER_AGENT, nfc, proxy_unit_price

OPTIMIZER_URL = "https://manapool.com/api/v1/buyer/optimizer"
ALT_OPTIMIZER_URL = "https://manapool.com/api/v1/buyer/optimizer"
PAGE_TIMEOUT_S = 30
OPTIMIZER_TIMEOUT_S = 120
# 1-card US quotes are ~$1.35 (letter). 40–96 card fewest_packages quotes
# from this cube were a flat ~$5.99 package. Use the package rate so we do
# not add a second seller for a handful of bulk commons.
US_SHIP_CENTS = 599
BUYER_FEE_RATE = 0.01
MAX_SELLERS = 6
PAGE_WORKERS = 4
CONDITIONS = frozenset({"NM", "LP"})


@dataclass(frozen=True)
class Offer:
    card_name: str
    seller_id: str
    seller_name: str
    price_cents: int
    available: int
    country: str
    finish: str
    condition: str
    inventory_id: str
    card_url: str


@dataclass
class PackedBuy:
    card_name: str
    quantity: int
    seller_id: str
    seller_name: str
    price_cents: int
    listing: Listing


@dataclass
class ShippingPlan:
    buys: list[PackedBuy]
    proxy_names: list[str]
    estimated_card_cents: int
    estimated_ship_cents: int
    estimated_fee_cents: int
    proxy_cards: int
    proxy_unit_usd: float
    proxy_print_usd: float
    sellers: list[dict[str, Any]]
    notes: list[str] = field(default_factory=list)
    optimizer: dict[str, Any] | None = None

    @property
    def estimated_total_usd(self) -> float:
        manapool = (
            self.estimated_card_cents
            + self.estimated_ship_cents
            + self.estimated_fee_cents
        ) / 100
        return round(manapool + self.proxy_print_usd, 2)


def proxy_cost_cents(card_count: int) -> int:
    if card_count <= 0:
        return 0
    return int(round(proxy_unit_price(card_count) * 100 * card_count))


def data_json_url(card_url: str) -> str:
    return card_url.rstrip("/") + "/__data.json"


def hydrate_svelte_node(data: list[Any]) -> Any:
    memo: dict[int, Any] = {}

    def resolve(idx: int) -> Any:
        if idx in memo:
            return memo[idx]
        if idx < 0 or idx >= len(data):
            return None
        val = data[idx]
        if isinstance(val, dict):
            obj: dict[str, Any] = {}
            memo[idx] = obj
            for key, inner in val.items():
                obj[key] = resolve(inner) if isinstance(inner, int) else inner
            return obj
        if isinstance(val, list):
            arr: list[Any] = []
            memo[idx] = arr
            arr.extend(resolve(item) if isinstance(item, int) else item for item in val)
            return arr
        memo[idx] = val
        return val

    return resolve(0)


def parse_svelte_ndjson(text: str) -> Any:
    first = text.splitlines()[0] if text.strip() else ""
    payload = json.loads(first)
    nodes = payload.get("nodes") or []
    if len(nodes) < 3 or not isinstance(nodes[2], dict):
        raise ValueError("unexpected __data.json shape")
    data = nodes[2].get("data")
    if not isinstance(data, list) or not data:
        raise ValueError("missing svelte data array")
    return hydrate_svelte_node(data)


def walk_username_map(obj: Any, mapping: dict[str, str]) -> None:
    if isinstance(obj, dict):
        ids = obj.get("seller_ids")
        names = obj.get("seller_normalized_usernames")
        if isinstance(ids, list) and isinstance(names, list) and len(ids) == len(names):
            for seller_id, name in zip(ids, names):
                if isinstance(seller_id, str) and isinstance(name, str) and seller_id:
                    mapping[seller_id] = name
        for value in obj.values():
            walk_username_map(value, mapping)
    elif isinstance(obj, list):
        for value in obj:
            walk_username_map(value, mapping)


def offers_from_page(
    hydrated: Any,
    card_name: str,
    card_url: str,
    names: dict[str, str],
) -> list[Offer]:
    listings = hydrated.get("listings") if isinstance(hydrated, dict) else None
    if not isinstance(listings, list):
        return []
    out: list[Offer] = []
    for row in listings:
        if not isinstance(row, dict):
            continue
        product = row.get("product") or {}
        finish = str(product.get("finishId") or "")
        lang = str(product.get("languageId") or "")
        condition = str(product.get("conditionId") or "")
        country = str(row.get("country") or "")
        if finish != "NF" or lang != "EN" or condition not in CONDITIONS:
            continue
        if country and country != "US":
            continue
        try:
            price = int(row.get("priceCents") or 0)
            available = int(row.get("quantityAvailable") or 0)
        except (TypeError, ValueError):
            continue
        seller_id = str(row.get("sellerId") or "")
        if price <= 0 or available <= 0 or not seller_id:
            continue
        out.append(
            Offer(
                card_name=card_name,
                seller_id=seller_id,
                seller_name=names.get(seller_id, ""),
                price_cents=price,
                available=available,
                country=country or "US",
                finish=finish,
                condition=condition,
                inventory_id=str(row.get("inventoryId") or ""),
                card_url=card_url,
            )
        )
    return out


def cache_key_for_url(url: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", url.replace("https://manapool.com/card/", ""))
    return slug.strip("-")[:180] + ".json"


def http_get(url: str, timeout: int, extra_headers: dict[str, str] | None = None) -> bytes:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json,text/html",
            **(extra_headers or {}),
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def load_or_fetch_page(url: str, cache_dir: Path, refresh: bool) -> dict[str, Any]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / cache_key_for_url(url)
    if path.exists() and not refresh:
        return json.loads(path.read_text(encoding="utf-8"))
    try:
        raw = http_get(data_json_url(url), PAGE_TIMEOUT_S)
        hydrated = parse_svelte_ndjson(raw.decode("utf-8", "replace"))
    except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError, IndexError) as exc:
        payload = {"url": url, "error": str(exc), "offers": [], "seller_names": {}}
        path.write_text(json.dumps(payload), encoding="utf-8")
        return payload
    names: dict[str, str] = {}
    walk_username_map(hydrated, names)
    card_name = ""
    if isinstance(hydrated, dict):
        card = hydrated.get("card") or {}
        if isinstance(card, dict):
            card_name = nfc(str(card.get("name") or ""))
    offers = offers_from_page(hydrated, card_name, url, names)
    payload = {
        "url": url,
        "card_name": card_name,
        "seller_names": names,
        "offers": [asdict(row) for row in offers],
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return payload


def collect_offers(
    listings_by_name: dict[str, Listing],
    cache_dir: Path,
    refresh: bool,
) -> tuple[list[Offer], dict[str, str], list[str]]:
    names: dict[str, str] = {}
    offers: list[Offer] = []
    errors: list[str] = []
    items = list(listings_by_name.items())
    total = len(items)
    done = 0

    def work(item: tuple[str, Listing]) -> tuple[str, dict[str, Any]]:
        name, listing = item
        return name, load_or_fetch_page(listing.url, cache_dir, refresh)

    print(f"Loading per-seller offers for {total} card pages …")
    with ThreadPoolExecutor(max_workers=PAGE_WORKERS) as pool:
        futures = [pool.submit(work, item) for item in items]
        for future in as_completed(futures):
            name, payload = future.result()
            done += 1
            if done % 40 == 0 or done == total:
                print(f"  {done}/{total} pages")
            if payload.get("error"):
                errors.append(f"{name}: {payload['error']}")
            for seller_id, seller_name in (payload.get("seller_names") or {}).items():
                if seller_id and seller_name:
                    names[str(seller_id)] = str(seller_name)
            listing = listings_by_name[name]
            for raw in payload.get("offers") or []:
                page_name = nfc(str(raw.get("card_name") or name))
                if page_name and page_name != nfc(name):
                    continue
                offers.append(
                    Offer(
                        card_name=name,
                        seller_id=str(raw["seller_id"]),
                        seller_name=str(raw.get("seller_name") or names.get(str(raw["seller_id"]), "")),
                        price_cents=int(raw["price_cents"]),
                        available=int(raw["available"]),
                        country=str(raw.get("country") or "US"),
                        finish=str(raw.get("finish") or "NF"),
                        condition=str(raw.get("condition") or "NM"),
                        inventory_id=str(raw.get("inventory_id") or ""),
                        card_url=str(raw.get("card_url") or listing.url),
                    )
                )
    return offers, names, errors


def best_offer_index(offers: Iterable[Offer]) -> dict[str, dict[str, Offer]]:
    index: dict[str, dict[str, Offer]] = defaultdict(dict)
    for offer in offers:
        current = index[offer.seller_id].get(offer.card_name)
        if current is None or offer.price_cents < current.price_cents:
            index[offer.seller_id][offer.card_name] = offer
        elif offer.price_cents == current.price_cents and offer.available > current.available:
            index[offer.seller_id][offer.card_name] = offer
    return index


def pack_sellers(
    seller_ids: list[str],
    coverage: dict[str, dict[str, Offer]],
    counts: dict[str, int],
    listings: dict[str, Listing],
    names: dict[str, str],
    ship_cents: int = US_SHIP_CENTS,
    total_cards: int | None = None,
) -> tuple[list[PackedBuy], int]:
    total_cards = total_cards if total_cards is not None else sum(counts.values())
    chosen: dict[str, Offer] = {}
    for seller_id in seller_ids:
        for card_name, offer in coverage.get(seller_id, {}).items():
            need = counts.get(card_name, 0)
            if need <= 0 or offer.available < need:
                continue
            prev = chosen.get(card_name)
            if prev is None or offer.price_cents < prev.price_cents:
                chosen[card_name] = offer

    # Prefer staying in the 200-copy $0.75 proxy tier (max 160 cube buys).
    max_buy = max(0, total_cards - 200)
    affordable = [
        name
        for name in chosen
        if chosen[name].price_cents < 75 and name in listings
    ]
    affordable.sort(key=lambda name: (chosen[name].price_cents, name.casefold()))
    included: set[str] = set()
    bought = 0
    for name in affordable:
        qty = counts[name]
        if bought + qty > max_buy:
            continue
        included.add(name)
        bought += qty

    def cost(include: set[str]) -> int:
        n_buy = sum(counts[name] for name in include)
        n_proxy = total_cards - n_buy
        used = {chosen[name].seller_id for name in include}
        cards = sum(chosen[name].price_cents * counts[name] for name in include)
        fees = int(round(cards * BUYER_FEE_RATE))
        return cards + ship_cents * len(used) + fees + proxy_cost_cents(n_proxy)

    changed = True
    while changed and included:
        changed = False
        by_seller: dict[str, list[str]] = {}
        for name in included:
            by_seller.setdefault(chosen[name].seller_id, []).append(name)
        base = cost(included)
        for _seller_id, card_names in by_seller.items():
            trial = included - set(card_names)
            if cost(trial) < base:
                included = trial
                changed = True
                break

    buys = [
        PackedBuy(
            card_name=name,
            quantity=counts[name],
            seller_id=chosen[name].seller_id,
            seller_name=chosen[name].seller_name or names.get(chosen[name].seller_id, ""),
            price_cents=chosen[name].price_cents,
            listing=listings[name],
        )
        for name in sorted(included, key=str.casefold)
        if name in listings
    ]
    return buys, cost(included)


def greedy_seller_plan(
    coverage: dict[str, dict[str, Offer]],
    counts: dict[str, int],
    listings: dict[str, Listing],
    names: dict[str, str],
    ship_cents: int = US_SHIP_CENTS,
) -> tuple[list[str], list[PackedBuy], int]:
    empty_cost = proxy_cost_cents(sum(counts.values()))
    selected: list[str] = []
    best_buys: list[PackedBuy] = []
    best_cost = empty_cost

    ranked = sorted(
        coverage,
        key=lambda sid: (
            -sum(
                1
                for name, offer in coverage[sid].items()
                if counts.get(name, 0)
                and offer.available >= counts[name]
                and offer.price_cents < 75
            ),
            -sum(
                1
                for name, offer in coverage[sid].items()
                if counts.get(name, 0) and offer.available >= counts[name]
            ),
        ),
    )[:80]

    for _ in range(MAX_SELLERS):
        best_add: tuple[int, str, list[PackedBuy]] | None = None
        for seller_id in ranked:
            if seller_id in selected:
                continue
            buys, packed_cost = pack_sellers(
                selected + [seller_id], coverage, counts, listings, names, ship_cents
            )
            if packed_cost < best_cost and (best_add is None or packed_cost < best_add[0]):
                best_add = (packed_cost, seller_id, buys)
        if best_add is None:
            break
        best_cost, seller_id, best_buys = best_add
        selected.append(seller_id)

    for seller_id in ranked[:40]:
        buys, packed_cost = pack_sellers(
            [seller_id], coverage, counts, listings, names, ship_cents
        )
        if packed_cost < best_cost:
            best_cost = packed_cost
            best_buys = buys
            selected = [seller_id]

    top = ranked[:12]
    for i, seller_a in enumerate(top):
        for seller_b in top[i + 1 :]:
            buys, packed_cost = pack_sellers(
                [seller_a, seller_b], coverage, counts, listings, names, ship_cents
            )
            if packed_cost < best_cost:
                best_cost = packed_cost
                best_buys = buys
                selected = [seller_a, seller_b]

    return selected, best_buys, best_cost


def plan_from_buys(
    buys: list[PackedBuy],
    counts: dict[str, int],
    names: dict[str, str],
    ship_cents: int,
    notes: list[str],
) -> ShippingPlan:
    buy_names = {row.card_name for row in buys}
    proxy_names = sorted((name for name in counts if name not in buy_names), key=str.casefold)
    proxy_cards = sum(counts[name] for name in proxy_names)
    card_cents = sum(row.price_cents * row.quantity for row in buys)
    seller_ids = sorted({row.seller_id for row in buys})
    fee = int(round(card_cents * BUYER_FEE_RATE))
    sellers: list[dict[str, Any]] = []
    for seller_id in seller_ids:
        rows = [row for row in buys if row.seller_id == seller_id]
        sellers.append(
            {
                "seller_id": seller_id,
                "seller_name": rows[0].seller_name or names.get(seller_id, ""),
                "cards": sum(row.quantity for row in rows),
                "unique": len(rows),
                "card_usd": round(sum(row.price_cents * row.quantity for row in rows) / 100, 2),
            }
        )
    sellers.sort(key=lambda row: -int(row["cards"]))
    unit = proxy_unit_price(proxy_cards) if proxy_cards else 0.0
    return ShippingPlan(
        buys=buys,
        proxy_names=proxy_names,
        estimated_card_cents=card_cents,
        estimated_ship_cents=ship_cents * len(seller_ids),
        estimated_fee_cents=fee,
        proxy_cards=proxy_cards,
        proxy_unit_usd=unit,
        proxy_print_usd=round(unit * proxy_cards, 2),
        sellers=sellers,
        notes=notes,
    )


def decisions_from_plan(
    plan: ShippingPlan,
    counts: dict[str, int],
    listings: dict[str, Listing],
    pick_reasons: dict[str, str],
) -> list[Decision]:
    buy_map = {row.card_name: row for row in plan.buys}
    out: list[Decision] = []
    for name, quantity in sorted(counts.items(), key=lambda item: item[0].casefold()):
        listing = listings.get(name)
        packed = buy_map.get(name)
        if packed is not None:
            seller = packed.seller_name or packed.seller_id[:8]
            out.append(
                Decision(
                    name,
                    quantity,
                    "manapool",
                    packed.price_cents,
                    packed.listing,
                    f"seller_pack:{seller}",
                    packed.seller_id,
                    packed.seller_name,
                )
            )
            continue
        if listing is None or listing.price_cents is None:
            reason = pick_reasons.get(name, "no_manapool_listing")
            if not reason.startswith("no_"):
                reason = "no_manapool_listing"
        else:
            reason = "proxy_cheaper_than_shipped_single"
        out.append(
            Decision(
                name,
                quantity,
                "proxy",
                listing.price_cents if listing else None,
                listing,
                reason,
            )
        )
    return out


def parse_optimizer_payload(raw: bytes) -> dict[str, Any]:
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        raise ValueError("empty optimizer response")
    last = [line for line in text.splitlines() if line.strip()][-1]
    return json.loads(last)


def extract_optimizer_totals(result: dict[str, Any]) -> dict[str, Any]:
    totals = result.get("totals") or result.get("totals") or {}
    subtotal = totals.get("subtotal_cents", totals.get("subtotal_cents"))
    shipping = totals.get("shipping_cents", totals.get("shipping_cents"))
    total = totals.get("total_cents", totals.get("total_cents"))
    sellers = totals.get("seller_count", totals.get("seller_count"))
    fee = totals.get("buyer_fee_cents", totals.get("buyer_fee_cents")) or 0
    if total is None and subtotal is not None and shipping is not None:
        total = int(subtotal) + int(shipping) + int(fee or 0)
    return {
        "subtotal_cents": subtotal,
        "shipping_cents": shipping,
        "fee_cents": fee,
        "total_cents": total,
        "seller_count": sellers,
        "cart_lines": len(result.get("cart") or result.get("cart") or []),
    }


def optimizer_auth_headers() -> dict[str, str] | None:
    email = os.environ.get("MANAPOOL_EMAIL") or os.environ.get("MANAPOOL_EMAIL")
    token = os.environ.get("MANAPOOL_TOKEN") or os.environ.get("MANAPOOL_API_TOKEN")
    if not email or not token:
        return None
    return {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-ManaPool-Email": email,
        "X-ManaPool-Access-Token": token,
    }


def cart_from_buys(buys: list[PackedBuy]) -> list[dict[str, Any]]:
    return [
        {
            "type": "uri",
            "uri": row.listing.url,
            "quantity_requested": row.quantity,
            "language_ids": ["EN"],
            "finish_ids": ["NF"],
            "condition_ids": ["NM", "LP"],
        }
        for row in buys
    ]


def quote_optimizer(buys: list[PackedBuy], model: str) -> dict[str, Any]:
    headers = optimizer_auth_headers()
    if headers is None:
        return {"skipped": True, "reason": "set MANAPOOL_EMAIL and MANAPOOL_TOKEN to quote"}
    cart = cart_from_buys(buys)
    bodies = [
        (OPTIMIZER_URL, {"cart": cart, "model": model, "destination_country": "US"}),
    ]
    last_error = ""
    for url, body in bodies:
        data = json.dumps(body).encode()
        request = urllib.request.Request(url, data=data, method="POST", headers=headers)
        started = time.time()
        try:
            with urllib.request.urlopen(request, timeout=OPTIMIZER_TIMEOUT_S) as response:
                raw = response.read()
            result = parse_optimizer_payload(raw)
            totals = extract_optimizer_totals(result)
            totals["model"] = model
            totals["url"] = url
            totals["seconds"] = round(time.time() - started, 1)
            totals["ok"] = True
            return totals
        except urllib.error.HTTPError as exc:
            last_error = f"{url} HTTP {exc.code} {exc.read()[:300]!r}"
        except Exception as exc:  # noqa: BLE001 — quote is best-effort
            last_error = f"{url} {type(exc).__name__}: {exc}"
    return {"ok": False, "model": model, "error": last_error}


def build_shipping_plan(
    counts: dict[str, int],
    listings: dict[str, Listing],
    pick_reasons: dict[str, str],
    cache_dir: Path,
    refresh_pages: bool,
    run_optimizer: bool,
) -> tuple[ShippingPlan, list[Decision]]:
    page_dir = cache_dir / "manapool-pages"
    offers, names, errors = collect_offers(listings, page_dir, refresh_pages)
    notes = [f"offers:{len(offers)} sellers:{len({row.seller_id for row in offers})}"]
    if errors:
        notes.append(f"page_errors:{len(errors)}")
    coverage = best_offer_index(offers)
    selected, buys, _cost = greedy_seller_plan(coverage, counts, listings, names)
    plan = plan_from_buys(buys, counts, names, US_SHIP_CENTS, notes)
    plan.notes.append(f"selected_sellers:{len(selected)}")

    proxy_all = proxy_cost_cents(sum(counts.values())) / 100
    if plan.estimated_total_usd >= proxy_all:
        plan = plan_from_buys(
            [],
            counts,
            names,
            US_SHIP_CENTS,
            plan.notes
            + [f"greedy_lost_to_proxy_all:{plan.estimated_total_usd:.2f}>={proxy_all:.2f}"],
        )

    if run_optimizer and plan.buys:
        quotes = []
        for model in ("fewest_packages", "lowest_price"):
            print(f"Quoting optimizer model={model} for {len(plan.buys)} lines …")
            quotes.append(quote_optimizer(plan.buys, model))
            time.sleep(2)
        plan.optimizer = {"quotes": quotes}
        good = [row for row in quotes if row.get("ok") and row.get("total_cents") is not None]
        if good:
            best = min(good, key=lambda row: int(row["total_cents"]))
            plan.estimated_card_cents = int(
                best.get("subtotal_cents") or plan.estimated_card_cents
            )
            plan.estimated_ship_cents = int(
                best.get("shipping_cents") or plan.estimated_ship_cents
            )
            plan.estimated_fee_cents = int(best.get("fee_cents") or 0)
            plan.notes.append(
                f"optimizer:{best.get('model')} total=${int(best['total_cents']) / 100:.2f} "
                f"sellers={best.get('seller_count')}"
            )

    decisions = decisions_from_plan(plan, counts, listings, pick_reasons)
    return plan, decisions
