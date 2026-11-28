"""settlement.py 逐笔交收演练核心逻辑测试（unittest，不依赖 Flask）。"""

import unittest

from settlement import (
    MAX_TRADES,
    DrillState,
    SettlementTrade,
    build_initial_state,
)


def make_trades(specs):
    """specs: [(seq, buyer, seller, lots), ...]"""
    return [
        SettlementTrade(seq=seq, buyer=buyer, seller=seller, lots=lots)
        for seq, buyer, seller, lots in specs
    ]


def make_state(price, specs, cash, positions):
    return build_initial_state(
        price, make_trades(specs), dict(cash), dict(positions)
    )


class RecommendationTests(unittest.TestCase):
    def test_basic_chain_uses_incoming_cash_and_lots(self):
        # 开盘价 10：
        # 1: B<-A 2 手，需款 20；A 有券 2。
        # 2: A<-C 1 手，需款 10；A 初始 0 款，须等第 1 笔回款 20。
        trades = make_trades(
            [
                (1, "B", "A", 2),
                (2, "A", "C", 1),
            ]
        )
        state = build_initial_state(
            10,
            trades,
            cash={"A": 0, "B": 20, "C": 0},
            positions={"A": 2, "B": 0, "C": 1},
        )
        ordered, blocked = state.recommendation()
        self.assertEqual([t.seq for t in ordered], [1, 2])
        self.assertEqual(blocked, [])

    def test_prefers_larger_lots_first(self):
        # 两笔都可交收，先手数大的。
        trades = make_trades(
            [
                (1, "B", "A", 1),
                (2, "B", "A", 3),
            ]
        )
        state = build_initial_state(
            10,
            trades,
            cash={"A": 0, "B": 100},
            positions={"A": 4, "B": 0},
        )
        ordered, blocked = state.recommendation()
        self.assertEqual([t.lots for t in ordered], [3, 1])
        self.assertEqual([t.seq for t in ordered], [2, 1])

    def test_lot_tie_break_prefers_earlier_seq_lexicographically(self):
        # 手数并列：从首笔开始比原序号，取第一个不同处序号较小者。
        trades = make_trades(
            [
                (1, "B", "A", 2),
                (2, "B", "A", 2),
                (3, "B", "A", 2),
            ]
        )
        state = build_initial_state(
            10,
            trades,
            cash={"A": 0, "B": 100},
            positions={"A": 6, "B": 0},
        )
        ordered, _ = state.recommendation()
        self.assertEqual([t.seq for t in ordered], [1, 2, 3])

    def test_blocked_trades_listed_and_recoverable_after_supplement(self):
        # B 只有 10 元，第 1 笔需 20 元，全部受阻。
        trades = make_trades([(1, "B", "A", 2)])
        state = build_initial_state(
            10, trades, cash={"A": 0, "B": 10}, positions={"A": 2, "B": 0}
        )
        ordered, blocked = state.recommendation()
        self.assertEqual(ordered, [])
        self.assertEqual([t.seq for t in blocked], [1])

        state.supplement("B", 10, 0)
        ordered, blocked = state.recommendation()
        self.assertEqual([t.seq for t in ordered], [1])
        self.assertEqual(blocked, [])

    def test_seller_short_position_blocks_until_supplement(self):
        trades = make_trades([(1, "B", "A", 3)])
        state = build_initial_state(
            10, trades, cash={"A": 0, "B": 30}, positions={"A": 1, "B": 0}
        )
        ordered, blocked = state.recommendation()
        self.assertEqual(ordered, [])
        self.assertEqual(len(blocked), 1)
        state.supplement("A", 0, 2)
        ordered, blocked = state.recommendation()
        self.assertEqual([t.seq for t in ordered], [1])
        self.assertEqual(blocked, [])

    def test_settle_updates_both_books_atomically(self):
        trades = make_trades([(1, "B", "A", 2)])
        state = build_initial_state(
            10, trades, cash={"A": 5, "B": 20}, positions={"A": 2, "B": 0}
        )
        state.settle(trades[0])
        # 买方 B：扣款 20，增券 2；卖方 A：扣券 2，增款 20。
        self.assertEqual(state.cash["B"], 0)
        self.assertEqual(state.positions["B"], 2)
        self.assertEqual(state.cash["A"], 25)
        self.assertEqual(state.positions["A"], 0)
        self.assertEqual(state.settled_seqs, [1])

    def test_settle_refuses_when_funds_or_lots_insufficient(self):
        trades = make_trades([(1, "B", "A", 2)])
        state = build_initial_state(
            10, trades, cash={"A": 0, "B": 19}, positions={"A": 2, "B": 0}
        )
        with self.assertRaises(ValueError):
            state.settle(trades[0])
        state2 = build_initial_state(
            10, trades, cash={"A": 0, "B": 20}, positions={"A": 1, "B": 0}
        )
        with self.assertRaises(ValueError):
            state2.settle(trades[0])

    def test_rerank_after_each_confirmation_keeps_settled(self):
        # 第 1 笔交收后 A 获款，可作为买方交收第 2 笔；排序每次重算。
        trades = make_trades(
            [
                (1, "B", "A", 1),   # 10 元
                (2, "A", "C", 1),   # 10 元，A 初始 0 款
                (3, "D", "C", 2),   # 20 元，D 款足，C 券足
            ]
        )
        state = build_initial_state(
            10,
            trades,
            cash={"A": 0, "B": 10, "C": 0, "D": 20},
            positions={"A": 1, "B": 0, "C": 3, "D": 0},
        )
        # 初始：可交收 1（1 手）与 3（2 手），大手优先 => 3，然后 1，再 2。
        ordered, _ = state.recommendation()
        self.assertEqual([t.seq for t in ordered], [3, 1, 2])

        state.settle(trades[2])  # 确认第 3 笔
        ordered, _ = state.recommendation()
        self.assertEqual([t.seq for t in ordered], [1, 2])
        self.assertEqual(state.settled_seqs, [3])

        state.settle(trades[0])  # 确认第 1 笔，A 回款 10
        ordered, _ = state.recommendation()
        self.assertEqual([t.seq for t in ordered], [2])

    def test_supplement_validation(self):
        trades = make_trades([(1, "B", "A", 1)])
        state = build_initial_state(
            10, trades, cash={"A": 0, "B": 10}, positions={"A": 1, "B": 0}
        )
        with self.assertRaises(ValueError):
            state.supplement("B", 0, 0)
        with self.assertRaises(ValueError):
            state.supplement("B", -1, 0)
        state.supplement("B", 5, 2)
        self.assertEqual(state.cash["B"], 15)
        self.assertEqual(state.positions["B"], 2)


