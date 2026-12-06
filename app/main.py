import asyncio
import logging
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from statistics import mean
from urllib.parse import urlsplit

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, update
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.config import Settings
from app.database import Base, sessions_for
from app.llm.demo_provider import corpus
from app.llm.provider import check_provider
from app.models import Evaluation, Mandate, Result, Review, Run
from app.schemas import CompanyInput, MandateInput, ReviewInput, StartInput
from app.services.export import csv_export, excel_export
from app.services.imports import MAX_UPLOAD, preview, read_upload, sample_input
from app.services.runs import create_run, process_run, result_rows
from app.services.sample import EXAMPLE
from evaluation.runner import evaluate

ROOT = Path(__file__).resolve().parent
TEMPLATES = Jinja2Templates(directory=ROOT / "templates")
LOGGER = logging.getLogger(__name__)
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def launch(state, coroutine):
    task = asyncio.create_task(coroutine)
    state.jobs.add(task)

    def done(finished):
        state.jobs.discard(finished)
        if not finished.cancelled() and finished.exception():
            LOGGER.error("Background task failed (%s)", type(finished.exception()).__name__)

    task.add_done_callback(done)
    return task


def require(value):
    if value is None:
        raise HTTPException(404, "Record not found")
    return value


def file_download(body, fmt, filename):
    mime = {"csv": "text/csv", "xlsx": XLSX, "json": "application/json"}[fmt]
    return Response(
        body, media_type=mime, headers={"Content-Disposition": f'attachment; filename="{filename}.{fmt}"'}
    )


def provider_label(provider: str) -> str:
    return {"demo": "Offline demo", "openai": "OpenAI", "anthropic": "Anthropic"}[provider]


def run_progress(rows):
    counts = Counter(item["status"] for item in rows)
    return {
        "total": len(rows),
        "completed": counts["completed"],
        "failed": counts["failed"],
        "processing": counts["processing"],
        "queued": counts["queued"],
        "done": counts["completed"] + counts["failed"] == len(rows),
    }


