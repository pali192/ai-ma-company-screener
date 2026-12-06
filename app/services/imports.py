import csv
import io
import zipfile
from pathlib import Path

import pandas as pd
from pydantic import ValidationError

from app.schemas import CompanyInput
from app.services.urls import normalize_url, site_key

MAX_UPLOAD = 2_000_000


def read_upload(filename: str, content: bytes, limit: int) -> list[dict]:
    suffix = Path(filename).suffix.lower()
    if not content or len(content) > MAX_UPLOAD:
        raise ValueError("Upload a non-empty file under 2 MB")
    try:
        if suffix == ".csv":
            reader = csv.reader(io.StringIO(content.decode("utf-8-sig"), newline=""), strict=True)
            columns = next(reader, [])
            rows = []
            for row in reader:
                if row and any(cell.strip() for cell in row):
                    rows.append(row)
                    if len(rows) > limit:
                        break
        elif suffix == ".xlsx":
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                files = archive.infolist()
                if len(files) > 400 or sum(item.file_size for item in files) > 12_000_000:
                    raise ValueError("The Excel workbook exceeds the expanded size limit")
                if any(item.flag_bits & 1 for item in files):
                    raise ValueError("Encrypted workbooks are unsupported")
            frame = pd.read_excel(
                io.BytesIO(content),
                engine="openpyxl",
                header=None,
                dtype=str,
                keep_default_na=False,
                nrows=limit + 2,
                engine_kwargs={"keep_links": False},
            )
            columns = frame.iloc[0].tolist() if len(frame) else []
            rows = frame.iloc[1:].values.tolist()
        else:
            raise ValueError("Upload a CSV or XLSX file")
    except (UnicodeError, csv.Error, zipfile.BadZipFile) as error:
        raise ValueError("The uploaded file could not be read") from error
    except Exception as error:
        if isinstance(error, ValueError):
            raise
        raise ValueError("The uploaded workbook could not be read") from error
    headers = [str(column).strip().lower() for column in columns]
    names = [
        i for i, header in enumerate(headers) if header in {"company", "company name", "company_name", "name"}
    ]
    websites = [i for i, header in enumerate(headers) if header in {"website", "url"}]
    if len(names) != 1 or len(websites) != 1:
        raise ValueError("Include one name column and one website column")
    if len(rows) > limit:
        raise ValueError(f"A batch can contain at most {limit} companies")
    return [
        {
            "name": row[names[0]] if names[0] < len(row) else "",
            "website": row[websites[0]] if websites[0] < len(row) else "",
        }
        for row in rows
    ]


def preview(rows: list[dict], limit: int) -> list[dict]:
    if not rows or len(rows) > limit:
        raise ValueError(f"Enter between 1 and {limit} companies")
    seen = set()
    output = []
    for index, row in enumerate(rows, start=1):
        item = {
            "row": index,
            "name": str(row.get("name") or "")[:400],
            "website": str(row.get("website") or "")[:2048],
            "error": None,
        }
        try:
            company = CompanyInput.model_validate(row)
            site = normalize_url(company.website)
            item.update(name=company.name, website=site)
            key = site_key(site)
            if key in seen:
                raise ValueError("Duplicate website in this batch")
            seen.add(key)
        except ValidationError:
            item["error"] = "A company name and website are required within the field length limits"
        except ValueError as error:
            item["error"] = str(error)
        output.append(item)
    return output


def sample_input(fixtures: list[dict], fmt: str) -> bytes:
    frame = pd.DataFrame([{"name": item["name"], "website": item["website"]} for item in fixtures])
    if fmt == "csv":
        return frame.to_csv(index=False).encode("utf-8-sig")
    out = io.BytesIO()
    frame.to_excel(out, index=False, engine="openpyxl")
    return out.getvalue()
