import threading
from collections import defaultdict


class Metrics:
    def __init__(self):
        self._lock = threading.Lock()
        self._requests = defaultdict(int)
        self._payments = defaultdict(int)

    def request(self, method, route, status):
        with self._lock:
            self._requests[(method, route, status)] += 1

    def payment(self, result):
        with self._lock:
            self._payments[result] += 1

    def render(self):
        with self._lock:
            requests = dict(self._requests)
            payments = dict(self._payments)
        lines = [
            "# HELP ledger_http_requests_total HTTP requests handled by the ledger API.",
            "# TYPE ledger_http_requests_total counter",
        ]
        for (method, route, status), value in sorted(requests.items()):
            lines.append(
                'ledger_http_requests_total{method="%s",route="%s",status="%s"} %d'
                % (method, route, status, value)
            )
        lines.extend(
            [
                "# HELP ledger_payments_total Payment requests by outcome.",
                "# TYPE ledger_payments_total counter",
            ]
        )
        for result, value in sorted(payments.items()):
            lines.append('ledger_payments_total{result="%s"} %d' % (result, value))
        return "\n".join(lines) + "\n"
