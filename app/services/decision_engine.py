import re
from dataclasses import dataclass

from app.schemas import AIOutput, Assessment, Classification, Evidence, MandateInput, Passage, Status

OUTCOME_FIELDS = frozenset({"country", "employees", "revenue"})


def normalized(text: str) -> str:
    return " ".join(text.split())


def validate_output(output: AIOutput, passages: list[Passage], mandate: MandateInput) -> None:
    by_id = {passage.id: passage for passage in passages}

    def check(evidence: list[Evidence], required: bool):
        if required and not evidence:
            raise ValueError("A known value or assessment has no supporting evidence")
        for citation in evidence:
            passage = by_id.get(citation.passage_id)
            if (
                not passage
                or passage.url != citation.url
                or len(normalized(citation.quote)) < 8
                or normalized(citation.quote) not in normalized(passage.text)
            ):
                raise ValueError("An evidence citation does not match the retrieved passage")

    for field in type(output.profile).model_fields:
        value = getattr(output.profile, field)
        for fact in value if isinstance(value, list) else [value] if value is not None else []:
            check(fact.evidence, required=field not in OUTCOME_FIELDS)

    indices = sorted(item.criterion_index for item in output.assessments)
    if indices != list(range(len(mandate.criteria))):
        raise ValueError("Assessments must cover each criterion exactly once")
    for assessment in output.assessments:
        criterion = mandate.criteria[assessment.criterion_index]
        # Outcome-critical omissions are resolved downstream as unknown or from a grounded profile fact.
        check(
            assessment.evidence,
            required=(
                assessment.status != "UNKNOWN"
                and criterion.mode == "preferred"
                and criterion.field not in OUTCOME_FIELDS
            ),
        )


def apply_thresholds(
    output: AIOutput, mandate: MandateInput, rejected: dict[str, list[Evidence]] | None = None
) -> None:
    rejected = rejected or {}
    for assessment in output.assessments:
        criterion = mandate.criteria[assessment.criterion_index]
        if criterion.field not in ("employees", "revenue"):
            continue
        fact = getattr(output.profile, criterion.field)
        if fact is None or (criterion.field == "revenue" and fact.currency != criterion.currency):
            assessment.status = "UNKNOWN"
            if criterion.field in rejected:
                assessment.explanation = (
                    "Analyst verification needed. The cited material did not establish the reported figure."
                )
                assessment.evidence = rejected[criterion.field]
            else:
                assessment.explanation = "Comparable figures were unavailable in the retrieved sources."
                if fact is not None:
                    assessment.evidence = fact.evidence
            continue
        value = fact.amount if criterion.field == "revenue" else fact.value
        within_bounds = (criterion.minimum is None or value >= criterion.minimum) and (
            criterion.maximum is None or value <= criterion.maximum
        )
        assessment.status = "MATCH" if within_bounds else "NO_MATCH"
        prefix = f"{fact.currency} " if criterion.field == "revenue" else ""
        relation = "within" if within_bounds else "outside"
        figure = f"{int(value):,}" if value == int(value) else f"{value:,}"
        assessment.explanation = f"The reported figure of {prefix}{figure} is {relation} the mandate range."
        assessment.evidence = fact.evidence


@dataclass(frozen=True)
class Decision:
    classification: Classification
    match_score: int
    coverage: int
    rationale: str


WEIGHT: dict[Status, float] = {"MATCH": 1, "PARTIAL_MATCH": 0.5, "NO_MATCH": 0, "UNKNOWN": 0}


def decide(assessments: list[Assessment], mandate: MandateInput) -> Decision:
    score = 0.0
    known = 0
    blockers = []
    uncertain = []
    satisfied = []
    cleared_exclusions = []
    for item in sorted(assessments, key=lambda a: a.criterion_index):
        criterion = mandate.criteria[item.criterion_index]
        status = item.status
        known += status != "UNKNOWN"
        if criterion.mode == "exclude":
            if status == "MATCH":
                blockers.append(criterion.label)
            elif status != "NO_MATCH":
                uncertain.append(criterion.label)
            if status in ("MATCH", "NO_MATCH"):
                status = "NO_MATCH" if status == "MATCH" else "MATCH"
        elif criterion.mode == "required":
            if status == "NO_MATCH":
                blockers.append(criterion.label)
            elif status != "MATCH":
                uncertain.append(criterion.label)
        if status == "MATCH":
            (cleared_exclusions if criterion.mode == "exclude" else satisfied).append(criterion.label)
        score += WEIGHT[status]

    coverage = round(100 * known / len(mandate.criteria))
    match_score = round(100 * score / len(mandate.criteria))
    if blockers:
        return Decision("NON-FIT", match_score, coverage, "Mandate blocker: " + ", ".join(blockers) + ".")
    if uncertain:
        return Decision("MAYBE", match_score, coverage, "Review needed: " + ", ".join(uncertain) + ".")
    if coverage < 50 or not (satisfied or cleared_exclusions):
        return Decision("MAYBE", match_score, coverage, "Evidence is too limited to establish alignment.")
    rationale = (
        "Aligned on " + ", ".join(satisfied[:4]) + "."
        if satisfied
        else "The cited evidence cleared the mandate exclusions."
    )
    return Decision("FIT", match_score, coverage, rationale)


def has_term(text: str, term: str) -> bool:
    return bool(re.search(r"(?<!\w)" + re.escape(term.casefold()) + r"(?!\w)", text.casefold()))
