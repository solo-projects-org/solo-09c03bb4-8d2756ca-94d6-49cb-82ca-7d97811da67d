#!/usr/bin/env python3
"""换表与查询交错的可试跑 API 示例（仅用标准库，可直接对运行中的服务执行）。

用法：
  python3 examples/interleaving_demo.py            # 默认 http://127.0.0.1:8000
  BASE_URL=http://localhost:8000 python3 examples/interleaving_demo.py

演示并自检三件事：
  A. 同版多份有效换表并发提交：全部成功，修订号按提交顺序各升一号、无重复；
  B. 查数中途换表：长覆盖查询读到的始终是某一个已提交状态，期间上报/换表照常提交；
  C. 换表失败：返回 400，原表与修订号照旧，且不占用新修订号。

退出码 0 表示全部断言通过。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:8000")
# 用独立版号前缀，避免与其它示例数据互相干扰
NS = f"interleave-{os.getpid()}"


def call(method: str, path: str, body: dict | None = None, timeout: float = 60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE_URL + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


def table(version: str, src_start: int, source_no: str = "A") -> dict:
    return {
        "version_id": version,
        "segments": [
            {"edit_start": 0, "edit_end": 100, "source_no": source_no, "source_start": src_start}
        ],
    }


def check(cond: bool, msg: str) -> None:
    print(f"  [{'PASS' if cond else 'FAIL'}] {msg}")
    if not cond:
        raise AssertionError(msg)


def demo_concurrent_swaps() -> None:
    print("== A. 同版有效换表并发提交：修订号唯一、按序各升一号 ==")
    version = f"{NS}-a"
    # 先登记一份基准表（revision=1），制造「换表」而非「首次建表」场景
    status, _ = call("PUT", "/cut-tables", table(version, 0))
    check(status == 200, "基准剪辑表登记成功，revision=1")

    n = 8
    results: list[tuple[int, int]] = []
    errors: list[Exception] = []

    def worker(i: int) -> None:
        try:
            st, body = call("PUT", "/cut-tables", table(version, 1000 + i))
            results.append((i, st, body["table_revision"]))
        except Exception as exc:  # noqa: BLE001 - 演示脚本需要兜底
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    revisions = sorted(rev for _, st, rev in results if st == 200)
    check(not errors, f"并发提交无异常（{len(errors)} 个）")
    check(len(results) == n, f"{n} 份换表全部返回 200（实际 {len(results)}）")
    check(
        revisions == list(range(2, n + 2)),
        f"换表修订号在基准 1 之上恰为 2..{n + 1} 且无重复：{revisions}",
    )
    st, body = call("GET", f"/cut-tables/{version}")
    check(st == 200 and body["table_revision"] == n + 1, f"当前已提交修订号为 {n + 1}")


def demo_query_during_swap() -> None:
    print("== B. 长覆盖查询进行中换表 + 上报：查询自洽、写入不阻塞 ==")
    # 用进程号派生唯一原片号与不重叠坐标：覆盖按原片聚合，跨版号映射到同一原片
    # 会叠加，因此必须保证本演示的落点在整个数据库里没有历史数据，判据才严谨。
    run_tag = os.getpid()
    source = f"B{run_tag}"
    far = 8000 + (run_tag % 1000) * 100  # 每轮互不重叠的远端落点
    version = f"{NS}-b"
    call("PUT", "/cut-tables", table(version, 0, source))
    n_viewers = 200
    for i in range(n_viewers):
        st, _ = call(
            "POST",
            "/viewings",
            {"viewer_id": f"v{i}", "version_id": version, "watch_start": 0, "watch_end": 40},
        )
        assert st == 201

    # 两个互斥落点（都在本运行专属原片上）：表 X -> src[0,40)；表 Y -> src[far,far+40)
    table_x = table(version, 0, source)
    table_y = table(version, far, source)

    stop = threading.Event()
    bad: list = []
    http_errors: list = []
    n_queries = 0
    # 合法的已提交总人数：初始 n_viewers，每追加一条上报 +1，最终 n_viewers+10。
    # 查询线程可能在任意两次提交之间取快照，因此允许取该区间内的任一历史合法值，
    # 但绝不允许出现「不属于任何已提交状态」的中间值。
    legal_totals = set(range(n_viewers, n_viewers + 11))

    def long_query() -> None:
        nonlocal n_queries
        while not stop.is_set():
            st, body = call(
                # 窗口覆盖本运行专属原片的两个互斥落点：X->src[0,40)，Y->src[far,far+40)
                "GET", f"/coverage?source_no={source}&start=0&end={far + 40}", timeout=60
            )
            if st != 200:
                http_errors.append(st)
                continue
            n_queries += 1
            counts = {iv["viewers"] for iv in body["intervals"]}
            covered = sum(iv["viewers"] * (iv["end"] - iv["start"]) for iv in body["intervals"])
            # 任一已提交快照下：
            #  * 每秒观众数只能是 0 或某个历史合法总人数，不允许出现拼出来的中间值；
            #  * 有人看的总「人·秒」= 该快照总人数 × 人均 40 秒（观看长度不变），
            #    即 covered/40 必须是一个合法总人数。
            implied_total = covered // 40
            # 所有记录等长（均看 40 秒）且归位到同一落点：任一已提交快照下，
            # 非零秒的观众数必为单一值 N（该快照总人数），且 covered = 40*N。
            nonzero = counts - {0}
            if (
                counts - {0} - legal_totals
                or len(nonzero) > 1
                or covered % 40 != 0
                or implied_total not in legal_totals
            ):
                bad.append((sorted(counts), covered, implied_total))

    qt = threading.Thread(target=long_query)
    qt.start()
    time.sleep(0.1)

    # 查询进行中：上报仍可提交
    ingest_ok = True
    for i in range(10):
        st, _ = call(
            "POST",
            "/viewings",
            {"viewer_id": f"new{i}", "version_id": version, "watch_start": 0, "watch_end": 40},
        )
        ingest_ok = ingest_ok and st == 201

    # 查询进行中：换表仍可提交，修订号 +1
    swaps = 6
    rev_after = 1
    swap_ok = True
    for k in range(swaps):
        st, body = call("PUT", "/cut-tables", table_y if k % 2 else table_x)
        swap_ok = swap_ok and st == 200
        rev_after = body["table_revision"]

    stop.set()
    qt.join()

    check(ingest_ok, "长查询读期间 10 条上报全部 201 提交成功")
    check(swap_ok and rev_after == swaps + 1, f"长查询读期间 {swaps} 次换表全部成功，最终修订号 {rev_after}")
    check(not http_errors and not bad, f"期间 {n_queries} 次覆盖查询全部对应单一已提交状态、无中间值")

    # 换表全部结束后：旧记录按最终已提交表归位
    st, cur = call("GET", f"/cut-tables/{version}")
    final_src = cur["segments"][0]["source_start"]
    st, cov = call("GET", f"/coverage?source_no={source}&start={final_src}&end={final_src + 40}")
    check(
        st == 200 and cov["intervals"][0]["viewers"] == n_viewers + 10,
        f"换表结束后全部 {n_viewers + 10} 条记录按最终表归位到 {source}[{final_src},...)",
    )


def demo_failed_swap() -> None:
    print("== C. 换表失败：400 拒绝，原表与修订号照旧，不占用修订号 ==")
    version = f"{NS}-c"
    call("PUT", "/cut-tables", table(version, 0))
    bad_table = {
        "version_id": version,
        "segments": [
            {"edit_start": 0, "edit_end": 10, "source_no": "A", "source_start": 0},
            {"edit_start": 5, "edit_end": 20, "source_no": "A", "source_start": 9},
        ],
    }
    st, body = call("PUT", "/cut-tables", bad_table)
    check(st == 400 and "重叠" in body["detail"], f"重叠剪辑表被 400 拒绝：{body.get('detail')}")

    st, cur = call("GET", f"/cut-tables/{version}")
    check(st == 200 and cur["table_revision"] == 1, "失败后当前表仍是 revision 1")
    check(
        [s["source_start"] for s in cur["segments"]] == [0],
        "失败后剪辑段仍是旧表内容（source_start=0）",
    )

    st, body = call("PUT", "/cut-tables", table(version, 7))
    check(st == 200 and body["table_revision"] == 2, "失败不占号：下一次有效换表仍是 revision 2")


def main() -> int:
    print(f"目标服务：{BASE_URL}\n")
    try:
        demo_concurrent_swaps()
        print()
        demo_query_during_swap()
        print()
        demo_failed_swap()
    except AssertionError:
        print("\n存在未通过项，退出码 1")
        return 1
    except urllib.error.URLError as exc:
        print(f"\n无法连接服务 {BASE_URL}：{exc}", file=sys.stderr)
        return 2
    print("\n全部交错场景自检通过 ✔")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
