import json
from pathlib import Path

import pytest

from app import MAX_ORDERS, create_app


@pytest.fixture()
def client():
    app = create_app({"TESTING": True})
    return app.test_client()


def test_home_page_renders(client):
    response = client.get("/")
    assert response.status_code == 200
    text = response.get_data(as_text=True)
    assert "集合竞价试算" in text
    assert "昨收价" in text


def test_sample_renders_and_calculates(client):
    response = client.get("/?sample=1")
    assert response.status_code == 200
    sample = json.loads(
        Path(__file__).resolve().parents[1].joinpath("sample_orders.json").read_text(
            encoding="utf-8"
        )
    )
    form = {"prev_close": str(sample["prev_close"]), "side": [], "account_group": [], "price": [], "lots": []}
    for item in sample["orders"]:
        form["side"].append(item["side"])
        form["account_group"].append(item["account_group"])
        form["price"].append(str(item["price"]))
        form["lots"].append(str(item["lots"]))

    response = client.post("/", data=form)
    assert response.status_code == 200
    text = response.get_data(as_text=True)
    assert "开盘价" in text
    assert "无开盘成交" not in text
    assert "配对成交" in text
    assert "各单余量" in text


def test_validation_rejects_bad_numbers(client):
    response = client.post(
        "/",
        data={
            "prev_close": "10",
            "side": ["buy", "sell"],
            "account_group": ["A", "B"],
            "price": ["0", "10"],
            "lots": ["abc", "2"],
        },
    )
    assert response.status_code == 400
    text = response.get_data(as_text=True)
    assert "报价必须为" in text
    assert "手数必须为" in text


def test_validation_rejects_more_than_24_orders(client):
    form = {
        "prev_close": "10",
        "side": ["buy"] * (MAX_ORDERS + 1),
        "account_group": [f"G{i}" for i in range(MAX_ORDERS + 1)],
        "price": ["10"] * (MAX_ORDERS + 1),
        "lots": ["1"] * (MAX_ORDERS + 1),
    }
    response = client.post("/", data=form)
    assert response.status_code == 400
    assert "至多录入 24 笔" in response.get_data(as_text=True)


def test_no_trade_page(client):
    response = client.post(
        "/",
        data={
            "prev_close": "10",
            "side": ["buy", "sell"],
            "account_group": ["A", "A"],
            "price": ["10", "10"],
            "lots": ["5", "5"],
        },
    )
    assert response.status_code == 200
    text = response.get_data(as_text=True)
    assert "无开盘成交" in text
    assert "余量保持原申报手数" in text


def test_blank_rows_are_ignored(client):
    response = client.post(
        "/",
        data={
            "prev_close": "10",
            "side": ["buy", "sell", ""],
            "account_group": ["A", "B", ""],
            "price": ["10", "10", ""],
            "lots": ["3", "3", ""],
        },
    )
    assert response.status_code == 200
    text = response.get_data(as_text=True)
    assert "配对成交" in text


def test_validation_rejects_too_many_digits(client):
    response = client.post(
        "/",
        data={
            "prev_close": "10",
            "side": ["buy", "sell"],
            "account_group": ["A", "B"],
            "price": ["1234567890", "10"],
            "lots": ["1", "1"],
        },
    )
    assert response.status_code == 400
    assert "报价必须为" in response.get_data(as_text=True)


def test_healthz(client):
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.get_json() == {"status": "ok"}
