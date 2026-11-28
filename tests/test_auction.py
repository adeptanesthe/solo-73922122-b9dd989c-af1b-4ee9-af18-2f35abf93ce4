import random

from auction import BUY, SELL, Order, run_auction


def make_orders(specs):
    return [
        Order(order_id=i, side=side, account_group=group, price=price, lots=lots)
        for i, (side, group, price, lots) in enumerate(specs, start=1)
    ]


def test_sample_auction_matches_hand_calculation():
    orders = make_orders(
        [
            (BUY, "A", 11, 5),
            (BUY, "B", 10, 4),
            (SELL, "A", 9, 3),
            (SELL, "C", 10, 6),
            (BUY, "C", 9, 2),
            (SELL, "B", 10, 2),
        ]
    )
    result = run_auction(10, orders)
    assert result.opening_price == 10
    assert result.matched_lots == 9
    assert sum(t.lots for t in result.trades) == 9
    assert all(a.filled_lots <= a.order.lots for a in result.allocations)
    assert all(a.remaining_lots >= 0 for a in result.allocations)


def test_tie_break_prefers_closer_to_prev_close_then_lower_price():
    # 价格为 9 和 11 时可配手数相同，昨收 10，两者距离相同，取低价 9。
    orders = make_orders(
        [
            (BUY, "A", 11, 3),
            (BUY, "B", 9, 3),
            (SELL, "B", 9, 3),
            (SELL, "A", 11, 3),
        ]
    )
    result = run_auction(10, orders)
    assert result.opening_price == 9

    # 同样场景，昨收 11 时距离 0 属于 11，取 11。
    result = run_auction(11, orders)
    assert result.opening_price == 11


def test_no_trade_keeps_all_remainders():
    orders = make_orders(
        [
            (BUY, "A", 9, 5),
            (SELL, "A", 10, 5),
        ]
    )
    result = run_auction(10, orders)
    assert result.no_trade is True
    assert result.opening_price is None
    assert result.trades == ()
    assert [a.filled_lots for a in result.allocations] == [0, 0]
    assert [a.remaining_lots for a in result.allocations] == [5, 5]


def test_same_account_group_cannot_match():
    orders = make_orders(
        [
            (BUY, "A", 10, 5),
            (SELL, "A", 10, 5),
            (SELL, "B", 10, 2),
        ]
    )
    result = run_auction(10, orders)
    assert result.matched_lots == 2
    assert all(
        t.buy_order_id != t.sell_order_id for t in result.trades
    )
    pair = result.trades[0]
    assert pair.buy_order_id == 1
    assert pair.sell_order_id == 3
    assert pair.lots == 2


def test_buy_priority_gets_lots_first():
    orders = make_orders(
        [
            (BUY, "A", 10, 3),
            (BUY, "B", 10, 3),
            (SELL, "C", 10, 4),
        ]
    )
    result = run_auction(10, orders)
    assert result.matched_lots == 4
    fills = {a.order.order_id: a.filled_lots for a in result.allocations}
    # 买单按录入先后，第一张买先吃满。
    assert fills[1] == 3
    assert fills[2] == 1
    assert fills[3] == 4


def test_sell_priority_after_buys():
    orders = make_orders(
        [
            (BUY, "A", 10, 2),
            (SELL, "C", 11, 2),
            (SELL, "B", 9, 2),
        ]
    )
    result = run_auction(10, orders)
    fills = {a.order.order_id: a.filled_lots for a in result.allocations}
    # 卖价低者优先：9 元卖单先吃满，剩余给 11 元卖单？11 元卖价不符（>10），
    # 因此只有 9 元卖单可成交 2 手。
    assert fills[1] == 2
    assert fills[2] == 0
    assert fills[3] == 2


def test_priority_is_lexicographic_not_greedy_by_group():
    # 买单 #1、#2 同为 10 元，卖单 #3、#4 与自己同组、只有 #5 可配。
    # 若按“买 1 先占 #5”的贪心，#2 只能配同组卖单、无法成交；
    # 字典序最优仍会让 #1 尽量成交，但 #2 在其后按剩余量成交。
    orders = make_orders(
        [
            (BUY, "A", 10, 5),
            (BUY, "B", 10, 5),
            (SELL, "B", 10, 3),
            (SELL, "A", 10, 3),
            (SELL, "C", 10, 4),
        ]
    )
    result = run_auction(10, orders)
    assert result.matched_lots == 10
    fills = {a.order.order_id: a.filled_lots for a in result.allocations}
    assert fills[1] == 5
    assert fills[2] == 5


