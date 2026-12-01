"""保存点（savepoint）端到端试跑：通过 Flask 测试客户端走完整 HTTP/JSON 链路。

覆盖题目对保存点的全部要求：
  1. 事务进行中且未等锁时可设多个不同名称的保存点；
  2. 回退只撤销设点后本事务的改动，保留设点时已持有的锁；
  3. 目标点保留，比它晚的保存点清除；选已清除的点 -> 提示重选，事务与队列原样；
  4. 等锁时回退：撤销当前排队请求；
  5. 设点后的排队请求即使已获锁，也撤销改动并释放该锁，按原队列顺序交接；
  6. 其他操作只看到回退前或交接完成后的状态（并发读快照不变量）；
  7. 公共库存仍只在提交时更新；死锁诊断按回退后留下的改动与等待关系计算；
  8. 反复改同一行时，保存点留存的恢复记录数不随修改次数增长。

运行：python3 tests/verify_savepoints.py
"""

import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.web import create_app  # noqa: E402

app = create_app(preload_classic=False)
client = app.test_client()
engine = app.extensions["lock_drill_engine"]

FAILURES = []
CHECKS = 0


def check(cond, label):
    global CHECKS
    CHECKS += 1
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {label}")
    if not cond:
        FAILURES.append(label)


def call(method, path, body=None):
    if method == "GET":
        resp = client.get(path)
    else:
        resp = client.post(path, data=json.dumps(body or {}), content_type="application/json")
    try:
        data = resp.get_json()
    except Exception:
        data = None
    return resp.status_code, data


def state():
    return call("GET", "/api/state")[1]["state"]


def tx(st, tid):
    return next(t for t in st["transactions"] if t["id"] == tid)


def row(st, rid):
    return next(r for r in st["rows"] if r["row_id"] == rid)


def new_tx():
    return call("POST", "/api/transactions", {})[1]["tx_id"]


def modify(tid, rid, delta):
    return call("POST", f"/api/transactions/{tid}/modify", {"row_id": rid, "delta": delta})


def savepoint(tid, name):
    return call("POST", f"/api/transactions/{tid}/savepoints", {"name": name})


def to_savepoint(tid, name):
    return call("POST", f"/api/transactions/{tid}/savepoints/rollback", {"name": name})


def reset():
    call("POST", "/api/reset")


print("=" * 78)
print("A. 设点 + 回退：只撤销设点后的改动与锁，目标点保留、更晚点清除")
print("=" * 78)
reset()
t1 = new_tx()
modify(t1, "R1", 10)                       # R1: 100 -> 110（持 R1）
code, data = savepoint(t1, "after-r1")
check(code == 200 and data["ok"], "进行中事务设置保存点 A 成功")
check([s["name"] for s in data["result"]["savepoints"]] == ["after-r1"], "响应列出保存点 A")
modify(t1, "R2", 5)                        # R2: 80 -> 85（持 R2）
modify(t1, "R1", 1)                        # 同一行再改 -> R1: +11
code, data = savepoint(t1, "after-r2")
check(code == 200 and [s["name"] for s in data["result"]["savepoints"]] == ["after-r1", "after-r2"],
      "同一事务可设置多个不同名称的保存点（A、B）")
modify(t1, "R3", 2)                        # 设点 B 后：持 R3

st = state()
t = tx(st, t1)
check(set(t["holds"]) == {"R1", "R2", "R3"}, "回退前 T1 持有 R1、R2、R3")
check(row(st, "R1")["committed"] == 100 and row(st, "R2")["committed"] == 80
      and row(st, "R3")["committed"] == 200, "未提交期间公共库存始终为已提交值")

code, data = to_savepoint(t1, "after-r1")
check(code == 200 and data["ok"], "回退到保存点 A 成功")
r = data["result"]
check(r["released_rows"] == ["R2", "R3"], f"释放设点 A 之后获得的 R2、R3 锁（实际 {r['released_rows']}）")
check(r["kept_locks"] == ["R1"], "保留了设点时已持有的 R1 锁")
st = state()
t = tx(st, t1)
check(t["status"] == "active", "回退后事务仍在进行中（未结束）")
check(t["holds"] == ["R1"], "T1 仍持有 R1")
check({c["row_id"]: c["delta"] for c in t["changes"]} == {"R1": 10},
      "设点后的改动全部撤销：R1 回到 +10，R2/R3 改动消失")
check([s["name"] for s in t["savepoints"]] == ["after-r1"], "目标点 A 保留，更晚的 B 被清除")
check(row(st, "R2")["lock_owner"] is None and row(st, "R3")["lock_owner"] is None, "R2/R3 锁已释放")
check(row(st, "R1")["committed"] == 100, "回退不动公共库存（仍为已提交值 100）")

