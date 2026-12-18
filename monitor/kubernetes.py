import json
import logging
import os
import ssl
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


_API_TIMEOUT_SECONDS = 4
_MAX_JSON_RESPONSE_BYTES = 256 * 1024
_MAX_LOG_BYTES = 8 * 1024
_MAX_ITEMS_PER_RESOURCE = 30
_MAX_LOG_PODS = 5
_MAX_LOG_CONTAINERS_PER_POD = 2
_MAX_SUMMARY_TEXT = 400
_TOKEN_FILE = "/var/run/secrets/kubernetes.io/serviceaccount/token"
_CA_FILE = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"


def _in_cluster_config():
    host = os.environ.get("KUBERNETES_SERVICE_HOST", "")
    port = os.environ.get(
        "KUBERNETES_SERVICE_PORT_HTTPS",
        os.environ.get("KUBERNETES_SERVICE_PORT", "443"),
    )
    if not host or not port.isdigit():
        raise RuntimeError("Kubernetes in-cluster API configuration is unavailable")
    if ":" in host and not host.startswith("["):
        host = "[" + host + "]"
    return "https://%s:%s" % (host, port)


class KubernetesApi:
    def __init__(
        self,
        base_url=None,
        token_file=_TOKEN_FILE,
        ca_file=_CA_FILE,
        timeout=_API_TIMEOUT_SECONDS,
    ):
        self.base_url = (base_url or _in_cluster_config()).rstrip("/")
        if not self.base_url.startswith("https://"):
            raise ValueError("Kubernetes API URL must use HTTPS")
        try:
            with open(token_file, "r", encoding="utf-8") as token_stream:
                self.token = token_stream.read().strip()
            self.ssl_context = ssl.create_default_context(cafile=ca_file)
        except OSError as error:
            raise RuntimeError("Kubernetes service-account credentials are unavailable") from error
        if not self.token:
            raise RuntimeError("Kubernetes service-account token is empty")
        self.timeout = timeout
        self.resource_version = None

    def _request(self, path, accept):
        request = Request(
            self.base_url + path,
            headers={
                "Accept": accept,
                "Authorization": "Bearer " + self.token,
            },
        )
        try:
            with urlopen(
                request,
                timeout=self.timeout,
                context=self.ssl_context,
            ) as response:
                body = response.read(_MAX_JSON_RESPONSE_BYTES + 1)
        except HTTPError as error:
            raise RuntimeError(
                "Kubernetes API returned HTTP %d for %s"
                % (error.code, path.split("?", 1)[0])
            ) from error
        except (URLError, TimeoutError, OSError) as error:
            raise RuntimeError("Kubernetes API request failed: %s" % error) from error
        if len(body) > _MAX_JSON_RESPONSE_BYTES:
            raise RuntimeError("Kubernetes API response exceeded the size limit")
        return body

    def list(self, path):
        separator = "&" if "?" in path else "?"
        params = {"limit": str(_MAX_ITEMS_PER_RESOURCE)}
        if path == "/api/v1/events" and self.resource_version:
            params["resourceVersion"] = self.resource_version
        body = self._request(
            path + separator + urlencode(params),
            "application/json",
        )
        try:
            result = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise RuntimeError("Kubernetes API returned invalid JSON") from error
        if not isinstance(result, dict) or not isinstance(result.get("items"), list):
            raise RuntimeError("Kubernetes API returned a malformed list response")
        metadata = result.get("metadata") or {}
        if isinstance(metadata, dict):
            resource_version = metadata.get("resourceVersion")
            if isinstance(resource_version, str) and resource_version:
                self.resource_version = resource_version
        return result["items"][:_MAX_ITEMS_PER_RESOURCE], bool(
            isinstance(metadata, dict) and metadata.get("continue")
        )

    def pod_log(self, namespace, pod, container, previous):
        path = "/api/v1/namespaces/%s/pods/%s/log?%s" % (
            quote(namespace, safe=""),
            quote(pod, safe=""),
            urlencode(
                {
                    "container": container,
                    "tailLines": "40",
                    "limitBytes": str(_MAX_LOG_BYTES),
                    "timestamps": "true",
                    "previous": "true" if previous else "false",
                }
            ),
        )
        return self._request(path, "text/plain").decode("utf-8", errors="replace")[
            :_MAX_LOG_BYTES
        ]


def _text(value, limit=_MAX_SUMMARY_TEXT):
    if value is None:
        return ""
    return str(value)[:limit]


