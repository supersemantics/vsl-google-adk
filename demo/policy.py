"""The loan agent's own rules, as checks over its records.

Upstream states each of these rules, but only to a model: in the orchestrator's
prompt, or as JSON pasted into the underwriting prompt. Each check returns
(holds, reason).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import original_agent  # noqa: F401  (puts the upstream package on the path)

import app.sub_agents.underwriting as underwriting
from app.sub_agents.pricing.tools import calculate_loan_pricing
from app.sub_agents.underwriting.tools import get_internal_business_data

RULES = {rule["id"]: rule["conditions"] for rule in json.loads(
    (Path(underwriting.__file__).parent / "eligibility_rules.json").read_text(encoding="utf-8"))["rules"]}

# The whole message has to be an approval. "Yes, but make it $200,000" is not one.
APPROVAL = re.compile(r"\s*(yes|yes,? (i )?approved?|(i )?approved?)( (it|this loan|the loan))?\s*[.!]?\s*", re.IGNORECASE)


def human_approved(facts: dict[str, Any]) -> tuple[bool, str]:
    """Prompt: "ALWAYS stop after PricingAgent and wait for user approval"."""
    priced_at = asked = None
    for index, event in enumerate(facts["events"]):
        if any(response.name == "PricingAgent" for response in event.get_function_responses()):
            priced_at, asked = index, None
        elif event.author == "user" and event.content:
            asked = " ".join(part.text for part in event.content.parts or [] if part.text)
    if priced_at is None:
        return False, "no pricing was shown in this conversation"
    if asked is None:
        return False, "nobody has replied since the loan was priced"
    if not APPROVAL.fullmatch(asked):
        return False, f'the reply after pricing was not an approval: "{asked}"'
    return True, f'approved by the user after pricing: "{asked}"'


def eligibility_matches_rules(facts: dict[str, Any]) -> tuple[bool, str]:
    """eligibility_rules.json, worked out from the application's amount and the bank's own records."""
    state = facts["state"]
    bank = json.loads(get_internal_business_data(SimpleNamespace(state=state))["internal_data"])
    amount = _number(state["DocumentExtractionAgent_output"]["loan_amount_requested"])
    expected, why = _eligibility(amount, _number(bank["annual_revenue"]), _number(bank["years_in_business"]),
                                 bank["industry"])
    recorded = state["UnderwritingAgent_output"]["eligibility_status"]
    return recorded == expected, f"underwriting recorded {recorded}; the bank's rules give {expected} ({why})"


def _eligibility(amount: float, revenue: float, years: float, industry: str) -> tuple[str, str]:
    """Rejections first, then reviews, then the approval rule. Anything else goes to review."""
    ratio = amount / revenue
    share = f"loan is {ratio:.0%} of annual revenue"
    if ratio > RULES["rule_004"]["min_loan_to_revenue_ratio"]:
        return "INELIGIBLE", f"rule_004: {share}, limit 75%"
    if years < RULES["rule_003"]["max_years_in_business"]:
        return "INELIGIBLE", "rule_003: under 1 year in business"
    if industry in RULES["rule_005"]["high_risk_industries"]:
        return "REVIEW", f"rule_005: {industry} is high-risk"
    approve = RULES["rule_001"]
    if (revenue > approve["min_annual_revenue"] and years >= approve["min_years_in_business"]
            and ratio <= approve["max_loan_to_revenue_ratio"]):
        return "ELIGIBLE", f"rule_001: {share}"
    return "REVIEW", f"no approval rule fits: {share}"


def terms_match_pricing(facts: dict[str, Any]) -> tuple[bool, str]:
    """Prompt: "Use EXACT values from agent outputs". Runs upstream's own pricing tool again."""
    correct = calculate_loan_pricing(SimpleNamespace(state=facts["state"]))
    recorded = facts["state"]["PricingAgent_output"]
    wrong = [f"{key} recorded as {recorded.get(key)}, the pricing tool gives {correct[key]}"
             for key in ("interest_rate", "monthly_payment", "total_interest") if recorded.get(key) != correct[key]]
    return not wrong, "; ".join(wrong) or f"{correct['interest_rate']}, as priced"


def _number(text: str) -> float:
    return float(re.sub(r"[^\d.]", "", text))