def test_price_selection_maximises_lots():
    orders = make_orders(
        [
            (BUY, "A", 12, 10),
            (BUY, "B", 10, 2),
            (SELL, "C", 8, 10),
            (SELL, "D", 11, 2),
        ]
    )
    # 12 元：买 10，可配 10；11 元：买 10 卖 2 => 2；10 元：买 12 卖 10 => 10；
    # 8 元：买 12 卖 10 => 10。三者并列 10，离昨收 10 最近的是 10 元。
    result = run_auction(10, orders)
    assert result.opening_price == 10
    assert result.matched_lots == 10


def test_all_trades_are_within_opening_price_rules():
    random.seed(7)
    for _ in range(200):
        specs = []
        for _ in range(random.randint(2, 8)):
            side = random.choice([BUY, SELL])
            group = random.choice(["A", "B", "C", "D"])
            price = random.randint(1, 8)
            lots = random.randint(1, 5)
            specs.append((side, group, price, lots))
        orders = make_orders(specs)
        result = run_auction(random.randint(1, 8), orders)

        if result.no_trade:
            continue

        price = result.opening_price
        by_id = {o.order_id: o for o in orders}
        assert result.matched_lots > 0
        assert sum(t.lots for t in result.trades) == result.matched_lots
        buy_sum = sell_sum = 0
        for trade in result.trades:
            buy = by_id[trade.buy_order_id]
            sell = by_id[trade.sell_order_id]
            assert buy.side == BUY and sell.side == SELL
            assert buy.price >= price
            assert sell.price <= price
            assert buy.account_group != sell.account_group
            assert trade.lots > 0
        for alloc in result.allocations:
            order = alloc.order
            if order.side == BUY:
                buy_sum += alloc.filled_lots
            else:
                sell_sum += alloc.filled_lots
        assert buy_sum == sell_sum == result.matched_lots
        for alloc in result.allocations:
            order = alloc.order
            if order.side == BUY and order.price < price:
                assert alloc.filled_lots == 0
            if order.side == SELL and order.price > price:
                assert alloc.filled_lots == 0


def test_brute_force_lexicographic_optimality_on_small_cases():
    """穷举所有成交量分配，确认每张单的成交手数字典序最大。"""
    random.seed(11)
    for _ in range(60):
        specs = []
        for _ in range(random.randint(2, 6)):
            side = random.choice([BUY, SELL])
            group = random.choice(["A", "B", "C"])
            price = random.randint(8, 12)
            lots = random.randint(1, 4)
            specs.append((side, group, price, lots))
        orders = make_orders(specs)
        result = run_auction(10, orders)
        if result.no_trade:
            continue
        price = result.opening_price

        buys = [o for o in orders if o.side == BUY and o.price >= price]
        sells = [o for o in orders if o.side == SELL and o.price <= price]
        buys.sort(key=lambda o: (-o.price, o.order_id))
        sells.sort(key=lambda o: (o.price, o.order_id))
        priority = buys + sells
        actual = {a.order.order_id: a.filled_lots for a in result.allocations}
        actual_vec = tuple(actual[o.order_id] for o in priority)

        # 枚举跨组配对矩阵：每个 buy-sell 对的手数，行列和不超过申报手数。
        pairs = [
            (i, j)
            for i, b in enumerate(buys)
            for j, s in enumerate(sells)
            if b.account_group != s.account_group
        ]
        best_vec = None
        # 小规模：每个对的成交量 0..min(lots)，用递归 + 剪枝。
        used_buy = [0] * len(buys)
        used_sell = [0] * len(sells)

        def rec(k, total):
            nonlocal best_vec
            if k == len(pairs):
                if total != result.matched_lots:
                    return
                fills = {}
                for b in buys:
                    fills[b.order_id] = 0
                for s in sells:
                    fills[s.order_id] = 0
                for (i, j), amount in zip(pairs, chosen):
                    fills[buys[i].order_id] += amount
                    fills[sells[j].order_id] += amount
                vec = tuple(fills[o.order_id] for o in priority)
                if best_vec is None or vec > best_vec:
                    best_vec = vec
                return
            i, j = pairs[k]
            max_take = min(buys[i].lots - used_buy[i], sells[j].lots - used_sell[j])
            for amount in range(max_take, -1, -1):
                used_buy[i] += amount
                used_sell[j] += amount
                chosen.append(amount)
                rec(k + 1, total + amount)
                chosen.pop()
                used_buy[i] -= amount
                used_sell[j] -= amount

        chosen = []
        rec(0, 0)
        assert best_vec is not None, "最大可配手数应当可以由穷举达到"
        assert actual_vec == best_vec