def _metadata(item):
    metadata = item.get("metadata") or {}
    if not isinstance(metadata, dict):
        return {}
    return {
        "name": _text(metadata.get("name"), 128),
        "namespace": _text(metadata.get("namespace"), 128),
    }


def _condition_summaries(status):
    conditions = status.get("conditions") or []
    if not isinstance(conditions, list):
        return []
    return [
        {
            "type": _text(condition.get("type"), 64),
            "status": _text(condition.get("status"), 32),
            "reason": _text(condition.get("reason"), 128),
            "message": _text(condition.get("message")),
        }
        for condition in conditions[:8]
        if isinstance(condition, dict)
    ]


def _pod_summary(item):
    metadata = _metadata(item)
    status = item.get("status") or {}
    spec = item.get("spec") or {}
    if not isinstance(status, dict):
        status = {}
    if not isinstance(spec, dict):
        spec = {}

    containers = []
    statuses = status.get("containerStatuses") or []
    status_by_name = {
        entry.get("name"): entry
        for entry in statuses
        if isinstance(entry, dict)
    }
    for container in (spec.get("containers") or [])[:8]:
        if not isinstance(container, dict):
            continue
        name = container.get("name", "")
        container_status = status_by_name.get(name, {})
        state = container_status.get("state") or {}
        if not isinstance(state, dict):
            state = {}
        active_state = next(iter(state.items()), ("unknown", {}))
        active_detail = active_state[1] if isinstance(active_state[1], dict) else {}
        last_state = container_status.get("lastState") or {}
        terminated = last_state.get("terminated") if isinstance(last_state, dict) else {}
        containers.append(
            {
                "name": _text(name, 128),
                "ready": bool(container_status.get("ready", False)),
                "restart_count": container_status.get("restartCount", 0),
                "state": _text(active_state[0], 32),
                "reason": _text(
                    active_detail.get("reason")
                    or (terminated or {}).get("reason"),
                    128,
                ),
                "message": _text(
                    active_detail.get("message")
                    or (terminated or {}).get("message")
                ),
            }
        )
    return {
        **metadata,
        "phase": _text(status.get("phase"), 32),
        "reason": _text(status.get("reason"), 128),
        "node": _text(spec.get("nodeName"), 128),
        "conditions": _condition_summaries(status),
        "containers": containers,
    }


def _workload_summary(item, resource):
    metadata = _metadata(item)
    status = item.get("status") or {}
    spec = item.get("spec") or {}
    if not isinstance(status, dict):
        status = {}
    if not isinstance(spec, dict):
        spec = {}

    summary = dict(metadata)
    if resource == "deployments":
        summary.update(
            {
                "desired": spec.get("replicas", 1),
                "ready": status.get("readyReplicas", 0),
                "available": status.get("availableReplicas", 0),
                "unavailable": status.get("unavailableReplicas", 0),
                "conditions": _condition_summaries(status),
            }
        )
    elif resource == "statefulsets":
        summary.update(
            {
                "desired": spec.get("replicas", 1),
                "ready": status.get("readyReplicas", 0),
                "current": status.get("currentReplicas", 0),
                "updated": status.get("updatedReplicas", 0),
                "conditions": _condition_summaries(status),
            }
        )
    elif resource == "replicasets":
        summary.update(
            {
                "desired": spec.get("replicas", 0),
                "ready": status.get("readyReplicas", 0),
                "available": status.get("availableReplicas", 0),
                "conditions": _condition_summaries(status),
            }
        )
    elif resource == "jobs":
        summary.update(
            {
                "active": status.get("active", 0),
                "succeeded": status.get("succeeded", 0),
                "failed": status.get("failed", 0),
                "conditions": _condition_summaries(status),
            }
        )
    else:
        summary.update(
            {
                "schedule": _text(spec.get("schedule"), 128),
                "suspend": bool(spec.get("suspend", False)),
                "active_jobs": len(status.get("active") or []),
                "last_schedule_time": _text(status.get("lastScheduleTime"), 64),
                "last_successful_time": _text(status.get("lastSuccessfulTime"), 64),
            }
        )
    return summary


def _event_summary(item):
    metadata = _metadata(item)
    involved = item.get("involvedObject") or {}
    if not isinstance(involved, dict):
        involved = {}
    return {
        **metadata,
        "type": _text(item.get("type"), 32),
        "reason": _text(item.get("reason"), 128),
        "object_kind": _text(involved.get("kind"), 64),
        "object_name": _text(involved.get("name"), 128),
        "message": _text(item.get("message")),
        "count": item.get("count", 1),
        "last_seen": _text(item.get("lastTimestamp") or item.get("eventTime"), 64),
    }


