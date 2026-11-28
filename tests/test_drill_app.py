"""逐笔交收演练的页面/接口测试。"""

import re

import pytest

from app import create_app


def auction_form():
    """构造一组申报：买单 B 2 手、C 3 手；卖单 A 两笔共 5 手。

    撮合后产生 3 笔配对成交（卖单按订单分别配对）：
      序号 1：B <- A，2 手，款 20
      序号 2：C <- A，2 手，款 20
      序号 3：C <- A，1 手，款 10
    """
    return {
        "prev_close": "10",
        "side": ["buy", "buy", "sell", "sell"],
        "account_group": ["B", "C", "A", "A"],
        "price": ["10", "10", "9", "9"],
        "lots": ["2", "3", "4", "1"],
    }


DRILL_ORDERS = dict(
    prev_close="10",
    order_side=["buy", "buy", "sell", "sell"],
    order_group=["B", "C", "A", "A"],
    order_price=["10", "10", "9", "9"],
    order_lots=["2", "3", "4", "1"],
)


@pytest.fixture()
def client(tmp_path):
    app = create_app({"TESTING": True, "DRILL_DIR": str(tmp_path / "drills")})
    return app.test_client()


def create_drill(client, cash=None, positions=None):
    """走完整 POST / -> POST /drills 流程，返回演练页响应。"""
    response = client.post("/", data=auction_form())
    assert response.status_code == 200
    assert "发起逐笔交收演练" in response.get_data(as_text=True)

    cash = cash or {"A": 0, "B": 20, "C": 30}
    positions = positions or {"A": 5, "B": 0, "C": 0}
    form = dict(DRILL_ORDERS)
    for group, value in cash.items():
        form[f"cash_{group}"] = str(value)
    for group, value in positions.items():
        form[f"pos_{group}"] = str(value)
    response = client.post("/drills", data=form, follow_redirects=True)
    assert response.status_code == 200
    return response


def drill_id_from_response(response):
    return response.request.path.rstrip("/").split("/")[-1]


def next_recommended_seq(page):
    match = re.search(r"确认交收第 (\d+) 笔", page)
    return int(match.group(1)) if match else None


def section(text, start_marker, end_marker):
    start = text.find(start_marker)
    end = text.find(end_marker, start)
    return text[start:end]


def ordered_seqs(page):
    block = section(page, "建议交收顺序", "按建议顺序仍交收不了的成交")
    # 每行第二个单元格是原序号。
    rows = re.findall(r'<tr class="[^"]*">\s*<td>\d+</td>\s*<td>(\d+)</td>', block)
    return [int(value) for value in rows]


def blocked_seqs(page):
    block = section(page, "按建议顺序仍交收不了的成交", "已交收记录")
    return [int(value) for value in re.findall(r"<td>(\d+)</td>", block)]


def settled_count(page):
    match = re.search(r"已交收记录（共 (\d+) 笔）", page)
    return int(match.group(1))


def test_drill_entry_only_when_trades_between_1_and_12(client):
    response = client.post("/", data=auction_form())
    assert "发起逐笔交收演练" in response.get_data(as_text=True)

    response = client.post(
        "/",
        data={
            "prev_close": "10",
            "side": ["buy", "sell"],
            "account_group": ["X", "X"],
            "price": ["10", "10"],
            "lots": ["2", "2"],
        },
    )
    assert "发起逐笔交收演练" not in response.get_data(as_text=True)


def test_create_drill_shows_books_recommendation_and_blocked(client):
    # B 只有 15 元（需 20），其成交受阻并显示缺款 5；C 款足。
    response = create_drill(
        client,
        cash={"A": 0, "B": 15, "C": 30},
        positions={"A": 5, "B": 0, "C": 0},
    )
    page = response.get_data(as_text=True)
    assert "逐笔交收演练" in page
    assert "建议交收顺序" in page
    assert blocked_seqs(page) == [1]
    assert "缺款 5" in page
    # C 的两笔可交收，2 手的序号 2 排在 1 手的序号 3 前。
    assert ordered_seqs(page) == [2, 3]
    assert next_recommended_seq(page) == 2


def test_recommendation_tie_break_uses_earlier_seq(client):
    # 全部可交收：序号 1、2 同为 2 手并列，字典序取序号 1；序号 3 为 1 手垫后。
    response = create_drill(client)
    page = response.get_data(as_text=True)
    assert ordered_seqs(page) == [1, 2, 3]
    assert blocked_seqs(page) == []
    assert next_recommended_seq(page) == 1


def test_confirm_settlement_updates_books_and_reranks(client):
    response = create_drill(client)
    drill_id = drill_id_from_response(response)

    first = next_recommended_seq(client.get(f"/drills/{drill_id}").get_data(as_text=True))
    assert first == 1
    response = client.post(
        f"/drills/{drill_id}/confirm", data={"seq": str(first)}, follow_redirects=True
    )
    page = response.get_data(as_text=True)
    assert settled_count(page) == 1
    # A 卖出 2 手后持仓 5-2=3，剩下 C 的 2+1 手恰好可继续交收。
    assert ordered_seqs(page) == [2, 3]

    response = client.post(
        f"/drills/{drill_id}/confirm", data={"seq": "2"}, follow_redirects=True
    )
    assert settled_count(response.get_data(as_text=True)) == 2
    response = client.post(
        f"/drills/{drill_id}/confirm", data={"seq": "3"}, follow_redirects=True
    )
    page = response.get_data(as_text=True)
    assert settled_count(page) == 3
    assert ordered_seqs(page) == []
    assert blocked_seqs(page) == []


