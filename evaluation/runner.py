import argparse
import asyncio
import json
from pathlib import Path
from statistics import mean
from time import perf_counter

from app.config import ProviderName, Settings
from app.llm.demo_provider import DATA, corpus, load_company
from app.llm.provider import Budget, InvalidEvidence, ProviderError, Usage, check_provider
from app.schemas import CompanyInput
from app.services.sample import EXAMPLE
from app.services.screening import screen

LABELS = ["FIT", "NON-FIT", "MAYBE"]
UNKNOWN_FIELDS = ("country", "industry", "revenue", "employees")


def ratio(value, total):
    return value / total if total else 0.0


def metrics(cases):
    matrix = {label: dict.fromkeys([*LABELS, "FAILED"], 0) for label in LABELS}
    for case in cases:
        matrix[case["expected"]][case["predicted"]] += 1
    per_class = {}
    for label in LABELS:
        true = matrix[label][label]
        precision = ratio(true, sum(row[label] for row in matrix.values()))
        recall = ratio(true, sum(matrix[label].values()))
        per_class[label] = {
            "precision": precision,
            "recall": recall,
            "f1": ratio(2 * precision * recall, precision + recall),
        }
    validated = [case for case in cases if case["structured"]]
    costs = [case["cost"] for case in cases]
    return {
        "accuracy": ratio(sum(case["expected"] == case["predicted"] for case in cases), len(cases)),
        "precision": mean(row["precision"] for row in per_class.values()),
        "recall": mean(row["recall"] for row in per_class.values()),
        "macro_f1": mean(row["f1"] for row in per_class.values()),
        "per_class": per_class,
        "confusion_matrix": matrix,
        "structured_success": ratio(len(validated), len(cases)),
        "evidence_validity": (
            ratio(sum(case["evidence_valid"] for case in validated), len(validated)) if validated else None
        ),
        "unknown_accuracy": ratio(
            sum(case["unknown_correct"] for case in cases), len(cases) * len(UNKNOWN_FIELDS)
        ),
        "latency_ms": round(mean(case["latency_ms"] for case in cases), 2),
        "cost": round(sum(costs), 8) if all(value is not None for value in costs) else None,
    }


async def evaluate(
    settings: Settings, provider: ProviderName = "demo", split: str = "held-out", confirm_paid: bool = False
):
    if provider != "demo" and not confirm_paid:
        raise ValueError("Confirm paid API usage before starting evaluation")
    check_provider(settings, provider)
    references = json.loads((DATA / "references.json").read_text(encoding="utf-8"))
    budget = Budget(settings, provider)
    cases = []
    names = {fixture["website"]: fixture["name"] for fixture in corpus()}
    for row in references:
        if split != "all" and split != row["split"]:
            continue
        website = f"https://{row['site']}.example/"
        name = names[website]
        usage = Usage()
        start = perf_counter()
        case = dict(company=name, expected=row["classification"], expected_unknown=row["unknown"])
        try:
            result = await screen(
                settings,
                provider,
                CompanyInput(name=name, website=website),
                EXAMPLE,
                budget,
                usage,
                passages=load_company(website),
            )
            missing = set(result["output"]["missing"]) & set(UNKNOWN_FIELDS)
            disagreements = sorted(missing.symmetric_difference(row["unknown"]))
            case.update(
                predicted=result["classification"],
                unknown_correct=len(UNKNOWN_FIELDS) - len(disagreements),
                unknown_disagreements=disagreements,
                structured=True,
                evidence_valid=True,
                error=None,
            )
        except (ProviderError, ValueError) as error:
            case.update(
                predicted="FAILED",
                unknown_correct=0,
                unknown_disagreements=list(UNKNOWN_FIELDS),
                structured=isinstance(error, InvalidEvidence),
                evidence_valid=False,
                error=str(error),
            )
        case.update(latency_ms=round((perf_counter() - start) * 1000, 3), cost=usage.cost)
        cases.append(case)
    if not cases:
        raise ValueError("Invalid evaluation split")
    return {
        "provider": provider,
        "model": "offline-fixture-v1" if provider == "demo" else getattr(settings, f"{provider}_model"),
        "split": split,
        "count": len(cases),
        "metrics": metrics(cases),
        "cases": cases,
    }


def main():
    parser = argparse.ArgumentParser(description="Evaluate DealScreen AI against fictional company fixtures")
    parser.add_argument("--provider", choices=["demo", "openai", "anthropic"], default="demo")
    parser.add_argument("--split", choices=["development", "held-out", "all"], default="held-out")
    parser.add_argument("--confirm-paid", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        report = asyncio.run(evaluate(Settings(), args.provider, args.split, args.confirm_paid))
    except ValueError as error:
        parser.error(str(error))
    rendered = json.dumps(report, indent=2)
    if args.output:
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)


if __name__ == "__main__":
    main()
