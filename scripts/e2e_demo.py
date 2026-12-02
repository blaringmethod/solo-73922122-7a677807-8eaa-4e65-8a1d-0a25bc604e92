#!/usr/bin/env python3
"""端到端试办脚本：互换标签 + 旧票查件（仅用 Python 标准库）。

用法（先启动服务，例如 `docker compose up -d` 或本地 uvicorn）：

    python3 -I scripts/e2e_demo.py
    BASE_URL=http://localhost:8000 python3 -I scripts/e2e_demo.py

脚本会：
  1. 走原有试合流程，交付一个 3 套瓷器批次（原件号 G-001..G-003 / S-001..S-003）；
  2. 核对首版（v1）标签沿用交付单号；
  3. 提交整册换签，把盖签 G-001↔G-002、器身签 S-001↔S-003 错位贴到别的件上，出 v2；
  4. 故意提交重号盖签，验证 409 且整笔回滚、不出版；
  5. 旧票 (G-001, S-001) 跨各版查件：唯一命中 v1 原套，返回原件号与 v2 当前标签；
  6. 按版号查：v1 命中、v2 查无此套、version_code 精确命中；
  7. 再出 v3，让同一组票面号码在 v3 配到另一套原件上；
  8. 不带版号查 → 多套命中，列出各套与相应版号；
  9. 用 swap-labels 接口同类互换出 v4，并按版号/全局版号查整册重印；
  10. 核对旧交付单接口仍按原编号查询，以及“查无此套”与 404 行为。

任何断言失败都会以非零码退出。
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")

CHECKS = 0
FAILURES: list[str] = []


def check(condition: bool, label: str, detail: object = "") -> None:
    global CHECKS
    CHECKS += 1
    if condition:
        print(f"  \033[32m[PASS]\033[0m {label}")
    else:
        FAILURES.append(label)
        print(f"  \033[31m[FAIL]\033[0m {label} {detail if detail else ''}")


def section(title: str) -> None:
    print(f"\n=== {title} ===")


def call(method: str, path: str, payload: dict | None = None, expect: int | None = None):
    url = BASE_URL + path
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            status = response.status
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read().decode("utf-8")
    try:
        body = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        body = raw
    if expect is not None and status != expect:
        raise AssertionError(
            f"{method} {path} 期望 HTTP {expect}，实际 {status}：{str(body)[:600]}"
        )
    return status, body


def qs(params: dict) -> str:
    return "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})


def assignment(kind: str, original: str, label: str) -> dict:
    return {"piece_kind": kind, "original_no": original, "label_no": label}


def deliver_three_kits() -> tuple[str, str]:
    section("步骤 1：走原有试合流程交付 3 套批次")
    pairs = [("G-001", "S-001"), ("G-002", "S-002"), ("G-003", "S-003")]
    _, batch = call(
        "POST",
        "/batches",
        {"pairs": [{"lid_id": lid, "body_id": body} for lid, body in pairs]},
        expect=201,
    )
    batch_id = batch["batch_id"]
    print(f"  batch_id = {batch_id}")

    for _ in range(12):
        _, state = call("GET", f"/batches/{batch_id}")
        delivery = state.get("delivery")
        if delivery:
            delivery_id = delivery["delivery_id"]
            print(f"  delivery_id = {delivery_id}，交付套数 = {delivery['size']}")
            check(delivery["size"] == 3, "交付 3 套", delivery["size"])
            original_pairs = {(p["lid_id"], p["body_id"]) for p in delivery["pairs"]}
            check(original_pairs == set(pairs), "交付单原编号为 G-00x/S-00x 三套", original_pairs)
            return batch_id, delivery_id
        order = state.get("trial_order")
        if order is None:
            raise AssertionError(f"批次既无交付也无试合单：{state}")
        for pair in order["pairs"]:
            if pair["result"] is None:
                call(
                    "POST",
                    f"/trial-orders/{order['order_id']}/report",
                    {
                        "lid_id": pair["lid_id"],
                        "body_id": pair["body_id"],
                        "result": "pass",
                    },
                    expect=200,
                )
        call("POST", f"/trial-orders/{order['order_id']}/claim", expect=200)
    raise AssertionError("试合流程在限定轮次内未到达交付")


def booklet_map(version: dict) -> dict[tuple[str, str], dict]:
    return {
        (kit["original_lid_no"], kit["original_body_no"]): kit for kit in version["kits"]
    }


def main() -> int:
    print(f"目标服务：{BASE_URL}")
    status, health = call("GET", "/health", expect=200)
    check(health == {"status": "ok"}, "健康检查 /health", health)

    batch_id, delivery_id = deliver_three_kits()

    section("步骤 2：核对首版 v1 标签沿用交付单盖号/器身号")
    _, delivery = call("GET", f"/deliveries/{delivery_id}", expect=200)
    check(len(delivery["label_versions"]) == 1, "交付时自动生成 1 个首版", delivery["label_versions"])
    v1 = delivery["latest_label_version"]
    check(v1["version_no"] == 1 and v1["source"] == "initial", "首版 version_no=1/source=initial", v1)
    v1map = booklet_map(v1)
    check(
        all(
            v1map[(g, s)]["lid_label_no"] == g and v1map[(g, s)]["body_label_no"] == s
            for g, s in [("G-001", "S-001"), ("G-002", "S-002"), ("G-003", "S-003")]
        ),
        "v1 每条标签号 = 交付单原件号",
        v1["kits"],
    )
    v1_code = v1["version_code"]
    print(f"  首版版号：{v1_code}")

    section("步骤 3：整册换签，模拟旧票号码贴到别的件上 → 出 v2")
    v2_sheet = [
        assignment("lid", "G-001", "G-002"),  # 盖签 G-001 贴到原件 G-002，反之亦然
        assignment("lid", "G-002", "G-001"),
        assignment("lid", "G-003", "G-003"),
        assignment("body", "S-001", "S-003"),  # 器身签 S-001 ↔ S-003
        assignment("body", "S-002", "S-002"),
        assignment("body", "S-003", "S-001"),
    ]
    _, v2 = call(
        "POST",
        f"/deliveries/{delivery_id}/label-versions",
        {"operator": "仓管·小李", "note": "门店退一套，按原件号整册重贴", "assignments": v2_sheet},
        expect=201,
    )
    check(v2["version_no"] == 2 and v2["source"] == "relabel", "换签成功生成 v2", v2.get("version_no"))
    v2map = booklet_map(v2)
    check(
        (v2map[("G-001", "S-001")]["lid_label_no"], v2map[("G-001", "S-001")]["body_label_no"])
        == ("G-002", "S-003"),
        "原套 K1(G-001/S-001) 当前标签变为 (G-002, S-003)",
        v2map[("G-001", "S-001")],
    )
    check(
        (v2map[("G-002", "S-002")]["lid_label_no"], v2map[("G-002", "S-002")]["body_label_no"])
        == ("G-001", "S-002"),
        "原套 K2 当前标签变为 (G-001, S-002)",
    )
    check(
        (v2map[("G-003", "S-003")]["lid_label_no"], v2map[("G-003", "S-003")]["body_label_no"])
        == ("G-003", "S-001"),
        "原套 K3 当前标签变为 (G-003, S-001)",
    )
    print(f"  v2 版号：{v2['version_code']}")
    v2_code = v2["version_code"]

    section("步骤 4：盖签重号 → 409 整笔退回，不生成新版")
    bad_sheet = [
        assignment("lid", "G-001", "DUP-G"),
        assignment("lid", "G-002", "DUP-G"),  # 两个盖件分到同一个盖签号
        assignment("lid", "G-003", "G-003"),
        assignment("body", "S-001", "S-001"),
        assignment("body", "S-002", "S-002"),
        assignment("body", "S-003", "S-003"),
    ]
    status, err = call(
        "POST", f"/deliveries/{delivery_id}/label-versions", {"assignments": bad_sheet}, expect=409
    )
    error_codes = {e["code"] for e in err["detail"]["errors"]}
    check(err["detail"]["rollback"] is True, "响应标明整笔回滚", err["detail"].get("message"))
    check("duplicate_label" in error_codes, "错误包含 duplicate_label（盖签查重）", error_codes)

    bad_body = [
        assignment("lid", "G-001", "G-001"),
        assignment("lid", "G-002", "G-002"),
        assignment("lid", "G-003", "G-003"),
        assignment("body", "S-001", "DUP-S"),
        assignment("body", "S-002", "DUP-S"),  # 器身重号
        assignment("body", "S-003", "S-003"),
    ]
    _, err_body = call(
        "POST", f"/deliveries/{delivery_id}/label-versions", {"assignments": bad_body}, expect=409
    )
    check(
        "duplicate_label" in {e["code"] for e in err_body["detail"]["errors"]}
        and any(e.get("piece_kind") == "body" for e in err_body["detail"]["errors"]),
        "器身签同样各自查重",
        err_body["detail"]["errors"],
    )
    _, versions_after_bad = call("GET", f"/deliveries/{delivery_id}/label-versions", expect=200)
    check(
        [v["version_no"] for v in versions_after_bad] == [1, 2],
        "两次失败后版次仍只有 v1/v2（无脏版本）",
        [v["version_no"] for v in versions_after_bad],
    )

    section("步骤 5：旧票 (G-001, S-001) 不带版号查各版 → 唯一一套")
    _, found = call("GET", "/lookup" + qs({"lid_no": "G-001", "body_no": "S-001"}), expect=200)
    print(f"  柜台提示：{found['message']}")
    check(found["outcome"] == "unique" and found["match_count"] == 1, "唯一命中", found["outcome"])
    kit = found["kit"]
    check(
        (kit["original_lid_no"], kit["original_body_no"]) == ("G-001", "S-001"),
        "返回原件号 G-001 / S-001",
        kit,
    )
    check(
        (kit["current_labels"]["lid_label_no"], kit["current_labels"]["body_label_no"])
        == ("G-002", "S-003")
        and kit["current_labels"]["version_no"] == 2,
        "返回当前标签（v2）(G-002, S-003)",
        kit["current_labels"],
    )

    section("步骤 6：票上有版号 → 只查那一版")
    _, hit_v1 = call(
        "GET", "/lookup" + qs({"lid_no": "G-001", "body_no": "S-001", "version_no": 1}), expect=200
    )
    check(hit_v1["outcome"] == "unique" and hit_v1["matches"][0]["matched_version"]["version_no"] == 1,
          "版号=1 命中首版原套")
    _, miss_v2 = call(
        "GET", "/lookup" + qs({"lid_no": "G-001", "body_no": "S-001", "version_no": 2}), expect=200
    )
    check(miss_v2["outcome"] == "none" and "查无此套" in miss_v2["message"],
          "版号=2 中该号码未配在一起 → 查无此套", miss_v2["message"])
    _, hit_code = call(
        "GET",
        "/lookup" + qs({"lid_no": "G-002", "body_no": "S-003", "version_code": v2_code}),
        expect=200,
    )
    check(
        hit_code["outcome"] == "unique"
        and hit_code["matches"][0]["original_lid_no"] == "G-001"
        and hit_code["matches"][0]["matched_version"]["version_code"] == v2_code,
        "全局 version_code 精确查到 v2 中的 K1",
        hit_code.get("message"),
    )
    _, alias = call("GET", "/kits/lookup" + qs({"lid_no": "G-002", "body_no": "S-003"}), expect=200)
    check(alias["outcome"] == "unique", "/kits/lookup 别名同样可用")

    section("步骤 7：再出 v3，使同一票面号码在 v3 配到另一套原件")
    v3_sheet = [
        assignment("lid", "G-001", "G-002"),
        assignment("lid", "G-002", "G-001"),  # K2 的盖签 = G-001
        assignment("lid", "G-003", "G-003"),
        assignment("body", "S-001", "S-002"),
        assignment("body", "S-002", "S-001"),  # K2 的器身签 = S-001
        assignment("body", "S-003", "S-003"),
    ]
    _, v3 = call(
        "POST", f"/deliveries/{delivery_id}/label-versions",
        {"operator": "仓管·小李", "note": "二次核对后重贴", "assignments": v3_sheet},
        expect=201,
    )
    check(v3["version_no"] == 3, "v3 生成", v3.get("version_no"))
    v3map = booklet_map(v3)
    check(
        (v3map[("G-002", "S-002")]["lid_label_no"], v3map[("G-002", "S-002")]["body_label_no"])
        == ("G-001", "S-001"),
        "v3 中票面 pair (G-001,S-001) 配在原套 K2(G-002,S-002) 上",
        v3map[("G-002", "S-002")],
    )

    section("步骤 8：同一票号跨各版查到多套 → 列出各套及版号供翻票")
    _, multi = call("GET", "/lookup" + qs({"lid_no": "G-001", "body_no": "S-001"}), expect=200)
    print(f"  柜台提示：{multi['message']}")
    check(multi["outcome"] == "multiple" and multi["match_count"] == 2, "命中 2 套候选",
          multi["match_count"])
    listed = {
        (m["original_lid_no"], m["original_body_no"], m["matched_version"]["version_no"])
        for m in multi["matches"]
    }
    check(
        listed == {("G-001", "S-001", 1), ("G-002", "S-002", 3)},
        "列出原套 K1@v1 与 K2@v3 及相应版号",
        sorted(map(str, listed)),
    )
    for match in multi["matches"]:
        print(
            f"    - 原件 {match['original_lid_no']}/{match['original_body_no']} "
            f"↔ 命中版 {match['matched_version']['version_no']} "
            f"({match['matched_version']['version_code']})；"
            f"当前标签 v{match['current_labels']['version_no']} "
            f"{match['current_labels']['lid_label_no']}/"
            f"{match['current_labels']['body_label_no']}"
        )

    section("步骤 9：swap-labels 同类互换出 v4，并按版号查整册重印")
    _, v4 = call(
        "POST",
        f"/deliveries/{delivery_id}/swap-labels",
        {
            "piece_kind": "lid",
            "original_no_a": "G-001",
            "original_no_b": "G-003",
            "operator": "仓管·小王",
            "note": "现场互换两件盖签",
        },
        expect=201,
    )
    check(v4["version_no"] == 4 and v4["source"] == "swap", "互换生成 v4(source=swap)", v4.get("version_no"))
    v4map = booklet_map(v4)
    check(
        {k: v4map[(k, b)]["lid_label_no"] for k, b in [("G-001", "S-001"), ("G-002", "S-002"), ("G-003", "S-003")]}
        == {"G-001": "G-003", "G-002": "G-001", "G-003": "G-002"},
        "v4 中 G-001/G-003 的盖签已交换（G-002 不变）",
        {k: v4map[(k, b)]["lid_label_no"] for k, b in [("G-001", "S-001"), ("G-002", "S-002"), ("G-003", "S-003")]},
    )
    _, reprint_no = call(
        "GET", f"/deliveries/{delivery_id}/label-versions/4", expect=200
    )
    check(len(reprint_no["kits"]) == 3 and reprint_no["version_code"] == v4["version_code"],
          "按交付单内版号 4 查到整册（3 行）")
    _, reprint_code = call(
        "GET", f"/label-versions/{v4['version_code']}", expect=200
    )
    check(reprint_code["version_id"] == v4["version_id"], "按全局版号 version_code 查到同一整册")

    section("步骤 10：旧交付单仍按原编号查询；无命中/404 行为")
    _, batch_state = call("GET", f"/batches/{batch_id}", expect=200)
    old_pairs = {(p["lid_id"], p["body_id"]) for p in batch_state["delivery"]["pairs"]}
    check(old_pairs == set([("G-001", "S-001"), ("G-002", "S-002"), ("G-003", "S-003")]),
          "旧 GET /batches/{id} 交付单仍返回原编号")
    _, deliveries = call("GET", "/deliveries", expect=200)
    mine = [d for d in deliveries if d["delivery_id"] == delivery_id]
    check(bool(mine) and mine[0]["label_version_count"] == 4,
          "GET /deliveries 列出本单且版数=4", mine[0] if mine else None)
    _, none_hit = call("GET", "/lookup" + qs({"lid_no": "ZZZ-9", "body_no": "YYY-9"}), expect=200)
    check(none_hit["outcome"] == "none" and none_hit["message"].startswith("查无此套"),
          "对不上时返回“查无此套”提示", none_hit["message"])
    call("GET", "/deliveries/delivery_does_not_exist", expect=404)
    call("POST", "/deliveries/delivery_does_not_exist/label-versions",
         {"assignments": [assignment("lid", "G-001", "X")]}, expect=404)
    call("GET", "/deliveries/" + delivery_id + "/label-versions/99", expect=404)
    check(True, "未知交付单/未知版号均返回 404")

    print(f"\n========== 试办完成：{CHECKS} 项检查，失败 {len(FAILURES)} 项 ==========")
    if FAILURES:
        for label in FAILURES:
            print(f"  - 未通过：{label}")
        return 1
    print("全部通过。可在 http://localhost:8000/docs 用相同参数继续手工试办。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"\n[脚本中止] {exc}", file=sys.stderr)
        sys.exit(2)
    except urllib.error.URLError as exc:
        print(f"\n[无法连接服务 {BASE_URL}] {exc}\n请先启动：docker compose up -d --build "
              f"或设置 BASE_URL。", file=sys.stderr)
        sys.exit(3)