# 重复回退同一保存点：幂等，不改动其他状态
before = state()
code, data = to_savepoint(t1, "after-r1")
check(code == 200 and data["result"]["discarded_changes"] == []
      and data["result"]["released_rows"] == [], "重复回退同一保存点无差异、无副作用")
st = state()
check(tx(st, t1)["holds"] == ["R1"] and tx(st, t1)["savepoints"][0]["name"] == "after-r1",
      "重复回退后锁与保存点状态不变")
check({x["row_id"]: x["committed"] for x in st["rows"]}
      == {x["row_id"]: x["committed"] for x in before["rows"]}, "重复回退后公共库存不变")

# 选已清除的点：提示重选，事务与队列原样
st_before = state()
code, data = to_savepoint(t1, "after-r2")
check(code == 409 and data["error"]["code"] == "savepoint_not_found", "选择已清除的保存点 B 返回 409")
check("重新选择" in data["error"]["message"], "错误信息提示重新选择")
st_after = state()
check(tx(st_after, t1)["holds"] == tx(st_before, t1)["holds"]
      and tx(st_after, t1)["status"] == "active"
      and {c["row_id"]: c["delta"] for c in tx(st_after, t1)["changes"]}
      == {c["row_id"]: c["delta"] for c in tx(st_before, t1)["changes"]},
      "选择不存在的点后事务改动、锁与状态原样保留")
check({x["row_id"]: (x["committed"], x["lock_owner"], [q["tx_id"] for q in x["queue"]])
       for x in st_after["rows"]}
      == {x["row_id"]: (x["committed"], x["lock_owner"], [q["tx_id"] for q in x["queue"]])
          for x in st_before["rows"]}, "选择不存在的点后公共库存与锁队列原样保留")

# 不存在的名称 / 空名称 / 重复名称 / 等锁设点
code, data = savepoint(t1, "after-r1")
check(code == 409 and data["error"]["code"] == "savepoint_exists", "同名保存点被拒绝（名称需唯一）")
code, data = call("POST", f"/api/transactions/{t1}/savepoints", {})
check(code == 400 and data["error"]["code"] == "bad_savepoint_name", "空名称返回 400")
code, data = call("POST", f"/api/transactions/{t1}/savepoints/rollback", {"name": "  "})
check(code == 409 and data["error"]["code"] == "savepoint_not_found", "空名称回退被要求重选")

# ---------------------------------------------------------------- B. 等锁回退

print("\n" + "=" * 78)
print("B. 等锁时回退：撤销当前排队请求，已持有的锁与改动保留")
print("=" * 78)
reset()
holder = new_tx()
waiter = new_tx()
modify(holder, "R4", 10)                   # T1 持 R4
modify(waiter, "R5", 1)                    # T2 持 R5
savepoint(waiter, "holding-r5")            # T2 持 R5 时设点
modify(waiter, "R4", 3)                    # T2 等 R4 -> waiting
st = state()
check(tx(st, waiter)["status"] == "waiting", "T2 在回退前处于等锁状态")
check([q["tx_id"] for q in row(st, "R4")["queue"]] == [waiter], "R4 队列中有 T2 的请求")

code, data = to_savepoint(waiter, "holding-r5")
check(code == 200 and data["ok"], "等锁时回退到保存点成功")
r = data["result"]
check(r["cancelled_wait"] and r["cancelled_wait"]["row_id"] == "R4", "撤销了当前排队请求")
check(r["released_rows"] == [], "等锁回退不释放任何锁（设点后未获锁）")
st = state()
t = tx(st, waiter)
check(t["status"] == "active", "回退后 T2 恢复为进行中")
check(t["pending"] is None and row(st, "R4")["queue"] == [], "排队请求已从队列移除")
check(list(t["holds"]) == ["R5"] and {c["row_id"]: c["delta"] for c in t["changes"]} == {"R5": 1},
      "设点时持有的 R5 锁与 +1 改动保留")
check(row(st, "R4")["lock_owner"] == holder, "持锁者 T1 的锁不受影响")
check(row(st, "R4")["committed"] == 50, "公共库存不变")

# ------------------------------------------------- C. 设点后排队并在回退前获锁

print("\n" + "=" * 78)
print("C. 设点后的排队请求已获锁：回退撤销其改动、释放锁，按原队列顺序交接")
print("=" * 78)
reset()
t1 = new_tx()
t2 = new_tx()
t3 = new_tx()
modify(t1, "R5", 4)                        # T1 持 R5（30 -> 34）
savepoint(t2, "waiting")                   # T2 设点（未持锁）
modify(t2, "R5", 7)                        # T2 排队
modify(t3, "R5", -1)                       # T3 排在 T2 之后
st = state()
check([q["tx_id"] for q in row(st, "R5")["queue"]] == [t2, t3], "R5 队列顺序 T2 → T3")

