# -*- coding: utf-8 -*-
"""端到端联调脚本：真实数据 → 因子评估 → 排名 → 回测。

不依赖前端，直接打 API，用于交付前回归验证。
用法：
    python scripts/e2e_check.py [base_url] [username] [password]

v1.1 起所有业务接口都要登录，脚本会先自动注册/登录一个专门的验收账号
（默认 quantpulse_e2e），再用它的 token 跑全链路。
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8899"
if not BASE.rstrip("/").endswith("/api"):
    BASE = BASE.rstrip("/") + "/api"

USER = sys.argv[2] if len(sys.argv) > 2 else "quantpulse_e2e"
PWD = sys.argv[3] if len(sys.argv) > 3 else "QpE2e123456"

_TOKEN = ""


def _req(method: str, path: str, body: dict | None = None, timeout: float = 180.0,
         auth: bool = True):
    url = BASE + path
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if auth and _TOKEN:
        headers["Authorization"] = "Bearer " + _TOKEN
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "ignore")[:300]
        raise RuntimeError(f"{method} {path} → {exc.code} {detail}") from None


def ensure_login() -> None:
    """先试登录，账号不存在就注册。返回的 token 存进模块级 _TOKEN。"""
    global _TOKEN
    try:
        r = _req("POST", "/auth/login", {"username": USER, "password": PWD},
                 auth=False)
    except RuntimeError:
        try:
            r = _req("POST", "/auth/register",
                     {"username": USER, "password": PWD}, auth=False)
        except RuntimeError as exc:
            raise SystemExit(
                f"无法登录也无法注册验收账号（{exc}）。\n"
                f"如果本实例关闭了注册，请用已有账号：\n"
                f"  python scripts/e2e_check.py {BASE} 用户名 密码") from None
    _TOKEN = r["token"]
    print(f"login           : {r['user']['username']} (token {len(_TOKEN)} chars)")


def wait_task(tid: str, timeout: float = 300.0, label: str = "") -> dict:
    """轮询任务直到 done / error。"""
    t0 = time.time()
    last = ""
    while time.time() - t0 < timeout:
        t = _req("GET", f"/tasks/{tid}")
        pct = int((t.get("progress") or 0) * 100)
        msg = t.get("message") or ""
        line = f"  [{label}] {pct:3d}% {msg}"
        if line != last:
            print(line)
            last = line
        if t.get("status") in ("done", "error", "failed"):
            return t
        time.sleep(0.35)
    raise TimeoutError(f"任务 {tid} 超时")


def main() -> None:
    print("=" * 72)
    ensure_login()
    h = _req("GET", "/health", auth=False)
    print("health          :", json.dumps(h, ensure_ascii=False)[:160])

    ds_list = _req("GET", "/datasets")["items"]
    if not ds_list:
        print("!! 该账号还没有数据集。")
        print("   两种办法：① 用有数据的账号跑（上面第二/三个参数）；")
        print("            ② 先用在线源建一个：")
        print("   curl -X POST 服务地址/api/sources/import-online \\")
        print("     -H 'Authorization: Bearer <token>' \\")
        print("     -d '{\"codes\":[\"600000\",\"000001\",\"600519\"],"
              "\"start\":\"20220101\"}'")
        return
    ds = ds_list[0]
    dsid = ds["id"]
    print(f"dataset         : {ds['name']} {ds['n_codes']} 只 / {ds['n_rows']} 行 / "
          f"{ds['start_date']}→{ds['end_date']} / {ds.get('size_mb')} MB")

    # ---------------- 因子评估 ----------------
    print("-" * 72)
    exprs = [
        {"name": "20日反转", "expression": "-DELTA(close,20)/DELAY(close,20)"},
        {"name": "低波动",   "expression": "-TS_STD(returns,60)"},
        {"name": "量价背离", "expression": "-CORR(RANK(volume),RANK(returns),20)"},
        {"name": "RSI超卖",  "expression": "-RSI(close,14)"},
        {"name": "瑕疵因子", "expression": "close.__class__"},
        {"name": "除零测试", "expression": "close/(volume-0)"},
    ]
    r = _req("POST", "/factors/evaluate", {
        "dataset_id": dsid, "factors": exprs, "horizon": 20, "n_groups": 5,
    })
    print("evaluate task   :", r["task_id"])
    t = wait_task(r["task_id"], label="eval")
    if t.get("status") != "done":
        print("!! 评估失败:", t.get("error"))
        return
    res = t["result"]["results"]
    print(f"\n{'因子':<10}{'状态':<10}{'IC':>9}{'IC_IR':>9}{'NW-t':>8}"
          f"{'去通胀t':>9}{'多空年化':>10}{'覆盖':>8}")
    for x in res:
        if x.get("status") == "ERROR":
            print(f"{x['name']:<10}{'ERROR':<10}  {x.get('error')}")
            continue
        if x.get("ic_mean") is None:
            # 标的太少（<2×分层数）时横截面相关算不出来，如实报状态而不是崩掉
            print(f"{x['name']:<10}{x.get('status', '?'):<10}  "
                  f"（样本不足，无法计算 IC）")
            continue
        print(f"{x['name']:<10}{x['status']:<10}"
              f"{x['ic_mean']:>9.4f}{x['ic_ir']:>9.3f}{x['ic_t']:>8.2f}"
              f"{x['deflated_t']:>9.2f}{x['long_short_ann']:>9.2%}"
              f"{x['coverage']:>8.1%}")
    ok = [x for x in res if x.get("status") not in ("ERROR", "INSUFFICIENT")
          and x.get("ic_mean") is not None]
    if not ok:
        print("\n!! 没有可用因子。常见原因：数据集标的太少（<20 只），"
              "横截面 IC 与分层收益都算不出来。")
        print("   把标的数提到几十只以上再评估才有意义。")
        return

    top = max(ok, key=lambda x: abs(x.get("ic_mean") or 0))
    print(f"\n最优因子：{top['name']}  {top['expression']}  IC={top['ic_mean']:.4f}")

    # ---------------- 回测 ----------------
    print("-" * 72)
    bt_cfg = {
        "dataset_id": dsid,
        "capital": 100000, "top_n": 10, "rebalance_every": 5, "max_hold_days": 20,
        "weight_mode": "equal",
        "factors": [
            {"name": "20日反转", "expression": "-DELTA(close,20)/DELAY(close,20)",
             "weight": 0.5, "direction": "high"},
            {"name": "低波动", "expression": "-TS_STD(returns,60)",
             "weight": 0.3, "direction": "high"},
            {"name": "RSI超卖", "expression": "-RSI(close,14)",
             "weight": 0.2, "direction": "high"},
        ],
        "fee_bps": 2.5, "stamp_bps": 5.0, "slip_bps": 5.0,
        "stop_loss": 0.08, "take_profit": 0.0, "trailing_stop": 0.0,
        # 中性玩具档位（与 app/core/evaluate.py 的 DEFAULT_* 一致）。
        # 这是自检脚本的临时参数，不代表任何实盘口径。
        "min_amount": 10000000, "min_price": 1.0, "min_list_days": 60,
    }
    r = _req("POST", "/backtest/run", bt_cfg)
    print("backtest task   :", r["task_id"])
    t = wait_task(r["task_id"], label="bt")
    if t.get("status") != "done":
        print("!! 回测失败:", t.get("error"))
        return
    # 任务结果形如 {message, backtest_id, result:{nav,metrics,...}}
    res = t["result"].get("result") or t["result"]
    m = res["metrics"]
    n_nav = len(res.get("nav") or [])
    print(f"\n{'指标':<16}{'值':>14}")
    for k, fmt in [
        ("total_return", "{:.2%}"), ("annual_return", "{:.2%}"),
        ("max_drawdown", "{:.2%}"), ("sharpe", "{:.2f}"), ("sortino", "{:.2f}"),
        ("calmar", "{:.2f}"), ("volatility", "{:.2%}"),
        ("win_rate", "{:.2%}"), ("n_trades", "{:.0f}"),
        ("turnover_x", "{:.2f}"), ("years", "{:.2f}"),
        ("final_nav", "{:,.0f}"), ("ex_best3_geo", "{:.2%}"),
        ("mdd_duration_pct", "{:.1%}"),
    ]:
        v = m.get(k)
        print(f"{k:<16}{(fmt.format(v) if v is not None else '—'):>14}")
    print(f"\n净值点数={n_nav} 交易笔数={m.get('n_trades')} "
          f"买={m.get('n_buys')} 卖={m.get('n_sells')}")
    print("=" * 72)
    print("联调完成：全链路无异常")


if __name__ == "__main__":
    main()