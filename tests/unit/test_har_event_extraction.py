"""Event schema versions and SDK build IDs are different capture fields."""
from pathlib import Path
import runpy


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "har_extract_stripe_events.py"


def test_rum_schema_version_survives_extraction():
    scrub = runpy.run_path(str(SCRIPT))["_scrub"]
    event = scrub({"event_name": "rum.stripejs", "version": "3"})
    assert event["version"] == "3"


def test_stripe_build_remains_a_runtime_substitution():
    scrub = runpy.run_path(str(SCRIPT))["_scrub"]
    event = scrub({"event_name": "elements.controller.load", "version": "53a4eba35f"})
    assert event["version"] == "{{version}}"
