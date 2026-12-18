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

from monitor.chat import collect_chat_context, validate_prometheus_url
from monitor.dashboard import DASHBOARD_HTML
from monitor.llm import (
    analyze_alert,
    answer_chat,
    validate_chat_config,
    validate_provider_config,
)


_MAX_BODY_BYTES = 64 * 1024
_MAX_CHAT_MESSAGES = 12
_MAX_CHAT_MESSAGE_CHARS = 2000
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


def chat_messages(payload):
    if not isinstance(payload, dict):
        raise ValueError("Chat request must be a JSON object")
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValueError("Chat request must contain a non-empty messages list")
    if len(messages) > _MAX_CHAT_MESSAGES:
        raise ValueError("Chat request contains too many messages")

    bounded_messages = []
    for message in messages:
        if not isinstance(message, dict):
            raise ValueError("Each chat message must be an object")
        role = message.get("role")
        content = message.get("content")
        if role not in ("user", "assistant"):
            raise ValueError("Chat message role must be user or assistant")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("Chat message content must be non-empty text")
        if len(content) > _MAX_CHAT_MESSAGE_CHARS:
            raise ValueError("Chat message is too long")
        bounded_messages.append({"role": role, "content": content.strip()})
    if bounded_messages[-1]["role"] != "user":
        raise ValueError("The latest chat message must be from the user")
    return bounded_messages


def make_handler(
    provider,
    base_url,
    model,
    api_key,
    ntfy_url,
    ntfy_token,
    alert_store=None,
    chat_enabled=False,
    chat_base_url="",
    chat_model="",
    prometheus_url="",
    kubernetes_access=True,
):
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
            is_chat = self.path == "/api/v1/chat"
            if self.path != "/api/v1/alerts" and not is_chat:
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
                if is_chat:
                    messages = chat_messages(payload)
                    if not chat_enabled:
                        self._send(503, {"error": "chat_not_configured"})
                        return
                    context = collect_chat_context(prometheus_url, kubernetes_access)
                    reply = answer_chat(messages, context, chat_base_url, chat_model)
                    self._send(200, {"reply": reply})
                    return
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
                error_name = "invalid_chat_request" if is_chat else "invalid_alert_payload"
                self._send(400, {"error": error_name, "message": str(error)})
                return
            except RuntimeError as error:
                if is_chat:
                    logging.error("Could not answer incident chat request: %s", error)
                    self._send(
                        502,
                        {"error": "chat_unavailable", "message": str(error)[:400]},
                    )
                else:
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
    chat_enabled_value = os.environ.get("CHAT_ENABLED", "false").lower()
    if chat_enabled_value not in ("true", "false"):
        raise RuntimeError("CHAT_ENABLED must be true or false")
    chat_enabled = chat_enabled_value == "true"
    chat_base_url = os.environ.get("CHAT_OLLAMA_BASE_URL", "")
    chat_model = os.environ.get("CHAT_OLLAMA_MODEL", "")
    kubernetes_access_value = os.environ.get(
        "CHAT_KUBERNETES_ACCESS", "true"
    ).lower()
    if kubernetes_access_value not in ("true", "false"):
        raise RuntimeError("CHAT_KUBERNETES_ACCESS must be true or false")
    kubernetes_access = kubernetes_access_value == "true"
    prometheus_url = os.environ.get("PROMETHEUS_URL", "")
    ntfy_url = os.environ.get("NTFY_URL", "")
    ntfy_token = os.environ.get("NTFY_TOKEN", "")
    try:
        base_url = validate_provider_config(provider, base_url, model, api_key)
    except ValueError as error:
        raise RuntimeError(str(error)) from error
    if chat_enabled:
        try:
            chat_base_url = validate_chat_config(chat_base_url, chat_model)
            prometheus_url = validate_prometheus_url(prometheus_url)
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
            chat_enabled,
            chat_base_url,
            chat_model,
            prometheus_url,
            kubernetes_access,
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
