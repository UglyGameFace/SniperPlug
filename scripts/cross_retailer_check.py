"""Read-only live cross-retailer check for one product (owner-approved lanes).

Builds a minimal card from the arguments and runs the exact service the
public posting boundary uses — Target Redsky live search and the HP
known-SKU live price refetch — then prints the outcome as JSON. It never
posts anything and never writes a proof row (proof rows are written only
for proofs actually used on a post).

Usage:
    python3 scripts/cross_retailer_check.py --title "Fitbit Versa 4 Fitness Smartwatch" --price 119.95 --db data/sniperplug.sqlite3
    python3 scripts/cross_retailer_check.py --title "HP CE980A Toner Collection Unit" --price 27.19 --model CE980A --brand HP --db data/sniperplug.sqlite3
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aiosqlite  # noqa: E402

from sniperplug.services.cross_retailer_verify import run_cross_retailer_check  # noqa: E402


class _LocalDb:
    """Minimal Database stand-in over a local SQLite file (read path only)."""

    def __init__(self, path: str) -> None:
        self._path = path
        self.conn = None

    async def connect(self) -> None:
        self.conn = await aiosqlite.connect(self._path)
        self.conn.row_factory = aiosqlite.Row

    def require_conn(self):  # noqa: ANN202
        if self.conn is None:
            raise RuntimeError("not connected")
        return self.conn

    async def close(self) -> None:
        if self.conn is not None:
            await self.conn.close()
            self.conn = None


async def _main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--title", required=True)
    parser.add_argument("--price", required=True, type=float)
    parser.add_argument("--upc", default="")
    parser.add_argument("--model", default="")
    parser.add_argument("--brand", default="")
    parser.add_argument("--db", default="data/sniperplug.sqlite3")
    args = parser.parse_args()

    deal = SimpleNamespace(title=args.title, model=args.model or None, upc=args.upc or None)
    card = SimpleNamespace(
        label=args.title,
        embed=None,
        deal=deal,
        candidate=None,
        retailer="walmart",
        api_current_price=args.price,
        current_price=args.price,
        variant_attributes={"brand": args.brand} if args.brand else {},
        upc=args.upc or None,
    )

    db = _LocalDb(args.db)
    await db.connect()
    try:
        check = await run_cross_retailer_check(db, card)
    finally:
        await db.close()

    payload: dict[str, object] = {"outcome": check.outcome, "detail": check.detail, "lanes": list(check.lanes)}
    if check.proof is not None:
        proof = check.proof
        payload["proof"] = {
            "twin_retailer": proof.twin_retailer,
            "match_grade": proof.match_grade,
            "matched_identifier": proof.matched_identifier,
            "card_price": proof.card_price,
            "twin_price": proof.twin_price,
            "twin_product_url": proof.twin_product_url,
            "queries_used": proof.queries_used,
            "results_total": proof.results_total,
            "pages_scanned": proof.pages_scanned,
            "comparison_line": proof.comparison_line(),
        }
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
