import csv
import io
from time import sleep

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from app.config import Settings
from app.llm.demo_provider import corpus
from app.main import app_factory
from app.services.export import spreadsheet_text
from app.services.imports import preview, read_upload, sample_input
from app.services.sample import EXAMPLE


def make_app(tmp_path):
    return app_factory(Settings(_env_file=None, database_url=f"sqlite:///{tmp_path / 'test.sqlite3'}"))


def wait_run(client, run):
    for _ in range(120):
        response = client.get(f"/api/runs/{run}")
        assert response.status_code == 200
        data = response.json()
        if data["done"]:
            return data
        sleep(0.025)
    pytest.fail("Screening run did not finish")


@pytest.mark.parametrize("fmt", ["csv", "xlsx"])
def test_import_formats_and_preview(fmt):
    data = read_upload("longlist." + fmt, sample_input(corpus(), fmt), 50)
    assert len(data) == 18
    assert data[0] == {"name": "Kesselwerk Controls", "website": "https://kesselwerk.example/"}
    data += [
        {"name": "Duplicate", "website": "www.kesselwerk.example/about"},
        {"name": "Invalid", "website": "http://127.0.0.1"},
        {"name": "", "website": ""},
    ]
    outcomes = preview(data, 50)
    assert outcomes[0]["error"] is None
    assert [row["error"].split()[0] for row in outcomes[-3:]] == ["Duplicate", "Only", "A"]


def test_bad_files_and_batch_limit():
    with pytest.raises(ValueError, match="name column"):
        read_upload("missing.csv", b"Company,Comment\nTest,Hi\n", 50)
    with pytest.raises(ValueError, match="at most"):
        read_upload("longlist.csv", b"name,website\nA,a.example\nB,b.example\n", 1)
    with pytest.raises(ValueError, match="could not be read"):
        read_upload("broken.xlsx", b"nope", 10)
    with pytest.raises(ValueError, match="CSV or XLSX"):
        read_upload("broken.txt", b"nope", 10)


@pytest.mark.parametrize("fmt", ["csv", "xlsx"])
def test_import_preview_keeps_raw_values_for_row_removal(tmp_path, fmt):
    name = "A" * 401
    website = "kesselwerk.example"
    if fmt == "csv":
        content = f"name,website\n{name},{website}\nMissing website,\n".encode()
    else:
        book = Workbook()
        book.active.append(["name", "website"])
        book.active.append([name, website])
        book.active.append(["Missing website", ""])
        stream = io.BytesIO()
        book.save(stream)
        content = stream.getvalue()

    with TestClient(make_app(tmp_path)) as client:
        response = client.post("/api/import", files={"file": (f"overlength.{fmt}", content)})
        response.raise_for_status()
        imported = response.json()
        assert all(row["error"] for row in imported)
        long_row = imported[0]
        assert long_row["name"] == name[:400]
        assert long_row["input"] == {"name": name, "website": website}
        # The client now revalidates the original surviving row after removing another row.
        result = client.post("/api/preview", json=[long_row["input"]])
        assert result.status_code == 200 and result.json()[0]["error"] == long_row["error"]


@pytest.mark.parametrize("raw", ["=1+1", " \t+1", "@test", "-2+3", "\nhello", "＝1+1"])
def test_formula_escaping(raw):
    assert spreadsheet_text(raw) == "'" + raw


