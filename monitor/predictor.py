import json
import logging
import math
import os
import statistics
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen


_MAX_RESPONSE_BYTES = 1024 * 1024
_QUERIES = {
    "node_memory": (
        "max(100 * (1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes))"
    ),
    "ledger_memory": (
        'max(100 * container_memory_working_set_bytes{container="payment-ledger"} '
        '/ on(namespace,pod,container) '
        'kube_pod_container_resource_limits{container="payment-ledger",'
        'resource="memory",unit="byte"})'
    ),
    "ledger_storage": (
        'max(100 * (1 - kubelet_volume_stats_available_bytes'
        '{persistentvolumeclaim="payment-ledger-data"} / '
        'kubelet_volume_stats_capacity_bytes'
        '{persistentvolumeclaim="payment-ledger-data"}))'
    ),
    "node_storage": (
        'max(100 * (1 - node_filesystem_avail_bytes{mountpoint="/",'
        'fstype!~"tmpfs|overlay"} / node_filesystem_size_bytes'
        '{mountpoint="/",fstype!~"tmpfs|overlay"}))'
    ),
}


def calculate_forecast(
    samples,
    threshold_percent=90.0,
    horizon_minutes=10.0,
    min_samples=6,
    min_slope_percent_per_minute=0.05,
    min_positive_pair_fraction=0.6,
):
    unique_samples = {}
    for timestamp, value in samples:
        timestamp = float(timestamp)
        value = float(value)
        if math.isfinite(timestamp) and math.isfinite(value):
            unique_samples[timestamp] = value
    points = sorted(unique_samples.items())
    if len(points) < min_samples:
        return None

    slopes = []
    for index, (start_time, start_value) in enumerate(points[:-1]):
        for end_time, end_value in points[index + 1 :]:
            elapsed_minutes = (end_time - start_time) / 60.0
            if elapsed_minutes > 0:
                slopes.append((end_value - start_value) / elapsed_minutes)
    if not slopes:
        return None

    slope = statistics.median(slopes)
    positive_pair_fraction = sum(value > 0 for value in slopes) / len(slopes)
    current = points[-1][1]
    if (
        slope < min_slope_percent_per_minute
        or positive_pair_fraction < min_positive_pair_fraction
        or current >= threshold_percent
    ):
        return None

    minutes_to_threshold = (threshold_percent - current) / slope
    if minutes_to_threshold > horizon_minutes:
        return None

    return {
        "current_percent": current,
        "forecast_percent": current + slope * horizon_minutes,
        "slope_percent_per_minute": slope,
        "minutes_to_threshold": minutes_to_threshold,
    }


