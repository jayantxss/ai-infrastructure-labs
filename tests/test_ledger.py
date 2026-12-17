import tempfile
import unittest
from pathlib import Path

from ledger.store import Ledger, LedgerError


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.ledger = Ledger(Path(self.temp_dir.name) / "ledger.db")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_transfer_is_atomic_and_idempotent(self):
        self.ledger.create_account("alice", 5000)
        self.ledger.create_account("bob")

        first = self.ledger.transfer("request-1", "alice", "bob", 1250)
        retry = self.ledger.transfer("request-1", "alice", "bob", 1250)

        self.assertFalse(first["idempotent"])
        self.assertTrue(retry["idempotent"])
        self.assertEqual(first["payment_id"], retry["payment_id"])
        self.assertEqual(self.ledger.get_account("alice")["balance_minor"], 3750)
        self.assertEqual(self.ledger.get_account("bob")["balance_minor"], 1250)

    def test_insufficient_funds_does_not_change_balances(self):
        self.ledger.create_account("alice", 100)
        self.ledger.create_account("bob")

        with self.assertRaises(LedgerError) as raised:
            self.ledger.transfer("request-2", "alice", "bob", 101)

        self.assertEqual(raised.exception.code, "insufficient_funds")
        self.assertEqual(self.ledger.get_account("alice")["balance_minor"], 100)
        self.assertEqual(self.ledger.get_account("bob")["balance_minor"], 0)

    def test_idempotency_key_cannot_be_reused_for_another_payment(self):
        self.ledger.create_account("alice", 500)
        self.ledger.create_account("bob")
        self.ledger.create_account("carol")
        self.ledger.transfer("request-3", "alice", "bob", 100)

        with self.assertRaises(LedgerError) as raised:
            self.ledger.transfer("request-3", "alice", "carol", 100)

        self.assertEqual(raised.exception.code, "idempotency_conflict")
        self.assertEqual(self.ledger.get_account("alice")["balance_minor"], 400)
        self.assertEqual(self.ledger.get_account("carol")["balance_minor"], 0)

    def test_rejects_non_integer_amounts(self):
        self.ledger.create_account("alice", 500)
        self.ledger.create_account("bob")

        with self.assertRaises(LedgerError) as raised:
            self.ledger.transfer("request-4", "alice", "bob", True)

        self.assertEqual(raised.exception.code, "invalid_amount")
        self.assertEqual(self.ledger.get_account("alice")["balance_minor"], 500)


if __name__ == "__main__":
    unittest.main()
