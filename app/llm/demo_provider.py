import json
import re
from pathlib import Path

from app.llm.tools import TOOL_NAME, EvidenceSearch
from app.schemas import (
    AIOutput,
    Assessment,
    CountFact,
    Evidence,
    MandateInput,
    Profile,
    RevenueFact,
    TextFact,
)
from app.services.content import extract_page
from app.services.decision_engine import has_term
from app.services.urls import site_key

DATA = Path(__file__).resolve().parents[2] / "evaluation" / "data"

LABELS = {
    "headquarters": "country",
    "firmensitz": "country",
    "sector": "industry",
    "branche": "industry",
    "sales model": "business_model",
    "geschäftsmodell": "business_model",
    "overview": "description",
    "überblick": "description",
    "offerings": "products",
    "produkte": "products",
    "buyers": "customers",
    "kunden": "customers",
    "technology": "technologies",
    "technologie": "technologies",
    "team size": "employees",
    "mitarbeitende": "employees",
    "annual sales": "revenue",
    "jahresumsatz": "revenue",
    "ownership": "ownership",
    "eigentümer": "ownership",
    "billing": "commercial_model",
    "abrechnung": "commercial_model",
}
TRANSLATIONS = {
    "Deutschland": "Germany",
    "Österreich": "Austria",
    "Schweiz": "Switzerland",
    "Industriesoftware": "Industrial software",
    "Fabrikautomation": "Factory automation",
    "Industrielles IoT": "Industrial IoT",
    "Industrielle Kunden": "Industrial customers",
    "Eigene Software": "Proprietary software",
    "Wiederkehrende Umsätze": "Recurring revenue",
}
LIST_FIELDS = {"products", "customers", "technologies"}


def corpus():
    return json.loads((DATA / "websites.json").read_text(encoding="utf-8"))


def load_company(website: str):
    for fixture in corpus():
        if site_key(website) == site_key(fixture["website"]):
            passages = []
            for page in fixture["pages"]:
                extracted, _ = extract_page(
                    page["html"], fixture["website"].rstrip("/") + page["path"], len(passages)
                )
                passages.extend(extracted)
            return passages
    raise ValueError("This website has no offline fixture. Use a company from the sample longlist.")


def analyze(passages: list, mandate: MandateInput, search: EvidenceSearch) -> AIOutput:
    search.invoke(TOOL_NAME, {"query": "billing abrechnung annual sales jahresumsatz"})
    observed: dict = {}
    for passage in passages:
        label, separator, value = passage.text.partition(": ")
        field = LABELS.get(label.casefold())
        if not separator or not field:
            continue
        observed.setdefault(field, []).append(
            (value, Evidence(passage_id=passage.id, url=passage.url, quote=passage.text))
        )
    fields = {}
    for field in Profile.model_fields:
        entries = observed.get(field, [])
        values = {TRANSLATIONS.get(value, value) for value, _ in entries}
        if field in LIST_FIELDS:
            fields[field] = [
                TextFact(value=value, evidence=[e for v, e in entries if TRANSLATIONS.get(v, v) == value])
                for value in sorted(values)
            ]
            continue
        fields[field] = None
        if len(values) != 1:
            continue
        value = next(iter(values))
        evidence = [item for _, item in entries]
        if field == "employees":
            if value.isascii() and value.isdecimal():
                fields[field] = CountFact(value=int(value), evidence=evidence)
        elif field == "revenue":
            match = re.fullmatch(r"([A-Z]{3}) (\d+) \((\d{4})\)", value)
            if match:
                fields[field] = RevenueFact(
                    currency=match[1], amount=float(match[2]), period=match[3], evidence=evidence
                )
        else:
            fields[field] = TextFact(value=value, evidence=evidence)

    profile = Profile.model_validate(fields)
    assessments = []
    for index, criterion in enumerate(mandate.criteria):
        fact = getattr(profile, criterion.field, None)
        facts = fact if isinstance(fact, list) else [fact] if fact else []
        if not facts or criterion.field in {"employees", "revenue"}:
            assessments.append(
                Assessment(
                    criterion_index=index,
                    status="UNKNOWN",
                    explanation="The fixture does not establish a comparable value.",
                    evidence=[],
                )
            )
            continue
        matched = [item for item in facts if any(has_term(item.value, term) for term in criterion.terms)]
        assessments.append(
            Assessment(
                criterion_index=index,
                status="MATCH" if matched else "NO_MATCH",
                explanation="Source disclosures: "
                + "; ".join(item.value for item in (matched or facts))[:375],
                evidence=[evidence for item in (matched or facts) for evidence in item.evidence],
            )
        )
    return AIOutput(profile=profile, assessments=assessments)
