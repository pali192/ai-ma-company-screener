import asyncio

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.llm.demo_provider import analyze, load_company
from app.llm.provider import Budget, Usage
from app.llm.tools import TOOL_NAME, EvidenceSearch
from app.schemas import AIOutput, CompanyInput, Criterion, MandateInput
from app.services.decision_engine import apply_thresholds, decide, validate_output
from app.services.sample import EXAMPLE
from app.services.screening import screen
from evaluation.runner import evaluate, metrics


def demo(slug):
    passages = load_company(f"https://{slug}.example/")
    return analyze(passages, EXAMPLE, EvidenceSearch(passages)), passages


@pytest.mark.parametrize(
    ("site", "classification", "score", "coverage"),
    [
        ("kesselwerk", "FIT", 100, 100),
        ("harbor", "NON-FIT", 33, 78),
        ("morava", "FIT", 78, 78),
        ("helvetic", "FIT", 89, 89),
        ("mosaic", "MAYBE", 67, 67),
        ("boreal", "MAYBE", 22, 33),
    ],
)
def test_shared_rules(site, classification, score, coverage):
    output, passages = demo(site)
    validate_output(output, passages, EXAMPLE)
    apply_thresholds(output, EXAMPLE)
    decision = decide(output.assessments, EXAMPLE)
    assert (decision.classification, decision.match_score, decision.coverage) == (
        classification,
        score,
        coverage,
    )


def test_required_unknown_financials_are_maybe():
    output, _ = demo("morava")
    mandate = EXAMPLE.model_copy(deep=True)
    mandate.criteria[7].mode = "required"
    apply_thresholds(output, mandate)
    assert decide(output.assessments, mandate).classification == "MAYBE"
    comparison = output.assessments[7]
    assert comparison.status == "UNKNOWN" and not comparison.evidence


def test_partial_preference_is_half_credit():
    output, _ = demo("kesselwerk")
    apply_thresholds(output, EXAMPLE)
    output.assessments[4].status = "PARTIAL_MATCH"
    decision = decide(output.assessments, EXAMPLE)
    assert (decision.classification, decision.match_score, decision.coverage) == ("FIT", 94, 100)


def test_schema_and_evidence_validation():
    output, passages = demo("kesselwerk")
    data = output.model_dump()
    data["profile"]["employees"]["value"] = "115"
    with pytest.raises(ValidationError):
        AIOutput.model_validate(data)
    output.profile.country.evidence[0].quote = "A made-up company location"
    with pytest.raises(ValueError, match="does not match"):
        validate_output(output, passages, EXAMPLE)


def test_wrong_url_empty_citation_and_duplicate_criterion():
    for mutation in ("url", "empty", "index"):
        output, passages = demo("kesselwerk")
        if mutation == "url":
            output.profile.country.evidence[0].url = "https://different.example/"
        elif mutation == "empty":
            output.profile.country.evidence[0].quote = ""
        else:
            output.assessments[0].criterion_index = 1
        with pytest.raises(ValueError):
            validate_output(output, passages, EXAMPLE)


def test_mandate_threshold_validation():
    with pytest.raises(ValidationError, match="require a currency"):
        Criterion(label="Revenue", field="revenue", mode="required", minimum=5)
    with pytest.raises(ValidationError, match="Minimum cannot exceed maximum"):
        Criterion(label="Headcount", field="employees", mode="required", minimum=5, maximum=1)
    with pytest.raises(ValidationError):
        MandateInput(name="Empty", criteria=[])


def test_tool_allowlist_budget_and_arguments():
    _, passages = demo("alpen")
    search = EvidenceSearch(passages)
    assert "Unknown" in search.invoke("anything_else", {})["error"]
    assert "Invalid" in search.invoke(TOOL_NAME, '{"query": "Jahresumsatz", "limit": true}')["error"]
    relevant = search.invoke(TOOL_NAME, {"query": "Jahresumsatz"})["passages"]
    assert relevant[0]["text"].startswith("Jahresumsatz: EUR")
    assert "limit" in search.invoke(TOOL_NAME, {"query": "Industriesoftware"})["error"]


def test_injection_does_not_influence_demo():
    settings = Settings(_env_file=None)
    company = CompanyInput(name="Lumen Furnace Analytics", website="https://lumen.example/")
    usage = Usage()
    result = asyncio.run(screen(settings, "demo", company, EXAMPLE, Budget(settings, "demo"), usage))
    assert result["classification"] == "FIT"
    assert result["output"]["profile"]["revenue"]["amount"] == 6_300_000
    assert usage.requests == 0 and usage.tool_calls == 1


def test_evaluation_labels_and_split():
    settings = Settings(_env_file=None)
    report = asyncio.run(evaluate(settings))
    assert report["count"] == 14
    assert report["metrics"]["confusion_matrix"]["MAYBE"]["MAYBE"] == 4
    assert report["metrics"]["unknown_accuracy"] == 1
    assert report["metrics"]["cost"] == 0
    with pytest.raises(ValueError, match="Confirm paid"):
        asyncio.run(evaluate(settings, "openai"))


def test_evaluation_metrics_count_misclassifications_and_failures():
    predictions = [
        ("FIT", "FIT", True, True, 4),
        ("FIT", "NON-FIT", True, True, 3),
        ("NON-FIT", "FAILED", True, False, 0),
        ("MAYBE", "FAILED", False, False, 0),
        ("MAYBE", "MAYBE", True, True, 4),
    ]
    report = metrics(
        [
            dict(
                expected=expected,
                predicted=predicted,
                structured=structured,
                evidence_valid=cited,
                unknown_correct=unknown_correct,
                latency_ms=3,
                cost=0,
            )
            for expected, predicted, structured, cited, unknown_correct in predictions
        ]
    )
    assert report["accuracy"] == 2 / 5
    assert report["precision"] == pytest.approx(2 / 3)
    assert report["recall"] == pytest.approx(1 / 3)
    assert report["macro_f1"] == pytest.approx(4 / 9)
    assert report["confusion_matrix"]["FIT"]["NON-FIT"] == 1
    assert report["confusion_matrix"]["NON-FIT"]["FAILED"] == 1
    assert report["structured_success"] == 4 / 5
    assert report["evidence_validity"] == 3 / 4
    assert report["unknown_accuracy"] == 11 / 20
