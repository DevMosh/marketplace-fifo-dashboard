import unittest

from app import connect, initialize, record, report


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        self.addCleanup(self.db.close)
        initialize(self.db)

    def test_seed_reconciles_fifo_margin_and_inventory(self):
        totals, products, channels, stock, receipts, sales, breakdown = report(
            self.db, "2026-12-01", "2026-12-31")
        self.assertEqual((totals["revenue"], totals["fifo_cost"], totals["fees"], totals["profit"]),
                         (690_000, 400_000, 129_000, 161_000))
        self.assertEqual([row["profit"] for row in products], [85_000, 76_000])
        self.assertEqual([row["profit"] for row in channels], [141_000, 20_000])
        self.assertEqual([(r["product"], r["quantity"], r["value"]) for r in stock],
                         [("A", 1, 100_000), ("B", 3, 180_000)])
        self.assertEqual(len(receipts), 3)
        self.assertEqual([(lot["quantity"], lot["unit_cost"]) for lot in breakdown[sales[0]["id"]]],
                         [(1, 80_000), (1, 100_000)])

    def test_period_does_not_reset_fifo_or_include_later_operations(self):
        totals, _, _, stock, receipts, sales, _ = report(self.db, "2026-12-06", "2026-12-06")
        self.assertEqual((totals["sales"], totals["fifo_cost"], totals["profit"]), (1, 100_000, 20_000))
        self.assertEqual(sales[0]["channel"], "WB")
        self.assertEqual(receipts, [])
        self.assertEqual([(r["product"], r["quantity"]) for r in stock], [("A", 1), ("B", 5)])

    def test_backdated_receipt_reallocates_and_invalid_sale_rolls_back(self):
        record(self.db, ("2026-11-30", "A", 1, 50_000, None, 0, 0, 0))
        totals, _, _, stock, _, _, _ = report(self.db, "2026-12-01", "2026-12-31")
        self.assertEqual((totals["fifo_cost"], totals["profit"], stock[0]["quantity"]), (350_000, 211_000, 2))
        with self.assertRaisesRegex(ValueError, "не хватает"):
            record(self.db, ("2026-12-02", "A", 3, 150_000, "Ozon", 0, 0, 0))
        result = report(self.db, "2026-12-01", "2026-12-31")[0]
        self.assertEqual(dict(totals), dict(result))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM operation").fetchone()[0], 7)


if __name__ == "__main__":
    unittest.main()
