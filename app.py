"""集合竞价试算网页，含逐笔交收演练。

运行方式：
    python app.py
或（Docker Compose 中使用）：
    gunicorn --bind 0.0.0.0:5000 app:app
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from dataclasses import asdict
from pathlib import Path

import fcntl

from flask import (
    Flask,
    abort,
    redirect,
    render_template,
    request,
    url_for,
)

from auction import BUY, SELL, Order, run_auction
from settlement import (
    MAX_INT_DIGITS as SETTLE_MAX_INT_DIGITS,
    MAX_TRADES,
    DrillState,
    SettlementTrade,
    build_initial_state,
)

MAX_ORDERS = 24
MAX_ACCOUNT_LABEL_LEN = 64
MAX_INT_DIGITS = 9
INT_PATTERN = re.compile(r"^[0-9]+$")
SAMPLE_PATH = Path(__file__).with_name("sample_orders.json")
DRILL_TTL_SECONDS = 12 * 3600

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


def _parse_non_negative_int(raw: str) -> int | None:
    """交收演练的资金/持仓/补记：允许 0 的非负整数。"""
    text = (raw or "").strip()
    if not INT_PATTERN.fullmatch(text):
        return None
    if len(text.lstrip("0")) > SETTLE_MAX_INT_DIGITS:
        return None
    return int(text)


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


class DrillStore:
    """文件持久化的演练仓库。

    两个标签页（乃至 gunicorn 的多个 worker）通过同一数据目录共享账面；
    每次读改写都在文件锁内完成，写入用临时文件 + rename 保证原子性。
    """

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)

    def _path(self, drill_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{16,}", drill_id):
            abort(404)
        return self.directory / f"{drill_id}.json"

    def create(
        self,
        opening_price: int,
        trades: list[SettlementTrade],
        cash: dict[str, int],
        positions: dict[str, int],
        orders: list[Order],
    ) -> str:
        drill_id = secrets.token_hex(16)
        state = build_initial_state(opening_price, trades, cash, positions)
        payload = {
            "version": 0,
            "created_at": int(time.time()),
            "opening_price": opening_price,
            "orders": [asdict(order) for order in orders],
            "trades": [asdict(trade) for trade in state.trades],
            "cash": state.cash,
            "positions": state.positions,
            "settled_seqs": state.settled_seqs,
            "logs": state.logs,
        }
        self.cleanup()
        self._atomic_write(self._path(drill_id), payload)
        return drill_id

    def _atomic_write(self, path: Path, payload: dict) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, path)

    def _load_locked(self, path: Path) -> dict:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)

    def read(self, drill_id: str) -> dict:
        path = self._path(drill_id)
        if not path.exists():
            abort(404)
        self.directory.mkdir(parents=True, exist_ok=True)
        lock_path = path.with_suffix(".lock")
        with lock_path.open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_SH)
            return self._load_locked(path)

    def mutate(
        self, drill_id: str, fn
    ) -> tuple[dict, object | None]:
        """在排他锁内读改写。

        fn(DrillState) 返回 (changed, result)：changed 为 False 时账面未发生
        实际变化（如过期确认），不递增版本号、不写盘，直接返回当前内容。
        """
        path = self._path(drill_id)
        if not path.exists():
            abort(404)
        self.directory.mkdir(parents=True, exist_ok=True)
        lock_path = path.with_suffix(".lock")
        with lock_path.open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            payload = self._load_locked(path)
            state = _state_from_payload(payload)
            changed, result = fn(state)
            if not changed:
                return payload, result
            payload["version"] += 1
            payload["cash"] = state.cash
            payload["positions"] = state.positions
            payload["settled_seqs"] = state.settled_seqs
            payload["logs"] = state.logs
            self._atomic_write(path, payload)
            return payload, result

    def cleanup(self) -> None:
        now = int(time.time())
        for path in self.directory.glob("*.json"):
            try:
                age = now - path.stat().st_mtime
            except OSError:
                continue
            if age > DRILL_TTL_SECONDS:
                path.unlink(missing_ok=True)


def _state_from_payload(payload: dict) -> DrillState:
    trades = tuple(
        SettlementTrade(
            seq=item["seq"],
            buyer=item["buyer"],
            seller=item["seller"],
            lots=item["lots"],
            buy_order_id=item.get("buy_order_id", 0),
            sell_order_id=item.get("sell_order_id", 0),
        )
        for item in payload["trades"]
    )
    return DrillState(
        opening_price=payload["opening_price"],
        trades=trades,
        cash=dict(payload["cash"]),
        positions=dict(payload["positions"]),
        settled_seqs=list(payload["settled_seqs"]),
        logs=list(payload["logs"]),
    )


def _view_model(drill_id: str, payload: dict) -> dict:
    """给模板准备的展示模型：账面、建议顺序、受阻成交、已交收记录。"""
    state = _state_from_payload(payload)
    ordered, blocked = state.recommendation()
    next_seq = ordered[0].seq if ordered else None

    orders = [Order(**item) for item in payload.get("orders", [])]
    order_by_id = {order.order_id: order for order in orders}
    trade_by_seq = {trade.seq: trade for trade in state.trades}

    settled = [trade_by_seq[seq] for seq in state.settled_seqs]
    return {
        "id": drill_id,
        "version": payload["version"],
        "state": state,
        "opening_price": state.opening_price,
        "group_rows": state.group_rows(),
        "ordered": ordered,
        "blocked": blocked,
        "next_seq": next_seq,
        "settled": settled,
        "all_trades": sorted(state.trades, key=lambda t: t.seq),
        "order_by_id": order_by_id,
        "trade_by_seq": trade_by_seq,
    }


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 64 * 1024
    if test_config:
        app.config.update(test_config)

    drill_dir = Path(app.config.get("DRILL_DIR", "/tmp/call-auction-drills"))
    store = DrillStore(drill_dir)
    app.extensions["drill_store"] = store

    @app.errorhandler(400)
    def bad_request(err):
        return render_template("error.html", code=400, message=err.description), 400

    @app.errorhandler(404)
    def not_found(err):
        return render_template("error.html", code=404, message=err.description), 404

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.route("/", methods=["GET", "POST"])
    def index():
        result = None
        errors: list[str] = []
        order_by_id: dict[int, Order] = {}
        drill_form: dict | None = None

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
                    if not result.no_trade and 1 <= len(result.trades) <= MAX_TRADES:
                        groups = sorted(
                            {
                                group
                                for trade in result.trades
                                for group in (
                                    order_by_id[trade.buy_order_id].account_group,
                                    order_by_id[trade.sell_order_id].account_group,
                                )
                            }
                        )
                        drill_form = {
                            "groups": groups,
                            "cash": {group: "" for group in groups},
                            "positions": {group: "" for group in groups},
                        }

        return (
            render_template(
                "index.html",
                prev_close=prev_close_raw,
                rows=rows,
                result=result,
                errors=errors,
                order_by_id=order_by_id,
                max_orders=MAX_ORDERS,
                max_trades=MAX_TRADES,
                drill_form=drill_form,
            ),
            400 if errors else 200,
        )

    @app.post("/drills")
    def create_drill():
        """冻结本次开盘价与配对成交，按账户组录入初始账面后开启演练。"""
        prev_close = _parse_positive_int(request.form.get("prev_close", ""))
        if prev_close is None:
            abort(400, "昨收价缺失或非法。")

        sides = request.form.getlist("order_side")
        groups = request.form.getlist("order_group")
        prices_raw = request.form.getlist("order_price")
        lots_raw = request.form.getlist("order_lots")
        order_count = len(sides)
        if not (
            order_count
            and len(groups) == order_count
            and len(prices_raw) == order_count
            and len(lots_raw) == order_count
            and order_count <= MAX_ORDERS
        ):
            abort(400, "申报数据缺失或条数不一致。")

        raw_orders: list[Order] = []
        for index in range(order_count):
            side = SIDE_ALIASES.get(sides[index])
            group = groups[index].strip()
            price = _parse_positive_int(prices_raw[index])
            lots = _parse_positive_int(lots_raw[index])
            if (
                side is None
                or not group
                or len(group) > MAX_ACCOUNT_LABEL_LEN
                or price is None
                or lots is None
            ):
                abort(400, f"第 {index + 1} 笔申报数据非法。")
            raw_orders.append(
                Order(
                    order_id=index + 1,
                    side=side,
                    account_group=group,
                    price=price,
                    lots=lots,
                )
            )

        try:
            result = run_auction(prev_close, raw_orders)
        except ValueError as exc:
            abort(400, f"试算失败：{exc}")
        if result.no_trade or not 1 <= len(result.trades) <= MAX_TRADES:
            abort(400, f"交收演练仅支持 1~{MAX_TRADES} 笔配对成交。")

        order_by_id = {order.order_id: order for order in raw_orders}
        trades: list[SettlementTrade] = []
        for index, trade in enumerate(result.trades, start=1):
            buy = order_by_id[trade.buy_order_id]
            sell = order_by_id[trade.sell_order_id]
            trades.append(
                SettlementTrade(
                    seq=index,
                    buyer=buy.account_group,
                    seller=sell.account_group,
                    lots=trade.lots,
                    buy_order_id=buy.order_id,
                    sell_order_id=sell.order_id,
                )
            )

        involved = sorted(
            {group for trade in trades for group in (trade.buyer, trade.seller)}
        )
        cash: dict[str, int] = {}
        positions: dict[str, int] = {}
        errors: list[str] = []
        for group in involved:
            cash_value = _parse_non_negative_int(
                request.form.get(f"cash_{group}", "")
            )
            pos_value = _parse_non_negative_int(
                request.form.get(f"pos_{group}", "")
            )
            if cash_value is None:
                errors.append(f"账户组 {group}：可用资金必须为非负整数（最多 9 位）。")
            else:
                cash[group] = cash_value
            if pos_value is None:
                errors.append(f"账户组 {group}：持仓必须为非负整数（最多 9 位）。")
            else:
                positions[group] = pos_value
        if errors:
            abort(400, " ".join(errors))

        drill_id = store.create(
            result.opening_price, trades, cash, positions, raw_orders
        )
        return redirect(url_for("drill_page", drill_id=drill_id))

    @app.get("/drills/<drill_id>")
    def drill_page(drill_id: str):
        payload = store.read(drill_id)
        view = _view_model(drill_id, payload)
        message = request.args.get("msg", "")
        stale = request.args.get("stale") == "1"
        return render_template(
            "drill.html",
            view=view,
            message=message,
            stale=stale,
        )

    @app.post("/drills/<drill_id>/confirm")
    def confirm_settlement(drill_id: str):
        seq_raw = request.form.get("seq", "")
        if not seq_raw.isdigit():
            abort(400, "缺少成交序号。")
        seq = int(seq_raw)

        def apply(state: DrillState):
            if seq in state.settled_seqs:
                return False, "already"
            current_next = state.next_recommended_seq()
            if current_next != seq:
                # 该笔已不再是建议的下一笔：提示刷新，账面照旧。
                return False, "stale"
            trade = state.trade_by_seq(seq)
            if not state.can_settle(trade):
                return False, "stale"
            state.settle(trade)
            return True, "ok"

        _, outcome = store.mutate(drill_id, apply)
        if outcome == "stale":
            return redirect(
                url_for(
                    "drill_page",
                    drill_id=drill_id,
                    stale=1,
                    msg="该笔已不是建议的下一笔交收，请刷新后按最新顺序操作。",
                )
            )
        if outcome == "already":
            return redirect(
                url_for(
                    "drill_page",
                    drill_id=drill_id,
                    msg="该笔成交已交收，账面未改动。",
                )
            )
        return redirect(url_for("drill_page", drill_id=drill_id))

    @app.post("/drills/<drill_id>/supplement")
    def supplement(drill_id: str):
        group = request.form.get("group", "").strip()
        if not group or len(group) > MAX_ACCOUNT_LABEL_LEN:
            abort(400, "账户组缺失或非法。")
        cash_delta = _parse_non_negative_int(request.form.get("cash_delta", "0"))
        lots_delta = _parse_non_negative_int(request.form.get("lots_delta", "0"))
        if cash_delta is None or lots_delta is None:
            abort(400, "补款、补券数额必须为非负整数（最多 9 位）。")

        def apply(state: DrillState):
            if group not in state.cash:
                return False, ("unknown", None)
            before_next = state.next_recommended_seq()
            state.supplement(group, cash_delta, lots_delta)
            after_next = state.next_recommended_seq()
            # 补记必然改变账面（version 递增）；是否改变下一笔仅影响提示文案。
            return True, (
                "unchanged" if before_next == after_next else "changed",
                before_next,
            )

        _, outcome = store.mutate(drill_id, apply)
        if outcome[0] == "unknown":
            abort(400, "该账户组不在本次演练范围内。")
        status = outcome[0]
        if status == "unchanged":
            # 补记未改变下一笔：旧页仍可确认，给出普通提示即可。
            return redirect(
                url_for(
                    "drill_page",
                    drill_id=drill_id,
                    msg="补记已入账，但建议的下一笔未变化，当前页面仍可直接确认。",
                )
            )
        return redirect(
            url_for(
                "drill_page",
                drill_id=drill_id,
                msg="补记已入账，未交收成交已按新账面重新排序。",
            )
        )

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
