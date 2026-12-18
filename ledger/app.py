import json
import logging
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

from ledger.metrics import Metrics
from ledger.store import Ledger, LedgerError


_MAX_BODY_BYTES = 16 * 1024
_ACCOUNT_ROUTE = re.compile(r"^/api/accounts/[^/]+$")
_PAYMENT_ROUTE = re.compile(r"^/api/payments/[^/]+$")


def _read_json(handler):
    try:
        content_length = int(handler.headers.get("Content-Length", "0"))
    except ValueError as error:
        raise LedgerError(400, "invalid_content_length", "Content-Length must be an integer") from error
    if content_length <= 0 or content_length > _MAX_BODY_BYTES:
        raise LedgerError(413, "invalid_body_size", "Request body must be between 1 and 16384 bytes")
    try:
        payload = json.loads(handler.rfile.read(content_length).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise LedgerError(400, "invalid_json", "Request body must be valid JSON") from error
    if not isinstance(payload, dict):
        raise LedgerError(400, "invalid_json", "Request body must be a JSON object")
    return payload


def _route(path):
    if _ACCOUNT_ROUTE.fullmatch(path):
        return "/api/accounts/{account_id}"
    if _PAYMENT_ROUTE.fullmatch(path):
        return "/api/payments/{idempotency_key}"
    return path


def make_handler(ledger, metrics):
    class RequestHandler(BaseHTTPRequestHandler):
        server_version = "LedgerDemo/1.0"

        def log_message(self, format_string, *args):
            logging.info("%s - %s", self.address_string(), format_string % args)

        def _send(self, status, payload, content_type="application/json; charset=utf-8"):
            if content_type.startswith("application/json"):
                body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            else:
                body = payload.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)
            metrics.request(self.command, _route(urlsplit(self.path).path), status)

        def _dispatch(self):
            path = urlsplit(self.path).path
            try:
                if self.command == "GET":
                    self._get(path)
                elif self.command == "POST":
                    self._post(path)
                else:
                    self._send(405, {"error": "method_not_allowed"})
            except LedgerError as error:
                if path == "/api/payments":
                    metrics.payment("rejected")
                self._send(error.status, {"error": error.code, "message": str(error)})
            except Exception:
                logging.exception("Unhandled request error for %s %s", self.command, _route(path))
                self._send(500, {"error": "internal_error"})

        def _get(self, path):
            if path == "/healthz":
                self._send(200, {"status": "ok"})
            elif path == "/readyz":
                ledger.check_ready()
                self._send(200, {"status": "ready"})
            elif path == "/metrics":
                self._send(200, metrics.render(), "text/plain; version=0.0.4; charset=utf-8")
            elif path == "/api/accounts":
                self._send(200, {"accounts": ledger.list_accounts()})
            elif path.startswith("/api/accounts/"):
                account_id = unquote(path[len("/api/accounts/"):])
                self._send(200, ledger.get_account(account_id))
            elif path.startswith("/api/payments/"):
                key = unquote(path[len("/api/payments/"):])
                self._send(200, ledger.get_payment(key))
            elif path == "/debug/fail" and os.environ.get("ENABLE_FAULT_INJECTION", "").lower() == "true":
                raise RuntimeError("Deliberately injected application error")
            else:
                self._send(404, {"error": "not_found"})

        def _post(self, path):
            payload = _read_json(self)
            if path == "/api/accounts":
                account = ledger.create_account(
                    payload.get("account_id"),
                    payload.get("initial_balance_minor", 0),
                )
                self._send(201, account)
            elif path == "/api/payments":
                payment = ledger.transfer(
                    payload.get("idempotency_key"),
                    payload.get("from_account"),
                    payload.get("to_account"),
                    payload.get("amount_minor"),
                )
                metrics.payment("accepted")
                self._send(200 if payment["idempotent"] else 201, payment)
            else:
                self._send(404, {"error": "not_found"})

        def do_GET(self):
            self._dispatch()

        def do_POST(self):
            self._dispatch()

    return RequestHandler


def main():
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    ledger = Ledger(os.environ.get("LEDGER_DATABASE", "/data/ledger.db"))
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer((host, port), make_handler(ledger, Metrics()))
    server.daemon_threads = True
    logging.info("Payment ledger listening on %s:%d", host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logging.info("Shutting down payment ledger")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
