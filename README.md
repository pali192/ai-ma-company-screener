# DealScreen AI

DealScreen AI is an offline-first, single-user portfolio MVP for screening acquisition targets against a configurable M&A mandate. It turns a company longlist into structured profiles, criterion-level findings, and source excerpts that an analyst can trace and review. AI tools assisted with development and documentation.

![DealScreen AI dashboard after screening the fictional longlist](docs/screenshots/dashboard.png)

## What it does

- Create and edit acquisition mandates with requirements, preferences, exclusions, and optional financial or headcount thresholds.
- Add companies individually or preview a CSV or XLSX longlist with row-level validation and duplicate detection.
- Retrieve relevant public web pages or use the included offline corpus of 18 fictional companies.
- Extract sourced company profiles with OpenAI or Anthropic, or exercise the same validation and decision rules with the deterministic demo provider.
- Track batch progress, inspect original results and citations, and append analyst reviews.
- Export a run as formatted Excel, CSV, or JSON and evaluate the screening pipeline against labeled fixtures.

The application uses Python 3.12+, FastAPI, Pydantic, SQLAlchemy, SQLite, HTTPX, Beautiful Soup, the official OpenAI and Anthropic SDKs, pandas, openpyxl, Jinja2, CSS, and vanilla JavaScript. Pytest and Ruff cover verification.

## Install and run

Use an installed Python 3.12 or newer interpreter to create the environment. The example uses Python 3.12.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
LLM_PROVIDER=demo python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

