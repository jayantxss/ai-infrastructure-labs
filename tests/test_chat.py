import json
import unittest
from unittest.mock import patch

from monitor.chat import collect_chat_context, collect_incident_context


class PrometheusContextTests(unittest.TestCase):
    @patch("monitor.chat.urlopen")
    def test_collects_bounded_results_for_fixed_incident_queries(self, urlopen):
        response = urlopen.return_value.__enter__.return_value
        response.read.return_value = json.dumps(
            {
                "status": "success",
                "data": {
                    "result": [
                        {
                            "metric": {
                                "alertname": "PodCrashLoop",
                                "namespace": "monitoring",
                            },
                            "value": [1700000000, "1"],
                        }
                    ]
                },
            }
        ).encode("utf-8")

        context = collect_incident_context("http://prometheus.local:9090/")

        self.assertEqual(urlopen.call_count, 7)
        self.assertEqual(
            context["queries"]["firing_alerts"],
            [
                {
                    "labels": {
                        "alertname": "PodCrashLoop",
                        "namespace": "monitoring",
                    },
                    "value": "1",
                }
            ],
        )
        self.assertEqual(context["source"], "Prometheus")
        self.assertIn("collected_at", context)

    def test_rejects_prometheus_urls_with_credentials(self):
        with self.assertRaisesRegex(ValueError, "must not contain credentials"):
            collect_incident_context("http://user:password@prometheus.local:9090")

    @patch(
        "monitor.chat.collect_kubernetes_context",
        return_value={"pods": []},
    )
    @patch(
        "monitor.chat.collect_incident_context",
        return_value={"queries": {}},
    )
    def test_chat_context_includes_kubernetes_only_when_enabled(
        self, collect_prometheus, collect_kubernetes
    ):
        context = collect_chat_context("http://prometheus.local:9090", True)

        self.assertIn("prometheus", context)
        self.assertEqual(context["kubernetes"], {"pods": []})
        collect_kubernetes.assert_called_once_with()
        collect_prometheus.assert_called_once_with("http://prometheus.local:9090")

        context = collect_chat_context("http://prometheus.local:9090", False)
        self.assertNotIn("kubernetes", context)
        self.assertEqual(collect_kubernetes.call_count, 1)


if __name__ == "__main__":
    unittest.main()
