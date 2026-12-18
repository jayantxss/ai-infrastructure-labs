import json
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from monitor.kubernetes import collect_kubernetes_context


_MAX_RESPONSE_BYTES = 128 * 1024
_MAX_SERIES_PER_QUERY = 20
_QUERY_TIMEOUT_SECONDS = 5
_INCIDENT_QUERIES = (
    ("firing_alerts", 'ALERTS{alertstate="firing"}'),
    ("unhealthy_scrape_targets", "up == 0"),
    (
        "crash_loop_or_image_errors",
        'kube_pod_container_status_waiting_reason'
        '{reason=~"CrashLoopBackOff|ImagePullBackOff|ErrImagePull"} == 1',
    ),
    (
        "oom_killed_containers",
        'kube_pod_container_status_last_terminated_reason{reason="OOMKilled"} == 1',
    ),
    ("failed_jobs", "kube_job_status_failed > 0"),
    ("unavailable_deployments", "kube_deployment_status_replicas_unavailable > 0"),
    (
        "recent_container_restarts",
        "increase(kube_pod_container_status_restarts_total[15m]) > 0",
    ),
)


def _bounded_labels(metric):
    return {
        str(key)[:64]: str(value)[:256]
        for key, value in list(metric.items())[:24]
    }


def _query_prometheus(prometheus_url, query):
    request_url = "%s/api/v1/query?%s" % (
        prometheus_url.rstrip("/"),
        urlencode({"query": query}),
    )
    request = Request(request_url, headers={"Accept": "application/json"})
    try:
        with urlopen(request, timeout=_QUERY_TIMEOUT_SECONDS) as response:
            body = response.read(_MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        raise RuntimeError("Prometheus query returned HTTP %d" % error.code) from error
    except (URLError, TimeoutError, OSError) as error:
        raise RuntimeError("Prometheus query failed: %s" % error) from error
    if len(body) > _MAX_RESPONSE_BYTES:
        raise RuntimeError("Prometheus response exceeded the size limit")
    try:
        result = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeError("Prometheus returned invalid JSON") from error
    if not isinstance(result, dict) or result.get("status") != "success":
        raise RuntimeError("Prometheus query was not successful")
    try:
        series = result["data"]["result"]
    except (KeyError, TypeError) as error:
        raise RuntimeError("Prometheus response did not contain query results") from error
    if not isinstance(series, list):
        raise RuntimeError("Prometheus returned malformed query results")

    observations = []
    for item in series[:_MAX_SERIES_PER_QUERY]:
        if not isinstance(item, dict):
            continue
        metric = item.get("metric")
        sample = item.get("value")
        if not isinstance(metric, dict) or not isinstance(sample, list) or len(sample) != 2:
            continue
        observations.append(
            {
                "labels": _bounded_labels(metric),
                "value": str(sample[1])[:64],
            }
        )
    return observations


def collect_incident_context(prometheus_url):
    validate_prometheus_url(prometheus_url)

    queries = {}
    for name, query in _INCIDENT_QUERIES:
        queries[name] = _query_prometheus(prometheus_url, query)
    return {
        "source": "Prometheus",
        "collected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "queries": queries,
    }


def collect_chat_context(prometheus_url, kubernetes_access=True):
    context = {"prometheus": collect_incident_context(prometheus_url)}
    if kubernetes_access:
        context["kubernetes"] = collect_kubernetes_context()
    return context


def validate_prometheus_url(prometheus_url):
    parts = urlsplit(prometheus_url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("PROMETHEUS_URL must be a valid HTTP(S) URL")
    if parts.username or parts.password:
        raise ValueError("PROMETHEUS_URL must not contain credentials")
    return prometheus_url.rstrip("/")
