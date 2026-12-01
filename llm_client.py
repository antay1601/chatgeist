"""
Провайдеры LLM с единым интерфейсом для tool-цикла (llm_core.run_tool_loop).

Нейтральный формат сообщений:
  {"role": "user", "content": str}
  {"role": "assistant", "content": str, "tool_calls": [{"id", "name", "input"}]}
  {"role": "tool_results", "results": [{"id", "content"}]}

Turn.stop: "end_turn" | "tool_use" | "max_tokens" | иное (как вернул провайдер).
"""

import json
import os
import time
from dataclasses import dataclass, field

import httpx

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"


class LLMError(RuntimeError):
    """Ошибка API провайдера (общая для всех бэкендов)."""


@dataclass
class Turn:
    text: str
    tool_calls: list[dict]
    stop: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None  # реальная стоимость, если провайдер её отдаёт


class AnthropicClient:
    provider = "anthropic"

    def __init__(self, api_key: str | None = None):
        import anthropic
        self._c = anthropic.Anthropic(api_key=api_key or os.getenv("ANTHROPIC_API_KEY"))

    @staticmethod
    def _wire(messages: list[dict]) -> list[dict]:
        out = []
        for m in messages:
            if m["role"] == "assistant":
                blocks = []
                if m.get("content"):
                    blocks.append({"type": "text", "text": m["content"]})
                for tc in m.get("tool_calls", []):
                    blocks.append({"type": "tool_use", "id": tc["id"], "name": tc["name"], "input": tc["input"]})
                out.append({"role": "assistant", "content": blocks})
            elif m["role"] == "tool_results":
                out.append({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": r["id"], "content": r["content"]} for r in m["results"]
                ]})
            else:
                out.append({"role": m["role"], "content": m["content"]})
        return out

    def complete(self, *, model, system, messages, tools, max_tokens) -> Turn:
        import anthropic
        try:
            r = self._c.messages.create(
                model=model, max_tokens=max_tokens, system=system,
                tools=tools, messages=self._wire(messages),
            )
        except anthropic.APIError as e:
            raise LLMError(str(e)) from e
        text = "\n".join(b.text for b in r.content if hasattr(b, "text"))
        calls = [{"id": b.id, "name": b.name, "input": dict(b.input)} for b in r.content if b.type == "tool_use"]
        return Turn(text, calls, r.stop_reason, r.usage.input_tokens or 0, r.usage.output_tokens or 0)


class OpenRouterClient:
    provider = "openrouter"

    def __init__(self, api_key: str | None = None, timeout: float = 180.0, retries: int = 4):
        self.api_key = api_key or os.getenv("OPENROUTER_API_KEY")
        if not self.api_key:
            raise ValueError("OPENROUTER_API_KEY не найден в переменных окружения!")
        self.retries = retries
        self._http = httpx.Client(timeout=timeout)

    @staticmethod
    def _wire(system: str, messages: list[dict]) -> list[dict]:
        out = [{"role": "system", "content": system}]
        for m in messages:
            if m["role"] == "assistant":
                msg = {"role": "assistant", "content": m.get("content") or None}
                if m.get("tool_calls"):
                    msg["tool_calls"] = [{
                        "id": tc["id"], "type": "function",
                        "function": {"name": tc["name"], "arguments": json.dumps(tc["input"], ensure_ascii=False)},
                    } for tc in m["tool_calls"]]
                out.append(msg)
            elif m["role"] == "tool_results":
                out += [{"role": "tool", "tool_call_id": r["id"], "content": r["content"]} for r in m["results"]]
            else:
                out.append({"role": m["role"], "content": m["content"]})
        return out

    @staticmethod
    def _tools(tools: list[dict]) -> list[dict]:
        return [{"type": "function", "function": {
            "name": t["name"], "description": t["description"], "parameters": t["input_schema"],
        }} for t in tools]

    def complete(self, *, model, system, messages, tools, max_tokens) -> Turn:
        body = {
            "model": model, "max_tokens": max_tokens,
            "messages": self._wire(system, messages),
            "usage": {"include": True},  # вернуть реальную стоимость запроса
        }
        if tools:
            body["tools"] = self._tools(tools)
        headers = {"Authorization": f"Bearer {self.api_key}", "X-Title": "ChatGeist"}

        for attempt in range(self.retries + 1):
            try:
                resp = self._http.post(OPENROUTER_URL, json=body, headers=headers)
            except httpx.TransportError:
                if attempt == self.retries:
                    raise LLMError("OpenRouter: сетевая ошибка")
                time.sleep(2 ** attempt)
                continue
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < self.retries:
                time.sleep(2 ** attempt)
                continue
            if resp.status_code >= 400:
                raise LLMError(f"OpenRouter {resp.status_code}: {resp.text[:300]}")
            data = resp.json()
            if "error" in data:  # OpenRouter иногда отдаёт ошибку с кодом 200
                if attempt < self.retries:
                    time.sleep(2 ** attempt)
                    continue
                raise LLMError(f"OpenRouter error: {str(data['error'])[:300]}")
            break

        choice = data["choices"][0]
        msg = choice["message"]
        calls = []
        for tc in msg.get("tool_calls") or []:
            try:
                args = json.loads(tc["function"]["arguments"] or "{}")
            except json.JSONDecodeError:
                args = {}
            calls.append({"id": tc["id"], "name": tc["function"]["name"], "input": args})
        finish = choice.get("finish_reason")
        stop = "tool_use" if calls else {"stop": "end_turn", "length": "max_tokens"}.get(finish, finish or "end_turn")
        u = data.get("usage") or {}
        return Turn(msg.get("content") or "", calls, stop,
                    u.get("prompt_tokens", 0), u.get("completion_tokens", 0), u.get("cost"))


def make_client(provider: str | None = None):
    provider = provider or os.getenv("LLM_PROVIDER") or ("openrouter" if os.getenv("OPENROUTER_API_KEY") else "anthropic")
    if provider == "openrouter":
        return OpenRouterClient()
    if provider == "anthropic":
        return AnthropicClient()
    raise ValueError(f"Неизвестный провайдер: {provider}")