call("POST", f"/api/transactions/{t1}/rollback", {})   # T1 回滚 -> T2 接手 R5
st = state()
check(row(st, "R5")["lock_owner"] == t2, "T1 回滚后队首 T2 已获得 R5 锁（设点后的请求已获锁）")
check(tx(st, t2)["status"] == "active", "T2 已从等待转为进行中")

code, data = to_savepoint(t2, "waiting")
check(code == 200 and data["ok"], "回退 T2 到其设点（设点后获得的 R5 锁需撤销）")
r = data["result"]
check(r["released_rows"] == ["R5"], "释放设点后获得的 R5 锁")
check([g["tx_id"] for g in r["grants"]] == [t3], "释放的锁按原队列顺序交给 T3（不是被回退者自己）")
st = state()
check(row(st, "R5")["lock_owner"] == t3, "R5 现由 T3 持有")
check(row(st, "R5")["queue"] == [], "R5 队列已清空")
check(tx(st, t2)["status"] == "active" and tx(st, t2)["holds"] == []
      and tx(st, t2)["changes"] == [], "T2 的 +7 改动被撤销、不再持锁，事务仍在进行")
check({c["row_id"]: c["delta"] for c in tx(st, t3)["changes"]} == {"R5": -1},
      "T3 交接后的 -1 改动生效于其私有视图")
check(row(st, "R5")["committed"] == 30, "全程公共库存仍为已提交值 30")
# 重复回退 T2：已无锁/无改动可撤销，仍为幂等
code, data = to_savepoint(t2, "waiting")
check(code == 200 and data["result"]["released_rows"] == [] and data["result"]["grants"] == [],
      "对同一保存点重复回退幂等，不会重复释放或错误交接")
check(row(state(), "R5")["lock_owner"] == t3, "重复回退没有影响已交接给 T3 的锁")

# ------------------------------------------------- D. 诊断与恢复记录

print("\n" + "=" * 78)
print("D. 回退后诊断按留下的改动/等待关系计算；恢复记录不随修改次数增长")
print("=" * 78)
reset()
t1 = new_tx()
t2 = new_tx()
modify(t1, "R3", 4)
savepoint(t1, "only-r3")
modify(t1, "R1", 10)                       # 设点后：T1 改 2 行
modify(t2, "R2", 5)
modify(t1, "R2", -1)                       # T1 -> 等 R2
modify(t2, "R1", -2)                       # T2 -> 等 R1，成环
st = state()
c = st["cycles"][0]
check({m["id"]: m["changed_rows"] for m in c["members"]} == {t1: 2, t2: 1},
      "回退前诊断：T1 改 2 行、T2 改 1 行")
check(c["recommended"] == t2, "回退前建议回滚改动更少的 T2")
code, data = to_savepoint(t1, "only-r3")
check(code == 200, "T1 等锁中回退成功")
st = state()
check(st["cycles"] == [], "T1 撤销排队请求后环解除")
t1p = tx(st, t1)
check(t1p["changed_rows"] == 1 and t1p["change_steps"] == 1,
      "诊断使用的改动行数/步数按回退后留下的状态计算（T1 1 行 / 1 步）")
check(set(t1p["holds"]) == {"R3"}, "T1 只保留设点时已持有的 R3 锁")
check(tx(st, t2)["status"] == "active" and row(st, "R1")["lock_owner"] == t2,
      "排队等 R1 的 T2 在锁释放后按 FIFO 接手")

# 反复改同一行：保存点恢复记录（行数 + 持锁数）保持不变
reset()
t1 = new_tx()
modify(t1, "R1", 10)
savepoint(t1, "sp")
counts = []
for i in range(120):
    modify(t1, "R1", 1 if i % 2 == 0 else -1)
    if i in (0, 10, 60, 119):
        st = state()
        sp = tx(st, t1)["savepoints"][0]
        counts.append((sp["records"], len(sp["delta_by_row"]), len(sp["holds"])))
check(all(c == (2, 1, 1) for c in counts),
      f"120 步反复改同一行，恢复记录始终为 1 行 + 1 把锁（{counts}）")
check(tx(state(), t1)["change_steps"] == 121, "事务步数正常累加（121 步），但不影响恢复记录规模")
code, data = to_savepoint(t1, "sp")
check(code == 200 and {c["row_id"]: c["delta"] for c in tx(state(), t1)["changes"]} == {"R1": 10},
      "回退后恢复为设点时的 R1 +10")