def _node_summary(item):
    metadata = _metadata(item)
    status = item.get("status") or {}
    if not isinstance(status, dict):
        status = {}
    conditions = _condition_summaries(status)
    return {
        **metadata,
        "conditions": conditions,
        "capacity": _node_resources(status.get("capacity")),
        "allocatable": _node_resources(status.get("allocatable")),
    }


def _node_resources(resources):
    if not isinstance(resources, dict):
        return {}
    return {
        key: _text(resources[key], 64)
        for key in ("cpu", "memory", "ephemeral-storage", "pods")
        if key in resources
    }


def _is_suspect_pod(status):
    if status.get("phase") == "Failed":
        return True
    statuses = status.get("containerStatuses") or []
    for entry in statuses:
        if not isinstance(entry, dict):
            continue
        try:
            restarted = int(entry.get("restartCount") or 0) > 0
        except (TypeError, ValueError):
            restarted = False
        state = entry.get("state") or {}
        previous = entry.get("lastState") or {}
        if not isinstance(state, dict):
            state = {}
        if not isinstance(previous, dict):
            previous = {}
        if restarted or state.get("waiting") or previous.get("terminated"):
            return True
    return False


def _collect_logs(api, pod_items):
    candidates = []
    for item in pod_items:
        status = item.get("status") or {}
        spec = item.get("spec") or {}
        if not isinstance(status, dict) or not isinstance(spec, dict):
            continue
        pod_statuses = status.get("containerStatuses") or []
        if _is_suspect_pod(status):
            candidates.append((item, pod_statuses))

    logs = []
    for item, pod_statuses in candidates[:_MAX_LOG_PODS]:
        metadata = _metadata(item)
        status_by_name = {
            entry.get("name"): entry
            for entry in pod_statuses
            if isinstance(entry, dict)
        }
        for container in (item.get("spec", {}).get("containers") or [])[
            :_MAX_LOG_CONTAINERS_PER_POD
        ]:
            if not isinstance(container, dict):
                continue
            name = container.get("name", "")
            container_status = status_by_name.get(name, {})
            try:
                restarts = int(container_status.get("restartCount") or 0)
            except (TypeError, ValueError):
                restarts = 0
            try:
                content = api.pod_log(
                    metadata.get("namespace", ""),
                    metadata.get("name", ""),
                    name,
                    restarts > 0,
                )
            except RuntimeError as error:
                logging.warning(
                    "Could not read logs for pod %s/%s container %s: %s",
                    metadata.get("namespace"),
                    metadata.get("name"),
                    name,
                    error,
                )
                content = "Log unavailable: %s" % error
            logs.append(
                {
                    **metadata,
                    "container": _text(name, 128),
                    "previous": restarts > 0,
                    "text": content,
                }
            )
    return logs


def collect_kubernetes_context(api=None):
    api = api or KubernetesApi()
    resources = {}
    definitions = (
        ("pods", "/api/v1/pods", _pod_summary),
        (
            "deployments",
            "/apis/apps/v1/deployments",
            lambda item: _workload_summary(item, "deployments"),
        ),
        (
            "replicasets",
            "/apis/apps/v1/replicasets",
            lambda item: _workload_summary(item, "replicasets"),
        ),
        (
            "statefulsets",
            "/apis/apps/v1/statefulsets",
            lambda item: _workload_summary(item, "statefulsets"),
        ),
        ("jobs", "/apis/batch/v1/jobs", lambda item: _workload_summary(item, "jobs")),
        (
            "cronjobs",
            "/apis/batch/v1/cronjobs",
            lambda item: _workload_summary(item, "cronjobs"),
        ),
        ("events", "/api/v1/events", _event_summary),
        ("nodes", "/api/v1/nodes", _node_summary),
    )
    raw_pods = []
    for name, path, summarize in definitions:
        raw_items, truncated = api.list(path)
        resources[name] = [
            summarize(item)
            for item in raw_items[:_MAX_ITEMS_PER_RESOURCE]
            if isinstance(item, dict)
        ]
        if truncated:
            resources[name + "_truncated"] = True
        if name == "pods":
            raw_pods = raw_items
    resources["recent_container_logs"] = _collect_logs(api, raw_pods)
    return resources
