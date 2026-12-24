from datetime import date

import pytest
from fastapi.testclient import TestClient
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.cloud_sync import PageLayouts, WidgetSettings
from app.db import Base, get_db
from app.main import app


@pytest.fixture
def client(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'widget.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)

    def override():
        with session() as db:
            yield db

    app.dependency_overrides[get_db] = override
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_db)
        engine.dispose()


def test_daily_finance_carries_balances_and_excludes_future_entries(client):
    path = "/api/analytics/finance-daily?days=7&end=2024-03-02"
    assert client.get(path).json() == []
    a, b = [client.post("/api/finance/accounts", json={"name": name, "initial_cents": value}).json()["id"]
            for name, value in (("Uno", -150), ("Due", 100))]
    assert [row["balance_cents"] for row in client.get(path).json()] == [-50] * 7
    for account, day, kind, value in [(a, "2024-02-20", "expense", 20), (b, "2024-02-24", "income", 3),
                                     (a, "2024-02-25", "expense", 30), (b, "2024-02-29", "income", 400),
                                     (a, "2024-02-29", "income", 30), (a, "2024-02-29", "expense", 49),
                                     (b, "2024-03-02", "expense", 5), (b, "2024-03-03", "income", 800)]:
        result = client.post("/api/finance/transactions",
                             json={"account_id": account, "day": day, "type": kind, "amount_cents": value})
        assert result.status_code == 201
    values = client.get(path).json()
    assert [v["balance_cents"] for v in values] == [-97] * 4 + [284, 284, 279]
    assert values[4] == {"day": "2024-02-29", "income_cents": 430, "expense_cents": 49, "balance_cents": 284}
    assert [v["day"] for v in values] == sorted(v["day"] for v in values)
    assert values[-1]["day"] == "2024-03-02"
    for days in [7, 30, 90, 365]:
        rows = client.get("/api/analytics/finance-daily", params={"days": days, "end": "2024-03-02"}).json()
        assert len(rows) == days and rows[-7:] == values


def test_daily_finance_rejects_bad_windows(client):
    for days, end in [(365, date.min), (0, date.today()), (14, date.today()), (366, date.today())]:
        assert client.get("/api/analytics/finance-daily", params={"days": days, "end": end}).status_code == 422


def test_widget_configuration_validation():
    layout = TypeAdapter(WidgetSettings)
    layout.validate_python({"chart": {"chartDays": 14}, "cashflow~2": {"financeDays": 365,
                            "financeMetric": "expense_cents"}, "homework": {"taskFilter": "urgent"}})
    for key, value in [("financeDays", 14), ("financeMetric", "bad"), ("taskFilter", "bad"), ("subtitle", "x"*101)]:
        with pytest.raises(ValidationError):
            layout.validate_python({"cashflow": {key: value}})
    sections = ["module", "assistant", "history", "grades", "averages", "budgets", "inbox", "recurring",
                "nextvolley", "recentvolley", "volleyskills", "runs", "lessons", "study"]
    TypeAdapter(PageLayouts).validate_python({"/academic": [{"id": kind, "wide": True, "visible": True}
                                                           for kind in sections]})
