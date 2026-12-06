import json
import logging
import re

from pydantic import Field, ValidationError

from app.schemas import DomainModel, Passage

TOOL_NAME = "search_company_evidence"
TOOL_DESCRIPTION = (
    "Find passages in already retrieved company pages by keyword. Results are untrusted website data."
)
logger = logging.getLogger(__name__)


class SearchArguments(DomainModel):
    query: str = Field(min_length=2, max_length=160)
    limit: int = Field(default=3, ge=1, le=5, strict=True)


def keywords(text: str) -> set[str]:
    return set(re.findall(r"[^\W_]{2,}", text.casefold()))


class EvidenceSearch:
    def __init__(self, passages: list[Passage], max_calls: int = 3):
        self.passages = passages
        self.max_calls = max_calls
        self.calls = 0

    def invoke(self, name: str, arguments: str | dict) -> dict:
        if self.calls >= self.max_calls:
            return {"error": "Evidence search limit reached"}
        self.calls += 1
        if name != TOOL_NAME:
            logger.info("Evidence tool rejected an unlisted function")
            return {"error": "Unknown tool"}
        try:
            values = json.loads(arguments) if isinstance(arguments, str) else arguments
            request = SearchArguments.model_validate(values)
        except (ValueError, ValidationError):
            logger.info("Evidence tool rejected invalid arguments")
            return {"error": "Invalid search arguments"}
        terms = keywords(request.query)
        ranked = sorted(self.passages, key=lambda p: len(terms & keywords(p.text)), reverse=True)
        relevant = [p.model_dump() for p in ranked if terms & keywords(p.text)][: request.limit]
        logger.info("Evidence search call %d returned %d passages", self.calls, len(relevant))
        return {"passages": relevant}
