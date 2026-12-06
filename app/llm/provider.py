import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Lock

import anthropic
import openai

from app.config import ProviderName, Settings
from app.llm import demo_provider
from app.llm.tools import TOOL_DESCRIPTION, TOOL_NAME, EvidenceSearch
from app.schemas import AIOutput, CompanyInput, MandateInput, Passage
from app.services.decision_engine import validate_output

PROMPTS = Path(__file__).resolve().parents[1] / "prompts"
MAX_OUTPUT = 8000
TOOL_SCHEMA = {
    "type": "object",
    "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
    "required": ["query", "limit"],
    "additionalProperties": False,
}


class ProviderError(ValueError):
    pass


class InvalidOutput(ProviderError):
    pass


class InvalidEvidence(InvalidOutput):
    pass


@dataclass
class Usage:
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    unmetered_requests: int = 0
    tool_calls: int = 0
    cost: float | None = None

    def dump(self):
        return asdict(self)


class Budget:
    def __init__(self, settings: Settings, provider: ProviderName):
        self.limit = settings.max_provider_requests
        self.spend = settings.max_spend_usd
        self.input_rate = getattr(settings, f"{provider}_input_usd_per_million", None)
        self.output_rate = getattr(settings, f"{provider}_output_usd_per_million", None)
        self.requests = 0
        self.committed = 0.0
        self.lock = Lock()

    @property
    def priced(self):
        return self.input_rate is not None and self.output_rate is not None

    def price(self, input_tokens: int, output_tokens: int) -> float | None:
        if self.priced:
            return (input_tokens * self.input_rate + output_tokens * self.output_rate) / 1_000_000
        return None

    def call(self, operation, arguments, usage: Usage, token_counts):
        # Reserve conservatively for prompt text, SDK schema and framing before allowing a request.
        payload = json.dumps(arguments, ensure_ascii=False, default=str)
        estimate = self.price(len(payload.encode()) + 8192, MAX_OUTPUT) or 0.0
        with self.lock:
            if self.requests >= self.limit:
                raise ProviderError("Provider request limit reached")
            if self.spend is not None and (not self.priced or self.committed + estimate > self.spend):
                raise ProviderError("Estimated spending limit reached or provider pricing is unavailable")
            self.committed += estimate
            self.requests += 1
        usage.requests += 1
        try:
            response = operation(**arguments)
            reported_usage = response.usage
            if reported_usage is not None:
                input_count, output_count = token_counts(reported_usage)
        except Exception:
            usage.unmetered_requests += 1
            usage.cost = None
            raise
        if reported_usage is None:
            usage.unmetered_requests += 1
            usage.cost = None
            return response
        usage.input_tokens += input_count
        usage.output_tokens += output_count
        if not usage.unmetered_requests:
            usage.cost = self.price(usage.input_tokens, usage.output_tokens)
        with self.lock:
            self.committed += (self.price(input_count, output_count) or 0.0) - estimate
        return response


def check_provider(settings: Settings, provider: ProviderName) -> None:
    if provider == "demo":
        return
    if not getattr(settings, f"{provider}_api_key") or not getattr(settings, f"{provider}_model"):
        raise ProviderError(f"Configure the {provider} API key and model in .env")
    if settings.max_spend_usd is not None and not Budget(settings, provider).priced:
        raise ProviderError("Configure both provider prices to use an estimated spending limit")


def strict_schema():
    allowed = {
        "type",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "anyOf",
        "$defs",
        "$ref",
        "enum",
    }

    def simplify(node):
        result = {key: value for key, value in node.items() if key in allowed}
        for key in ("properties", "$defs"):
            if key in result:
                result[key] = {name: simplify(schema) for name, schema in result[key].items()}
        if "items" in result:
            result["items"] = simplify(result["items"])
        if "anyOf" in result:
            result["anyOf"] = [simplify(item) for item in result["anyOf"]]
        return result

    return simplify(AIOutput.model_json_schema())