def app_factory(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app):
        app.state.settings = settings
        app.state.sessions = sessions_for(settings.database_url)
        app.state.jobs = set()
        app.state.slots = asyncio.Semaphore(settings.max_concurrent_companies)
        app.state.evaluation_running = False
        app.state.evaluation_error = None
        engine = app.state.sessions.kw["bind"]
        Base.metadata.create_all(engine)
        with app.state.sessions() as db:
            if db.scalar(select(Mandate.id).limit(1)) is None:
                db.add(Mandate(name=EXAMPLE.name, definition=EXAMPLE.model_dump()))
            db.execute(
                update(Result)
                .where(Result.status.in_(("processing", "queued")))
                .values(status="failed", error="Screening was interrupted by an application restart")
            )
            db.commit()
        try:
            yield
        finally:
            jobs = list(app.state.jobs)
            for task in jobs:
                task.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            engine.dispose()

    app = FastAPI(title="DealScreen AI", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "[::1]", "testserver"])
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

    @app.middleware("http")
    async def local_requests(request, call_next):
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            origin = request.headers.get("origin")
            same_origin = not origin or (
                urlsplit(origin).scheme == request.url.scheme
                and urlsplit(origin).netloc == request.url.netloc
            )
            if request.headers.get("sec-fetch-site") == "cross-site" or not same_origin:
                return JSONResponse({"detail": "Cross-origin changes are disabled"}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        if not request.url.path.startswith(("/docs", "/redoc")):
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; "
                "base-uri 'none'; form-action 'self'; object-src 'none'"
            )
        return response

    def render(request, page, nav, **values):
        return TEMPLATES.TemplateResponse(
            request,
            page + ".html",
            {
                "nav": nav,
                "settings": settings,
                "label": field_label,
                "provider_label": provider_label,
                **values,
            },
        )

    @app.get("/")
    def dashboard(request: Request):
        with app.state.sessions() as db:
            rows = result_rows(db)
            latest = db.scalars(select(Run).order_by(Run.id.desc()).limit(6)).all()
        counts = Counter(row["effective"] for row in rows if row["effective"])
        total = sum(counts.values())
        coverage = [row["coverage"] for row in rows if row["coverage"] is not None]
        metered = [row["cost"] for row in rows if row["provider"] != "demo"]
        cost = sum(metered) if metered and all(value is not None for value in metered) else None
        shares = [100 * counts[label] / total if total else 0 for label in ("FIT", "MAYBE", "NON-FIT")]
        recap = [(run, run_progress([row for row in rows if row["run_id"] == run.id])) for run in latest]
        return render(
            request,
            "dashboard",
            "dashboard",
            counts=counts,
            total=total,
            progress=run_progress(rows),
            average=round(mean(coverage)) if coverage else None,
            cost=cost,
            has_live=bool(metered),
            shares=shares,
            recent=recap,
        )

    @app.get("/screenings/new")
    def new_screening(request: Request):
        with app.state.sessions() as db:
            mandates = db.scalars(select(Mandate).order_by(Mandate.id)).all()
        return render(request, "new", "new", mandates=mandates)

    @app.get("/mandates")
    def mandates_page(request: Request):
        with app.state.sessions() as db:
            mandates = db.scalars(select(Mandate).order_by(Mandate.id)).all()
        return render(request, "mandates", "mandates", mandates=mandates)

    @app.get("/results")
    def results_page(request: Request, run: int | None = None):
        with app.state.sessions() as db:
            selected = require(db.get(Run, run)) if run is not None else None
            runs = db.scalars(select(Run).order_by(Run.id.desc())).all()
            records = result_rows(db, run_id=run)
        return render(
            request,
            "results",
            "results",
            records=records,
            runs=runs,
            selected=selected,
            progress=run_progress(records),
        )

    @app.get("/results/{result_id}")
    def details(request: Request, result_id: int):
        with app.state.sessions() as db:
            rows = result_rows(db, result_id=result_id, include_passages=True)
            reviews = db.scalars(
                select(Review).where(Review.result_id == result_id).order_by(Review.id.desc())
            ).all()
        return render(
            request, "details", "results", record=require(rows[0] if rows else None), reviews=reviews
        )

    @app.get("/evaluation")
    def evaluation_page(request: Request):
        with app.state.sessions() as db:
            report = db.scalar(select(Evaluation).order_by(Evaluation.id.desc()).limit(1))
        return render(
            request,
            "evaluation",
            "evaluation",
            report=report.report if report else None,
            running=app.state.evaluation_running,
            error=app.state.evaluation_error,
        )

    @app.get("/api/mandates/{mandate_id}")
    def get_mandate(mandate_id: int):
        with app.state.sessions() as db:
            return require(db.get(Mandate, mandate_id)).definition

    def save_mandate(definition: MandateInput, mandate_id: int | None):
        with app.state.sessions() as db:
            mandate = require(db.get(Mandate, mandate_id)) if mandate_id is not None else Mandate()
            mandate.name, mandate.definition = definition.name, definition.model_dump()
            db.add(mandate)
            db.commit()
            return {"id": mandate.id}

    @app.post("/api/mandates", status_code=201)
    def create_mandate(definition: MandateInput):
        return save_mandate(definition, None)

    @app.put("/api/mandates/{mandate_id}")
    def edit_mandate(mandate_id: int, definition: MandateInput):
        return save_mandate(definition, mandate_id)

    @app.post("/api/preview")
    def preview_rows(rows: list[dict]):
        try:
            return preview(rows, settings.max_companies_per_batch)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    @app.post("/api/import")
    async def import_rows(file: UploadFile = File()):
        try:
            content = await file.read(MAX_UPLOAD + 1)
            rows = await asyncio.to_thread(
                read_upload, file.filename or "", content, settings.max_companies_per_batch
            )
            validated = preview_rows(rows)
            # Keep source input separate from the shortened or normalized display values.
            return [dict(item, input=row) for item, row in zip(validated, rows, strict=True)]
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        finally:
            await file.close()

    @app.get("/examples/longlist.{fmt}")
    def longlist(fmt: str):
        if fmt not in {"csv", "xlsx"}:
            raise HTTPException(404)
        return file_download(
            sample_input(corpus()[: settings.max_companies_per_batch], fmt), fmt, "dealscreen-longlist"
        )

    @app.post("/api/runs", status_code=202)
    async def start(data: StartInput):
        if data.provider != "demo" and not data.confirm_paid:
            raise HTTPException(422, "Confirm paid provider usage before starting")
        try:
            check_provider(settings, data.provider)
            rows = preview(
                [company.model_dump() for company in data.companies], settings.max_companies_per_batch
            )
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        if any(row["error"] for row in rows):
            raise HTTPException(422, "Resolve invalid or duplicate rows before screening")
        companies = [CompanyInput(name=row["name"], website=row["website"]) for row in rows]
        with app.state.sessions() as db:
            mandate = require(db.get(Mandate, data.mandate_id))
            run = create_run(db, mandate, data.provider, companies)
        launch(app.state, process_run(app.state, run.id))
        return {"id": run.id, "total": len(companies)}

    @app.get("/api/runs/{run_id}")
    def progress(run_id: int):
        with app.state.sessions() as db:
            require(db.get(Run, run_id))
            rows = (
                db.execute(
                    select(Result.id, Result.name, Result.status, Result.error)
                    .where(Result.run_id == run_id)
                    .order_by(Result.id)
                )
                .mappings()
                .all()
            )
        return {**run_progress(rows), "results": [dict(row) for row in rows]}

    @app.post("/api/results/{result_id}/reviews", status_code=201)
    def review_result(result_id: int, data: ReviewInput):
        with app.state.sessions() as db:
            result = require(db.get(Result, result_id))
            if result.status != "completed":
                raise HTTPException(409, "Only completed screenings can be reviewed")
            review = Review(result_id=result_id, **data.model_dump())
            db.add(review)
            db.commit()
            return {"id": review.id}

    @app.get("/runs/{run_id}/export.{fmt}")
    def export(run_id: int, fmt: str):
        with app.state.sessions() as db:
            run = require(db.get(Run, run_id))
            records = result_rows(db, run_id=run_id)
        if fmt == "json":
            body = JSONResponse(
                jsonable_encoder(
                    {"run": run_id, "mandate": run.mandate, "date_utc": run.created_at, "results": records}
                )
            ).body
        elif fmt == "xlsx":
            body = excel_export(records, run.mandate, run.created_at)
        elif fmt == "csv":
            body = csv_export(records)
        else:
            raise HTTPException(404)
        return file_download(body, fmt, f"dealscreen-run-{run_id}")

    async def run_evaluation():
        try:
            report = await evaluate(settings)
            with app.state.sessions() as db:
                db.add(Evaluation(report=report))
                db.commit()
        except Exception as error:
            LOGGER.error("Evaluation failed (%s)", type(error).__name__)
            app.state.evaluation_error = "The offline evaluation failed."
        finally:
            app.state.evaluation_running = False

    @app.post("/api/evaluation", status_code=202)
    async def start_evaluation():
        if app.state.evaluation_running:
            raise HTTPException(409, "Evaluation is already running")
        app.state.evaluation_running = True
        app.state.evaluation_error = None
        launch(app.state, run_evaluation())
        return {"running": True}

    @app.get("/api/evaluation/status")
    def evaluation_status():
        return {"running": app.state.evaluation_running, "error": app.state.evaluation_error}

    return app


FIELD_NAMES = {
    "country": "Headquarters country",
    "products": "Products and services",
    "customers": "Customer segments",
    "employees": "Employee count",
    "technologies": "Relevant technologies",
    "revenue": "Annual revenue",
    "commercial_model": "Commercial model",
    "ownership": "Ownership structure",
    "other": "Other criterion",
}


def field_label(name):
    return FIELD_NAMES.get(name, name.replace("_", " ").capitalize())


app = app_factory()
