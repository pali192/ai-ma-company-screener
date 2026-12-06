import re
from decimal import Decimal
from functools import partial

from app.schemas import AIOutput, Evidence, MandateInput, Passage
from app.services.decision_engine import apply_thresholds, normalized

# Recognize explicit disclosures. Unrecognized or qualified values do not supply a hard gate.
ABSENT = object()
COUNTRY_NAMES = {
    "austria": ("österreich", "austria"),
    "belgium": ("belgium", "belgien"),
    "canada": ("canada", "kanada"),
    "czech republic": ("czech republic", "czechia", "tschechien"),
    "denmark": ("denmark", "dänemark"),
    "finland": ("finland", "finnland"),
    "france": ("france", "frankreich"),
    "germany": ("germany", "deutschland"),
    "italy": ("italy", "italien"),
    "netherlands": ("netherlands", "the netherlands", "niederlande"),
    "norway": ("norway", "norwegen"),
    "poland": ("poland", "polen"),
    "slovakia": ("slovakia", "slowakei"),
    "spain": ("spain", "spanien"),
    "sweden": ("sweden", "schweden"),
    "switzerland": ("switzerland", "schweiz"),
    "united kingdom": ("united kingdom", "uk", "vereinigtes königreich"),
    "united states": ("united states", "united states of america", "usa", "us"),
}
COUNTRIES = {alias: name for name, aliases in COUNTRY_NAMES.items() for alias in aliases}
YEAR = r"(?:19|20)[0-9]{2}"
REVENUE_LABEL = r"annual (?:revenue|sales)|jahresumsatz"
REVENUE_LINE = re.compile(
    rf"(?P<label>{REVENUE_LABEL})(?:\s*\((?P<before>{YEAR})\)|\s+for (?P<for_year>{YEAR}))?"
    rf"(?:\s*:\s*|\s+(?:was|is)\s+)(?P<amount>.+?)(?:\s*\((?P<after>{YEAR})\))?",
    re.IGNORECASE,
)
CURRENCIES = frozenset("AUD CAD CHF CNY CZK DKK EUR GBP HUF INR JPY NOK PLN SEK USD".split())
MULTIPLIERS = {
    "": 1,
    "k": 1_000,
    "thousand": 1_000,
    "tsd": 1_000,
    "m": 1_000_000,
    "million": 1_000_000,
    "mio": 1_000_000,
    "b": 1_000_000_000,
    "billion": 1_000_000_000,
    "mrd": 1_000_000_000,
}
AMOUNT = re.compile(
    r"(?:(?P<prefix>[A-Za-z]{3}|€)\s*)?(?P<number>[0-9][0-9.,]*)"
    r"\s*(?P<scale>thousand|million|billion|tsd\.?|mio\.?|mrd\.?|[kmb])?"
    r"(?:\s+(?P<suffix>[A-Za-z]{3}|€))?",
    re.IGNORECASE,
)
HEADCOUNT = re.compile(r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?: employees)?", re.IGNORECASE)
QUALITATIVE_LABELS = {
    "industry": {"industry", "sector", "branche"},
    "business_model": {"business model", "sales model", "geschäftsmodell"},
    "commercial_model": {"commercial model", "billing", "abrechnung"},
    "ownership": {"ownership", "eigentümer"},
}


def revenue_reading(text: str):
    match = REVENUE_LINE.fullmatch(text)
    if not match:
        return ABSENT
    periods = [year for year in (match["before"], match["for_year"], match["after"]) if year]
    if len(periods) != 1:
        return None
    amount = AMOUNT.fullmatch(match["amount"])
    if not amount or bool(amount["prefix"]) == bool(amount["suffix"]):
        return None
    currency = (amount["prefix"] or amount["suffix"]).upper().replace("€", "EUR")
    if currency not in CURRENCIES:
        return None
    grouped, decimal = (".", ",") if match["label"].casefold() == "jahresumsatz" else (",", ".")
    number = amount["number"]
    pattern = rf"(?:[0-9]{{1,3}}(?:\{grouped}[0-9]{{3}})+|[0-9]+)(?:\{decimal}[0-9]+)?"
    if not re.fullmatch(pattern, number):
        return None
    scale = MULTIPLIERS[(amount["scale"] or "").casefold().rstrip(".")]
    return (
        Decimal(number.replace(grouped, "").replace(decimal, ".")) * scale,
        currency,
        periods[0],
    )