def test_offline_web_workflow_and_persistence(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        for path, heading in (
            ("/", "Screening overview"),
            ("/screenings/new", "New screening"),
            ("/mandates", "Acquisition mandates"),
            ("/results", "Screening results"),
            ("/evaluation", "Evaluation"),
        ):
            response = client.get(path)
            assert response.status_code == 200 and heading in response.text

        example = client.get("/examples/longlist.xlsx")
        preview_response = client.post("/api/import", files={"file": ("sample.xlsx", example.content)})
        assert len(preview_response.json()) == 18
        companies = [
            {"name": "=42", "website": "https://kesselwerk.example/"},
            {"name": "Morava Shift Systems", "website": "morava.example"},
            {"name": "No offline source", "website": "unlisted.example"},
        ]
        definition = EXAMPLE.model_copy(deep=True)
        definition.name = "Analyst coverage"
        mandate = client.post("/api/mandates", json=definition.model_dump())
        assert mandate.status_code == 201
        mandate_id = mandate.json()["id"]
        payload = {"mandate_id": mandate_id, "companies": companies, "provider": "demo"}
        response = client.post("/api/runs", json=payload)
        assert response.status_code == 202
        run = response.json()["id"]
        state = wait_run(client, run)
        assert state["completed"] == 2 and state["failed"] == 1
        completed = state["results"][0]["id"]
        failed = state["results"][-1]["id"]

        definition.name = "Edited mandate"
        assert client.put(f"/api/mandates/{mandate_id}", json=definition.model_dump()).status_code == 200
        assert "Analyst coverage" in client.get(f"/results?run={run}").text
        assert "Homepage" not in client.get(f"/results/{failed}").text

        client.post(
            f"/api/results/{completed}/reviews", json={"classification": "MAYBE", "notes": "=HYPERLINK(1)"}
        ).raise_for_status()
        assert (
            client.post(f"/api/results/{failed}/reviews", json={"classification": "MAYBE"}).status_code == 409
        )
        detail = client.get(f"/results/{completed}")
        assert detail.status_code == 200
        assert "Headquarters country" in detail.text and "Retrieved passages" in detail.text
        assert "Review history" in detail.text and "MAYBE" in detail.text and "FIT" in detail.text

        book = load_workbook(io.BytesIO(client.get(f"/runs/{run}/export.xlsx").content))
        assert book.sheetnames == ["Summary", "Screening Results", "Evidence & Sources"]
        assert book["Summary"]["B2"].value == "Analyst coverage"
        row = book["Screening Results"][2]
        assert row[0].value == "'=42" and row[0].data_type == "s"
        assert row[5].value == "FIT" and row[6].value == "MAYBE" and row[11].value == "'=HYPERLINK(1)"
        assert book["Screening Results"].freeze_panes == "A2"
        assert book["Screening Results"].conditional_formatting
        assert book["Evidence & Sources"]["D2"].hyperlink.target.startswith("https://kesselwerk.example/")
        csv_data = client.get(f"/runs/{run}/export.csv").content.decode("utf-8-sig")
        assert list(csv.reader(io.StringIO(csv_data)))[1][0] == "'=42"
        data = client.get(f"/runs/{run}/export.json").json()["results"]
        assert data[0]["name"] == "=42" and data[0]["classification"] == "FIT"
        assert data[0]["review"]["classification"] == "MAYBE"
        assert data[2]["classification"] is None and data[2]["error"]

        client.post("/api/evaluation").raise_for_status()
        for _ in range(120):
            if not client.get("/api/evaluation/status").json()["running"]:
                break
            sleep(0.025)
        assert "Confusion matrix" in client.get("/evaluation").text

    with TestClient(make_app(tmp_path)) as restarted:
        assert restarted.get(f"/api/runs/{run}").json()["completed"] == 2
        assert "Review history" in restarted.get(f"/results/{completed}").text


def test_confirmation_invalid_input_and_origin_checks(tmp_path):
    with TestClient(make_app(tmp_path)) as client:
        payload = {
            "mandate_id": 1,
            "provider": "openai",
            "companies": [{"name": "Kesselwerk Controls", "website": "kesselwerk.example"}],
        }
        assert "Confirm paid" in client.post("/api/runs", json=payload).json()["detail"]
        payload["provider"] = "demo"
        assert (
            client.post(
                "/api/runs", json=payload, headers={"Origin": "https://elsewhere.example"}
            ).status_code
            == 403
        )
        assert client.get("/", headers={"Host": "rebound.example"}).status_code == 400
        payload["companies"] *= 2
        assert client.post("/api/runs", json=payload).status_code == 422
        payload["companies"] = [{"name": "Bad", "website": "127.0.0.1"}]
        assert client.post("/api/runs", json=payload).status_code == 422
        assert client.get("/api/runs/909").status_code == 404
