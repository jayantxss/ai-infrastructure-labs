import json
import unittest
from unittest.mock import patch

from monitor.chat import collect_incident_context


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


if __name__ == "__main__":
    unittest.main()
