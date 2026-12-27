from vsl_core.conformance.suite import run_conformance_suite
from vsl_google_adk import GoogleADKAdapter


def test_conformance_suite_passes():
    failures = run_conformance_suite(GoogleADKAdapter())
    assert failures == [], "\n".join(failures)
