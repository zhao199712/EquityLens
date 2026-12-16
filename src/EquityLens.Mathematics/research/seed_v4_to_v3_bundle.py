"""Adapt a seed v4 research file (schema equitylens-research-v4) to the v3 bundle shape.

`research/variance_model_comparison.py` reads the v3 bundle layout
(`tables.security`, `tables.market_price`, `selection`). Seed v4 instead carries
per-session records with official-corporate-action adjusted OHLC. This adapter
maps them without changing any research code:

- open/high/low/close = v4 adj_open/adj_high/adj_low/adj_close, and
  adjusted_close = adj_close, so the loader's adjusted/close scale factor is 1.
- Only `status == "observed"` rows with complete adjusted OHLC are kept;
  suspended rows (explicit nulls in v4) are dropped, never forward filled.
- v4 has no portfolio weights, so `selection` (snapshot weights) is copied from
  a v3-derived file that carries it (seed v3 bundle or the repaired research
  prices file).

The v4 input can be the research json.gz or the `prices.parquet` pinned by
`data/seed/research-lock.json` (same per-session columns, more tickers). For
parquet, only the lock's `tickers` are kept, which reproduces the json.gz rows
exactly; reading it needs pyarrow.

Usage:
    python -I research/seed_v4_to_v3_bundle.py \
        prices.parquet \
        equitylens-repaired-research-prices-v1.json.gz \
        bundle-v4-as-v3.json.gz

Research only. Seed data is private and must not be committed.
"""

import gzip
import json
import sys
from pathlib import Path

RESEARCH_LOCK = Path(__file__).resolve().parents[3] / "data/seed/research-lock.json"


def load_v4(path: str) -> dict:
    if not path.endswith(".parquet"):
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            return json.load(handle)
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    lock = json.loads(RESEARCH_LOCK.read_text())
    table = pq.read_table(path)
    table = table.filter(pc.is_in(table["ticker"], value_set=pa.array(lock["tickers"])))
    records = table.to_pylist()
    for row in records:
        row["date"] = row["date"].isoformat()
    return {"schema": lock["schema"], "as_of": lock["asOf"], "records": records}


def main() -> None:
    if len(sys.argv) != 4:
        raise SystemExit(__doc__)
    v4_path, selection_source, out_path = sys.argv[1:4]
    v4 = load_v4(v4_path)
    if v4.get("schema") != "equitylens-research-v4":
        raise SystemExit(f"unexpected schema {v4.get('schema')!r}")
    with gzip.open(selection_source, "rt", encoding="utf-8") as handle:
        selection = json.load(handle)["selection"]

    tickers = sorted({row["ticker"] for row in v4["records"]})
    ids = {ticker: i + 1 for i, ticker in enumerate(tickers)}
    prices, skipped = [], 0
    for row in v4["records"]:
        values = [row.get(key) for key in ("adj_open", "adj_high", "adj_low", "adj_close")]
        if row["status"] != "observed" or None in values:
            skipped += 1
            continue
        o, h, l, c = values
        prices.append({
            "security_id": ids[row["ticker"]], "interval": "1d", "price_time": f"{row['date']}T00:00:00+08:00",
            "open": o, "high": h, "low": l, "close": c, "adjusted_close": c, "volume": row.get("volume"),
        })
    bundle = {
        "tables": {"security": [{"id": i, "ticker": t} for t, i in ids.items()], "market_price": prices},
        "selection": selection, "excludedPrices": [], "historyAudit": {},
        "adaptedFrom": {"schema": v4["schema"], "asOf": v4["as_of"]},
    }
    with gzip.open(out_path, "wt", encoding="utf-8") as handle:
        json.dump(bundle, handle)
    print(f"rows={len(prices)} skipped={skipped} tickers={tickers}")


if __name__ == "__main__":
    main()
