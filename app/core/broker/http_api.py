# -*- coding: utf-8 -*-
"""通用 HTTP 下单通道（http）：把委托 POST 给用户自己填的接口。

为什么做成"字段映射可配"
------------------------
每家券商/自建服务的报文格式都不一样：
  有的是 `{"symbol":"600000","side":"B","qty":100}`
  有的是 `{"code":"600000.SH","action":"buy","volume":100,"type":"limit"}`
硬编任何一种都会把用户挡在门外。所以这里让用户填一张**映射表**：

    {
      "url": "https://your-broker/api/order",
      "method": "POST",
      "auth": {"type": "header", "name": "X-API-Key", "value": "sk-xxx"},
      "payload": {                       // ← 值里的 $xxx 是占位符
        "symbol":   "$code",
        "action":   "$side",
        "quantity": "$qty",
        "price":    "$price"
      },
      "paths": {                         // ← 从响应里取字段
        "ok":       "success",
        "order_id": "data.orderId",
        "message":  "msg"
      },
      "dry_run": true
    }

占位符
------
`$code` `$side` `$qty` `$price` `$remark` `$account` `$ts`
出现在字符串值里会被替换（`"$qty"` 整体替换成数字，保持类型）；
出现在 `$price` 且值为 0 时，替换成 null（多数接口用 null 表示市价）。

★ 安全边界
----------
* 只允许 http/https；`dry_run=True` 时**根本不发请求**，只回显将要发送的报文。
  这是让用户先看清"我到底要发什么"的关键 —— 配错了不会打真单。
* `timeout` 默认 8 秒；下单接口卡住比失败更危险（不知道到底成没成）。
* 响应里取不到 `ok` 字段时按 HTTP 2xx 判成功，但**在 message 里明确说明
  "无法确认业务状态"**，不假装确定。
"""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request

from .base import BrokerAdapter, Account, OrderRequest, OrderResult, Position, now_ts

log = logging.getLogger(__name__)

_DEFAULT_UA = "QuantPulse/1.1 (+https://github.com/jihonglin10-ai/qmt_web)"


def _dig(obj, path: str):
    """按 `a.b.c` / `a.0.b` 取值，取不到返回 None。"""
    if not path:
        return None
    cur = obj
    for part in str(path).split("."):
        if cur is None:
            return None
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, (list, tuple)):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return cur


def _fill(tpl, req: OrderRequest, account: str):
    """把 `$xxx` 占位符替换成实际值（保持原始类型）。"""
    mapping = {
        "$code": req.code,
        "$side": req.side,
        "$qty": int(req.qty),
        "$price": (float(req.price) if req.price > 0 else None),
        "$remark": req.remark,
        "$account": account,
        "$ts": now_ts(),
    }
    if isinstance(tpl, dict):
        return {k: _fill(v, req, account) for k, v in tpl.items()}
    if isinstance(tpl, list):
        return [_fill(v, req, account) for v in tpl]
    if isinstance(tpl, str):
        if tpl in mapping:                 # 整体占位 → 保留类型
            return mapping[tpl]
        for k, v in mapping.items():       # 嵌在字符串里 → 转字符串拼接
            if k in tpl:
                tpl = tpl.replace(k, "" if v is None else str(v))
        return tpl
    return tpl


