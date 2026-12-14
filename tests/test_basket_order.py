"""Brand-only modal pack ranking must not depend on the order of quotes.

crawler#595: a brand-only line (nutella, no size) ranks each store's MODAL
normalized pack size above the cheapest pack. The modal preference was
evaluated with a stale ``store_id`` left over from the grouping loop, so a
store's winner depended on which store happened to own the last price row.
Each occurrence must be ranked with its own store's modal sizes.
"""

import random
from datetime import date
from decimal import Decimal

from tests.test_basket_large_list_517 import listing, quote, stub_line

DAY = date(2026, 12, 11)
D = Decimal


def test_brand_only_modal_winner_independent_of_quote_order(monkeypatch):
    listings = [
        listing(1, 101, "Nutella 200 g", "kg", "0.200 kg"),
        listing(2, 102, "Nutella 200 g", "kg", "0.200 kg"),
        listing(3, 103, "Nutella 400 g", "kg", "0.400 kg"),
        listing(4, 104, "Nutella 400 g", "kg", "0.400 kg"),
    ]
    quotes = [
        quote(1, 1, D("2.49")),
        quote(1, 2, D("2.49")),
        quote(2, 1, D("2.99")),
        quote(3, 1, D("1.99")),
        quote(3, 2, D("1.99")),
        quote(4, 2, D("2.89")),
    ]
    chains = {1: "lidl", 2: "lidl"}
    expected = {1: (1, 249), 2: (3, 199)}

    for order_name, rows in (
        ("original", list(quotes)),
        ("reversed", list(reversed(quotes))),
        ("shuffled", random.Random(595).sample(quotes, len(quotes))),
    ):
        lookup, _ = stub_line(monkeypatch, listings, rows, chains)
        winners, _ = lookup("nutella", D(1), None, None)
        got = {
            store: (cand.cp_id, int(cand.eff_price * 100))
            for store, cand in winners.items()
        }
        assert got == expected, f"order={order_name}: {got}"