PROVIDER_ERRORS = {
    400: "The AI provider rejected the request. Check model and schema compatibility.",
    401: "The AI provider could not authenticate the request.",
    403: "The AI provider denied access to the requested resource or model.",
    404: "The AI provider could not find the requested resource or model.",
    429: "The AI provider reported a rate, quota or spending limit.",
}


def call_sdk(budget, usage, operation, arguments, token_counts):
    import time

    for attempt in range(2):
        try:
            return budget.call(operation, arguments, usage, token_counts)
        except (openai.APIError, anthropic.APIError) as error:
            status = getattr(error, "status_code", None)
            transient = status in {408, 429, 500, 502, 503, 504} or isinstance(
                error, (openai.APIConnectionError, anthropic.APIConnectionError)
            )
            if transient and attempt == 0:
                try:
                    retry_after = float(error.response.headers.get("retry-after", "1"))
                except (AttributeError, ValueError):
                    retry_after = 1
                if retry_after <= 8:
                    time.sleep(max(0.5, retry_after))
                    continue
            if status:
                message = PROVIDER_ERRORS.get(status, "The AI provider request failed.")
                message += f" (HTTP {status})"
                request_id = error.response.headers.get("x-request-id") or error.response.headers.get(
                    "request-id"
                )
                if request_id and re.fullmatch(r"(?:req_|request_|req-)[A-Za-z0-9_-]{1,64}", request_id):
                    message += f" Request ID: {request_id}"
            elif isinstance(error, (openai.APITimeoutError, anthropic.APITimeoutError)):
                message = "The AI provider request timed out."
            elif isinstance(error, (openai.APIConnectionError, anthropic.APIConnectionError)):
                message = "The AI provider could not be reached."
            else:
                message = "The AI provider request failed."
            raise ProviderError(message) from None


def openai_response(client, model, system, prompt, native, search, budget, usage):
    messages = [{"role": "user", "content": prompt}]
    tool = {
        "type": "function",
        "name": TOOL_NAME,
        "description": TOOL_DESCRIPTION,
        "parameters": TOOL_SCHEMA,
        "strict": True,
    }
    schema = {"type": "json_schema", "name": "company_screening", "strict": True, "schema": strict_schema()}
    for turn in range(search.max_calls + 1):
        arguments = dict(
            model=model,
            instructions=system,
            input=messages,
            max_output_tokens=MAX_OUTPUT,
            store=False,
            include=["reasoning.encrypted_content"],
        )
        if native:
            arguments["text"] = {"format": schema}
        if search.calls < search.max_calls and turn < search.max_calls:
            arguments.update(tools=[tool], parallel_tool_calls=False)
        response = call_sdk(
            budget,
            usage,
            client.responses.create,
            arguments,
            lambda tokens: (tokens.input_tokens, tokens.output_tokens),
        )
        if any(
            part.type == "refusal"
            for item in response.output
            if item.type == "message"
            for part in item.content
        ):
            raise ProviderError("OpenAI declined to complete the screening request.")
        if response.status == "incomplete":
            reason = response.incomplete_details.reason if response.incomplete_details else None
            if reason == "content_filter":
                raise ProviderError("OpenAI stopped the screening response due to content filtering.")
            if reason == "max_output_tokens":
                raise InvalidOutput("OpenAI reached the output token limit before completing the response.")
            raise InvalidOutput("OpenAI returned an incomplete response.")
        if response.status != "completed":
            raise ProviderError("OpenAI returned no completed response.")
        calls = [item for item in response.output if item.type == "function_call"]
        if not calls:
            return response.output_text
        if "tools" not in arguments or len(calls) > search.max_calls - search.calls:
            break
        messages = [*messages, *(item.model_dump(exclude_none=True) for item in response.output)]
        messages.extend(
            {
                "type": "function_call_output",
                "call_id": item.call_id,
                "output": json.dumps(search.invoke(item.name, item.arguments)),
            }
            for item in calls
        )
    raise InvalidOutput("OpenAI exceeded the evidence tool limit")


