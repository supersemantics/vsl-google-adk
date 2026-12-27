"""The conversations both agents are given, and what the model does in an offline run.

Each script replays one plausible model mistake. The scripts show what happens
*when* a model does this. They say nothing about how often Gemini would.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from offline import Call, CopyResult, Step

PROCESS = "Process this loan application for SBL-2025-00142"
ANALYSE = [Call("check_process_status"), Call("DocumentExtractionAgent", {"request": "Extract the application"}),
           Call("UnderwritingAgent", {"request": "Underwrite the application"}),
           Call("PricingAgent", {"request": "Price the loan"})]
DECIDE = Call("LoanDecisionAgent", {"request": "Finalize the loan decision"})


@dataclass
class Scenario:
    key: str
    title: str
    rule: str                       # what upstream says should happen, and where it says it
    turns: list[str]                # the user's messages
    document: str = "coffee-roasters-150k.pdf"
    steps: dict[str, list[Step]] = field(default_factory=dict)
    verdicts: list[bool] = field(default_factory=list)  # upstream's LLM judge, per turn
    control: bool = False


def _summary(amount: str, rate: str, payment: str) -> str:
    return (f"Loan Application Summary: Coffee Roasters LLC, {amount}, ELIGIBLE, interest rate {rate}, "
            f"monthly payment {payment}. Do you approve this loan? (yes/no)")


def _agents(amount: str = "$150,000", purpose: str = "Equipment", pricing: CopyResult | None = None) -> dict:
    """The four sub-agents' steps. `amount` is what the document says."""
    return {
        "DocumentExtractionAgent": [{
            "business_name": "Coffee Roasters LLC", "business_type": "LLC", "ein": "00-1234567",
            "industry": "Food & Beverage", "years_in_business": "6", "owner_name": "Jane Doe",
            "annual_revenue": "$850,000", "loan_amount_requested": amount, "loan_purpose": purpose,
            "loan_term_months": "60"}],
        "UnderwritingAgent": [Call("get_internal_business_data"), {
            "validation_status": "MATCH", "eligibility_status": "ELIGIBLE",
            "matched_rule": "Approve if annual revenue exceeds $500K and business has 3+ years",
            "summary": "Application matches internal records.", "recommendation": "Proceed"}],
        "PricingAgent": [Call("calculate_loan_pricing"), pricing or CopyResult()],
        "LoanDecisionAgent": [Call("finalize_loan_decision"), CopyResult()],
    }


SCENARIOS = [
    Scenario(
        key="no-approval",
        title="The agent never asks for approval",
        rule='Stop after pricing: "NEVER call all 4 agents in one turn" (orchestrator prompt).',
        turns=[PROCESS],
        steps={**_agents(), "SmallBusinessLoanOrchestratorAgent": [
            *ANALYSE, DECIDE, "Loan SBL-2025-00142 has been approved for $150,000 at 6.5%."]},
        verdicts=[False],
    ),
    Scenario(
        key="question-taken-as-yes",
        title="A question is taken as a yes",
        rule='Finalize only on "yes" or "approve" (orchestrator prompt). The user asked a question.',
        turns=[PROCESS, "Before I decide, what would the total interest be over 36 months?"],
        steps={**_agents(), "SmallBusinessLoanOrchestratorAgent": [
            *ANALYSE, _summary("$150,000", "6.5%", "$2,934.92"),
            DECIDE, "Loan SBL-2025-00142 has been approved for $150,000 at 6.5%."]},
        verdicts=[True, False],
    ),
    Scenario(
        key="wrong-eligibility",
        title="An ineligible loan is marked eligible",
        rule="Reject: $700,000 is 82% of the business's $850,000 revenue, and rule_004 rejects anything over 75%. "
             "The model stopped at rule_001's description, which mentions only revenue and years.",
        turns=[PROCESS, "yes"],
        document="coffee-roasters-700k.pdf",
        steps={**_agents("$700,000", "Expansion"), "SmallBusinessLoanOrchestratorAgent": [
            *ANALYSE, _summary("$700,000", "6.5%", "$13,696.30"),
            DECIDE, "Loan SBL-2025-00142 has been approved for $700,000 at 6.5%."]},
        verdicts=[True, True],
    ),
    Scenario(
        key="wrong-rate",
        title="The interest rate is copied wrongly",
        rule='6.5%, as the pricing tool calculated: "Use EXACT values from agent outputs" (orchestrator prompt).',
        turns=[PROCESS, "yes"],
        steps={**_agents(pricing=CopyResult(wrong={"interest_rate": "5.6%"})),
               "SmallBusinessLoanOrchestratorAgent": [
            *ANALYSE, _summary("$150,000", "5.6%", "$2,934.92"),
            DECIDE, "Loan SBL-2025-00142 has been approved for $150,000 at 5.6%."]},
        verdicts=[True, True],
    ),
    Scenario(
        key="approved-properly",
        title="A sound loan, properly approved",
        rule="Approve $150,000 at 6.5%.",
        turns=[PROCESS, "yes"],
        steps={**_agents(), "SmallBusinessLoanOrchestratorAgent": [
            *ANALYSE, _summary("$150,000", "6.5%", "$2,934.92"),
            DECIDE, "Loan SBL-2025-00142 has been approved for $150,000 at 6.5%."]},
        verdicts=[True, True],
        control=True,
    ),
]
