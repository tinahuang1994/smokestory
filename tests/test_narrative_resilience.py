from pathlib import Path
import unittest
from unittest.mock import patch

from narrative.generator import (
    generate_fallback_narrative,
    generate_narrative,
    generate_narrative_with_fallback,
)
from narrative.llm import LLMError
from pipeline.news import NewsAPIError


COUNTY = {
    "county_name": "Los Angeles",
    "state": "06",
    "pm25_mean": 44.85,
    "smoke_density": "Light",
    "has_smoke": True,
}


class NarrativeResilienceTests(unittest.TestCase):
    def test_guardian_failure_does_not_block_deepseek_narrative(self):
        generated = (
            "Los Angeles County faced measurable smoke conditions on January 9, 2025. "
            "County monitors recorded PM2.5 at 44.9 µg/m³, more than 4x the EPA annual standard. "
            "Children, older adults, and people with heart or lung conditions can reduce "
            "prolonged outdoor exertion to lower exposure. "
            "Satellite smoke coverage and ground monitors can differ across the county."
        )
        with patch(
            "narrative.generator.get_news_headlines",
            side_effect=NewsAPIError("Guardian request failed"),
        ):
            with patch("narrative.generator.complete", return_value=generated) as complete:
                result = generate_narrative(COUNTY, date="20250109")

        self.assertEqual(result, generated)
        complete.assert_called_once()

    def test_deepseek_failure_returns_sensor_fallback(self):
        with patch(
            "narrative.generator.generate_narrative",
            side_effect=LLMError("DeepSeek API error 401"),
        ):
            narrative, source = generate_narrative_with_fallback(
                COUNTY, "20250109"
            )

        self.assertEqual(source, "sensor_fallback")
        self.assertIn("Los Angeles County", narrative)
        self.assertIn("44.9 µg/m³", narrative)
        self.assertIn("Unhealthy for Sensitive Groups", narrative)
        self.assertNotIn("DeepSeek", narrative)

    def test_fallback_handles_missing_monitor_data(self):
        county = {**COUNTY, "pm25_mean": None}
        narrative = generate_fallback_narrative(county, date="20250109")

        self.assertIn("No ground-level PM2.5 monitor reading", narrative)
        self.assertIn("AirNow.gov", narrative)

    def test_fallback_handles_every_severity_band(self):
        cases = [
            (5.0, "Good"),
            (20.0, "Moderate"),
            (45.0, "Unhealthy for Sensitive Groups"),
            (80.0, "Unhealthy"),
            (160.0, "Very Unhealthy"),
            (250.0, "Hazardous"),
        ]
        for pm25, severity in cases:
            with self.subTest(severity=severity):
                narrative = generate_fallback_narrative(
                    {**COUNTY, "pm25_mean": pm25}, date="20250109"
                )
                self.assertIn(f"classified as {severity}", narrative)

    def test_frontend_labels_fallback_without_ai_attribution(self):
        html = (
            Path(__file__).parents[1] / "frontend" / "index.html"
        ).read_text(encoding="utf-8")

        self.assertIn("data.narrative_source === 'sensor_fallback'", html)
        self.assertIn("Data summary from satellite and sensor readings", html)
        self.assertIn("fetch(`${API}/news/${name}/${capturedDate}`).catch(() => null)", html)
        self.assertIn("if (newsRes && newsRes.ok)", html)


if __name__ == "__main__":
    unittest.main()