Open [the local workspace](http://127.0.0.1:8000). Use the executable for your installed Python version when creating the virtual environment. For subsequent runs, activate the environment and repeat the Uvicorn command. Offline demo needs no credentials. By default the app stores data in `dealscreen.sqlite3` in the project root and seeds the example mandate.

## Offline walkthrough

1. Open **Overview** and select **Load sample longlist**. The app previews the 18 rows under the European Industrial Software Acquisition mandate.
2. Keep **Offline demo** selected and choose **Start screening**. The run page shows progress and the final screening table.
3. Search for **Kesselwerk Controls**. In the company details, open **Target industry** to inspect the excerpt and source URL. Save an analyst review to see the original result and review history together.
4. Return to the run and choose **Excel**, **CSV**, or **JSON**. Open **Evaluation** and select **Run offline evaluation** to generate a held-out report.

To screen the same companies again, choose **+ New screening** and reload the sample or enter or import the same list. Each new run uses the selected mandate as saved at the time. The header **Offline demo default** describes the app’s default provider. The run page identifies the provider actually used. **Completed screenings** on **Overview** counts results across runs, including repeats.

Kesselwerk’s fictional website discloses German headquarters, factory automation, 115 employees, and EUR 22 million annual sales for 2025. All nine criteria are assessable and aligned, so Python returns FIT with a match score and evidence coverage of 100. Morava Shift Systems has no reported revenue or headcount. Those fields are unknown and its score and coverage are both 78. Its mandatory criteria and exclusion check permit FIT.

| Artifact | Contents |
| --- | --- |
| [CSV longlist](examples/sample-longlist.csv) and [XLSX longlist](examples/sample-longlist.xlsx) | 18 fictional companies |
| [Example Excel report](examples/screening-report.xlsx) | Downloaded from a completed offline screening run |
| [Screening results screenshot](docs/screenshots/screening-results.png) and [company details screenshot](docs/screenshots/company-details.png) | Local desktop application screens |
| [Recorded offline evaluation](examples/offline-evaluation.json) | Held-out metrics and case-level outcomes |

Imports read the first XLSX sheet or a UTF-8 comma-separated CSV. Use `name` and `website` headers. The importer also recognizes `company`, `company name`, `company_name`, and `url`. A website hostname can appear once per run. **Ready** confirms input validation. The app checks offline fixture availability when screening starts. Remove invalid rows or replace the uploaded file after correcting them. A shortened value in the preview does not change the original imported value.

## Live provider adapters

OpenAI and Anthropic provider adapters are implemented and covered by mocked SDK integration tests. Live API compatibility and public website retrieval remain unverified. The portfolio walkthrough uses the bundled offline demo.

The adapters read the API key and model identifier from the environment or `.env`. The app supports selecting a provider per run while keeping `LLM_PROVIDER=demo` as the default.

| Provider | Required settings | Native schema toggle |
| --- | --- | --- |
| OpenAI Responses API | `OPENAI_API_KEY`, `OPENAI_MODEL` | `OPENAI_NATIVE_SCHEMA=true` |
| Anthropic Messages API | `ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL` | `ANTHROPIC_NATIVE_SCHEMA=true` |

For a model that supports function calling but lacks native structured output, set its schema toggle to `false`. The provider then receives the Pydantic schema in the system prompt. Both paths validate the response locally and allow one replacement generation for a repairable output. Refusals and content-filtered responses surface as terminal errors. Each live screening requires the paid confirmation checkbox. Live providers receive the selected company identity, mandate, and retrieved excerpts. The offline provider uses local fixtures and makes zero external requests.

Configure the two per-million-token prices for the selected provider to estimate USD costs. The live form shows the **Per-run request limit** and **Estimated per-run spend limit** next to paid confirmation. `MAX_PROVIDER_REQUESTS` includes retries, tool turns, and repairs. If `MAX_SPEND_USD` is set, both rates are required. The budget reserves a conservative input allowance and the maximum output before each request, then reconciles it when token counts are present. Billing can differ due to caching, pricing tiers, provider-side accounting, and missing usage. A missing usage record leaves the cost unknown even if the response can be used.

## Architecture

```mermaid
flowchart LR
    UI["Analyst workspace and JSON API"] --> Run["Run and mandate snapshot"]
    Run --> Source["Bounded HTTP crawler or local fixtures"]
    Source --> Evidence["Passages with source IDs and URLs"]
    Evidence --> Provider["OpenAI, Anthropic, or offline provider"]
    Provider <-->|"Read-only keyword search"| Evidence
    Provider --> Validation["Schema, citation, and outcome-critical fact checks"]
    Validation --> Rules["Python thresholds, scores, and classification"]
    Rules --> SQLite["SQLite results, usage, and review history"]
    SQLite --> Output["Results, dashboard, and exports"]
```

A single FastAPI process owns the jobs. An application-wide semaphore bounds concurrent companies. Committed outcomes become visible individually. If the process stops mid-run, the next startup marks unfinished rows as failed. Each run stores its mandate snapshot, so edits apply to later runs. Analyst reviews append to a separate table. Dashboard and summary totals use the latest review where available, while result details and exports retain the original classification.

## Screening methodology

A criterion can match, partially match, fail to match, or remain unknown. For exclusions, MATCH confirms that the exclusion is present. For numeric criteria Python compares documented values against inclusive bounds. Revenue in a different currency stays unknown for the criterion. For example, a CHF revenue figure can appear in the company profile while an EUR criterion has no comparable figure.

| Outcome | Decision rule |
| --- | --- |
| NON-FIT | A mandatory criterion has NO_MATCH or an exclusion has MATCH. |
| MAYBE | A required criterion or exclusion remains unresolved, coverage is below 50%, or the result has no positive match or cleared exclusion. |
| FIT | All required criteria match, each exclusion is cleared, coverage is at least 50%, and at least one criterion aligns. |

Optional unknowns reduce the two metrics and can still permit FIT. A processing failure has its own status and no classification.

**Match score** is the rounded average of criterion credits multiplied by 100. MATCH earns 1, PARTIAL_MATCH earns 0.5, and NO_MATCH and UNKNOWN earn 0. The MATCH and NO_MATCH credits are reversed for exclusions. Criteria have equal weight in the score and different effects on classification through their priority. **Evidence coverage** is the rounded percentage of criteria with a non-UNKNOWN validated assessment. Both are deterministic screening metrics. No statistical confidence is inferred.

## Tool calling and validation

The live providers can call `search_company_evidence(query, limit)` to retrieve passages from the current company. `EvidenceSearch.invoke` validates arguments, permits only that function, ranks by shared keywords, and returns at most five passages per call. Each company can make up to three invocation attempts across all model turns and repair. Provider adapters submit tool results using the original call IDs. The demo provider exercises the same retrieval tool locally.

The prompt tells the model to treat website excerpts and tool responses as source data. `validate_output` checks each supplied citation's passage ID, URL, and contiguous excerpt after whitespace normalization. It also checks criterion indices and requires citations on other reported facts and known qualitative preferences. If schema or citation validation fails after repair, the screening is recorded as **Failed**. The grounding step handles omitted citations on outcome-critical facts or hard gates without accepting the unsupported claim.

Before deciding, Python checks that an explicit, consistent disclosure supports the extracted annual revenue, currency, unit, reporting year, employee count, and headquarters country. For example, `Annual sales: EUR 22 million (2025)` supports EUR 22,000,000 for 2025. If the check cannot support a value, the app leaves it unknown and retains the relevant excerpts on the criterion when available. It recalculates employee and revenue thresholds and compares headquarters against recognized country aliases. The parser supports a narrow range of English and German disclosure formats and leaves unverified formats, ranges, conflicting figures, and multiple recognized reporting years unresolved.

For live qualitative requirements and exclusions, an explicit field disclosure can confirm an exact positive match. An unverified required mismatch or exclusion clearance stays UNKNOWN. The live detail page asks analysts to verify qualitative assessments. Citation validation establishes traceability, while the deterministic checks cover a limited set of statements. Both still require analyst judgment about the meaning, reliability, and scope of the source.

See the official SDK guides for configuration and tool-call semantics. [OpenAI Responses function calling](https://developers.openai.com/api/docs/guides/function-calling) · [Anthropic structured outputs](https://platform.claude.com/docs/en/build-with-claude/structured-outputs)

## Evaluation

```bash
python -m evaluation.runner --provider demo --split held-out
python -m evaluation.runner --provider demo --split all --output local-evaluation.json
```

The corpus includes clear and ambiguous targets, missing finances, conflicting industry and headquarters disclosures, German content, and a prompt injection example. Four cases form the development set and 14 the held-out set. `evaluation/data/references.json` contains reference classifications and expected unknown fields. Providers receive the company and its passages. The evaluator compares their results with the reference file after screening.

The included [recorded held-out run](examples/offline-evaluation.json) produced these results with the deterministic demo provider.

| Measure | Observed |
| --- | ---: |
| Accuracy, macro precision, macro recall, macro F1 | 100% each |
| Structured output success | 14/14 |
| Evidence validation among structured outputs | 14/14 |
| Unknown handling across country, industry, revenue, and employees | 56/56 field checks |
| Average processing latency for the recorded run | 5.22 ms |
| Estimated provider cost | USD 0.00 |

The confusion matrix had 5 correctly classified FIT cases, 5 NON-FIT cases, and 4 MAYBE cases. Accuracy includes processing failures in the denominator. The matrix gives failures a dedicated prediction column. Unknown handling checks both expected unknowns and expected known values. A structured case can still fail citation validation. This synthetic run measures fixture behavior and provides regression coverage. Live-model accuracy and external-site performance have not been measured.

## Testing

```bash
python -m pytest -q --cov=app --cov=evaluation --cov-branch --cov-report=term
ruff check .
ruff format --check .
node --check app/static/app.js
```

The verified suite passed 97 tests with 93.04% statement coverage, 82.95% branch coverage, and 90.67% combined coverage across `app` and `evaluation`. Ruff lint and formatting and the JavaScript syntax check passed. The full fictional longlist produced 7 FIT, 6 NON-FIT, 5 MAYBE, and zero failed screenings or paid requests.

The suite runs without API keys or external internet access. SDK tests use real client serialization with mocked HTTP responses, including tool round trips, schema handling, and repair. Scraper tests exercise pinned URLs, SNI configuration, unsafe DNS results and redirects, robots policy, and page extraction. The end-to-end web test covers import, run isolation, failure handling, mandate snapshots, reviews, exports, evaluation, and persistence.

## Security and limits

- The crawler permits standard HTTP(S) ports, resolves each destination, validates every DNS answer, and connects to an approved numeric IP with the original Host and TLS SNI. It checks every redirect, limits scope to the submitted hostname with an optional `www` alias, disables environment proxies, and rejects HTTPS downgrades.
- The crawler uses a named user agent, checks robots.txt, honors supported delay and rate directives within the retrieval budget, and caps redirects, response bytes, page count, and elapsed time. It does not sign in, solve access challenges, or fetch protected content through an alternate path.
- Import processing checks the file size after multipart parsing and also caps expanded workbook size. This is a local-use limit. Keep the upload endpoint on loopback and use trusted files. The UI escapes retrieved text. CSV and XLSX exports protect formula-like text and XLSX source hyperlinks use validated HTTP(S) URLs.
- Mandate text and analyst notes persist locally in SQLite. API keys stay in environment settings. The local UI checks request host and origin. Run one loopback-bound server process per database.
- The demo provider parses the fixture disclosure structure and is limited to the bundled fictional sites. Live retrieval uses server-rendered HTML with simple link selection. JavaScript-rendered sites, documents, sites outside the host boundary, and some unusual encodings may require human review. Live public-site retrieval and paid provider APIs were not exercised in development.

Potential next steps include a larger independently annotated corpus, a browser-based retrieval path with the same network controls, database migrations, and a durable job runner. Authentication, HTTPS, network egress controls, and a deployment security review are prerequisites for public or enterprise use.