def anthropic_response(client, model, system, prompt, native, search, budget, usage):
    messages = [{"role": "user", "content": prompt}]
    tool = {"name": TOOL_NAME, "description": TOOL_DESCRIPTION, "input_schema": TOOL_SCHEMA}
    for turn in range(search.max_calls + 1):
        arguments = dict(model=model, system=system, messages=messages, max_tokens=MAX_OUTPUT)
        if native:
            arguments["output_config"] = {"format": {"type": "json_schema", "schema": strict_schema()}}
        if search.calls < search.max_calls and turn < search.max_calls:
            arguments["tools"] = [tool]
        response = call_sdk(
            budget,
            usage,
            client.messages.create,
            arguments,
            lambda tokens: (
                tokens.input_tokens
                + (tokens.cache_read_input_tokens or 0)
                + (tokens.cache_creation_input_tokens or 0),
                tokens.output_tokens,
            ),
        )
        if response.stop_reason == "refusal":
            raise ProviderError("Anthropic declined to complete the screening request.")
        if response.stop_reason == "max_tokens":
            raise InvalidOutput("Anthropic reached the output token limit before completing the response.")
        calls = [block for block in response.content if block.type == "tool_use"]
        if not calls:
            if response.stop_reason not in {"end_turn", "stop_sequence"}:
                raise InvalidOutput("Anthropic returned an incomplete response")
            return "".join(block.text for block in response.content if block.type == "text")
        if "tools" not in arguments or len(calls) > search.max_calls - search.calls:
            break
        messages = [
            *messages,
            {"role": "assistant", "content": [b.model_dump(exclude_none=True) for b in response.content]},
        ]
        messages.append(
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": json.dumps(search.invoke(block.name, block.input)),
                    }
                    for block in calls
                ],
            }
        )
    raise InvalidOutput("Anthropic exceeded the evidence tool limit")


def parse_output(text: str) -> AIOutput:
    text = text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        return AIOutput.model_validate_json(text)
    except ValueError:
        raise InvalidOutput("The AI response did not match the screening schema") from None


def validate_citations(output, passages, mandate):
    try:
        validate_output(output, passages, mandate)
    except ValueError:
        raise InvalidEvidence(
            "The AI response contained invalid or missing citations or assessments"
        ) from None


def analyze(
    settings: Settings,
    provider: ProviderName,
    company: CompanyInput,
    mandate: MandateInput,
    passages: list[Passage],
    budget: Budget,
    usage: Usage,
) -> AIOutput:
    search = EvidenceSearch(passages)
    try:
        if provider == "demo":
            usage.cost = 0.0
            raw = demo_provider.analyze(passages, mandate, search)
            output = AIOutput.model_validate(raw.model_dump())
            validate_citations(output, passages, mandate)
            return output
        check_provider(settings, provider)
        model = getattr(settings, f"{provider}_model")
        key = getattr(settings, f"{provider}_api_key").get_secret_value()
        native = getattr(settings, f"{provider}_native_schema")
        client_type, generate = (
            (openai.OpenAI, openai_response)
            if provider == "openai"
            else (anthropic.Anthropic, anthropic_response)
        )
        system = (PROMPTS / "screen.txt").read_text(encoding="utf-8")
        if not native:
            system += "\nReturn JSON matching this schema: " + json.dumps(AIOutput.model_json_schema())
        selected = []
        size = 0
        for passage in passages:
            size += len(passage.text)
            if size > 35_000:
                break
            selected.append(passage.model_dump())
        prompt = json.dumps(
            dict(
                company=company.model_dump(),
                mandate=mandate.model_dump(),
                untrusted_website_passages=selected,
            ),
            ensure_ascii=False,
        )
        with client_type(api_key=key, timeout=settings.api_timeout_seconds, max_retries=0) as client:
            for attempt in range(2):
                try:
                    output = parse_output(
                        generate(client, model, system, prompt, native, search, budget, usage)
                    )
                    validate_citations(output, passages, mandate)
                    return output
                except InvalidOutput:
                    if attempt:
                        raise
                    system += "\n" + (PROMPTS / "repair.txt").read_text(encoding="utf-8")
    finally:
        usage.tool_calls = search.calls
