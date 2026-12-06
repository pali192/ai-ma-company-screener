from app.schemas import Criterion, MandateInput

EXAMPLE = MandateInput(
    name="European Industrial Software Acquisition",
    description="Screen for industrial software businesses serving European manufacturers.",
    instructions="Treat unpublished financials as unknown and preserve conflicting claims for analyst review.",
    criteria=[
        Criterion(
            label="Target industry",
            field="industry",
            mode="required",
            terms=["Industrial software", "Factory automation", "Industrial IoT", "Manufacturing technology"],
        ),
        Criterion(
            label="Target headquarters",
            field="country",
            mode="required",
            terms=["Germany", "Austria", "Switzerland", "Slovakia", "Czech Republic", "Poland"],
        ),
        Criterion(
            label="Excluded industries",
            field="industry",
            mode="exclude",
            terms=["Consumer retail", "Hospitality", "Residential real estate"],
        ),
        Criterion(label="B2B business model", field="business_model", mode="preferred", terms=["B2B"]),
        Criterion(
            label="Proprietary software", field="products", mode="preferred", terms=["Proprietary software"]
        ),
        Criterion(
            label="Recurring revenue", field="commercial_model", mode="preferred", terms=["Recurring revenue"]
        ),
        Criterion(
            label="Industrial customers", field="customers", mode="preferred", terms=["Industrial customers"]
        ),
        Criterion(
            label="Annual revenue EUR 5–100m",
            field="revenue",
            mode="preferred",
            minimum=5_000_000,
            maximum=100_000_000,
            currency="EUR",
        ),
        Criterion(label="20–500 employees", field="employees", mode="preferred", minimum=20, maximum=500),
    ],
)
