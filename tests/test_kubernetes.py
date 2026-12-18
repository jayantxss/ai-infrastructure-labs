import json
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from monitor.kubernetes import KubernetesApi, collect_kubernetes_context


class FakeKubernetesApi:
    def __init__(self):
        self.list_paths = []
        self.log_requests = []

    def list(self, path):
        self.list_paths.append(path)
        if path == "/api/v1/pods":
            return (
                [
                    {
                        "metadata": {"name": "api-pod", "namespace": "payments"},
                        "spec": {
                            "nodeName": "node-a",
                            "containers": [{"name": "api"}],
                        },
                        "status": {
                            "phase": "Running",
                            "containerStatuses": [
                                {
                                    "name": "api",
                                    "ready": False,
                                    "restartCount": 3,
                                    "state": {
                                        "waiting": {
                                            "reason": "CrashLoopBackOff",
                                            "message": "Back-off restarting",
                                        }
                                    },
                                    "lastState": {
                                        "terminated": {"reason": "OOMKilled"}
                                    },
                                }
                            ],
                        },
                    }
                ],
                False,
            )
        if path == "/api/v1/nodes":
            return (
                [
                    {
                        "metadata": {"name": "node-a"},
                        "status": {
                            "capacity": {
                                "cpu": "4",
                                "memory": "8Gi",
                                "secret-resource": "hidden",
                            },
                            "conditions": [
                                {"type": "Ready", "status": "True"}
                            ],
                        },
                    }
                ],
                False,
            )
        return ([], path == "/api/v1/events")

    def pod_log(self, namespace, pod, container, previous):
        self.log_requests.append((namespace, pod, container, previous))
        return "container output"


class KubernetesContextTests(unittest.TestCase):
    def test_collects_read_only_cluster_context_and_bounded_suspect_logs(self):
        api = FakeKubernetesApi()

        context = collect_kubernetes_context(api)

        self.assertEqual(len(api.list_paths), 8)
        self.assertTrue(all("/namespaces/" not in path for path in api.list_paths))
        self.assertEqual(
            context["pods"][0]["containers"][0]["reason"],
            "CrashLoopBackOff",
        )
        self.assertEqual(context["recent_container_logs"][0]["text"], "container output")
        self.assertEqual(
            api.log_requests,
            [("payments", "api-pod", "api", True)],
        )
        self.assertTrue(context["events_truncated"])
        self.assertNotIn("secret-resource", context["nodes"][0]["capacity"])

    def test_kubernetes_client_uses_service_account_token_and_ca(self):
        with tempfile.TemporaryDirectory() as directory:
            token_file = Path(directory) / "token"
            ca_file = Path(directory) / "ca.crt"
            token_file.write_text("test-token", encoding="utf-8")
            response_body = json.dumps({"items": []}).encode("utf-8")

            with patch("monitor.kubernetes.urlopen") as urlopen_mock, patch(
                "monitor.kubernetes.ssl.create_default_context",
                return_value=ssl.create_default_context(),
            ) as ssl_context_mock:
                urlopen_mock.return_value.__enter__.return_value.read.return_value = (
                    response_body
                )
                api = KubernetesApi(
                    "https://kubernetes.default.svc",
                    str(token_file),
                    str(ca_file),
                )
                self.assertEqual(api.list("/api/v1/pods"), ([], False))

            request = urlopen_mock.call_args.args[0]
            self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
            ssl_context_mock.assert_called_once_with(cafile=str(ca_file))
            self.assertEqual(
                request.full_url,
                "https://kubernetes.default.svc/api/v1/pods?limit=30",
            )
            self.assertEqual(
                urlopen_mock.call_args.kwargs["context"].verify_mode,
                ssl.CERT_REQUIRED,
            )

    def test_event_list_uses_known_resource_version(self):
        with tempfile.TemporaryDirectory() as directory:
            token_file = Path(directory) / "token"
            ca_file = Path(directory) / "ca.crt"
            token_file.write_text("test-token", encoding="utf-8")
            responses = [
                json.dumps(
                    {"metadata": {"resourceVersion": "42"}, "items": []}
                ).encode("utf-8"),
                json.dumps(
                    {"metadata": {"resourceVersion": "43"}, "items": []}
                ).encode("utf-8"),
            ]

            with patch("monitor.kubernetes.urlopen") as urlopen_mock, patch(
                "monitor.kubernetes.ssl.create_default_context",
                return_value=ssl.create_default_context(),
            ):
                urlopen_mock.return_value.__enter__.return_value.read.side_effect = (
                    responses
                )
                api = KubernetesApi(
                    "https://kubernetes.default.svc",
                    str(token_file),
                    str(ca_file),
                )
                api.list("/api/v1/pods")
                api.list("/api/v1/events")

            event_request = urlopen_mock.call_args_list[1].args[0]
            self.assertEqual(
                event_request.full_url,
                "https://kubernetes.default.svc/api/v1/events"
                "?limit=30&resourceVersion=42",
            )

    def test_kubernetes_client_rejects_plain_http(self):
        with self.assertRaisesRegex(ValueError, "must use HTTPS"):
            KubernetesApi("http://kubernetes.default.svc")


if __name__ == "__main__":
    unittest.main()
