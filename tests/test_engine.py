"""锁引擎规则单元测试（标准库 unittest，无第三方依赖）。

运行：python3 tests/test_engine.py
"""

import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.engine import (  # noqa: E402
    MAX_OPEN_TRANSACTIONS,
    EngineError,
    LockDrill,
    STATUS_ACTIVE,
    STATUS_WAITING,
    STATUS_COMMITTED,
    STATUS_ROLLED_BACK,
)


class EngineRulesTest(unittest.TestCase):
    def setUp(self):
        self.e = LockDrill()

    # -- 经典互锁与建议规则 -------------------------------------------------

    def test_classic_cycle_tie_picks_later_opened(self):
        self.e.load_classic_scenario()
        cycles = self.e.find_cycles()
        self.assertEqual(len(cycles), 1)
        c = cycles[0]
        self.assertEqual(c["nodes"], ["T1", "T2"])
        fp = {tuple(x) for x in c["fingerprint"]}
        self.assertEqual(fp, {("T1", "R2", "T2"), ("T2", "R1", "T1")})
        # 两笔都只改了 1 行 -> 同数选后开的 T2
        self.assertEqual(c["recommended"], "T2")
        self.assertIn("后开", c["recommend_reason"])

    def test_recommend_fewest_changed_rows(self):
        self.e.reset()
        t1 = self.e.open_transaction()
        t2 = self.e.open_transaction()
        # T1 改了两行（R1、R3），持有两把锁
        self.e.modify(t1.tx_id, "R1", 10)
        self.e.modify(t1.tx_id, "R3", 4)
        # T2 只改一行（R2）
        self.e.modify(t2.tx_id, "R2", 5)
        # 构造环：T1 等 R2（T2 持有），T2 等 R1（T1 持有）
        self.e.modify(t1.tx_id, "R2", -1)
        self.e.modify(t2.tx_id, "R1", -2)
        c = self.e.find_cycles()[0]
        self.assertEqual(c["recommended"], "T2")  # 1 行 < T1 的 2 行
        counts = {m["id"]: m["changed_rows"] for m in c["members"]}
        self.assertEqual(counts, {"T1": 2, "T2": 1})

    def test_three_cycle_recommendation(self):
        self.e.reset()
        ids = [self.e.open_transaction().tx_id for _ in range(3)]  # T1 T2 T3
        # 各自先锁一行并改动
        self.e.modify("T1", "R1", 1)
        self.e.modify("T2", "R2", 2)
        self.e.modify("T3", "R3", 3)
        # 环：T1 等 R2(T2)，T2 等 R3(T3)，T3 等 R1(T1)
        self.e.modify("T1", "R2", -1)
        self.e.modify("T2", "R3", -1)
        self.e.modify("T3", "R1", -1)
        cycles = self.e.find_cycles()
        self.assertEqual(len(cycles), 1)
        c = cycles[0]
        self.assertEqual(set(c["nodes"]), {"T1", "T2", "T3"})
        # 各改 1 行，并列 -> 最晚开启 T3
        self.assertEqual(c["recommended"], "T3")

    # -- FIFO ---------------------------------------------------------------

    def test_fifo_grant_order_after_holder_rollback(self):
        self.e.load_fifo_scenario()  # T1 持 R3；T2/T3/T4 依次排队
        snap = self.e.snapshot()
        r3 = next(r for r in snap["rows"] if r["row_id"] == "R3")
        self.assertEqual(r3["lock_owner"], "T1")
        self.assertEqual([q["tx_id"] for q in r3["queue"]], ["T2", "T3", "T4"])

        # T1 回滚 -> 队首 T2 按原顺序接手
        res = self.e.rollback("T1")
        self.assertEqual([g["tx_id"] for g in res["grants"]], ["T2"])
        snap = self.e.snapshot()
        r3 = next(r for r in snap["rows"] if r["row_id"] == "R3")
        self.assertEqual(r3["lock_owner"], "T2")
        self.assertEqual([q["tx_id"] for q in r3["queue"]], ["T3", "T4"])
        t2 = next(t for t in snap["transactions"] if t["id"] == "T2")
        self.assertEqual(t2["status"], STATUS_ACTIVE)
        self.assertEqual(t2["changes"][0]["private_value"], 201)  # 200 + 1

        # 再回滚 T2 -> T3 接手
        self.e.rollback("T2")
        r3 = next(r for r in self.e.snapshot()["rows"] if r["row_id"] == "R3")
        self.assertEqual(r3["lock_owner"], "T3")
        self.assertEqual([q["tx_id"] for q in r3["queue"]], ["T4"])

        # 再回滚 T3 -> T4 接手，队列清空
        self.e.rollback("T3")
        r3 = next(r for r in self.e.snapshot()["rows"] if r["row_id"] == "R3")
        self.assertEqual(r3["lock_owner"], "T4")
        self.assertEqual(r3["queue"], [])

    def test_fifo_multiple_waiters_same_row_holder_commit(self):
        self.e.reset()
        self.e.open_transaction()  # T1
        self.e.open_transaction()  # T2
        self.e.modify("T1", "R4", 10)
        self.e.modify("T2", "R4", 1)   # T2 排队
        self.e.open_transaction()      # T3
        self.e.modify("T3", "R4", 1)   # T3 排队
        self.e.commit("T1")            # 提交释放 -> T2 先接手
        r4 = next(r for r in self.e.snapshot()["rows"] if r["row_id"] == "R4")
        self.assertEqual(r4["lock_owner"], "T2")
        self.assertEqual([q["tx_id"] for q in r4["queue"]], ["T3"])
        # T1 的提交已把 +10 写入公共库存
        self.assertEqual(self.e.inventory["R4"], 60)  # 50 + 10

    # -- 等待事务约束 --------------------------------------------------------

    def test_waiting_tx_only_rollback(self):
        self.e.load_classic_scenario()
        with self.assertRaises(EngineError) as cm:
            self.e.modify("T1", "R3", 1)
        self.assertEqual(cm.exception.code, "tx_waiting")
        with self.assertRaises(EngineError) as cm:
            self.e.commit("T1")
        self.assertEqual(cm.exception.code, "tx_waiting")
        # 回滚是允许的
        res = self.e.rollback("T1")
        self.assertEqual(res["outcome"], "rolled_back")

    def test_max_four_open_transactions(self):
        self.e.reset()
        for _ in range(MAX_OPEN_TRANSACTIONS):
            self.e.open_transaction()
        with self.assertRaises(EngineError) as cm:
            self.e.open_transaction()
        self.assertEqual(cm.exception.code, "max_transactions")
        # 结束一笔后可以再开
        self.e.rollback("T1")
        t5 = self.e.open_transaction()
        self.assertEqual(t5.tx_id, "T5")  # 序号单调，不复用

    def test_closed_tx_cannot_operate(self):
        self.e.reset()
        self.e.open_transaction()
        self.e.modify("T1", "R1", 5)
        self.e.commit("T1")
        with self.assertRaises(EngineError):
            self.e.modify("T1", "R1", 1)
        with self.assertRaises(EngineError):
            self.e.rollback("T1")

    # -- 可见性与提交 / 回滚 -------------------------------------------------

    def test_private_changes_vs_committed_view(self):
        self.e.reset()
        self.e.open_transaction()
        self.e.modify("T1", "R1", 10)
        snap = self.e.snapshot()
        self.assertEqual(snap["inventory"]["R1"], 100)          # 公共仍是已提交值
        t1 = snap["transactions"][0]
        self.assertEqual(t1["changes"][0]["private_value"], 110)
        self.e.rollback("T1")
        self.assertEqual(self.e.inventory["R1"], 100)           # 回滚不动公共库存
        self.assertEqual(self.e.locks["R1"].owner, None)

    def test_commit_applies_all_rows_and_releases_locks(self):
        self.e.reset()
        self.e.open_transaction()
        self.e.modify("T1", "R1", 10)
        self.e.modify("T1", "R2", -5)
        self.e.commit("T1")
        self.assertEqual(self.e.inventory["R1"], 110)
        self.assertEqual(self.e.inventory["R2"], 75)
        self.assertIsNone(self.e.locks["R1"].owner)
        self.assertIsNone(self.e.locks["R2"].owner)
        self.assertEqual(self.e.txs["T1"].status, STATUS_COMMITTED)

    def test_rollback_undoes_all_changes_and_cancels_queue(self):
        self.e.load_classic_scenario()
        # T2 持有 R2 且有 +5 改动，同时在 R1 队列中等待；回滚 T2
        res = self.e.rollback("T2")
        self.assertEqual(res["discarded_changes"], [{"row_id": "R2", "delta": 5}])
        self.assertEqual(res["cancelled_wait"]["row_id"], "R1")
        # 公共库存不变
        self.assertEqual(self.e.inventory["R2"], 80)
        self.assertEqual(self.e.inventory["R1"], 100)
        # R2 释放后 T1 的请求接手
        self.assertEqual(self.e.locks["R2"].owner, "T1")
        # R1 队列中 T2 请求已移除；R1 仍由 T1 持有
        self.assertEqual(list(self.e.locks["R1"].queue), [])
        self.assertEqual(self.e.locks["R1"].owner, "T1")
        self.assertEqual(self.e.txs["T2"].status, STATUS_ROLLED_BACK)

    # -- 建议过期复核 --------------------------------------------------------

    def test_stale_confirm_rejected_and_state_preserved(self):
        self.e.load_classic_scenario()
        fp = self.e.find_cycles()[0]["fingerprint"]
        # 诊断之后、确认之前，环内 T1 被手动回滚 -> 环解除，T2 获得 R1 锁
        self.e.rollback("T1")
        t2_before = self.e.txs["T2"]
        self.assertEqual(t2_before.status, STATUS_ACTIVE)  # 排队的 R1 修改已授予
        changes_before = dict(t2_before.delta_by_row)     # R2 +5, R1 -3
        inv_before = dict(self.e.inventory)

        res = self.e.confirm_recommendation(fp, "T2")
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "cycle_changed")
        # 关键：确认被拒不得回滚 T2，库存与锁保持
        self.assertEqual(self.e.txs["T2"].status, STATUS_ACTIVE)
        self.assertEqual(dict(self.e.txs["T2"].delta_by_row), changes_before)
        self.assertEqual(dict(self.e.inventory), inv_before)
        self.assertEqual(self.e.locks["R1"].owner, "T2")
        self.assertEqual(self.e.locks["R2"].owner, "T2")
        self.assertEqual(self.e.find_cycles(), [])

    def test_outside_cycle_change_does_not_invalidate_confirm(self):
        self.e.load_classic_scenario()
        fp = self.e.find_cycles()[0]["fingerprint"]
        # 环外新增 T3 并改 R3（自由行），不触碰环内边
        self.e.open_transaction()
        self.e.modify("T3", "R3", 7)
        self.assertEqual(len(self.e.find_cycles()), 1)  # 环仍在
        res = self.e.confirm_recommendation(fp, "T2")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["rolled_back"], "T2")
        # T3 不受影响，仍持有 R3
        self.assertEqual(self.e.txs["T3"].status, STATUS_ACTIVE)
        self.assertEqual(self.e.locks["R3"].owner, "T3")

    def test_confirm_tampered_fingerprint_rejected(self):
        self.e.load_classic_scenario()
        fake = [["T1", "R1", "T2"], ["T2", "R2", "T1"]]  # 争用行被篡改
        res = self.e.confirm_recommendation(fake, "T2")
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "cycle_changed")
        self.assertEqual(self.e.txs["T2"].status, STATUS_WAITING)  # 未执行回滚

    # -- 保存点 --------------------------------------------------------------

    def _sp(self, tx_id):
        return self.e.txs[tx_id].savepoints

    def test_savepoint_rollback_keeps_locks_held_at_point(self):
        self.e.reset()
        self.e.open_transaction()                 # T1
        self.e.modify("T1", "R1", 10)             # 100 -> 110，持 R1
        self.e.create_savepoint("T1", "after-r1")
        self.e.modify("T1", "R2", 5)              # 80 -> 85，持 R2
        self.e.modify("T1", "R1", 1)              # 同一行再改：R1 变为 +11
        res = self.e.rollback_to_savepoint("T1", "after-r1")
        self.assertEqual(res["outcome"], "savepoint_rolled_back")
        tx = self.e.txs["T1"]
        self.assertEqual(tx.status, STATUS_ACTIVE)          # 事务继续
        self.assertEqual(tx.delta_by_row, {"R1": 10})       # 设点后的改动全部撤销
        self.assertEqual(set(tx.holds), {"R1"})             # 只保留设点时已持有的锁
        self.assertEqual(res["released_rows"], ["R2"])
        self.assertIsNone(self.e.locks["R2"].owner)
        self.assertEqual(self.e.locks["R1"].owner, "T1")
        # 公共库存从未被这些未提交改动影响
        self.assertEqual(self.e.inventory["R1"], 100)
        self.assertEqual(self.e.inventory["R2"], 80)
        # 再次回退同一保存点（重复回退）是幂等的：无差异、无异常
        again = self.e.rollback_to_savepoint("T1", "after-r1")
        self.assertEqual(again["discarded_changes"], [])
        self.assertEqual(again["released_rows"], [])
        self.assertEqual(tx.delta_by_row, {"R1": 10})

    def test_savepoint_target_kept_later_cleared_and_stale_name_rejected(self):
        self.e.reset()
        self.e.open_transaction()
        self.e.create_savepoint("T1", "s1")
        self.e.modify("T1", "R1", 1)
        self.e.create_savepoint("T1", "s2")
        self.e.modify("T1", "R1", 1)
        self.e.create_savepoint("T1", "s3")
        res = self.e.rollback_to_savepoint("T1", "s2")
        self.assertEqual([sp.name for sp in self._sp("T1")], ["s1", "s2"])
        self.assertEqual(self.e.txs["T1"].delta_by_row, {"R1": 1})
        self.assertEqual(res["restored_changes"], [{"row_id": "R1", "delta": 1}])
        # s3 已被清除：选择它 -> 提示重选，事务 / 队列保持原样
        before = (dict(self.e.txs["T1"].delta_by_row), set(self.e.txs["T1"].holds),
                  self.e.locks["R1"].owner, len(self.e.locks["R1"].queue))
        with self.assertRaises(EngineError) as cm:
            self.e.rollback_to_savepoint("T1", "s3")
        self.assertEqual(cm.exception.code, "savepoint_not_found")
        self.assertIn("重新选择", cm.exception.message)
        after = (dict(self.e.txs["T1"].delta_by_row), set(self.e.txs["T1"].holds),
                 self.e.locks["R1"].owner, len(self.e.locks["R1"].queue))
        self.assertEqual(before, after)

    def test_savepoint_name_unique_per_tx_and_requires_active(self):
        self.e.reset()
        self.e.open_transaction()
        self.e.create_savepoint("T1", "p")
        with self.assertRaises(EngineError) as cm:
            self.e.create_savepoint("T1", "p")
        self.assertEqual(cm.exception.code, "savepoint_exists")
        self.e.create_savepoint("T1", "  p2  ")          # 名称去除首尾空白
        self.assertEqual([sp.name for sp in self._sp("T1")], ["p", "p2"])
        with self.assertRaises(EngineError) as cm:
            self.e.create_savepoint("T1", "   ")
        self.assertEqual(cm.exception.code, "bad_savepoint_name")
        # 另一事务可用同名保存点
        self.e.open_transaction()
        self.e.create_savepoint("T2", "p")
        self.assertEqual([sp.name for sp in self._sp("T2")], ["p"])
        # 等锁时不能新设保存点
        self.e.modify("T1", "R1", 1)
        self.e.modify("T2", "R1", 1)          # T2 排队
        self.assertEqual(self.e.txs["T2"].status, STATUS_WAITING)
        with self.assertRaises(EngineError) as cm:
            self.e.create_savepoint("T2", "while-waiting")
        self.assertEqual(cm.exception.code, "tx_waiting")

    def test_rollback_to_savepoint_while_waiting_cancels_pending(self):
        self.e.load_fifo_scenario()   # T1 持 R3；T2/T3/T4 排队
        # T1 在等锁之外设点后释放（这里直接验证：T2 没有保存点不能回退）
        with self.assertRaises(EngineError) as cm:
            self.e.rollback_to_savepoint("T2", "none")
        self.assertEqual(cm.exception.code, "savepoint_not_found")
        self.assertEqual([q.tx_id for q in self.e.locks["R3"].queue], ["T2", "T3", "T4"])

        # 另一组：T1 持 R4 并设点，T2 设点后改 R4 排队，回退 T2 到保存点 -> 撤销排队
        self.e.reset()
        self.e.open_transaction()  # T1
        self.e.open_transaction()  # T2
        self.e.modify("T1", "R4", 10)
        self.e.create_savepoint("T2", "before-wait")     # T2 设点时未持有任何锁
        self.e.modify("T2", "R4", 3)                     # T2 转为 waiting
        self.assertEqual(self.e.txs["T2"].status, STATUS_WAITING)
        res = self.e.rollback_to_savepoint("T2", "before-wait")
        self.assertEqual(res["outcome"], "savepoint_rolled_back")
        self.assertEqual(res["cancelled_wait"]["row_id"], "R4")
        self.assertEqual(res["grants"], [])              # 没有可交接者
        self.assertEqual(self.e.txs["T2"].status, STATUS_ACTIVE)
        self.assertEqual(self.e.txs["T2"].delta_by_row, {})
        self.assertEqual(list(self.e.locks["R4"].queue), [])
        self.assertEqual(self.e.locks["R4"].owner, "T1")  # T1 的锁原样保留
        self.assertEqual(self.e.txs["T2"].pending, None)

    def test_savepoint_rollback_release_hands_off_queued_request_granted_after_point(self):
        """设点后排队、回退前已获锁的请求：撤销其改动并释放该锁，按原顺序交接。"""
        self.e.reset()
        self.e.open_transaction()   # T1
        self.e.open_transaction()   # T2
        self.e.open_transaction()   # T3
        self.e.create_savepoint("T1", "sp")          # T1 未持锁
        self.e.modify("T1", "R5", 4)                 # T1 持 R5（设点后）
        self.e.modify("T2", "R5", 7)                 # T2 排队
        self.e.modify("T3", "R5", -1)                # T3 排队
        self.e.rollback("T1")                        # T2 接手 R5（已获锁）
        self.assertEqual(self.e.locks["R5"].owner, "T2")
        self.assertEqual(self.e.txs["T2"].delta_by_row, {"R5": 7})

        # T2 拿到锁后不能再退回 T1 的保存点——保存点是事务内的。
        with self.assertRaises(EngineError) as cm:
            self.e.rollback_to_savepoint("T2", "sp")
        self.assertEqual(cm.exception.code, "savepoint_not_found")

        # 关键场景：T2 自己设点（持锁后），再验证设点后获得的锁在回退时释放并交接。
        self.e.reset()
        self.e.open_transaction()   # T1
        self.e.open_transaction()   # T2
        self.e.open_transaction()   # T3
        self.e.modify("T1", "R5", 4)                 # T1 持 R5
        self.e.create_savepoint("T2", "waiting")     # T2 设点
        self.e.modify("T2", "R5", 7)                 # T2 排队
        self.e.modify("T3", "R5", -1)                # T3 排队在 T2 之后
        self.e.rollback("T1")                        # T2 接手 R5，T3 仍排队
        self.assertEqual(self.e.locks["R5"].owner, "T2")
        # T2 在设点后获得 R5；回退到保存点应撤销 +7、释放 R5，并把锁交给 T3
        res = self.e.rollback_to_savepoint("T2", "waiting")
        self.assertEqual(res["released_rows"], ["R5"])
        self.assertEqual([g["tx_id"] for g in res["grants"]], ["T3"])
        self.assertEqual(self.e.locks["R5"].owner, "T3")
        self.assertEqual(self.e.txs["T3"].delta_by_row, {"R5": -1})
        self.assertEqual(self.e.txs["T2"].delta_by_row, {})
        self.assertEqual(self.e.txs["T2"].status, STATUS_ACTIVE)
        self.assertEqual(self.e.inventory["R5"], 30)   # 公共值始终未变

    def test_savepoint_restore_records_do_not_grow_with_repeated_edits(self):
        self.e.reset()
        self.e.open_transaction()
        self.e.modify("T1", "R1", 10)             # 先改一行并持锁
        self.e.create_savepoint("T1", "sp")
        sizes = []
        for i in range(200):
            self.e.modify("T1", "R1", 1 if i % 2 == 0 else -1)
            if i in (1, 5, 50, 199):
                sp = self._sp("T1")[0]
                pub = self.e.snapshot()["transactions"][0]["savepoints"][0]
                sizes.append((len(sp.delta_by_row), len(sp.holds),
                              len(pub["delta_by_row"]), pub["records"]))
        # 无论改了多少步，恢复记录都只有 R1 这一行 + 该行锁，不随步数增长
        self.assertTrue(all(s == (1, 1, 1, 2) for s in sizes), sizes)
        self.assertEqual(self.e.txs["T1"].change_steps, 201)
        res = self.e.rollback_to_savepoint("T1", "sp")
        self.assertEqual(self.e.txs["T1"].delta_by_row, {"R1": 10})
        self.assertEqual(self.e.txs["T1"].holds, {"R1"})
        self.assertEqual(res["released_rows"], [])

    def test_savepoint_cleared_on_commit_and_rollback(self):
        self.e.reset()
        self.e.open_transaction()
        self.e.create_savepoint("T1", "sp")
        self.e.modify("T1", "R1", 2)
        self.e.commit("T1")
        self.assertEqual(self.e.txs["T1"].savepoints, [])
        with self.assertRaises(EngineError):
            self.e.rollback_to_savepoint("T1", "sp")
        self.e.reset()
        self.e.open_transaction()
        self.e.create_savepoint("T1", "sp")
        self.e.rollback("T1")
        self.assertEqual(self.e.txs["T1"].savepoints, [])

    def test_savepoint_after_rollback_isolated_from_diagnosis_counts(self):
        """回退后，死锁诊断按回退后留下的改动与等待关系计算。"""
        self.e.reset()
        self.e.open_transaction()  # T1
        self.e.open_transaction()  # T2
        self.e.modify("T1", "R3", 4)              # T1 改 1 行（R3）
        self.e.create_savepoint("T1", "only-r3")
        self.e.modify("T1", "R1", 10)             # 设点后：T1 改 2 行
        self.e.modify("T2", "R2", 5)
        self.e.modify("T1", "R2", -1)             # T1 等 R2
        self.e.modify("T2", "R1", -2)             # T2 等 R1 -> 成环
        c = self.e.find_cycles()[0]
        self.assertEqual({m["id"]: m["changed_rows"] for m in c["members"]}, {"T1": 2, "T2": 1})
        self.assertEqual(c["recommended"], "T2")   # T1 改 2 行 > T2 改 1 行

        # T1 等锁中回退到 "only-r3"：撤销排队请求与 R1 改动，保留 R3 与 R3 锁
        res = self.e.rollback_to_savepoint("T1", "only-r3")
        self.assertEqual(res["cancelled_wait"]["row_id"], "R2")
        self.assertEqual(self.e.txs["T1"].status, STATUS_ACTIVE)
        self.assertEqual(self.e.txs["T1"].holds, {"R3"})
        self.assertEqual(self.e.txs["T1"].delta_by_row, {"R3": 4})
        # 设点后获得的 R1 锁被释放，排队等 R1 的 T2 按原顺序接手（交接完成）
        self.assertEqual([(g["tx_id"], g["row_id"]) for g in res["grants"]], [("T2", "R1")])
        self.assertEqual(self.e.locks["R1"].owner, "T2")
        self.assertEqual(self.e.txs["T2"].status, STATUS_ACTIVE)
        self.assertEqual(self.e.txs["T2"].delta_by_row, {"R2": 5, "R1": -2})
        # 环因 T1 取消等待而解除；等待关系与改动统计都来自回退后的状态
        self.assertEqual(self.e.find_cycles(), [])
        self.assertEqual(self.e.wait_edges(), [])
        t1 = self.e.snapshot()["transactions"][0]
        self.assertEqual((t1["changed_rows"], t1["change_steps"]), (1, 1))
        # 之后 T1 整体回滚：T2 已不再排队，锁归属与改动不受影响
        res = self.e.rollback("T1")
        self.assertEqual(res["grants"], [])
        self.assertEqual(self.e.locks["R1"].owner, "T2")
        self.assertEqual(self.e.txs["T2"].delta_by_row, {"R2": 5, "R1": -2})

    # -- 并发烟测 ------------------------------------------------------------

    def test_concurrent_modify_lock_integrity(self):
        self.e.reset()
        for _ in range(4):
            self.e.open_transaction()

        def worker(tx_id, row_id, delta):
            for _ in range(20):
                try:
                    self.e.modify(tx_id, row_id, delta)
                except EngineError:
                    pass

        threads = [
            threading.Thread(target=worker, args=("T1", "R1", 1)),
            threading.Thread(target=worker, args=("T2", "R1", 1)),
            threading.Thread(target=worker, args=("T3", "R2", -1)),
            threading.Thread(target=worker, args=("T4", "R2", -1)),
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        snap = self.e.snapshot()
        # 不变量：每行锁要么空闲要么唯一持有；队列中请求不重复、不丢失归属
        for r in snap["rows"]:
            owners = {q["tx_id"] for q in r["queue"]}
            self.assertEqual(len(owners), len(r["queue"]))
            if r["lock_owner"]:
                self.assertNotIn(r["lock_owner"], owners)
        # 所有事务最终状态合法
        for t in snap["transactions"]:
            self.assertIn(t["status"], (STATUS_ACTIVE, STATUS_WAITING, STATUS_COMMITTED, STATUS_ROLLED_BACK))


if __name__ == "__main__":
    unittest.main(verbosity=2)
