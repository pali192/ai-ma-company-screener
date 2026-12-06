import asyncio
import logging
from time import perf_counter

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from app.llm.provider import Budget, Usage
from app.models import Company, Result, Review, Run
from app.schemas import CompanyInput, MandateInput
from app.services.scraper import RetrievalError
from app.services.screening import screen

logger = logging.getLogger(__name__)


def create_run(db, mandate, provider, companies):
    run = Run(mandate_id=mandate.id, mandate=mandate.definition, provider=provider)
    db.add(run)
    db.flush()
    for company in companies:
        db.execute(
            insert(Company)
            .values(name=company.name, website=company.website)
            .on_conflict_do_nothing(index_elements=["website"])
        )
        company_id = db.scalar(select(Company.id).where(Company.website == company.website))
        db.add(Result(run_id=run.id, company_id=company_id, name=company.name, website=company.website))
    db.commit()
    return run


def result_rows(db, run_id: int | None = None, result_id: int | None = None, include_passages=False):
    latest = (
        select(Review.id)
        .where(Review.result_id == Result.id)
        .order_by(Review.id.desc())
        .limit(1)
        .correlate(Result)
    )
    query = select(Result, Run, Review).join(Run).outerjoin(Review, Review.id == latest.scalar_subquery())
    if run_id is not None:
        query = query.where(Result.run_id == run_id)
    if result_id is not None:
        query = query.where(Result.id == result_id)
    query = query.order_by(Result.id.desc() if run_id is None else Result.id)
    data = []
    for result, run, review in db.execute(query):
        item = {
            column.name: getattr(result, column.name)
            for column in Result.__table__.columns
            if include_passages or column.name != "passages"
        }
        item.update(
            provider=run.provider,
            mandate=run.mandate,
            date=run.created_at,
            review={
                "classification": review.classification,
                "notes": review.notes,
                "created_at": review.created_at,
            }
            if review
            else None,
        )
        item["effective"] = review.classification if review else result.classification
        data.append(item)
    return data


async def process_run(state, run_id: int):
    settings = state.settings
    with state.sessions() as db:
        run = db.get(Run, run_id)
        mandate = MandateInput.model_validate(run.mandate)
        rows = db.execute(select(Result.id, Result.name, Result.website).where(Result.run_id == run_id)).all()
    budget = Budget(settings, run.provider)

    async def process(row):
        async with state.slots:
            with state.sessions() as db:
                result = db.get(Result, row.id)
                result.status = "processing"
                db.commit()
            usage = Usage()
            started = perf_counter()
            model = (
                "offline-fixture-v1" if run.provider == "demo" else getattr(settings, f"{run.provider}_model")
            )
            try:
                payload = await screen(
                    settings,
                    run.provider,
                    CompanyInput(name=row.name, website=row.website),
                    mandate,
                    budget,
                    usage,
                )
                status, error = "completed", None
            except Exception as exc:
                if isinstance(exc, (ValueError, RetrievalError)):
                    error = str(exc) if not hasattr(exc, "errors") else "Structured data failed validation"
                else:
                    error = "An unexpected processing error occurred"
                logger.warning("Screening result %d failed (%s)", row.id, type(exc).__name__)
                status = "failed"
                payload = {
                    "usage": usage.dump(),
                    "cost": usage.cost,
                    "latency_ms": round((perf_counter() - started) * 1000),
                }
            with state.sessions() as db:
                result = db.get(Result, row.id)
                for key, value in payload.items():
                    setattr(result, key, value)
                result.status, result.error, result.model = status, error, model
                db.commit()

    await asyncio.gather(*(process(row) for row in rows))
