import re
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


_ACCOUNT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MAX_AMOUNT_MINOR = 1_000_000_000_000


class LedgerError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


class Ledger:
    def __init__(self, database_path):
        self.database_path = str(database_path)
        Path(self.database_path).parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS accounts (
                    account_id TEXT PRIMARY KEY,
                    balance_minor INTEGER NOT NULL CHECK (balance_minor >= 0),
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS payments (
                    payment_id TEXT PRIMARY KEY,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    from_account TEXT NOT NULL REFERENCES accounts(account_id),
                    to_account TEXT NOT NULL REFERENCES accounts(account_id),
                    amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
                    created_at TEXT NOT NULL
                );
                """
            )

    def _connect(self):
        connection = sqlite3.connect(self.database_path, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    @staticmethod
    def _validate_account_id(account_id):
        if not isinstance(account_id, str) or not _ACCOUNT_ID.fullmatch(account_id):
            raise LedgerError(400, "invalid_account_id", "Account ID format is invalid")

    @staticmethod
    def _validate_amount(amount_minor, allow_zero=False):
        if type(amount_minor) is not int:
            raise LedgerError(400, "invalid_amount", "Amount must be an integer in minor units")
        minimum = 0 if allow_zero else 1
        if amount_minor < minimum or amount_minor > _MAX_AMOUNT_MINOR:
            raise LedgerError(400, "invalid_amount", "Amount is outside the allowed range")

    @staticmethod
    def _account(row):
        return {
            "account_id": row["account_id"],
            "balance_minor": row["balance_minor"],
            "created_at": row["created_at"],
        }

    @staticmethod
    def _payment(row, idempotent=False):
        return {
            "payment_id": row["payment_id"],
            "idempotency_key": row["idempotency_key"],
            "from_account": row["from_account"],
            "to_account": row["to_account"],
            "amount_minor": row["amount_minor"],
            "created_at": row["created_at"],
            "idempotent": idempotent,
        }

    def check_ready(self):
        with closing(self._connect()) as connection:
            connection.execute("SELECT 1").fetchone()

    def list_accounts(self):
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT account_id, balance_minor, created_at FROM accounts ORDER BY account_id"
            ).fetchall()
        return [self._account(row) for row in rows]

    def get_account(self, account_id):
        self._validate_account_id(account_id)
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT account_id, balance_minor, created_at FROM accounts WHERE account_id=?",
                (account_id,),
            ).fetchone()
        if row is None:
            raise LedgerError(404, "account_not_found", "Account was not found")
        return self._account(row)

    def create_account(self, account_id, initial_balance_minor=0):
        self._validate_account_id(account_id)
        self._validate_amount(initial_balance_minor, allow_zero=True)
        created_at = datetime.now(timezone.utc).isoformat()
        try:
            with closing(self._connect()) as connection, connection:
                connection.execute(
                    "INSERT INTO accounts(account_id, balance_minor, created_at) VALUES (?, ?, ?)",
                    (account_id, initial_balance_minor, created_at),
                )
        except sqlite3.IntegrityError as error:
            raise LedgerError(409, "account_exists", "Account ID already exists") from error
        return self.get_account(account_id)

    def get_payment(self, idempotency_key):
        if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 128:
            raise LedgerError(400, "invalid_idempotency_key", "Idempotency key is invalid")
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM payments WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
        if row is None:
            raise LedgerError(404, "payment_not_found", "Payment was not found")
        return self._payment(row)

    def transfer(self, idempotency_key, from_account, to_account, amount_minor):
        if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 128:
            raise LedgerError(400, "invalid_idempotency_key", "Idempotency key is invalid")
        self._validate_account_id(from_account)
        self._validate_account_id(to_account)
        self._validate_amount(amount_minor)
        if from_account == to_account:
            raise LedgerError(400, "same_account", "Source and destination must differ")

        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM payments WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
            if existing is not None:
                same_request = (
                    existing["from_account"] == from_account
                    and existing["to_account"] == to_account
                    and existing["amount_minor"] == amount_minor
                )
                if not same_request:
                    raise LedgerError(
                        409,
                        "idempotency_conflict",
                        "Idempotency key was already used for a different payment",
                    )
                connection.commit()
                return self._payment(existing, idempotent=True)

            source = connection.execute(
                "SELECT balance_minor FROM accounts WHERE account_id=?", (from_account,)
            ).fetchone()
            destination = connection.execute(
                "SELECT account_id FROM accounts WHERE account_id=?", (to_account,)
            ).fetchone()
            if source is None or destination is None:
                raise LedgerError(404, "account_not_found", "Source or destination account was not found")
            if source["balance_minor"] < amount_minor:
                raise LedgerError(409, "insufficient_funds", "Source account has insufficient funds")

            connection.execute(
                "UPDATE accounts SET balance_minor=balance_minor-? WHERE account_id=?",
                (amount_minor, from_account),
            )
            connection.execute(
                "UPDATE accounts SET balance_minor=balance_minor+? WHERE account_id=?",
                (amount_minor, to_account),
            )
            payment = {
                "payment_id": str(uuid.uuid4()),
                "idempotency_key": idempotency_key,
                "from_account": from_account,
                "to_account": to_account,
                "amount_minor": amount_minor,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            connection.execute(
                """
                INSERT INTO payments(
                    payment_id, idempotency_key, from_account, to_account, amount_minor, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    payment["payment_id"],
                    payment["idempotency_key"],
                    payment["from_account"],
                    payment["to_account"],
                    payment["amount_minor"],
                    payment["created_at"],
                ),
            )
            connection.commit()
            return dict(payment, idempotent=False)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
