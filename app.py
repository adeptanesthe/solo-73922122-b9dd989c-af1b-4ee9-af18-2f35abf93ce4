"""集合竞价试算网页。

运行方式：
    python app.py
或（Docker Compose 中使用）：
    gunicorn --bind 0.0.0.0:5000 app:app
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from flask import Flask, render_template, request

from auction import BUY, SELL, Order, run_auction

MAX_ORDERS = 24
MAX_ACCOUNT_LABEL_LEN = 64
MAX_INT_DIGITS = 9
INT_PATTERN = re.compile(r"^[0-9]+$")
SAMPLE_PATH = Path(__file__).with_name("sample_orders.json")

SIDE_ALIASES = {
    "buy": BUY,
    "买": BUY,
    "sell": SELL,
    "卖": SELL,
}


def load_sample() -> dict:
    with SAMPLE_PATH.open(encoding="utf-8") as handle:
        data = json.load(handle)
    return data


def _blank_row() -> dict:
    return {
        "side": "",
        "account_group": "",
        "price": "",
        "lots": "",
        "order_no": "",
        "blank": True,
    }


def _pad_rows(rows: list[dict]) -> list[dict]:
    """表格始终展示 MAX_ORDERS 行，便于继续录入。"""
    padded = list(rows)
    while len(padded) < MAX_ORDERS:
        padded.append(_blank_row())
    return padded


def _sample_rows() -> tuple[str, list[dict]]:
    data = load_sample()
    rows: list[dict] = []
    for index, item in enumerate(data["orders"], start=1):
        rows.append(
            {
                "side": item["side"],
                "account_group": item["account_group"],
                "price": str(item["price"]),
                "lots": str(item["lots"]),
                "order_no": index,
                "blank": False,
            }
        )
    return str(data["prev_close"]), _pad_rows(rows)


def _parse_positive_int(raw: str) -> int | None:
    text = raw.strip()
    if not text or not INT_PATTERN.fullmatch(text):
        return None
    if len(text.lstrip("0")) > MAX_INT_DIGITS:
        return None
    value = int(text)
    return value if value > 0 else None


def _read_form() -> tuple[str, list[dict], list[dict], list[str]]:
    """读取表单，返回 (昨收原文, 展示行, 待校验行, 错误列表)。"""
    prev_close_raw = request.form.get("prev_close", "")
    sides = request.form.getlist("side")
    groups = request.form.getlist("account_group")
    prices = request.form.getlist("price")
    lots_values = request.form.getlist("lots")

    row_count = max(len(sides), len(groups), len(prices), len(lots_values))
    rows: list[dict] = []
    candidates: list[dict] = []
    errors: list[str] = []

    for index in range(row_count):
        side = sides[index] if index < len(sides) else ""
        group = groups[index] if index < len(groups) else ""
        price = prices[index] if index < len(prices) else ""
        lots = lots_values[index] if index < len(lots_values) else ""
        blank = not any(value.strip() for value in (side, group, price, lots))
        row = {
            "side": side.strip(),
            "account_group": group.strip(),
            "price": price.strip(),
            "lots": lots.strip(),
            "order_no": "" if blank else len(candidates) + 1,
            "blank": blank,
        }
        rows.append(row)
        if not blank:
            candidates.append({"row": row, "form_row": index + 1})

    if not rows:
        rows = [_blank_row()]

    if not candidates:
        errors.append("至少填写一笔申报。")
    elif len(candidates) > MAX_ORDERS:
        errors.append(
            f"同一标的至多录入 {MAX_ORDERS} 笔申报，当前提交了 {len(candidates)} 笔。"
        )

    return prev_close_raw, _pad_rows(rows), candidates, errors


def _build_orders(candidates: list[dict]) -> tuple[list[Order], list[str]]:
    errors: list[str] = []
    orders: list[Order] = []

    for item in candidates:
        row = item["row"]
        form_row = item["form_row"]
        side_raw = row["side"]
        side = SIDE_ALIASES.get(side_raw)
        if side is None:
            errors.append(f"第 {form_row} 行：请选择买卖方向。")

        group = row["account_group"]
        if not group:
            errors.append(f"第 {form_row} 行：账户组不能为空。")
        elif len(group) > MAX_ACCOUNT_LABEL_LEN:
            errors.append(
                f"第 {form_row} 行：账户组不能超过 {MAX_ACCOUNT_LABEL_LEN} 个字符。"
            )

        price = _parse_positive_int(row["price"])
        if price is None:
            errors.append(
                f"第 {form_row} 行：报价必须为不超过 {MAX_INT_DIGITS} 位的正整数。"
            )

        lots = _parse_positive_int(row["lots"])
        if lots is None:
            errors.append(
                f"第 {form_row} 行：手数必须为不超过 {MAX_INT_DIGITS} 位的正整数。"
            )

        if (
            side is not None
            and group
            and len(group) <= MAX_ACCOUNT_LABEL_LEN
            and price is not None
            and lots is not None
        ):
            orders.append(
                Order(
                    order_id=len(orders) + 1,
                    side=side,
                    account_group=group,
                    price=price,
                    lots=lots,
                )
            )

    # 若中途有无效行，orders 的编号会与展示单号不一致，此时不执行计算。
    if errors:
        return [], errors
    return orders, errors


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 64 * 1024
    if test_config:
        app.config.update(test_config)

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.route("/", methods=["GET", "POST"])
    def index():
        result = None
        errors: list[str] = []
        order_by_id: dict[int, Order] = {}

        if request.method == "GET":
            if request.args.get("sample") == "1":
                prev_close_raw, rows = _sample_rows()
            else:
                prev_close_raw, rows = "", _pad_rows([_blank_row()])
        else:
            prev_close_raw, rows, candidates, errors = _read_form()

            prev_close = _parse_positive_int(prev_close_raw)
            if prev_close is None:
                errors.append(
                    f"昨收价必须为不超过 {MAX_INT_DIGITS} 位的正整数。"
                )

            if candidates:
                orders, order_errors = _build_orders(candidates)
                errors.extend(order_errors)
            else:
                orders = []

            if not errors:
                try:
                    result = run_auction(prev_close, orders)
                except ValueError as exc:
                    errors.append(f"试算失败：{exc}")
                else:
                    order_by_id = {order.order_id: order for order in orders}

        return (
            render_template(
                "index.html",
                prev_close=prev_close_raw,
                rows=rows,
                result=result,
                errors=errors,
                order_by_id=order_by_id,
                max_orders=MAX_ORDERS,
            ),
            400 if errors else 200,
        )

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