class BuildStateTests(unittest.TestCase):
    def test_rejects_wrong_trade_count(self):
        with self.assertRaises(ValueError):
            build_initial_state(10, [], {}, {})
        too_many = make_trades(
            [(i, "B", "A", 1) for i in range(1, MAX_TRADES + 2)]
        )
        with self.assertRaises(ValueError):
            build_initial_state(
                10,
                too_many,
                cash={"A": 0, "B": 10**9},
                positions={"A": MAX_TRADES + 1, "B": 0},
            )

    def test_rejects_missing_group_books(self):
        trades = make_trades([(1, "B", "A", 1)])
        with self.assertRaises(ValueError):
            build_initial_state(
                10, trades, cash={"B": 10}, positions={"A": 1, "B": 0}
            )
        with self.assertRaises(ValueError):
            build_initial_state(
                10, trades, cash={"A": 0, "B": 10}, positions={"B": 0}
            )

    def test_rejects_negative_books(self):
        trades = make_trades([(1, "B", "A", 1)])
        with self.assertRaises(ValueError):
            build_initial_state(
                10,
                trades,
                cash={"A": 0, "B": -1},
                positions={"A": 1, "B": 0},
            )

    def test_zero_initial_books_allowed(self):
        trades = make_trades([(1, "B", "A", 1)])
        state = build_initial_state(
            10, trades, cash={"A": 0, "B": 0}, positions={"A": 0, "B": 0}
        )
        ordered, blocked = state.recommendation()
        self.assertEqual(ordered, [])
        self.assertEqual(len(blocked), 1)

    def test_group_rows_sorted(self):
        trades = make_trades([(1, "C", "A", 1), (2, "B", "C", 1)])
        state = build_initial_state(
            10,
            trades,
            cash={"A": 0, "B": 5, "C": 7},
            positions={"A": 1, "B": 0, "C": 1},
        )
        self.assertEqual([row["group"] for row in state.group_rows()], ["A", "B", "C"])


if __name__ == "__main__":
    unittest.main()
