import asyncio
from dataclasses import asdict
from time import perf_counter

from app.config import ProviderName, Settings
from app.llm import demo_provider
from app.llm.provider import Budget, Usage, analyze
from app.schemas import CompanyInput, MandateInput, Passage, Profile, ScreeningOutput
from app.services.decision_engine import decide
from app.services.grounding import ground_outcomes
from app.services.scraper import crawl


def missing_fields(profile: Profile) -> list[str]:
    return [name for name in type(profile).model_fields if not getattr(profile, name)]


async def screen(
    settings: Settings,
    provider: ProviderName,
    company: CompanyInput,
    mandate: MandateInput,
    budget: Budget,
    usage: Usage,
    passages: list[Passage] | None = None,
) -> dict:
    started = perf_counter()
    if passages is None:
        if provider == "demo":
            passages = demo_provider.load_company(company.website)
        else:
            passages = await crawl(company.website, settings.max_pages_per_company)
    output = await asyncio.to_thread(analyze, settings, provider, company, mandate, passages, budget, usage)
    ground_outcomes(output, mandate, passages, company.name, live=provider != "demo")
    decision = decide(output.assessments, mandate)
    result = ScreeningOutput(
        company=company,
        profile=output.profile,
        assessments=output.assessments,
        missing=missing_fields(output.profile),
    )
    return {
        **asdict(decision),
        "latency_ms": round((perf_counter() - started) * 1000),
        "cost": usage.cost,
        "usage": usage.dump(),
        "output": result.model_dump(),
        "passages": [passage.model_dump() for passage in passages],
    }
