# -*- coding: utf-8 -*-
"""AI 助手：OpenAI 兼容协议的通用客户端（自配 base_url / model / key）。

兼容 OpenAI / DeepSeek / Moonshot / 通义 / 智谱 / Ollama / vLLM / LM Studio 等一切
走 /chat/completions 的服务。只用 httpx 发标准 JSON，不引入各家 SDK。

职责边界（很重要）：
  AI **只产出因子表达式与参数建议**，不直接执行代码、不碰回测结果数字。
  产出的表达式必须过本地 AST 白名单校验 + 真实回测，数字全部由本地引擎算。
  → 这样即使是幻觉出来的公式，也只会「跑不通」，不会「跑出假收益」。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

import httpx

from ..config import settings
from . import crypto, db
from .expression import DOC as EXPR_DOC, field_doc


class AIError(RuntimeError):
    """AI 调用失败（网络/鉴权/返回格式）。"""


@dataclass
class AIClient:
    base_url: str
    model: str
    api_key: str = ""
    timeout: int = 180

    def _url(self) -> str:
        b = self.base_url.rstrip("/")
        if b.endswith("/chat/completions"):
            return b
        if b.endswith("/v1"):
            return b + "/chat/completions"
        return b + "/v1/chat/completions"

    def chat(self, messages: list[dict], temperature: float = 0.4,
             max_tokens: int | None = None, json_mode: bool = False) -> str:
        """标准 chat completion，返回文本内容。"""
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens or settings.AI_MAX_TOKENS,
            "stream": False,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        try:
            r = httpx.post(self._url(), json=payload, headers=headers,
                           timeout=self.timeout)
        except httpx.RequestError as exc:
            raise AIError(f"无法连接 {self.base_url}：{exc}") from None
        if r.status_code == 401:
            raise AIError("API Key 无效或已过期（401）")
        if r.status_code == 404:
            raise AIError(f"接口路径不存在（404）：{self._url()}，请检查 Base URL")
        if r.status_code >= 400:
            raise AIError(f"HTTP {r.status_code}：{r.text[:400]}")
        try:
            js = r.json()
        except json.JSONDecodeError:
            raise AIError(f"返回不是 JSON：{r.text[:300]}") from None
        choices = js.get("choices") or []
        if not choices:
            raise AIError(f"返回中没有 choices：{json.dumps(js)[:300]}")
        msg = choices[0].get("message") or {}
        content = msg.get("content")
        if isinstance(content, list):     # 部分网关返回分段结构
            content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
        return (content or "").strip()

    def list_models(self) -> list[str]:
        b = self.base_url.rstrip("/")
        url = b + "/models" if b.endswith("/v1") else b + "/v1/models"
        headers = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        try:
            r = httpx.get(url, headers=headers, timeout=20)
            js = r.json()
        except Exception as exc:  # noqa: BLE001
            raise AIError(f"拉取模型列表失败：{exc}") from None
        return [m.get("id", "") for m in (js.get("data") or []) if m.get("id")]


def client_from_db(user_id: str, cfg_id: str | None = None) -> AIClient:
    """从数据库取配置（解密 key）。AI 配置按用户隔离，必须传 user_id。"""
    row = None
    if cfg_id:
        for c in db.list_ai_configs(user_id, mask_key=False):
            if c["id"] == cfg_id:
                row = c
                break
    if row is None:
        row = db.get_active_ai_config(user_id)
    if row is None:
        raise AIError("尚未配置 AI，请先在「AI 助手 → 配置」里填写 Base URL / 模型 / API Key")
    key = crypto.decrypt(row.get("key_cipher", ""))
    return AIClient(base_url=row["base_url"], model=row["model"],
                    api_key=key, timeout=settings.AI_TIMEOUT)


# --------------------------------------------------------------------------
# 提示词
# --------------------------------------------------------------------------
SYSTEM_PROMPT = f"""你是 QuantPulse 的量化因子工程师。你的唯一产出是**可执行的因子表达式**。

# 表达式语言（严格白名单，未列出的函数一律不可用）

{EXPR_DOC}

# 硬性要求
1. 结果必须是「面板序列」：同一天对所有股票各给一个数值。不能返回标量、不能只返回一只股票。
2. 严禁未来函数：只能用 rolling / shift(正数) / 同一天横截面算子。绝不能用 shift(-n)、
   不能用「明天的数据」。
3. 严禁把前复权价放进比值分母做「价格水平」类因子（vwap 已提供真实口径，直接用 vwap）。
4. 输出必须能被上面的语法解析：只允许数字、字段名、算子调用、四则运算、括号。
5. 每个因子必须附一句中文金融逻辑（为什么这个数能预测收益），以及预期方向
   （1 = 越大越好，-1 = 越小越好）。

# 输出格式
严格输出 JSON 对象，不要包 markdown 代码块：
{{"factors": [{{"name": "中文短名", "expression": "表达式", "direction": 1,
  "logic": "一句话金融逻辑", "category": "reversal|momentum|volatility|liquidity|value|quality"}}]}}
