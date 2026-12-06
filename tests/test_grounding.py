import asyncio

import pytest

from app.config import Settings
from app.llm.demo_provider import analyze, load_company
from app.llm.provider import Budget, Usage
from app.llm.tools import EvidenceSearch
from app.schemas import CompanyInput, Criterion, Evidence, MandateInput, Passage
from app.services import screening
from app.services.decision_engine import validate_output

COMPANY = CompanyInput(name="Kesselwerk Controls", website="https://kesselwerk.example/")


def screen_with_extraction(monkeypatch, criterion, edit=None, extra=()):
    mandate = MandateInput(name="Grounding check", criteria=[criterion])
    passages = load_company(COMPANY.website)
    extracted = analyze(passages, mandate, EvidenceSearch(passages))
    if edit:
        edit(extracted)
    passages.extend(extra)
    # Genuine citations still pass the provenance check before the grounding stage.
    validate_output(extracted, passages, mandate)
    monkeypatch.setattr(screening, "analyze", lambda *args: extracted)
    settings = Settings(_env_file=None, llm_provider="demo")
    return asyncio.run(
        screening.screen(settings, "openai", COMPANY, mandate, Budget(settings, "openai"), Usage(), passages)
    )


def revenue_gate(mode="required"):
    return Criterion(
        label="Annual revenue",
        field="revenue",
        mode=mode,
        minimum=5_000_000,
        maximum=100_000_000,
        currency="EUR",
    )


@pytest.mark.parametrize(
    "change",
    [
        {"amount": 2_200_000},
        {"amount": 22},
        {"amount": 22_000_000_000},
        {"currency": "USD"},
        {"period": "2024"},
    ],
    ids=["review-reproduction", "missing-million", "incorrect-billion", "wrong-currency", "wrong-period"],
)
def test_unsupported_revenue_cannot_drive_the_required_gate(monkeypatch, change):
    def edit(output):
        output.profile.revenue = output.profile.revenue.model_copy(update=change)

    result = screen_with_extraction(monkeypatch, revenue_gate(), edit)
    assessment = result["output"]["assessments"][0]
    assert result["output"]["profile"]["revenue"] is None
    assert "revenue" in result["output"]["missing"]
    assert assessment["status"] == "UNKNOWN"
    assert assessment["evidence"][0]["quote"] == "Annual sales: EUR 22000000 (2025)"
    assert "Analyst verification needed" in assessment["explanation"]
    assert (result["classification"], result["match_score"], result["coverage"], result["rationale"]) == (
        "MAYBE",
        0,
        0,
        "Review needed: Annual revenue.",
    )


@pytest.mark.parametrize(
    "disclosure",
    [
        "Annual revenue: EUR 22 million (2025)",
        "Annual revenue for 2025 was EUR 22 million",
        "Annual sales (2025): €22m",
        "Jahresumsatz: 22 Mio. EUR (2025)",
        "Annual sales: EUR 22,000,000 (2025)",
        "Jahresumsatz: EUR 22.000.000 (2025)",
    ],
)
def test_documented_amount_units_currency_and_year_continue_to_pass(monkeypatch, disclosure):
    extra = Passage(id="additional", url=COMPANY.website, text=disclosure)

    def edit(output):
        output.profile.revenue.evidence = [Evidence(passage_id=extra.id, url=extra.url, quote=extra.text)]

    result = screen_with_extraction(monkeypatch, revenue_gate(), edit, [extra])
    assert result["output"]["profile"]["revenue"]["amount"] == 22_000_000
    assert (result["classification"], result["match_score"], result["coverage"]) == ("FIT", 100, 100)


@pytest.mark.parametrize(
    "disclosure",
    [
        "Annual revenue: EUR 24 million (2025)",
        "Annual sales: EUR 15 million (2024)",
        "Annual sales: $22 million (2025)",
        "Annual sales: EUR 20–24 million (2025)",
        "Annual sales: EUR 22 million",
    ],
)
def test_conflicting_or_ambiguous_revenue_requires_review(monkeypatch, disclosure):
    extra = Passage(id="additional", url=COMPANY.website, text=disclosure)
    result = screen_with_extraction(monkeypatch, revenue_gate(), extra=[extra])
    assert result["output"]["profile"]["revenue"] is None
    assert result["output"]["assessments"][0]["status"] == "UNKNOWN"
    assert result["classification"] == "MAYBE"


def test_a_valid_revenue_can_still_trigger_an_exclusion(monkeypatch):
    result = screen_with_extraction(monkeypatch, revenue_gate("exclude"))
    assert result["output"]["assessments"][0]["status"] == "MATCH"
    assert (result["classification"], result["match_score"], result["coverage"]) == ("NON-FIT", 0, 100)


