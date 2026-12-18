import unittest

from monitor.predictor import ForecastMetrics, calculate_forecast


class CalculateForecastTests(unittest.TestCase):
    def test_detects_threshold_crossing_within_horizon(self):
        samples = [(index * 60, 70 + index * 2) for index in range(6)]

        forecast = calculate_forecast(samples)

        self.assertIsNotNone(forecast)
        self.assertAlmostEqual(forecast["current_percent"], 80)
        self.assertAlmostEqual(forecast["slope_percent_per_minute"], 2)
        self.assertAlmostEqual(forecast["minutes_to_threshold"], 5)
        self.assertAlmostEqual(forecast["forecast_percent"], 100)

    def test_ignores_flat_or_slow_trend(self):
        flat = [(index * 60, 50) for index in range(6)]
        slow = [(index * 60, 50 + index * 0.01) for index in range(6)]
        beyond_horizon = [(index * 60, 50 + index) for index in range(6)]

        self.assertIsNone(calculate_forecast(flat))
        self.assertIsNone(calculate_forecast(slow))
        self.assertIsNone(calculate_forecast(beyond_horizon))

    def test_requires_enough_samples_and_does_not_duplicate_timestamps(self):
        few_samples = [(index * 60, 70 + index * 2) for index in range(5)]
        duplicate_timestamps = [(60, 70), (60, 71), (120, 72), (180, 73), (240, 74), (300, 75)]

        self.assertIsNone(calculate_forecast(few_samples))
        self.assertIsNone(calculate_forecast(duplicate_timestamps))

    def test_does_not_duplicate_threshold_alert_when_already_over_limit(self):
        samples = [(index * 60, 91 + index) for index in range(6)]

        self.assertIsNone(calculate_forecast(samples))

    def test_exports_query_and_forecast_state(self):
        metrics = ForecastMetrics()
        samples = [(index * 60, 70 + index * 2) for index in range(6)]
        metrics.record("node_memory", samples, calculate_forecast(samples))

        output = metrics.render().decode("utf-8")

        self.assertIn('ai_predictor_query_success{resource="node_memory"} 1', output)
        self.assertIn('ai_resource_forecast_active{resource="node_memory"} 1', output)
        self.assertIn('ai_resource_time_to_threshold_minutes{resource="node_memory"} 5.0', output)


if __name__ == "__main__":
    unittest.main()