def disclosure(field: str, text: str, company_name: str):
    line = normalized(text).strip().rstrip(".")
    if field == "revenue":
        return revenue_reading(line)
    label, _, value = line.partition(":")
    label, value = label.casefold().strip(), value.strip()
    if field == "employees":
        if label not in {"employees", "employee count", "team size", "headcount", "mitarbeitende"}:
            return ABSENT
        return (
            int(value.lower().removesuffix(" employees").replace(",", ""))
            if HEADCOUNT.fullmatch(value)
            else None
        )
    if field == "country":
        if label not in {"headquarters", "headquarters country", "firmensitz", "hauptsitz"}:
            country = line.casefold().removeprefix(
                normalized(company_name).casefold() + " is headquartered in "
            )
            if country == line.casefold():
                return ABSENT
            value = country
        return COUNTRIES.get(value.casefold())
    if label in QUALITATIVE_LABELS.get(field, ()):
        return value.casefold() or None
    return ABSENT


def supported_citations(field, acceptable_values, evidence, passages, company_name):
    read = partial(disclosure, field, company_name=company_name)
    readings = {passage.id: read(passage.text) for passage in passages}
    observed = set(readings.values()) - {ABSENT}
    if len(observed) != 1 or None in observed or not observed <= acceptable_values:
        return []
    return [
        citation
        for citation in evidence
        if readings.get(citation.passage_id) in observed and read(citation.quote) in observed
    ]


def ground_outcomes(
    output: AIOutput, mandate: MandateInput, passages: list[Passage], company_name: str, *, live: bool
) -> None:
    rejected: dict[str, list[Evidence]] = {}
    profile = output.profile
    expected = {
        "revenue": (Decimal(str(profile.revenue.amount)), profile.revenue.currency, profile.revenue.period)
        if profile.revenue
        else None,
        "employees": profile.employees.value if profile.employees else None,
        "country": COUNTRIES.get(normalized(profile.country.value).casefold()) if profile.country else None,
    }
    for field, value in expected.items():
        fact = getattr(profile, field)
        if fact is None:
            continue
        citations = supported_citations(field, {value}, fact.evidence, passages, company_name)
        if citations:
            fact.evidence = citations
        else:
            rejected[field] = fact.evidence
            setattr(profile, field, None)

    apply_thresholds(output, mandate, rejected)
    for assessment in output.assessments:
        criterion = mandate.criteria[assessment.criterion_index]
        if criterion.field == "country":
            targets = {COUNTRIES.get(normalized(term).casefold()) for term in criterion.terms}
            assessment.evidence = (
                profile.country.evidence if profile.country else rejected.get("country", assessment.evidence)
            )
            country = expected["country"]
            if profile.country is None or (country not in targets and None in targets):
                assessment.status = "UNKNOWN"
                assessment.explanation = (
                    "Verify the headquarters country and the mandate terms with an analyst."
                )
            else:
                assessment.status = "MATCH" if country in targets else "NO_MATCH"
                assessment.explanation = (
                    f"The source identifies the headquarters country as {profile.country.value}."
                )
        elif live and criterion.mode != "preferred" and criterion.field not in expected:
            # Exact matches can substantiate presence. A different label does not establish absence.
            terms = {normalized(term).casefold() for term in criterion.terms}
            citations = []
            if assessment.status == "MATCH":
                citations = supported_citations(
                    criterion.field, terms, assessment.evidence, passages, company_name
                )
            if citations:
                assessment.evidence = citations
                assessment.explanation = (
                    "An explicit disclosure matches a mandate term. Verify its context with an analyst."
                )
            else:
                assessment.status = "UNKNOWN"
                assessment.explanation = "Analyst verification needed. The cited material cannot establish this qualitative criterion."