def test_stale_confirm_when_seq_no_longer_next_keeps_books(client):
    response = create_drill(client)
    drill_id = drill_id_from_response(response)
    page = client.get(f"/drills/{drill_id}").get_data(as_text=True)
    next_seq = next_recommended_seq(page)
    queued = [seq for seq in ordered_seqs(page) if seq != next_seq]
    stale_seq = queued[0]

    response = client.post(
        f"/drills/{drill_id}/confirm",
        data={"seq": str(stale_seq)},
        follow_redirects=False,
    )
    assert response.status_code == 302
    assert "stale=1" in response.headers["Location"]

    follow = client.get(response.headers["Location"]).get_data(as_text=True)
    assert "已不是建议的下一笔" in follow
    assert settled_count(follow) == 0
    # 账面照旧，建议顺序不变。
    assert next_recommended_seq(follow) == next_seq


def test_supplement_reranks_and_unchanged_next_still_confirms(client):
    # 初始全部受阻：B 需 20 只有 10；C 需 20/10 只有 0。
    response = create_drill(
        client,
        cash={"A": 0, "B": 10, "C": 0},
        positions={"A": 5, "B": 0, "C": 0},
    )
    drill_id = drill_id_from_response(response)
    page = client.get(f"/drills/{drill_id}").get_data(as_text=True)
    assert "没有可一次交清的成交" in page
    assert next_recommended_seq(page) is None

    # 给 B 补款 10：下一笔变为序号 1。
    response = client.post(
        f"/drills/{drill_id}/supplement",
        data={"group": "B", "cash_delta": "10", "lots_delta": "0"},
        follow_redirects=True,
    )
    page = response.get_data(as_text=True)
    assert "重新排序" in page
    assert next_recommended_seq(page) == 1

    # 再补一笔不改变下一笔的款项，提示旧页仍可确认。
    response = client.post(
        f"/drills/{drill_id}/supplement",
        data={"group": "B", "cash_delta": "5", "lots_delta": "0"},
        follow_redirects=True,
    )
    assert "下一笔未变化" in response.get_data(as_text=True)
    assert next_recommended_seq(response.get_data(as_text=True)) == 1

    response = client.post(
        f"/drills/{drill_id}/confirm", data={"seq": "1"}, follow_redirects=True
    )
    assert settled_count(response.get_data(as_text=True)) == 1


def test_supplement_lots_unblocks_seller(client):
    response = create_drill(
        client,
        cash={"A": 0, "B": 20, "C": 30},
        positions={"A": 0, "B": 0, "C": 0},
    )
    drill_id = drill_id_from_response(response)
    page = client.get(f"/drills/{drill_id}").get_data(as_text=True)
    assert "缺券" in page
    assert next_recommended_seq(page) is None

    response = client.post(
        f"/drills/{drill_id}/supplement",
        data={"group": "A", "cash_delta": "0", "lots_delta": "5"},
        follow_redirects=True,
    )
    page = response.get_data(as_text=True)
    assert next_recommended_seq(page) == 1
    assert "缺券" not in page


def test_two_clients_share_same_books(client):
    """模拟两个标签页：同一 drill_id 的两个会话看到同一批账面。"""
    response = create_drill(client)
    drill_id = drill_id_from_response(response)
    other = create_app(
        {"TESTING": True, "DRILL_DIR": client.application.config["DRILL_DIR"]}
    ).test_client()

    page = other.get(f"/drills/{drill_id}").get_data(as_text=True)
    assert "逐笔交收演练" in page
    assert "数据版本号 0" in page

    next_seq = next_recommended_seq(page)
    response = client.post(
        f"/drills/{drill_id}/confirm",
        data={"seq": str(next_seq)},
        follow_redirects=True,
    )
    assert settled_count(response.get_data(as_text=True)) == 1

    # 第二个标签页刷新后看到同一笔已交收、版本号推进。
    page = other.get(f"/drills/{drill_id}").get_data(as_text=True)
    assert settled_count(page) == 1
    assert "数据版本号 1" in page


def test_supplement_rejects_unknown_group_and_bad_numbers(client):
    response = create_drill(client)
    drill_id = drill_id_from_response(response)
    response = client.post(
        f"/drills/{drill_id}/supplement",
        data={"group": "Z", "cash_delta": "1", "lots_delta": "0"},
    )
    assert response.status_code == 400
    response = client.post(
        f"/drills/{drill_id}/supplement",
        data={"group": "B", "cash_delta": "-3", "lots_delta": "0"},
    )
    assert response.status_code == 400


def test_create_drill_rejects_bad_initial_books(client):
    form = dict(DRILL_ORDERS)
    form.update(
        cash_A="0",
        cash_B="abc",
        cash_C="30",
        pos_A="5",
        pos_B="0",
        pos_C="0",
    )
    response = client.post("/drills", data=form)
    assert response.status_code == 400
    assert "非负整数" in response.get_data(as_text=True)


def test_unknown_drill_returns_404(client):
    response = client.get("/drills/deadbeefdeadbeef")
    assert response.status_code == 404
