"""逐笔交收演练核心逻辑（不依赖 Flask，便于独立测试）。

一次演练冻结某轮集合竞价的开盘价与 1~12 笔配对成交，清算员按账户组
录入初始可用资金与持仓（非负整数，持仓以手计），然后逐笔交收。

交收规则：
1. 每笔成交一次交清，款额 = 开盘价 × 手数；
2. 买方资金足够、卖方持仓足够时，同时更新双方账面：
   买方扣款、增券；卖方扣券、增款；到账的款和券可用于下一笔；
3. 建议顺序为“累计可交收手数最多”的排列：贪心选取当前可交收的成交，
   手数并列时按原成交序号的字典序（从首笔开始比较，取第一个不同处
   序号较小的顺序）；
4. 按建议顺序仍交收不了的成交单独列出。
"""

from __future__ import annotations

from dataclasses import dataclass, field

MAX_TRADES = 12
MAX_INT_DIGITS = 9


@dataclass(frozen=True)
class SettlementTrade:
    """一笔待交收的配对成交。seq 为原成交序号，从 1 开始。"""

    seq: int
    buyer: str
    seller: str
    lots: int
    buy_order_id: int = 0
    sell_order_id: int = 0

    @property
    def groups(self) -> tuple[str, str]:
        return self.buyer, self.seller


@dataclass
class DrillState:
    """演练的可变账面与进度。"""

    opening_price: int
    trades: tuple[SettlementTrade, ...]
    cash: dict[str, int]
    positions: dict[str, int]
    settled_seqs: list[int] = field(default_factory=list)
    logs: list[dict] = field(default_factory=list)

    def trade_by_seq(self, seq: int) -> SettlementTrade:
        return self._trade_index[seq]

    def __post_init__(self) -> None:
        self._trade_index = {trade.seq: trade for trade in self.trades}

    def amount_of(self, trade: SettlementTrade) -> int:
        return self.opening_price * trade.lots

    def can_settle(self, trade: SettlementTrade) -> bool:
        """当前账面下，该笔能否一次交清。"""
        amount = self.amount_of(trade)
        return (
            self.cash.get(trade.buyer, 0) >= amount
            and self.positions.get(trade.seller, 0) >= trade.lots
        )

    def settle(self, trade: SettlementTrade) -> None:
        """执行一笔交收，调用方应先用 can_settle 校验。"""
        amount = self.amount_of(trade)
        if self.cash.get(trade.buyer, 0) < amount:
            raise ValueError("买方可用资金不足")
        if self.positions.get(trade.seller, 0) < trade.lots:
            raise ValueError("卖方持仓不足")
        self.cash[trade.buyer] = self.cash.get(trade.buyer, 0) - amount
        self.cash[trade.seller] = self.cash.get(trade.seller, 0) + amount
        self.positions[trade.buyer] = (
            self.positions.get(trade.buyer, 0) + trade.lots
        )
        self.positions[trade.seller] = (
            self.positions.get(trade.seller, 0) - trade.lots
        )
        self.settled_seqs.append(trade.seq)
        self.logs.append(
            {
                "kind": "settle",
                "seq": trade.seq,
                "buyer": trade.buyer,
                "seller": trade.seller,
                "lots": trade.lots,
                "amount": amount,
            }
        )

    def supplement(self, group: str, cash_delta: int, lots_delta: int) -> None:
        """补款/补券：只增不减，均为非负整数（允许其中一项为 0）。"""
        if cash_delta < 0 or lots_delta < 0:
            raise ValueError("补记数额必须为非负整数")
        if cash_delta == 0 and lots_delta == 0:
            raise ValueError("补款与补券至少填写一项")
        self.cash[group] = self.cash.get(group, 0) + cash_delta
        self.positions[group] = self.positions.get(group, 0) + lots_delta
        self.logs.append(
            {
                "kind": "supplement",
                "group": group,
                "cash_delta": cash_delta,
                "lots_delta": lots_delta,
            }
        )

    def pending_trades(self) -> list[SettlementTrade]:
        done = set(self.settled_seqs)
        return [trade for trade in self.trades if trade.seq not in done]

    def recommendation(self) -> tuple[list[SettlementTrade], list[SettlementTrade]]:
        """计算建议交收顺序与按此顺序仍交收不了的成交。

        贪心：每一步在“当前账面可一次交清”的未交收成交中，先手数最大、
        手数并列取原序号最小者；到账的款券进入账面后继续。不可交收的
        成交在建议序列走完后仍留在剩余集合中。
        """
        cash = dict(self.cash)
        positions = dict(self.positions)
        remaining = {trade.seq: trade for trade in self.pending_trades()}
        ordered: list[SettlementTrade] = []

        while remaining:
            feasible = [
                trade
                for trade in remaining.values()
                if cash.get(trade.buyer, 0) >= self.opening_price * trade.lots
                and positions.get(trade.seller, 0) >= trade.lots
            ]
            if not feasible:
                break
            chosen = min(feasible, key=lambda t: (-t.lots, t.seq))
            amount = self.opening_price * chosen.lots
            cash[chosen.buyer] = cash.get(chosen.buyer, 0) - amount
            cash[chosen.seller] = cash.get(chosen.seller, 0) + amount
            positions[chosen.buyer] = positions.get(chosen.buyer, 0) + chosen.lots
            positions[chosen.seller] = (
                positions.get(chosen.seller, 0) - chosen.lots
            )
            ordered.append(chosen)
            del remaining[chosen.seq]

        blocked = sorted(remaining.values(), key=lambda t: t.seq)
        return ordered, blocked

    def next_recommended_seq(self) -> int | None:
        ordered, _ = self.recommendation()
        return ordered[0].seq if ordered else None

    def group_rows(self) -> list[dict]:
        groups = sorted(
            {group for trade in self.trades for group in trade.groups}
        )
        return [
            {
                "group": group,
                "cash": self.cash.get(group, 0),
                "positions": self.positions.get(group, 0),
            }
            for group in groups
        ]


def build_initial_state(
    opening_price: int,
    trades: list[SettlementTrade],
    cash: dict[str, int],
    positions: dict[str, int],
) -> DrillState:
    """根据开盘价、成交与各账户组初始账面构造演练状态。"""
    if not 1 <= len(trades) <= MAX_TRADES:
        raise ValueError(f"交收演练仅支持 1~{MAX_TRADES} 笔配对成交")
    if opening_price <= 0:
        raise ValueError("开盘价必须为正整数")
    seqs = [trade.seq for trade in trades]
    if sorted(seqs) != list(range(1, len(trades) + 1)):
        raise ValueError("成交序号必须从 1 开始连续编号")
    groups = {group for trade in trades for group in trade.groups}
    missing_cash = sorted(groups - set(cash))
    missing_pos = sorted(groups - set(positions))
    if missing_cash or missing_pos:
        raise ValueError("每个涉及的账户组都必须填写初始资金与持仓")
    for group in groups:
        if cash[group] < 0 or positions[group] < 0:
            raise ValueError("资金与持仓必须为非负整数")
    return DrillState(
        opening_price=opening_price,
        trades=tuple(trades),
        cash={group: cash[group] for group in groups},
        positions={group: positions[group] for group in groups},
    )