def test_quote_must_be_an_explicit_disclosure_in_its_own_passage(monkeypatch):
    quote = "Annual sales: EUR 22000000 (2025)"
    passage = Passage(id="example", url=COMPANY.website, text=f"Sample financial text ({quote})")

    def edit(output):
        output.profile.revenue.evidence = [Evidence(passage_id=passage.id, url=passage.url, quote=quote)]

    result = screen_with_extraction(monkeypatch, revenue_gate(), edit, [passage])
    assert result["output"]["profile"]["revenue"] is None
    assert result["classification"] == "MAYBE"


def test_missing_revenue_citations_leave_a_required_criterion_unknown(monkeypatch):
    def edit(output):
        output.profile.revenue.evidence = []

    result = screen_with_extraction(monkeypatch, revenue_gate(), edit)
    assert result["output"]["profile"]["revenue"] is None
    assert result["output"]["assessments"][0]["status"] == "UNKNOWN"
    assert result["classification"] == "MAYBE"


@pytest.mark.parametrize(("count", "classification"), [(115, "FIT"), (15, "MAYBE")])
def test_employee_count_must_match_the_disclosure(monkeypatch, count, classification):
    criterion = Criterion(label="Employees", field="employees", mode="required", minimum=100)

    def edit(output):
        output.profile.employees.value = count

    result = screen_with_extraction(monkeypatch, criterion, edit)
    assert result["classification"] == classification
    assert (result["output"]["profile"]["employees"] is None) == (count == 15)


@pytest.mark.parametrize(
    ("extracted_country", "extra_text", "classification", "status"),
    [
        ("Germany", None, "FIT", "MATCH"),
        ("Deutschland", None, "FIT", "MATCH"),
        ("Austria", None, "MAYBE", "UNKNOWN"),
        ("Germany", "Headquarters: Austria", "MAYBE", "UNKNOWN"),
        ("Germany", "Headquarters: Germany or Austria", "MAYBE", "UNKNOWN"),
    ],
)
def test_headquarters_gate_uses_verified_profile_instead_of_model_status(
    monkeypatch, extracted_country, extra_text, classification, status
):
    criterion = Criterion(label="Germany", field="country", mode="required", terms=["Germany"])

    def edit(output):
        output.profile.country.value = extracted_country
        output.assessments[0].status = "NO_MATCH"
        output.assessments[0].explanation = "Unsupported negative assessment."

    extra = [Passage(id="additional", url=COMPANY.website, text=extra_text)] if extra_text else []
    result = screen_with_extraction(monkeypatch, criterion, edit, extra)
    assessment = result["output"]["assessments"][0]
    assert result["classification"] == classification
    assert assessment["status"] == status
    assert "Unsupported negative" not in assessment["explanation"]
    assert assessment["evidence"][0]["quote"] == "Headquarters: Germany"


def test_headquarters_can_still_trigger_a_normalized_country_exclusion(monkeypatch):
    criterion = Criterion(label="Germany", field="country", mode="exclude", terms=["Deutschland"])
    result = screen_with_extraction(monkeypatch, criterion)
    assert result["output"]["assessments"][0]["status"] == "MATCH"
    assert result["classification"] == "NON-FIT"


@pytest.mark.parametrize(
    ("mode", "provider_status"), [("required", "NO_MATCH"), ("exclude", "MATCH"), ("exclude", "NO_MATCH")]
)
def test_unsupported_qualitative_hard_gate_is_unknown_with_its_source(monkeypatch, mode, provider_status):
    criterion = Criterion(label="Industry", field="industry", mode=mode, terms=["Consumer retail"])

    def edit(output):
        output.assessments[0].status = provider_status

    result = screen_with_extraction(monkeypatch, criterion, edit)
    assessment = result["output"]["assessments"][0]
    assert (result["classification"], result["match_score"], result["coverage"]) == ("MAYBE", 0, 0)
    assert assessment["status"] == "UNKNOWN"
    assert assessment["evidence"][0]["quote"] == "Sector: Factory automation"
    assert "Analyst verification needed" in assessment["explanation"]


@pytest.mark.parametrize(("mode", "classification"), [("required", "FIT"), ("exclude", "NON-FIT")])
def test_explicit_qualitative_match_can_establish_presence(monkeypatch, mode, classification):
    criterion = Criterion(label="Industry", field="industry", mode=mode, terms=["Factory automation"])
    result = screen_with_extraction(monkeypatch, criterion)
    assert result["output"]["assessments"][0]["status"] == "MATCH"
    assert result["classification"] == classification


def test_matching_text_without_a_citation_cannot_clear_a_live_required_criterion(monkeypatch):
    criterion = Criterion(label="Industry", field="industry", mode="required", terms=["Factory automation"])

    def edit(output):
        output.assessments[0].evidence = []

    result = screen_with_extraction(monkeypatch, criterion, edit)
    assert result["output"]["assessments"][0]["status"] == "UNKNOWN"
    assert result["classification"] == "MAYBE"
