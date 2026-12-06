from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from app.config import ProviderName

Classification = Literal["FIT", "NON-FIT", "MAYBE"]
Status = Literal["MATCH", "PARTIAL_MATCH", "NO_MATCH", "UNKNOWN"]
Text = Annotated[str, Field(min_length=1, max_length=400)]
FactKey = Literal[
    "country",
    "industry",
    "business_model",
    "description",
    "products",
    "customers",
    "technologies",
    "employees",
    "revenue",
    "ownership",
    "commercial_model",
]
FieldKey = Literal[
    "country",
    "industry",
    "business_model",
    "description",
    "products",
    "customers",
    "technologies",
    "employees",
    "revenue",
    "ownership",
    "commercial_model",
    "other",
]


class DomainModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Criterion(DomainModel):
    label: Text
    field: FieldKey
    mode: Literal["required", "preferred", "exclude"]
    terms: list[Text] = Field(default_factory=list, max_length=30)
    minimum: Annotated[FiniteFloat, Field(ge=0)] | None = None
    maximum: Annotated[FiniteFloat, Field(ge=0)] | None = None
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")] | None = None

    @model_validator(mode="after")
    def check_shape(self):
        if self.field in ("revenue", "employees"):
            if self.terms or (self.minimum is None and self.maximum is None):
                raise ValueError("Numeric criteria require at least one threshold and no text terms")
            if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
                raise ValueError("Minimum cannot exceed maximum")
            if (self.field == "revenue") != bool(self.currency):
                raise ValueError("Revenue criteria require a currency. Employee criteria omit currency.")
        elif not self.terms or any(
            value is not None for value in (self.minimum, self.maximum, self.currency)
        ):
            raise ValueError("Text criteria require terms and no numeric thresholds")
        return self


class MandateInput(DomainModel):
    name: Text
    description: str = Field("", max_length=3000)
    instructions: str = Field("", max_length=4000)
    criteria: list[Criterion] = Field(min_length=1, max_length=30)


class CompanyInput(DomainModel):
    name: Text
    website: Annotated[str, Field(min_length=1, max_length=2048)]


class StartInput(DomainModel):
    mandate_id: int
    provider: ProviderName
    companies: list[CompanyInput] = Field(min_length=1, max_length=200)
    confirm_paid: bool = False


class ReviewInput(DomainModel):
    classification: Classification
    notes: str = Field("", max_length=4000)


class Passage(DomainModel):
    id: str
    url: str
    text: str


class Evidence(DomainModel):
    passage_id: str
    url: str
    quote: str


class TextFact(DomainModel):
    value: Text
    evidence: list[Evidence]


class CountFact(DomainModel):
    value: Annotated[int, Field(strict=True, ge=0)]
    evidence: list[Evidence]


class RevenueFact(DomainModel):
    amount: Annotated[FiniteFloat, Field(ge=0)]
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
    period: Annotated[str, Field(pattern=r"^\d{4}$")]
    evidence: list[Evidence]


class Profile(DomainModel):
    country: TextFact | None
    industry: TextFact | None
    business_model: TextFact | None
    description: TextFact | None
    products: list[TextFact]
    customers: list[TextFact]
    technologies: list[TextFact]
    employees: CountFact | None
    revenue: RevenueFact | None
    ownership: TextFact | None
    commercial_model: TextFact | None


class Assessment(DomainModel):
    criterion_index: int
    status: Status
    explanation: Text
    evidence: list[Evidence]


class AIOutput(DomainModel):
    profile: Profile
    assessments: list[Assessment]


class ScreeningOutput(AIOutput):
    company: CompanyInput
    missing: list[FactKey]