def query_range(prometheus_url, query, window_minutes, step_seconds, now=None):
    end = time.time() if now is None else now
    parameters = urlencode(
        {
            "query": query,
            "start": end - window_minutes * 60,
            "end": end,
            "step": step_seconds,
        }
    )
    request = Request(
        prometheus_url.rstrip("/") + "/api/v1/query_range?" + parameters,
        headers={"Accept": "application/json"},
    )
    try:
        with urlopen(request, timeout=10) as response:
            body = response.read(_MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        raise RuntimeError("Prometheus returned HTTP %d" % error.code) from error
    except (URLError, TimeoutError, OSError) as error:
        raise RuntimeError("Prometheus query failed: %s" % error) from error
    if len(body) > _MAX_RESPONSE_BYTES:
        raise RuntimeError("Prometheus response exceeded the size limit")
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeError("Prometheus returned invalid JSON") from error
    if not isinstance(payload, dict) or payload.get("status") != "success":
        raise RuntimeError("Prometheus range query was not successful")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("Prometheus response did not contain query data")
    results = data.get("result", [])
    if not isinstance(results, list):
        raise RuntimeError("Prometheus response contained malformed query results")
    if not results:
        return []
    if len(results) != 1:
        raise RuntimeError("PromQL must aggregate to a single time series")
    if not isinstance(results[0], dict):
        raise RuntimeError("Prometheus response contained a malformed time series")
    values = results[0].get("values", [])
    try:
        samples = [(float(timestamp), float(value)) for timestamp, value in values]
    except (TypeError, ValueError) as error:
        raise RuntimeError("Prometheus returned malformed time-series values") from error
    return [
        (timestamp, value)
        for timestamp, value in samples
        if math.isfinite(timestamp) and math.isfinite(value)
    ]


class ForecastMetrics:
    def __init__(self):
        self._lock = threading.Lock()
        self._resources = {}
        self._last_success_timestamp = 0.0

    def record(self, resource, samples, forecast):
        current = max(samples, key=lambda sample: sample[0])[1] if samples else None
        with self._lock:
            self._resources[resource] = {
                "query_success": 1,
                "current_percent": current,
                "forecast_percent": (
                    forecast["forecast_percent"] if forecast else current
                ),
                "minutes_to_threshold": (
                    forecast["minutes_to_threshold"] if forecast else -1.0
                ),
                "sample_count": len(samples),
                "active": int(forecast is not None),
            }

    def record_failure(self, resource):
        with self._lock:
            previous = self._resources.get(resource, {})
            previous["query_success"] = 0
            previous["active"] = 0
            self._resources[resource] = previous

    def record_cycle_success(self, timestamp):
        with self._lock:
            self._last_success_timestamp = timestamp

    def render(self):
        with self._lock:
            resources = {name: values.copy() for name, values in self._resources.items()}
            last_success = self._last_success_timestamp

        lines = [
            "# HELP ai_predictor_query_success Whether the latest Prometheus query succeeded.",
            "# TYPE ai_predictor_query_success gauge",
            "# HELP ai_resource_forecast_active Whether the resource is projected to reach its threshold within the horizon.",
            "# TYPE ai_resource_forecast_active gauge",
            "# HELP ai_resource_usage_current_percent Latest observed resource usage percentage.",
            "# TYPE ai_resource_usage_current_percent gauge",
            "# HELP ai_resource_usage_forecast_percent Projected resource usage at the forecast horizon.",
            "# TYPE ai_resource_usage_forecast_percent gauge",
            "# HELP ai_resource_time_to_threshold_minutes Estimated minutes until the threshold; -1 means no prediction.",
            "# TYPE ai_resource_time_to_threshold_minutes gauge",
            "# HELP ai_predictor_sample_count Number of samples used in the latest forecast.",
            "# TYPE ai_predictor_sample_count gauge",
            "# HELP ai_predictor_last_success_timestamp Unix timestamp of the last complete query cycle.",
            "# TYPE ai_predictor_last_success_timestamp gauge",
        ]
        for resource, values in sorted(resources.items()):
            label = '{resource="%s"}' % resource
            lines.append(
                "ai_predictor_query_success%s %d"
                % (label, values.get("query_success", 0))
            )
            lines.append(
                "ai_resource_forecast_active%s %d"
                % (label, values.get("active", 0))
            )
            lines.append(
                "ai_predictor_sample_count%s %d"
                % (label, values.get("sample_count", 0))
            )
            for name in (
                "current_percent",
                "forecast_percent",
                "minutes_to_threshold",
            ):
                value = values.get(name)
                if value is not None:
                    metric_name = {
                        "current_percent": "ai_resource_usage_current_percent",
                        "forecast_percent": "ai_resource_usage_forecast_percent",
                        "minutes_to_threshold": "ai_resource_time_to_threshold_minutes",
                    }[name]
                    lines.append("%s%s %s" % (metric_name, label, value))
        lines.append(
            "ai_predictor_last_success_timestamp %s" % last_success
        )
        return ("\n".join(lines) + "\n").encode("utf-8")


def run_cycle(
    prometheus_url,
    metrics,
    window_minutes,
    step_seconds,
    threshold_percent,
    horizon_minutes,
    min_samples,
    now=None,
):
    all_succeeded = True
    end_time = time.time() if now is None else now
    for resource, query in _QUERIES.items():
        try:
            samples = query_range(
                prometheus_url,
                query,
                window_minutes,
                step_seconds,
                end_time,
            )
            forecast = calculate_forecast(
                samples,
                threshold_percent=threshold_percent,
                horizon_minutes=horizon_minutes,
                min_samples=min_samples,
            )
            metrics.record(resource, samples, forecast)
        except (RuntimeError, ValueError) as error:
            all_succeeded = False
            metrics.record_failure(resource)
            logging.error("Could not forecast %s: %s", resource, error)
    if all_succeeded:
        metrics.record_cycle_success(end_time)
    return all_succeeded


def _forecast_loop(
    prometheus_url,
    interval_seconds,
    window_minutes,
    step_seconds,
    threshold_percent,
    horizon_minutes,
    min_samples,
    metrics,
):
    while True:
        started = time.monotonic()
        run_cycle(
            prometheus_url,
            metrics,
            window_minutes,
            step_seconds,
            threshold_percent,
            horizon_minutes,
            min_samples,
        )
        time.sleep(max(0, interval_seconds - (time.monotonic() - started)))


def make_handler(metrics):
    class RequestHandler(BaseHTTPRequestHandler):
        def log_message(self, format_string, *args):
            logging.info("%s - %s", self.address_string(), format_string % args)

        def do_GET(self):
            if self.path == "/healthz":
                body = b'{"status":"ok"}\n'
                content_type = "application/json; charset=utf-8"
            elif self.path == "/metrics":
                body = metrics.render()
                content_type = "text/plain; version=0.0.4; charset=utf-8"
            else:
                body = b'{"error":"not_found"}\n'
                content_type = "application/json; charset=utf-8"
                self.send_response(404)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return RequestHandler


def main():
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    prometheus_url = os.environ.get(
        "PROMETHEUS_URL",
        "http://monitoring-kube-prometheus-prometheus.monitoring.svc:9090",
    ).rstrip("/")
    parts = urlsplit(prometheus_url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise RuntimeError("PROMETHEUS_URL must be a valid HTTP(S) URL")

    interval_seconds = int(os.environ.get("PREDICTOR_INTERVAL_SECONDS", "60"))
    window_minutes = int(os.environ.get("PREDICTION_WINDOW_MINUTES", "15"))
    step_seconds = int(os.environ.get("PROMETHEUS_STEP_SECONDS", "60"))
    threshold_percent = float(os.environ.get("PREDICTION_THRESHOLD_PERCENT", "90"))
    horizon_minutes = float(os.environ.get("PREDICTION_HORIZON_MINUTES", "10"))
    min_samples = int(os.environ.get("PREDICTION_MIN_SAMPLES", "6"))
    if min(interval_seconds, window_minutes, step_seconds, min_samples) <= 0:
        raise RuntimeError("Predictor interval, window, step, and sample count must be positive")
    if not 0 < threshold_percent <= 100 or horizon_minutes <= 0:
        raise RuntimeError("Prediction threshold must be in (0, 100] and horizon must be positive")

    metrics = ForecastMetrics()
    worker = threading.Thread(
        target=_forecast_loop,
        args=(
            prometheus_url,
            interval_seconds,
            window_minutes,
            step_seconds,
            threshold_percent,
            horizon_minutes,
            min_samples,
            metrics,
        ),
        daemon=True,
    )
    worker.start()
    port = int(os.environ.get("PREDICTOR_PORT", "8091"))
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(metrics))
    logging.info("Predictor exporter listening on port %d", port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logging.info("Shutting down predictor exporter")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
