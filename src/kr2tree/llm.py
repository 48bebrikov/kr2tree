"""Клиент LLM (OpenAI-совместимый API, по умолчанию OpenRouter) с кэшем, валидацией и журналом."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import TypeVar

import httpx
import json_repair
from openai import APIError, OpenAI
from pydantic import BaseModel, ValidationError

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)
PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"
TRANSIENT_ATTEMPTS = 7
# длиннее этого предыдущий ответ в переспрос не вкладывается: раздувает контекст и провоцирует зацикливание
MAX_ECHO_CHARS = 30000
# DeepSeek принимает max_tokens и всё равно пишет до своего потолка; режем поток сами
CHARS_PER_TOKEN = 4
RETRY_TEMPERATURE = 0.3


class BudgetExceeded(BaseException):
    """Наследует BaseException, чтобы его не глотали обработчики «сбой одного блока - идём дальше»."""


def render_prompt(name: str, **values: str) -> str:
    text = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    missing = re.findall(r"\{\{(\w+)\}\}", text)
    if missing:
        raise KeyError(f"Промпт {name}: не заданы {missing}")
    return text


def extract_json(text: str) -> str:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fenced:
        text = fenced.group(1)
    start = min((i for i in (text.find("{"), text.find("[")) if i >= 0), default=-1)
    if start < 0:
        raise ValueError("В ответе нет JSON")
    end = max(text.rfind("}"), text.rfind("]"))
    return text[start : end + 1]


def parse_json(text: str):
    """JSON из ответа модели; синтаксические огрехи (неэкранированные кавычки, лишние запятые) чинятся локально."""
    blob = extract_json(text)
    try:
        return json.loads(blob)
    except json.JSONDecodeError as e:
        repaired = json_repair.loads(blob)
        if repaired in ("", None, [], {}):
            raise e
        return repaired


class LLMClient:
    def __init__(
        self,
        base_url: str,
        api_key_env: str,
        cache_dir: str | Path,
        log_path: str | Path,
        temperature: float = 0.0,
        max_tokens: int = 16000,
        max_fix_attempts: int = 2,
        offline: bool = False,
        timeout_s: float = 240,
        max_retries: int = 8,
        reasoning: dict | None = None,
        max_cost_usd: float | None = None,
        provider: str = "openai",
    ):
        self.reasoning = reasoning
        self.max_cost_usd = max_cost_usd
        self.offline = offline
        api_key = os.environ.get(api_key_env)
        if not api_key and not offline:
            raise RuntimeError(f"Не задан ключ API: переменная окружения {api_key_env} (см. .env.example)")
        self.gigachat = None
        self.client = None
        if not offline:
            if provider == "gigachat":
                from .gigachat import GigaChatTransport
                self.gigachat = GigaChatTransport(api_key, timeout_s)
            else:
                self.client = OpenAI(base_url=base_url, api_key=api_key, max_retries=max_retries, timeout=timeout_s)
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.max_fix_attempts = max_fix_attempts
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = Path(log_path)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.totals = {"calls": 0, "cache_hits": 0, "prompt_tokens": 0, "completion_tokens": 0, "cost": 0.0}
        self.expected: dict[str, int] = {}
        self._done: dict[str, int] = {}

    def expect(self, stage: str, n: int) -> None:
        """Сколько вызовов ожидается на этапе - для строки прогресса."""
        self.expected[stage] = n
        self._done[stage] = 0
        log.info("%s: начат, вызовов LLM: %d", stage, n)

    def json(self, *, model: str, system: str, user: str, schema: type[T], stage: str, tag: str = "") -> T:
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        key = self._key(model, messages, schema)
        cached = self.cache_dir / f"{key}.json"
        if cached.exists():
            payload = json.loads(cached.read_text(encoding="utf-8"))
            self._record(stage, tag, model, cache_hit=True)
            return schema.model_validate(payload["result"])
        if self.offline:
            raise RuntimeError(f"Режим offline: нет ответа в кэше для этапа {stage} ({tag})")

        base_messages = messages
        last_error = ""
        for attempt in range(self.max_fix_attempts + 1):
            if self.max_cost_usd is not None and self.totals["cost"] >= self.max_cost_usd:
                raise BudgetExceeded(f"потрачено ${self.totals['cost']:.2f}, лимит llm.max_cost_usd = ${self.max_cost_usd:.2f}")
            temperature = self.temperature if attempt == 0 else max(self.temperature, RETRY_TEMPERATURE)
            raw, usage, latency, finish = self._complete(model, messages, temperature)
            try:
                if finish == "length":
                    where = "поток закрыт клиентом" if usage.get("local_cut") else "провайдер остановил генерацию"
                    raise ValueError(
                        f"ответ обрезан ({where}): ответ {len(raw)} символов, рассуждения {usage.get('reasoning_chars', 0)} символов; "
                        "вероятно, модель зациклилась"
                    )
                result = schema.model_validate(parse_json(raw))
            except (ValueError, ValidationError) as e:
                last_error = str(e)[:3000]
                self._record(stage, tag, model, usage=usage, latency=latency, error=last_error)
                if finish == "length" or len(raw) > MAX_ECHO_CHARS:
                    messages = base_messages + [{"role": "user", "content": (
                        "Предыдущая попытка не уложилась в лимит длины (слишком длинный ответ или рассуждение). "
                        "Рассуждай кратко. "
                        "Каждое правило - ровно один раз, не повторяй элементы, верни компактный корректный JSON."
                    )}]
                else:
                    messages = base_messages + [
                        {"role": "assistant", "content": raw},
                        {"role": "user", "content": f"Ответ не прошёл проверку формата:\n{last_error}\nВерни исправленный JSON целиком."},
                    ]
                continue
            self._record(stage, tag, model, usage=usage, latency=latency)
            cached.write_text(
                json.dumps({"model": model, "stage": stage, "tag": tag, "result": result.model_dump(mode="json")}, ensure_ascii=False),
                encoding="utf-8",
            )
            return result
        raise RuntimeError(f"{stage} ({tag}): LLM не вернула корректный JSON: {last_error}")

    def _complete(self, model: str, messages: list[dict], temperature: float) -> tuple[str, dict, float, str | None]:
        if self.gigachat:
            return self.gigachat.complete(model, messages, temperature, self.max_tokens)
        t0 = time.time()
        kwargs = dict(
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=self.max_tokens,
            extra_body={"usage": {"include": True}, **({"reasoning": self.reasoning} if self.reasoning else {})},
        )
        json_mode = True
        for attempt in range(TRANSIENT_ATTEMPTS):
            try:
                extra = {"response_format": {"type": "json_object"}} if json_mode else {}
                content, usage, finish = self._stream(**extra, **kwargs)
                return content, usage, time.time() - t0, finish
            except (APIError, httpx.HTTPError) as e:
                status = getattr(e, "status_code", None)
                if status in (400, 422) and json_mode:
                    json_mode = False
                    continue
                transient = status is None or status in (403, 408, 429) or status >= 500
                if not transient or attempt == TRANSIENT_ATTEMPTS - 1:
                    raise
                pause = min(120, 5 * 2**attempt)
                log.warning("%s: временная ошибка (%s), повтор через %d с", model, status or type(e).__name__, pause)
                time.sleep(pause)
        raise RuntimeError("недостижимо")

    def _stream(self, **kwargs) -> tuple[str, dict, str | None]:
        """Потоковый ответ. При превышении бюджета соединение закрывается: провайдер перестаёт генерировать и брать плату за хвост."""
        parts: list[str] = []
        usage: dict = {}
        provider = None
        finish = None
        content_chars = 0
        reasoning_chars = 0
        local_cut = False
        limit = self.max_tokens * CHARS_PER_TOKEN
        with self.client.chat.completions.create(stream=True, **kwargs) as stream:
            for chunk in stream:
                provider = provider or (chunk.model_extra or {}).get("provider")
                if chunk.choices:
                    choice = chunk.choices[0]
                    if choice.delta:
                        if choice.delta.content:
                            parts.append(choice.delta.content)
                            content_chars += len(choice.delta.content)
                        extra = choice.delta.model_extra or {}
                        reasoning_chars += len(extra.get("reasoning") or extra.get("reasoning_content") or "")
                    finish = choice.finish_reason or finish
                if chunk.usage:
                    usage = chunk.usage.model_dump()
                if content_chars + reasoning_chars > limit:
                    local_cut = True
                    finish = "length"
                    log.warning(
                        "поток закрыт на %d символах (бюджет %d): провайдер не соблюдает max_tokens",
                        content_chars + reasoning_chars, limit,
                    )
                    break
        usage["provider"] = provider
        usage["reasoning_chars"] = reasoning_chars
        usage["local_cut"] = local_cut
        return "".join(parts), usage, finish

    def _key(self, model: str, messages: list[dict], schema: type[BaseModel]) -> str:
        blob = json.dumps([model, self.temperature, messages, schema.__name__], ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]

    def _record(self, stage, tag, model, usage=None, latency=0.0, cache_hit=False, error=None):
        usage = usage or {}
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "stage": stage,
            "tag": tag,
            "model": model,
            "provider": usage.get("provider"),
            "cache_hit": cache_hit,
            "prompt_tokens": usage.get("prompt_tokens", 0),
            "completion_tokens": usage.get("completion_tokens", 0),
            "reasoning_chars": usage.get("reasoning_chars", 0),
            "cost": None if usage.get("provider") == "GigaChat" and "cost" not in usage else usage.get("cost") or 0.0,
            "latency_s": round(latency, 2),
            "error": error,
        }
        with self._lock:
            self.totals["calls"] += 0 if cache_hit else 1
            self.totals["cache_hits"] += 1 if cache_hit else 0
            self.totals["prompt_tokens"] += entry["prompt_tokens"]
            self.totals["completion_tokens"] += entry["completion_tokens"]
            self.totals["cost"] += entry["cost"] or 0
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            if error:
                log.warning("%s %s: ответ не прошёл проверку, переспрашиваю (%s)", stage, tag, error.splitlines()[0][:120])
                return
            self._done[stage] = self._done.get(stage, 0) + 1
            total = self.expected.get(stage)
            progress = f"{self._done[stage]}/{total}" if total else str(self._done[stage])
            source = "кэш" if cache_hit else f"{latency:.0f} с"
            if entry["cost"] is None:
                log.info("%s %s %s (%s), API не сообщает стоимость", stage, progress, tag, source)
            else:
                log.info("%s %s %s (%s), всего $%.3f", stage, progress, tag, source, self.totals["cost"])
