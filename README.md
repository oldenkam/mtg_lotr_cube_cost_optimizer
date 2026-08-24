# LOTR cube cost optimizer

Splits [the LOTR Cube](https://cubecobra.com/cube/list/lotrcube) into:

1. Cards to buy as real singles on [ManaPool](https://manapool.com)
2. Cards to paste into [Printing Proxies](https://www.printingproxies.com/)

Default mode **ignores the old $1 cutoff** and packs **one (or few) sellers** so shipping does not wipe out cheap bulk.

## Why not $1?

A $0.15 common that needs its own shipment is more expensive than a $0.75 proxy. ManaPool’s public price feed has **no seller field**. The buyer optimizer also cannot pin a seller id. What *does* work:

- Each card page’s `__data.json` lists every live offer (`sellerId`, `priceCents`, qty, finish, condition, country).
- We cache those, greedily pick the seller whose cube coverage beats proxy print + **~$5.99 package shipping**.
- We cap real buys at **160 copies** so the other **200 stay in Printing Proxies’ $0.75 tier**.
- `POST /api/v1/buyer/optimizer` with `model: fewest_packages` then confirms one package. This script **never places an order**.

Nonfoil English NM/LP, US sellers only. Foil-only promos are not chosen as the cheap copy (that used to 409 the optimizer).

## Latest split (this cube)

| | |
| --- | --- |
| ManaPool | **160** cards, **1** seller, optimizer **$34.12** ($27.00 + $5.99 ship + $1.13 fees) |
| Proxies | **200** cards ≈ **$150** at $0.75 (plus Printing Proxies shipping, unknown) |
| All-in | **~$184** vs **$270** to proxy all 360 |

4× Nazgûl, 4× Shire Terrace, The One Ring, and the other expensive/sparse cards are on the proxy list.

## Run

Python 3.11+ (stdlib only):

```bash
python3 cube_cost.py --skip-optimizer
```

Quote the packed cart (needs env, ~90s, no purchase):

```bash
export MANAPOOL_EMAIL='you@example.com'
export MANAPOOL_TOKEN='mpat_…'
python3 cube_cost.py
```

Re-download cube, prices, and card pages:

```bash
python3 cube_cost.py --refresh --refresh-pages --skip-optimizer
```

Old under-$1 split (not recommended):

```bash
python3 cube_cost.py --mode threshold
```

## Output

| File | Use |
| --- | --- |
| `output/manapool_buylist.txt` | Add these printings on ManaPool, then Optimize → fewest packages |
| `output/manapool_buylist.csv` | Same list with URLs, seller id, and per-card prices |
| `output/manapool_checkout.txt` | Optimizer quote and how to check out |
| `output/proxy_buylist.txt` | Paste into Printing Proxies (`quantity name`) |
| `output/all_decisions.csv` | Every card and why |
| `output/shipping_plan.json` | Seller pack + notes |
| `output/summary.json` | Totals |

```bash
python3 -m unittest discover -s tests
```
