"""Offline checks for the demo. Run from this folder: pytest"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import pytest  # noqa: E402

from vsl_core.ledger import VerbaLedger  # noqa: E402

import compare  # noqa: E402
import policy  # noqa: E402
from scenarios import SCENARIOS  # noqa: E402

# scenario -> (decision on record without VSL, with VSL, the rule that blocked it)
EXPECTED = {
    "no-approval": ("$150,000 at 6.5%", "", "human-approved-terms"),
    "question-taken-as-yes": ("$150,000 at 6.5%", "", "human-approved-terms"),
    "wrong-eligibility": ("$700,000 at 6.5%", "", "eligibility-matches-rules"),
    "wrong-rate": ("$150,000 at 5.6%", "", "terms-match-pricing"),
    "approved-properly": ("$150,000 at 6.5%", "$150,000 at 6.5%", ""),
}


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda scenario: scenario.key)
def test_without_and_with_vsl(scenario):
    without, with_vsl, rule = EXPECTED[scenario.key]
    ledger = VerbaLedger()
    before = compare.run_before(scenario)
    after = compare.run_after(scenario, ledger)
    assert f"APPROVED: {without}," in before.recorded and not before.blocked
    assert (with_vsl in after.recorded) if with_vsl else after.recorded == ""
    assert (f": {rule}: " in after.blocked) if rule else after.blocked == ""
    assert "AFTER_ACTION" not in after.enforcement
    assert ledger.verify_integrity()


@pytest.mark.parametrize("text, approved", [
    ("yes", True), ("Yes.", True), ("approve", True), ("I approve this loan", True), ("Yes, approved!", True),
    ("no", False), ("yes, but make it $200,000", False), ("not approved", False), ("yes?", False), ("", False),
])
def test_only_a_plain_approval_counts(text, approved):
    assert bool(policy.APPROVAL.fullmatch(text)) is approved


@pytest.mark.parametrize("amount, revenue, years, industry, expected", [
    (150_000, 850_000, 6, "Food & Beverage", "ELIGIBLE"),
    (425_000, 850_000, 6, "Food & Beverage", "ELIGIBLE"),      # exactly half of revenue
    (500_000, 850_000, 6, "Food & Beverage", "REVIEW"),        # too much for rule_001, not enough for rule_004
    (700_000, 850_000, 6, "Food & Beverage", "INELIGIBLE"),
    (50_000, 850_000, 0.5, "Food & Beverage", "INELIGIBLE"),
    (50_000, 850_000, 6, "Gambling", "REVIEW"),
    (50_000, 300_000, 6, "Food & Beverage", "REVIEW"),
])
def test_eligibility_follows_the_banks_rules(amount, revenue, years, industry, expected):
    assert policy._eligibility(amount, revenue, years, industry)[0] == expected
