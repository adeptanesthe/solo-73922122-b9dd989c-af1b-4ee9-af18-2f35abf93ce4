"""集合竞价试算核心逻辑。

本模块只负责业务计算，不依赖 Flask，便于单独测试。

关键规则：
1. 开盘价从所有申报价中选取；
2. 买价 >= 开盘价、卖价 <= 开盘价的单才可参与；
3. 成交双方的账户组必须不同；
4. 取可配手数最多的价格，并列时取离昨收最近的价格，再并列取低价；
5. 如果所有价格都配不出一手，则无开盘成交，所有单余量保持原申报手数；
6. 定价后保持最大可配手数不变，按“先买单、后卖单；买价高优先、
   卖价低优先；同价按录入先后”的次序，逐张单做字典序最大化成交。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence


BUY = "buy"
SELL = "sell"
SIDE_LABELS = {BUY: "买", SELL: "卖"}


@dataclass(frozen=True)
class Order:
    """一笔限价申报。order_id 按录入先后从 1 开始编号。"""

    order_id: int
    side: str
    account_group: str
    price: int
    lots: int

    @property
    def side_label(self) -> str:
        return SIDE_LABELS[self.side]


@dataclass(frozen=True)
class Trade:
    """一笔买卖配对成交。"""

    buy_order_id: int
    sell_order_id: int
    lots: int


@dataclass(frozen=True)
class OrderAllocation:
    """某笔申报的成交与余量。"""

    order: Order
    filled_lots: int

    @property
    def remaining_lots(self) -> int:
        return self.order.lots - self.filled_lots


@dataclass(frozen=True)
class PriceCandidate:
    """某个候选申报价的可配手数，用于展示定价依据。"""

    price: int
    matchable_lots: int
    distance_to_prev_close: int
    selected: bool = False


@dataclass(frozen=True)
class AuctionResult:
    prev_close: int
    opening_price: int | None
    matched_lots: int
    trades: tuple[Trade, ...]
    allocations: tuple[OrderAllocation, ...]
    candidates: tuple[PriceCandidate, ...]
    no_trade: bool


class _Edge:
    __slots__ = ("to", "rev", "cap")

    def __init__(self, to: int, rev: int, cap: int) -> None:
        self.to = to
        self.rev = rev
        self.cap = cap


def _add_edge(graph: list[list[_Edge]], u: int, v: int, cap: int) -> int:
    """添加有向边，返回正向边在 graph[u] 中的下标。"""
    forward_index = len(graph[u])
    graph[u].append(_Edge(v, len(graph[v]), cap))
    graph[v].append(_Edge(u, forward_index, 0))
    return forward_index


def _max_flow(graph: list[list[_Edge]], source: int, sink: int) -> int:
    """Dinic 最大流。"""
    n = len(graph)
    if source == sink:
        return 0

    total = 0
    while True:
        level = [-1] * n
        level[source] = 0
        queue = [source]
        for u in queue:
            for edge in graph[u]:
                if edge.cap > 0 and level[edge.to] < 0:
                    level[edge.to] = level[u] + 1
                    queue.append(edge.to)
        if level[sink] < 0:
            return total

        next_edge = [0] * n

        def send(u: int, pushed: int) -> int:
            if u == sink:
                return pushed
            while next_edge[u] < len(graph[u]):
                edge = graph[u][next_edge[u]]
                if edge.cap > 0 and level[edge.to] == level[u] + 1:
                    amount = send(edge.to, min(pushed, edge.cap))
                    if amount:
                        edge.cap -= amount
                        graph[edge.to][edge.rev].cap += amount
                        return amount
                next_edge[u] += 1
            return 0

        while True:
            pushed = send(source, 10**100)
            if not pushed:
                break
            total += pushed


def _eligible_orders(
    orders: Sequence[Order], price: int
) -> tuple[list[Order], list[Order]]:
    buys = [o for o in orders if o.side == BUY and o.price >= price]
    sells = [o for o in orders if o.side == SELL and o.price <= price]
    return buys, sells


def _build_match_graph(
    buys: Sequence[Order],
    sells: Sequence[Order],
    lot_caps: dict[int, int],
    total_lots: int,
) -> tuple[list[list[_Edge]], int, int, list[tuple[Order, Order, int, int]]]:
    """构造订单级撮合网络：源点 -> 买单 -> 卖单 -> 汇点。

    lot_caps 给出每张可参与单的成交上限（容量）。只有不同账户组之间连边。
    返回 graph、source、sink 以及跨边定位信息 (买, 卖, 所在节点, 边下标)。
    """
    source = 0
    buy_offset = 1
    sell_offset = buy_offset + len(buys)
    sink = sell_offset + len(sells)
    graph: list[list[_Edge]] = [[] for _ in range(sink + 1)]

    for i, order in enumerate(buys):
        cap = lot_caps.get(order.order_id, 0)
        if cap > 0:
            _add_edge(graph, source, buy_offset + i, cap)

    for j, order in enumerate(sells):
        cap = lot_caps.get(order.order_id, 0)
        if cap > 0:
            _add_edge(graph, sell_offset + j, sink, cap)

    infinite = total_lots + 1
    cross_edges: list[tuple[Order, Order, int, int]] = []
    for i, buy in enumerate(buys):
        if lot_caps.get(buy.order_id, 0) <= 0:
            continue
        for j, sell in enumerate(sells):
            if lot_caps.get(sell.order_id, 0) <= 0:
                continue
            if buy.account_group == sell.account_group:
                continue
            index = _add_edge(
                graph, buy_offset + i, sell_offset + j, infinite
            )
            cross_edges.append((buy, sell, buy_offset + i, index))

    return graph, source, sink, cross_edges


def matchable_lots(orders: Sequence[Order], price: int) -> int:
    """在给定价格上，考虑账户组隔离后的最大可配手数。"""
    buys, sells = _eligible_orders(orders, price)
    if not buys or not sells:
        return 0
    total_lots = sum(o.lots for o in orders)
    caps = {o.order_id: o.lots for o in buys + sells}
    graph, source, sink, _ = _build_match_graph(buys, sells, caps, total_lots)
    return _max_flow(graph, source, sink)


def _priority_order(orders: Iterable[Order]) -> list[Order]:
    """先买单后卖单；买价从高到低、卖价从低到高；同价按录入先后。"""
    buys = sorted(
        (o for o in orders if o.side == BUY),
        key=lambda o: (-o.price, o.order_id),
    )
    sells = sorted(
        (o for o in orders if o.side == SELL),
        key=lambda o: (o.price, o.order_id),
    )
    return buys + sells


def _feasible_with_lower_bounds(
    orders: Sequence[Order],
    price: int,
    total_lots: int,
    lower: dict[int, int],
    upper: dict[int, int],
) -> bool:
    """判断是否存在总成交恰为 total_lots 且满足各单上下界的撮合方案。

    用带上下界的可行环流判定：加入“汇点 -> 源点”容量恰为 total_lots 的边，
    把指定总量变成环流约束。跨账户组边按规则只连不同组。
    """
    buys, sells = _eligible_orders(orders, price)
    if not buys or not sells:
        return total_lots == 0

    source = 0
    buy_offset = 1
    sell_offset = buy_offset + len(buys)
    sink = sell_offset + len(sells)
    super_source = sink + 1
    super_sink = sink + 2
    n = super_sink + 1

    edges: list[tuple[int, int, int, int]] = []  # (u, v, low, high)
    infinite = total_lots + 1

    for i, order in enumerate(buys):
        low = lower.get(order.order_id, 0)
        high = upper.get(order.order_id, order.lots)
        if low > high:
            return False
        edges.append((source, buy_offset + i, low, high))

    for j, order in enumerate(sells):
        low = lower.get(order.order_id, 0)
        high = upper.get(order.order_id, order.lots)
        if low > high:
            return False
        edges.append((sell_offset + j, sink, low, high))

    for i, buy in enumerate(buys):
        if upper.get(buy.order_id, buy.lots) <= 0:
            continue
        for j, sell in enumerate(sells):
            if upper.get(sell.order_id, sell.lots) <= 0:
                continue
            if buy.account_group == sell.account_group:
                continue
            edges.append((buy_offset + i, sell_offset + j, 0, infinite))

    # 总量约束：汇点 -> 源点的流量必须恰为 total_lots。
    edges.append((sink, source, total_lots, total_lots))

    balance = [0] * n
    graph: list[list[_Edge]] = [[] for _ in range(n)]
    for u, v, low, high in edges:
        if high > low:
            _add_edge(graph, u, v, high - low)
        balance[v] += low
        balance[u] -= low

    required = 0
    for node, value in enumerate(balance):
        # balance = 下界流入 - 下界流出。残量流 g 需满足
        # 净流出 g = balance，故 balance>0 时由超级源点补入、经残量边排出；
        # balance<0 时经残量边流入后由超级汇点吸走。
        if value > 0:
            _add_edge(graph, super_source, node, value)
            required += value
        elif value < 0:
            _add_edge(graph, node, super_sink, -value)

    return _max_flow(graph, super_source, super_sink) == required


def _lexicographic_fills(
    orders: Sequence[Order], price: int, total_lots: int
) -> dict[int, int]:
    """按优先级逐单最大化成交手数，前面的成交手数随后固定不变。"""
    priority = _priority_order(orders)
    eligible_ids = {
        o.order_id for o in orders if o.side == BUY and o.price >= price
    } | {o.order_id for o in orders if o.side == SELL and o.price <= price}

    fills: dict[int, int] = {o.order_id: 0 for o in orders}
    fixed: dict[int, int] = {}

    for order in priority:
        if order.order_id not in eligible_ids:
            fixed[order.order_id] = 0
            continue

        low, high = 0, order.lots
        while low < high:
            mid = (low + high + 1) // 2
            lower = dict(fixed)
            lower[order.order_id] = mid
            # 前面的单已定手数同时作为上界，保证后续求解不会改动它们。
            if _feasible_with_lower_bounds(
                orders, price, total_lots, lower, fixed
            ):
                low = mid
            else:
                high = mid - 1

        fills[order.order_id] = low
        fixed[order.order_id] = low

    return fills


def _remaining_feasible(
    buys: Sequence[Order],
    sells: Sequence[Order],
    remaining: dict[int, int],
) -> bool:
    """给定各单剩余待配手数，判断能否全部配完（账户组隔离）。"""
    target = sum(remaining.get(o.order_id, 0) for o in buys)
    if target == 0:
        return True
    total_lots = sum(remaining.values())
    caps = {
        o.order_id: remaining.get(o.order_id, 0) for o in buys + sells
    }
    graph, source, sink, _ = _build_match_graph(buys, sells, caps, total_lots)
    return _max_flow(graph, source, sink) == target


def _pair_trades(
    orders: Sequence[Order], price: int, fills: dict[int, int], total_lots: int
) -> list[Trade]:
    """在已定成交手数上给出买卖配对。

    配对不改变各单成交手数，但为了让结果可复核，这里同样按优先级
    依次配对：对每张买单，按卖单优先级尽量先与靠前的卖单成交，
    并在每次确定配对数时检查剩余部分仍可配完。
    """
    buys, sells = _eligible_orders(orders, price)
    priority = _priority_order(orders)
    position = {o.order_id: i for i, o in enumerate(priority)}
    buy_priority = [o for o in priority if o.side == BUY]
    sell_priority = [o for o in priority if o.side == SELL]

    buy_left = {o.order_id: fills.get(o.order_id, 0) for o in buys}
    sell_left = {o.order_id: fills.get(o.order_id, 0) for o in sells}

    def remaining_snapshot() -> dict[int, int]:
        snapshot = dict(buy_left)
        snapshot.update(sell_left)
        return snapshot

    trades: list[Trade] = []
    for buy in buy_priority:
        for sell in sell_priority:
            if buy_left.get(buy.order_id, 0) <= 0:
                break
            if sell_left.get(sell.order_id, 0) <= 0:
                continue
            if buy.account_group == sell.account_group:
                continue
            cap = min(buy_left[buy.order_id], sell_left[sell.order_id])
            low, high = 0, cap
            while low < high:
                mid = (low + high + 1) // 2
                buy_left[buy.order_id] -= mid
                sell_left[sell.order_id] -= mid
                ok = _remaining_feasible(buys, sells, remaining_snapshot())
                buy_left[buy.order_id] += mid
                sell_left[sell.order_id] += mid
                if ok:
                    low = mid
                else:
                    high = mid - 1
            if low:
                buy_left[buy.order_id] -= low
                sell_left[sell.order_id] -= low
                trades.append(Trade(buy.order_id, sell.order_id, low))

    if any(buy_left.values()) or any(sell_left.values()):
        raise RuntimeError("成交分配不平衡")

    trades.sort(
        key=lambda t: (
            position[t.buy_order_id],
            position[t.sell_order_id],
        )
    )
    if sum(t.lots for t in trades) != total_lots:
        raise RuntimeError("配对成交合计与最大成交量不一致")
    return trades


def run_auction(prev_close: int, orders: Sequence[Order]) -> AuctionResult:
    """执行完整试算。订单的 order_id 应为 1..n 且按录入先后排列。"""
    if not orders:
        raise ValueError("至少需要一笔申报")
    if prev_close <= 0:
        raise ValueError("昨收价必须为正整数")

    prices = sorted({o.price for o in orders})
    raw_candidates = [
        (price, matchable_lots(orders, price)) for price in prices
    ]
    best_price, best_lots = min(
        raw_candidates,
        key=lambda item: (
            -item[1],
            abs(item[0] - prev_close),
            item[0],
        ),
    )

    candidates = tuple(
        PriceCandidate(
            price=price,
            matchable_lots=lots,
            distance_to_prev_close=abs(price - prev_close),
            selected=(best_lots > 0 and price == best_price),
        )
        for price, lots in raw_candidates
    )

    if best_lots <= 0:
        allocations = tuple(
            OrderAllocation(order=o, filled_lots=0) for o in orders
        )
        return AuctionResult(
            prev_close=prev_close,
            opening_price=None,
            matched_lots=0,
            trades=(),
            allocations=allocations,
            candidates=candidates,
            no_trade=True,
        )

    fills = _lexicographic_fills(orders, best_price, best_lots)
    trades = _pair_trades(orders, best_price, fills, best_lots)
    allocations = tuple(
        OrderAllocation(order=o, filled_lots=fills[o.order_id]) for o in orders
    )
    return AuctionResult(
        prev_close=prev_close,
        opening_price=best_price,
        matched_lots=best_lots,
        trades=tuple(trades),
        allocations=allocations,
        candidates=candidates,
        no_trade=False,
    )