"""


def _strip_json(text: str) -> dict:
    """从模型输出里抠出 JSON（容忍 ``` 包裹与前后废话）。"""
    t = text.strip()
    t = re.sub(r"^```(?:json)?", "", t).strip()
    t = re.sub(r"```$", "", t).strip()
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{[\s\S]*\}", t)
    if m:
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            pass
    raise AIError(f"模型未返回合法 JSON：{text[:300]}")


def _norm_dir(v) -> int:
    """模型常把方向写成 "high"/"low"/"正向"，统一成 +1/-1。"""
    if isinstance(v, bool):
        return 1 if v else -1
    if isinstance(v, (int, float)):
        return -1 if v < 0 else 1
    s = str(v or "").strip().lower()
    if s in ("low", "short", "neg", "negative", "-1", "-", "down", "reverse",
             "反向", "小", "越小越好"):
        return -1
    try:
        return -1 if float(s) < 0 else 1
    except ValueError:
        return 1


def generate_factors(user_id: str, goal: str, n: int = 5,
                     dataset_hint: str = "",
                     client: AIClient | None = None) -> list[dict]:
    """让 AI 生成 n 个候选因子。

    Args:
        user_id: 用哪个用户的 AI 配置（各人自带 key，成本各付各的）
        goal: 用户目标（如「找 A 股中短期反转 + 低波动的组合因子」）
        n: 期望数量
        dataset_hint: 数据集说明（标的数、年份、可用字段）

    Returns:
        [{"name","expression","direction","logic","category"}]
    """
    cli = client or client_from_db(user_id)
    user = (f"目标：{goal}\n"
            f"请生成 {n} 个互补（低相关）的候选因子。\n"
            f"数据环境：{dataset_hint or 'A 股日线，含 open/high/low/close/volume/amount'}\n"
            f"注意：不同因子应覆盖不同经济逻辑，不要生成 5 个「换窗口的反转因子」。")
    text = cli.chat([
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ], temperature=0.5, json_mode=True)
    js = _strip_json(text)
    items = js.get("factors") or []
    out = []
    for it in items[:max(1, n)]:
        expr = str(it.get("expression") or "").strip()
        if not expr:
            continue
        out.append({
            "name": str(it.get("name") or "未命名")[:40],
            "expression": expr,
            "direction": _norm_dir(it.get("direction", 1)),
            "logic": str(it.get("logic") or "")[:300],
            "category": str(it.get("category") or "custom")[:20],
        })
    if not out:
        raise AIError("模型没有给出任何可用因子")
    return out


def repair_expression(expr: str, error: str,
                      client: AIClient | None = None) -> str:
    """让 AI 修正一个报错的表达式。"""
    cli = client or client_from_db()
    text = cli.chat([
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content":
            f"下面这个因子表达式报错了，请修正并只返回修正后的表达式本身（不要 JSON、不要解释）：\n"
            f"表达式：{expr}\n错误：{error}"},
    ], temperature=0.2, max_tokens=800)
    t = text.strip()
    t = re.sub(r"^```[a-z]*", "", t).strip()
    t = re.sub(r"```$", "", t).strip()
    t = t.split("\n")[0].strip().strip('"').strip("'")
    return t


def explain_result(metrics: dict, config: dict, factors: list[dict],
                   client: AIClient | None = None) -> str:
    """让 AI 解读回测结果（这一段不产生任何数字，只做定性解读）。"""
    cli = client or client_from_db()
    brief = {
        "metrics": metrics,
        "factors": [{"name": f.get("name"), "expression": f.get("expression"),
                     "direction": f.get("direction")} for f in factors],
        "config": {k: config.get(k) for k in
                   ("top_n", "rebalance_every", "fee_bps", "stamp_bps",
                    "slip_bps", "stop_loss", "take_profit", "max_hold_days")},
    }
    text = cli.chat([
        {"role": "system", "content":
            "你是严谨的量化研究员。基于给定的回测指标做**定性**诊断，"
            "不要编造任何未给出的数字。重点回答：①这个结果里 alpha 与 beta 各占多少迹象；"
            "②是否可能过拟合（参数/因子数/样本长度）；③最可能的三个失效原因；"
            "④给出 2 条可执行的下一步验证。中文，250 字内，分点。"},
        {"role": "user", "content": json.dumps(brief, ensure_ascii=False)},
    ], temperature=0.3, max_tokens=900)
    return text


def test_connection(base_url: str, model: str, api_key: str) -> dict:
    """连通性测试：发一条极短请求。"""
    cli = AIClient(base_url=base_url, model=model, api_key=api_key, timeout=40)
    try:
        out = cli.chat([{"role": "user", "content": "回复两个字：就绪"}],
                       temperature=0, max_tokens=20)
        return {"ok": True, "reply": out[:80], "url": cli._url()}
    except AIError as exc:
        return {"ok": False, "error": str(exc), "url": cli._url()}


def field_reference() -> dict:
    return field_doc()