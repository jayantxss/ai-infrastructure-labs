import json
import logging
import os
import uuid
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from monitor.dashboard import DASHBOARD_HTML
from monitor.llm import analyze_alert, validate_provider_config


_MAX_BODY_BYTES = 64 * 1024
_NTFY_TIMEOUT_SECONDS = 10
_MAX_STORED_EVENTS = 100


class AlertStore:
    def __init__(self):
        self._events = deque(maxlen=_MAX_STORED_EVENTS)
        self._lock = Lock()

    def add(self, context, analysis):
        event = {
            "id": uuid.uuid4().hex,
            "received_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "status": context["status"],
            "alerts": context["alerts"],
            "analysis": analysis,
        }
        with self._lock:
            self._events.appendleft(event)
        return event

    def recent(self):
        with self._lock:
            return list(self._events)


def alert_context(payload):
    status = payload.get("status", "unknown")
    alerts = payload.get("alerts", [])
    if not isinstance(alerts, list):
        raise ValueError("Alertmanager payload 'alerts' must be a list")
    summaries = []
    for alert in alerts[:10]:
        if not isinstance(alert, dict):
            raise ValueError("Each Alertmanager alert must be an object")
        labels = alert.get("labels") or {}
        annotations = alert.get("annotations") or {}
        if not isinstance(labels, dict) or not isinstance(annotations, dict):
            raise ValueError("Alert labels and annotations must be objects")
        bounded_labels = {
            str(key)[:64]: str(value)[:128]
            for key, value in list(labels.items())[:12]
        }
        summaries.append(
            {
                "name": str(labels.get("alertname", "UnknownAlert"))[:120],
                "severity": str(labels.get("severity", "unknown"))[:32],
                "status": str(alert.get("status", status))[:32],
                "summary": str(annotations.get("summary", ""))[:500],
                "description": str(annotations.get("description", ""))[:1000],
                "labels": bounded_labels,
            }
        )
    return {"status": str(status)[:32], "alerts": summaries}


def send_notification(message, title, ntfy_url, token):
    headers = {
        "Content-Type": "text/plain; charset=utf-8",
        "Title": title[:120],
        "Priority": "urgent" if "critical" in title.lower() else "high",
        "Tags": "warning",
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    request = Request(ntfy_url, data=message.encode("utf-8"), headers=headers, method="POST")
    try:
        with urlopen(request, timeout=_NTFY_TIMEOUT_SECONDS) as response:
            response.read()
    except (HTTPError, URLError, TimeoutError, OSError) as error:
        raise RuntimeError("Push notification delivery failed: %s" % error) from error


def process_alert(
    payload,
    provider,
    base_url,
    model,
    api_key,
    ntfy_url,
    ntfy_token,
    alert_store=None,
):
    context = alert_context(payload)
    if not context["alerts"]:
        return
    first = context["alerts"][0]
    status = context["status"]
    title = "%s [%s]: %s" % (status.upper(), first["severity"].upper(), first["name"])
    details = json.dumps(context, ensure_ascii=True, indent=2)
    try:
        analysis = analyze_alert(context, provider, base_url, model, api_key)
    except RuntimeError as error:
        logging.error("%s triage unavailable: %s", provider, error)
        analysis = "LLM triage unavailable. Check the alert and application logs."
    message = "Alert details:\n%s\n\nAI triage:\n%s" % (details, analysis)
    if alert_store is not None:
        alert_store.add(context, analysis)
    if ntfy_url:
        send_notification(message, title, ntfy_url, ntfy_token)


def make_handler(provider, base_url, model, api_key, ntfy_url, ntfy_token, alert_store=None):
    store = alert_store if alert_store is not None else AlertStore()

    class RequestHandler(BaseHTTPRequestHandler):
        server_version = "IncidentTriage/1.0"

        def log_message(self, format_string, *args):
            logging.info("%s - %s", self.address_string(), format_string % args)

        def _send(self, status, payload):
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_dashboard(self):
            body = DASHBOARD_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; script-src 'unsafe-inline'; "
                "style-src 'unsafe-inline'; connect-src 'self'",
            )
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/healthz":
                self._send(200, {"status": "ok"})
            elif self.path in ("/", "/ui"):
                self._send_dashboard()
            elif self.path == "/api/v1/alerts":
                self._send(200, {"alerts": store.recent()})
            else:
                self._send(404, {"error": "not_found"})

        def do_POST(self):
            if self.path != "/api/v1/alerts":
                self._send(404, {"error": "not_found"})
                return
            try:
                content_length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send(400, {"error": "invalid_content_length"})
                return
            if content_length <= 0 or content_length > _MAX_BODY_BYTES:
                self._send(413, {"error": "invalid_body_size"})
                return
            try:
                payload = json.loads(self.rfile.read(content_length).decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("Alertmanager payload must be a JSON object")
                process_alert(
                    payload,
                    provider,
                    base_url,
                    model,
                    api_key,
                    ntfy_url,
                    ntfy_token,
                    store,
                )
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
                self._send(400, {"error": "invalid_alert_payload", "message": str(error)})
                return
            except RuntimeError:
                logging.exception("Could not process Alertmanager notification")
                self._send(502, {"error": "notification_delivery_failed"})
                return
            self._send(202, {"status": "accepted"})

    return RequestHandler


def main():
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    provider = os.environ.get("LLM_PROVIDER", "none").lower()
    base_url = os.environ.get("LLM_BASE_URL", "")
    model = os.environ.get("LLM_MODEL", "lfm3-omni:latest")
    api_key = os.environ.get("LLM_API_KEY", "")
    ntfy_url = os.environ.get("NTFY_URL", "")
    ntfy_token = os.environ.get("NTFY_TOKEN", "")
    try:
        base_url = validate_provider_config(provider, base_url, model, api_key)
    except ValueError as error:
        raise RuntimeError(str(error)) from error
    if ntfy_url:
        ntfy_parts = urlsplit(ntfy_url)
        if ntfy_parts.scheme not in ("http", "https") or not ntfy_parts.netloc:
            raise RuntimeError("NTFY_URL must be an HTTP(S) ntfy topic URL")
    alert_store = AlertStore()
    port = int(os.environ.get("PORT", "8090"))
    server = ThreadingHTTPServer(
        ("0.0.0.0", port),
        make_handler(
            provider,
            base_url,
            model,
            api_key,
            ntfy_url,
            ntfy_token,
            alert_store,
        ),
    )
    server.daemon_threads = True
    logging.info("Incident receiver listening on port %d", port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logging.info("Shutting down incident receiver")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