# 提交后保存点随事务结束清空（提交时公共库存才更新）
call("POST", f"/api/transactions/{t1}/commit", {})
st = state()
check(row(st, "R1")["committed"] == 110, "提交时公共库存才更新为 110")
check(tx(st, t1)["savepoints"] == [], "事务结束后保存点清除")
code, data = to_savepoint(t1, "sp")
check(code == 409, "已结束事务不能再回退保存点")

# ------------------------------------------------- E. 并发：只看到回退前或交接后

print("\n" + "=" * 78)
print("E. 并发观察：快照只会看到回退前或交接完成后的状态")
print("=" * 78)
reset()
t1 = new_tx()
t2 = new_tx()
t3 = new_tx()
modify(t1, "R5", 1)
modify(t2, "R5", 1)
modify(t3, "R5", 1)                        # 队列 T2 -> T3
stop = threading.Event()
bad = []


def observer():
    while not stop.is_set():
        s = snapshot()
        r5 = next(r for r in s["rows"] if r["row_id"] == "R5")
        qids = [q["tx_id"] for q in r5["queue"]]
        # 不变量：所有者要么空要么在队列外；队列内无重复；每行最多一把锁。
        if r5["lock_owner"] and r5["lock_owner"] in qids:
            bad.append(("owner-in-queue", r5["lock_owner"], qids))
        if len(set(qids)) != len(qids):
            bad.append(("dup-queue", qids))
        for rr in s["rows"]:
            owners = [rr["lock_owner"]] if rr["lock_owner"] else []
            if len(owners) > 1:
                bad.append(("multi-owner", rr["row_id"]))
        # 事务状态与它的 pending / 持锁必须自洽
        for t in s["transactions"]:
            if t["status"] == "waiting" and not t["pending"]:
                bad.append(("waiting-no-pending", t["id"]))
            if t["status"] == "active" and t["pending"]:
                bad.append(("active-with-pending", t["id"]))


def snapshot():
    return engine.snapshot()


ths = [threading.Thread(target=observer) for _ in range(3)]
for th in ths:
    th.start()

try:
    for _ in range(6):
        code, data = savepoint(t1, f"p{_}")
        if code != 200:
            bad.append(("sp-create", code))
        modify(t1, "R5", 1)
        code, data = to_savepoint(t1, f"p{_}")
        if code != 200:
            bad.append(("sp-rollback", code))
        time.sleep(0.005)
finally:
    stop.set()
    for th in ths:
        th.join()

check(bad == [], f"并发观察期间无中间态（问题：{bad[:3]}）")
st = state()
r5 = row(st, "R5")
check(r5["lock_owner"] is not None and r5["lock_owner"] not in [q["tx_id"] for q in r5["queue"]],
      "结束时 R5 锁归属与队列仍然自洽")
check(r5["committed"] == 30, "未提交的修改全程不影响公共库存")

# 并发回退与提交的最终一致性：同一事务交替改/回退后提交，
# 公共库存必须等于设点后“幸存”的改动，不出现重复应用或丢失。
reset()
t1 = new_tx()
modify(t1, "R6", 7)
savepoint(t1, "base")
errors = []


def churn():
    for i in range(25):
        modify(t1, "R6", 1 if i % 2 == 0 else -1)
        code, data = to_savepoint(t1, "base")
        if code != 200:
            errors.append(("rollback", code))
        # 回退完成后私有改动必须恰好回到设点值 +7（不会出现 +6/+8 之类的中间残留）
        s = snapshot()
        t = next(x for x in s["transactions"] if x["id"] == t1)
        if t["delta_by_row"].get("R6") != 7:
            errors.append(("delta", t["delta_by_row"].get("R6")))


ths = [threading.Thread(target=churn) for _ in range(2)]
for th in ths:
    th.start()
for th in ths:
    th.join()
check(errors == [], f"两个线程交替修改/回退同一保存点不报错（{errors[:3]}）")
code, data = call("POST", f"/api/transactions/{t1}/commit", {})
check(code == 200, "并发改/回退后提交成功")
st = state()
check(row(st, "R6")["committed"] == 27, f"提交后公共库存 R6=27（20 + 7，未被重复应用），实际 {row(st, 'R6')['committed']}")

# ---------------------------------------------------------------- 汇总

print("\n" + "=" * 78)
print(f"保存点试跑完成：{CHECKS} 项检查，失败 {len(FAILURES)} 项")
if FAILURES:
    print("失败项：")
    for f in FAILURES:
        print("  - " + f)
    print("RESULT: FAILED")
    sys.exit(1)
print("RESULT: ALL SAVEPOINT CHECKS PASSED ✅")