class HttpBroker(BrokerAdapter):
    """用户自填接口的通用 HTTP 通道。"""

    kind = "http"

    def __init__(self, cfg: dict, user_id: str, broker_id: str) -> None:
        super().__init__(cfg, user_id, broker_id)
        self.url = str(self.cfg.get("url") or "")
        self.method = str(self.cfg.get("method") or "POST").upper()
        self.timeout = float(self.cfg.get("timeout") or 8.0)
        self.account = str(self.cfg.get("account") or "")
        self.payload_tpl = self.cfg.get("payload") or {}
        self.paths = self.cfg.get("paths") or {}
        self.extra_headers = self.cfg.get("headers") or {}
        self.auth = self.cfg.get("auth") or {}

    # -- 内部 ---------------------------------------------------------------
    def _headers(self) -> dict:
        h = {"Content-Type": "application/json; charset=utf-8",
             "User-Agent": _DEFAULT_UA,
             "Accept": "application/json"}
        for k, v in (self.extra_headers or {}).items():
            h[str(k)] = str(v)
        kind = str(self.auth.get("type") or "").lower()
        if kind == "header" and self.auth.get("name"):
            h[str(self.auth["name"])] = str(self.auth.get("value") or "")
        elif kind == "bearer" and self.auth.get("value"):
            h["Authorization"] = f"Bearer {self.auth['value']}"
        return h

    def _request(self, req: OrderRequest | None = None,
                 body: dict | None = None, method: str | None = None):
        """发一次请求，返回 (status, parsed_json_or_text, err)。"""
        if not self.url:
            return 0, None, "未填写接口地址"
        u = urllib.parse.urlsplit(self.url)
        if u.scheme not in ("http", "https"):
            return 0, None, f"只支持 http/https，收到 {u.scheme or '(空)'}"

        m = (method or self.method).upper()
        data = None
        if body is not None and m in ("POST", "PUT", "PATCH"):
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        r = urllib.request.Request(self.url, data=data, method=m,
                                   headers=self._headers())
        try:
            with urllib.request.urlopen(r, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", "ignore")
                try:
                    return resp.status, json.loads(raw), None
                except json.JSONDecodeError:
                    return resp.status, raw, None
        except urllib.error.HTTPError as exc:
            body_txt = ""
            try:
                body_txt = exc.read().decode("utf-8", "ignore")[:300]
            except OSError:
                pass
            return exc.code, body_txt, f"HTTP {exc.code}"
        except urllib.error.URLError as exc:
            return 0, None, f"连接失败：{exc.reason}"
        except OSError as exc:
            return 0, None, f"连接异常：{exc}"

    # -- 接口 ---------------------------------------------------------------
    def test(self) -> dict:
        if not self.url:
            return {"ok": False, "message": "未填写接口地址", "mode": self.mode()}
        # 优先打用户配置的健康检查路径，没有就打 base url
        probe = self.cfg.get("test_path") or ""
        url = self.url
        if probe:
            base = urllib.parse.urlsplit(self.url)
            url = f"{base.scheme}://{base.netloc}{probe}"
        saved, self.url = self.url, url
        try:
            status, body, err = self._request(method="GET")
        finally:
            self.url = saved

        if err and status == 0:
            return {"ok": False, "message": err, "mode": self.mode()}
        preview = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
        return {
            "ok": 200 <= status < 300,
            "message": (f"接口可达（HTTP {status}）" if 200 <= status < 300
                        else f"接口返回 HTTP {status}"),
            "mode": self.mode(),
            "status": status,
            "response_preview": (preview or "")[:200],
        }

    def account(self) -> Account:
        """尝试从 `paths.account` 里读账户；没配就返回 0（不猜）。"""
        p = self.paths.get("account")
        if not p:
            return Account()
        status, body, err = self._request(method="GET")
        if err or status >= 400:
            return Account()
        cash = float(_dig(body, f"{p}.cash") or 0)
        mv = float(_dig(body, f"{p}.market_value") or 0)
        nav = float(_dig(body, f"{p}.nav") or (cash + mv))
        return Account(cash=cash, nav=nav, market_value=mv)

    def positions(self) -> list[Position]:
        p = self.paths.get("positions")
        if not p:
            return []
        status, body, err = self._request(method="GET")
        if err or status >= 400:
            return []
        rows = _dig(body, p) or []
        out = []
        if isinstance(rows, list):
            for r in rows:
                if not isinstance(r, dict):
                    continue
                qty = float(r.get("qty") or r.get("quantity") or 0)
                px = float(r.get("last_price") or r.get("price") or 0)
                out.append(Position(
                    code=str(r.get("code") or r.get("symbol") or ""),
                    qty=qty, avail_qty=float(r.get("avail_qty") or qty),
                    cost=float(r.get("cost") or 0), last_price=px,
                    market_value=qty * px))
        return out

    def submit(self, req: OrderRequest) -> OrderResult:
        try:
            r = req.normalized()
        except ValueError as exc:
            return OrderResult(ok=False, status="rejected", message=str(exc))

        if not self.payload_tpl:
            return OrderResult(ok=False, status="rejected",
                               message="未配置报文映射（payload）。请在通道设置里填写字段对应关系。")
        body = _fill(self.payload_tpl, r, self.account)

        if self.dry_run:
            return OrderResult(
                ok=True, status="submitted", broker_oid=f"dry-{int(time.time())}",
                message="空跑：未发送请求。将要 POST 的报文 —— "
                        + json.dumps(body, ensure_ascii=False)[:400])

        status, resp, err = self._request(req=r, body=body)
        if err and status == 0:
            return OrderResult(ok=False, status="rejected", message=err)

        ok_path = self.paths.get("ok")
        oid = _dig(resp, self.paths.get("order_id") or "") or ""
        msg = _dig(resp, self.paths.get("message") or "") or ""

        if ok_path:
            raw_ok = _dig(resp, ok_path)
            ok = bool(raw_ok) and str(raw_ok).lower() not in ("false", "0", "none")
            note = str(msg or "")
        else:
            ok = 200 <= status < 300
            note = ("（未配置 paths.ok，按 HTTP 状态判定，无法确认业务结果 —— "
                    "请自行核对委托是否真的提交成功）")

        return OrderResult(
            ok=ok,
            status="submitted" if ok else "rejected",
            broker_oid=str(oid),
            filled=float(_dig(resp, self.paths.get("filled") or "") or 0),
            avg_price=float(_dig(resp, self.paths.get("avg_price") or "") or 0),
            fee=float(_dig(resp, self.paths.get("fee") or "") or 0),
            message=(f"HTTP {status} " + (note or "")).strip()[:400])
