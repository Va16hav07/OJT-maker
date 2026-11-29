"""Journal writing for OJT Maker, backed by Gemini, OpenRouter or Groq.

Both providers get the same prompts and the same validation; only the transport differs.
"""
import itertools
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime

import httpx
from google import genai
from google.genai import errors, types
from pydantic import BaseModel

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash")
# Suggested in the "overloaded" error, so the user has another model to switch to.
GEMINI_ALT_MODEL = "gemini-3.5-flash-lite"
# "openrouter/free" routes each request to a currently free model that supports structured outputs,
# so the default keeps working as individual free models come and go.
OPENROUTER_MODEL = os.environ.get("OPENROUTER_MODEL", "openrouter/free")
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_TIMEOUT = 120  # seconds per request
# Groq has a free tier (no card needed); its API is OpenAI-compatible.
GROQ_MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
# Groq models that accept strict json_schema output; others get plain JSON mode.
GROQ_STRICT_SCHEMA_PREFIXES = ("openai/gpt-oss",)

# batch_size: days written per request. Small batches keep each reply well under the
# output limit; one request for a whole month got cut off and produced no entries.
# parallel: requests in flight per API key.
# Groq's free tier has a low tokens-per-minute limit that also counts max_tokens, so it gets
# smaller batches, one request at a time per key, and max_tokens sized to each request.
PROVIDERS = {
    "gemini": {"label": "Gemini", "default_model": GEMINI_MODEL, "batch_size": 7, "parallel": 4},
    "openrouter": {"label": "OpenRouter", "default_model": OPENROUTER_MODEL, "batch_size": 7, "parallel": 4},
    "groq": {"label": "Groq", "default_model": GROQ_MODEL, "batch_size": 3, "parallel": 1},
}

MAX_PARALLEL_TOTAL = 12
MAX_ATTEMPTS = 3
RETRY_DELAYS = [5, 15, 30]  # seconds to wait after a rate-limit / overload error
MAX_RETRY_WAIT = 60  # cap on a provider's retry-after hint
MAX_OUTPUT_TOKENS = 16384

# Filler the model sometimes falls back to; never acceptable in a journal.
PLACEHOLDER_RE = re.compile(r"^\s*(n/?a|none|nil|-+|various( tools)?|tbd|not applicable)\s*\.?\s*$", re.IGNORECASE)


class AIError(Exception):
    """A provider failure with a message that can be shown to the user as-is."""


@dataclass(frozen=True)
class LLM:
    """Which provider, keys and model to write with.

    With several keys, requests are spread across them in turn, so their rate limits add up.
    """
    provider: str
    api_keys: tuple
    model: str
    _turn: itertools.count = field(default_factory=itertools.count, compare=False, repr=False)

    @property
    def label(self) -> str:
        return PROVIDERS[self.provider]["label"]

    def next_key(self) -> int:
        """Index of the key the next request should use (round-robin, thread-safe under the GIL)."""
        return next(self._turn) % len(self.api_keys)


def parse_api_keys(api_key: str) -> tuple:
    """Split the key field on commas, semicolons or whitespace; drop blanks and duplicates."""
    return tuple(dict.fromkeys(k for k in re.split(r"[\s,;]+", api_key or "") if k))


def make_llm(provider: str, api_key: str, model: str = "") -> LLM:
    provider = (provider or "gemini").strip().lower()
    if provider not in PROVIDERS:
        raise ValueError(f"Unknown AI provider '{provider}'. Choose one of: {', '.join(PROVIDERS)}.")
    keys = parse_api_keys(api_key)
    if not keys:
        raise ValueError(f"Please enter your {PROVIDERS[provider]['label']} API key.")
    return LLM(provider, keys, (model or "").strip() or PROVIDERS[provider]["default_model"])


class DayWork(BaseModel):
    day: int
    work: str


class JournalEntry(BaseModel):
    day: int
    my_space: str
    tasks_carried_out: list[str]
    key_learnings: list[str]
    tools_used: list[str]
    special_achievements: str


def get_ordinal_suffix(day: int) -> str:
    if 11 <= (day % 100) <= 13:
        return 'th'
    return {1: 'st', 2: 'nd', 3: 'rd'}.get(day % 10, 'th')

def format_date(date_str: str) -> str:
    try:
        for fmt in ["%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d", "%d-%m-%y"]:
            try:
                parsed = datetime.strptime(date_str, fmt)
                day = parsed.day
                suffix = get_ordinal_suffix(day)
                return parsed.strftime(f"{day}{suffix} %B %Y")
            except ValueError:
                continue
        return date_str
    except Exception:
        return date_str


# ── Provider calls ────────────────────────────────────────────────────────────

class _APIFailure(Exception):
    """A failed request, normalised across providers."""

    def __init__(self, code, message, retry_after=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_after = retry_after  # seconds, when the provider says how long to wait

    @property
    def retryable(self) -> bool:
        return self.code in (408, 429) or (self.code is not None and self.code >= 500)


def _friendly_error(llm: LLM, e: _APIFailure, key_index: int = 0) -> AIError:
    name, msg = llm.label, e.message
    if e.code in (401, 403) or "API key" in msg or "API_KEY" in msg:
        where = {"gemini": "Google AI Studio", "openrouter": "your OpenRouter account",
                 "groq": "the Groq console"}[llm.provider]
        which = f"API key #{key_index + 1}" if len(llm.api_keys) > 1 else "the API key"
        return AIError(f"{name} rejected {which}. Check that it is correct and enabled in {where}.")
    if e.code == 413:
        return AIError(
            f"This request is too big for {name}'s free limit on model '{llm.model}'. "
            "Try a shorter work description, fewer days, or a model with a higher limit."
        )
    if e.code == 402:
        return AIError(f"Your {name} account is out of credits. Add credits, or pick a free model (one ending in ':free').")
    if e.code == 429:
        if len(llm.api_keys) > 1:
            return AIError(f"{name}'s rate limit or daily quota was reached on all {len(llm.api_keys)} keys. Wait a minute and try again, or add another key.")
        return AIError(f"{name}'s rate limit or daily quota was reached. Wait a minute and try again, or add a second key (separate keys with a comma).")
    if e.code == 404 or (e.code == 400 and "model" in msg.lower() and "valid" in msg.lower()):
        return AIError(f"The {name} model '{llm.model}' is not available. Pick a current model.")
    if e.code == 408 or (e.code or 0) >= 500:
        if llm.provider == "gemini":
            other = GEMINI_ALT_MODEL if llm.model != GEMINI_ALT_MODEL else GEMINI_MODEL
            return AIError(
                f"Gemini model '{llm.model}' is overloaded right now. Change the model "
                f"(for example to '{other}') in the Model field, or try again in a minute."
            )
        return AIError(f"{name} is overloaded right now. Please try again in a minute.")
    return AIError(f"{name} request failed: {msg}")


def _parse_json_reply(text: str) -> list:
    """Pull the list of items out of a model's JSON reply; [] when it isn't usable."""
    text = (text or "").strip()
    text = re.sub(r'^```(?:json)?\s*', '', text)
    text = re.sub(r'\s*```$', '', text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):
        data = data.get("items", next((v for v in data.values() if isinstance(v, list)), []))
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def _gemini_request(llm: LLM, api_key: str, prompt: str, item_model, max_tokens=None) -> list:
    client = genai.Client(api_key=api_key)
    try:
        response = client.models.generate_content(
            model=llm.model,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0.7,
                top_p=0.95,
                max_output_tokens=MAX_OUTPUT_TOKENS,
                response_mime_type="application/json",
                response_schema=list[item_model],
            ),
        )
    except errors.APIError as e:
        raise _APIFailure(e.code, str(e)) from e

    if response.parsed is not None:
        return [item.model_dump() if isinstance(item, BaseModel) else item for item in response.parsed]
    # The reply didn't match the schema (usually cut off); fall back to raw JSON if it is valid.
    return _parse_json_reply(response.text)


def _json_schema(item_model) -> dict:
    """OpenAI-style strict JSON schema: an object holding an "items" array."""
    item = item_model.model_json_schema()
    item["additionalProperties"] = False
    return {
        "type": "object",
        "properties": {"items": {"type": "array", "items": item}},
        "required": ["items"],
        "additionalProperties": False,
    }


def _retry_after(res) -> float | None:
    try:
        return float(res.headers.get("retry-after"))
    except (TypeError, ValueError):
        return None


def _chat_completions_request(url, name, headers, payload) -> list:
    """POST to an OpenAI-compatible chat completions endpoint and parse the JSON reply."""
    try:
        res = httpx.post(url, json=payload, headers=headers, timeout=OPENROUTER_TIMEOUT)
    except httpx.TimeoutException as e:
        raise _APIFailure(408, "The request timed out.") from e
    except httpx.HTTPError as e:
        raise _APIFailure(503, f"Could not reach {name}: {e}") from e

    try:
        body = res.json()
    except ValueError:
        body = {}
    # Errors come as {"error": {"code", "message"}}; OpenRouter sometimes sends them with HTTP 200.
    err = body.get("error") if isinstance(body, dict) else None
    if res.status_code >= 400 or err:
        err = err if isinstance(err, dict) else {}
        code = err.get("code") if isinstance(err.get("code"), int) else res.status_code
        raise _APIFailure(code if code >= 400 else 502, err.get("message") or res.text[:300] or "Unknown error",
                          _retry_after(res))

    choices = body.get("choices") or []
    if not choices:
        return []
    return _parse_json_reply((choices[0].get("message") or {}).get("content"))


def _json_prompt(prompt: str) -> list:
    return [{
        "role": "user",
        "content": prompt + '\nReply with JSON only: an object whose "items" array holds one object per day.',
    }]


def _openrouter_request(llm: LLM, api_key: str, prompt: str, item_model, max_tokens=None) -> list:
    payload = {
        "model": llm.model,
        "messages": _json_prompt(prompt),
        "temperature": 0.7,
        "top_p": 0.95,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": item_model.__name__.lower(), "strict": True, "schema": _json_schema(item_model)},
        },
    }
    headers = {"Authorization": f"Bearer {api_key}", "X-Title": "OJT Journal Maker"}
    return _chat_completions_request(OPENROUTER_URL, "OpenRouter", headers, payload)


def _groq_request(llm: LLM, api_key: str, prompt: str, item_model, max_tokens=None) -> list:
    payload = {
        "model": llm.model,
        "messages": _json_prompt(prompt),
        "temperature": 0.7,
        "top_p": 0.95,
        "max_tokens": min(max_tokens or MAX_OUTPUT_TOKENS, MAX_OUTPUT_TOKENS),
    }
    if llm.model.startswith(GROQ_STRICT_SCHEMA_PREFIXES):
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": item_model.__name__.lower(), "strict": True, "schema": _json_schema(item_model)},
        }
        payload["reasoning_effort"] = "low"  # reasoning tokens count against the free per-minute limit
    else:
        payload["response_format"] = {"type": "json_object"}
    headers = {"Authorization": f"Bearer {api_key}"}
    return _chat_completions_request(GROQ_URL, "Groq", headers, payload)


_BACKENDS = {"gemini": _gemini_request, "openrouter": _openrouter_request, "groq": _groq_request}


def call_model(llm: LLM, prompt: str, item_model, on_retry=None, max_tokens=None) -> list:
    """Send one request and return the parsed JSON (list of dicts).

    max_tokens is the expected reply size; only providers whose rate limits count it (Groq) use it.

    On a rate limit or overload the request moves straight on to the next key; only when every
    key has failed in a row does it wait (RETRY_DELAYS) and go round again.
    """
    waits = 0
    failed_in_row = 0
    while True:
        key_index = llm.next_key()
        try:
            return _BACKENDS[llm.provider](llm, llm.api_keys[key_index], prompt, item_model, max_tokens)
        except _APIFailure as e:
            if not e.retryable:
                raise _friendly_error(llm, e, key_index) from e
            failed_in_row += 1
            if failed_in_row < len(llm.api_keys):
                continue  # another key may still have quota
            if waits >= len(RETRY_DELAYS):
                raise _friendly_error(llm, e, key_index) from e
            delay = RETRY_DELAYS[waits]
            if e.retry_after:
                delay = max(delay, min(e.retry_after, MAX_RETRY_WAIT))
            delay = int(delay + 0.999)
            if on_retry:
                on_retry(delay)
            time.sleep(delay)
            waits += 1
            failed_in_row = 0


def split_work_into_days(llm: LLM, work_description: str, dates: list, num_days: int) -> list:
    prompt = f"""
You are a professional OJT training supervisor.

Divide the following work into EXACTLY {num_days} day-wise entries, numbered 1 to {num_days}.

RULES:
- No HR / meetings / company talk
- Only technical/project work
- Each day must be unique
- Maintain progression:
  understanding → planning → implementation → debugging → improvement
- Each day: 2–4 meaningful sentences
- No generic phrases
- No repetition
- No empty or incomplete entries
- Use college/student-level tools (avoid professional tools like Jira, Azure, enterprise software)

WORK:
{work_description}
"""

    by_day = {}
    for _ in range(MAX_ATTEMPTS):
        for item in call_model(llm, prompt, DayWork, max_tokens=num_days * 160 + 1000):
            day, work = item.get("day"), str(item.get("work", "")).strip()
            if isinstance(day, int) and 1 <= day <= num_days and work and not PLACEHOLDER_RE.match(work):
                by_day.setdefault(day, work)
        if len(by_day) == num_days:
            break
    if len(by_day) < num_days:
        raise AIError(
            f"{llm.label} only planned {len(by_day)} of {num_days} days. "
            "Please try again, or add more detail to your work description."
        )

    return [
        {"day": i, "date": format_date(dates[i - 1]) if i - 1 < len(dates) else "", "work": by_day[i]}
        for i in range(1, num_days + 1)
    ]


# ── Journal entries ───────────────────────────────────────────────────────────
# Lengths are sized to the boxes on the journal page (see FIELD_COORDS in pdf_filler.py):
# long enough to fill them, short enough not to be cut off.
JOURNAL_PROMPT = """
You write daily OJT (on-the-job training) journal entries for a college student's internship.

The student's whole internship, day by day, for context:
{timeline}

Write the journal entries for these days only: {days}.

Every entry must be specific to that day's work: name the actual feature, module, bug, screen,
dataset or concept involved. Each day must read differently from the others.

Fields (fill every one; never write "N/A", "None", "Various tools" or similar):
- my_space: a first-person reflection of 110-150 words, in 5-7 sentences: what the student set out
  to do, how it went, what was tricky, how they handled it, and how they feel about the progress.
- tasks_carried_out: 5-6 items. Each item is one complete sentence of 10-14 words describing a
  concrete task done that day. No numbering or bullets.
- key_learnings: 4-5 items. Each item is one complete sentence of 8-14 words about something
  specific learned or observed. No numbering or bullets.
- tools_used: 5-7 items, each formatted "Tool – what it was used for today", at most 50 characters.
  Use realistic student tools (e.g. VS Code, Git, GitHub, Python, JavaScript, React, Flask, Node.js,
  MySQL, PostgreSQL, Postman, Chrome DevTools, Figma, Linux terminal). No enterprise tools such as
  Jira, Azure or Salesforce.
- special_achievements: 2-3 sentences, 35-55 words, about a concrete result or milestone that day
  (something finished, fixed, improved or understood). Never leave it empty.

No HR, meetings or company-policy content.
"""


def _words(text: str) -> int:
    return len(str(text).split())


def _clean_items(items) -> list:
    if isinstance(items, str):
        items = items.split("\n")
    out = []
    for item in items or []:
        item = re.sub(r"^\s*(?:[-•*]|\d+[.)])\s*", "", str(item)).strip()
        if item and not PLACEHOLDER_RE.match(item):
            out.append(item)
    return out


def _check_entry(raw: dict):
    """Return (entry, too_short). entry is None when the reply is unusable."""
    entry = {
        "my_space": str(raw.get("my_space", "")).strip(),
        "tasks_carried_out": _clean_items(raw.get("tasks_carried_out")),
        "key_learnings": _clean_items(raw.get("key_learnings")),
        "tools_used": _clean_items(raw.get("tools_used")),
        "special_achievements": str(raw.get("special_achievements", "")).strip(),
    }
    for key in ("my_space", "special_achievements"):
        if not entry[key] or PLACEHOLDER_RE.match(entry[key]):
            return None, True
    if min(len(entry["tasks_carried_out"]), len(entry["key_learnings"]), len(entry["tools_used"])) < 2:
        return None, True
    too_short = (
        _words(entry["my_space"]) < 80
        or len(entry["tasks_carried_out"]) < 4
        or len(entry["key_learnings"]) < 3
        or len(entry["tools_used"]) < 4
        or _words(entry["special_achievements"]) < 20
    )
    return entry, too_short


def _as_page_fields(entry: dict) -> dict:
    return {
        "my_space": entry["my_space"],
        "tasks_carried_out": "\n".join(entry["tasks_carried_out"]),
        "key_learnings": "\n".join(entry["key_learnings"]),
        "tools_used": "\n".join(entry["tools_used"]),
        "special_achievements": entry["special_achievements"],
    }


def _generate_batch(llm: LLM, timeline: str, day_numbers: list, on_retry=None) -> dict:
    """Write entries for the given day numbers, retrying days that come back missing, empty or thin."""
    done, fallback = {}, {}
    pending = list(day_numbers)
    for attempt in range(MAX_ATTEMPTS):
        prompt = JOURNAL_PROMPT.format(timeline=timeline, days=", ".join(f"Day {d}" for d in pending))
        for raw in call_model(llm, prompt, JournalEntry, on_retry, max_tokens=len(pending) * 900 + 1000):
            day = raw.get("day")
            if day not in pending or day in done:
                continue
            entry, too_short = _check_entry(raw)
            if entry and not too_short:
                done[day] = entry
            elif entry:
                fallback.setdefault(day, entry)  # usable, just shorter than asked; keep in case retries don't do better
        pending = [d for d in pending if d not in done]
        if not pending:
            break
    for day in pending:
        if day in fallback:
            done[day] = fallback[day]
    return done


def generate_all_journals(llm: LLM, daily_data: list, on_progress=None, on_retry=None) -> list:
    """Return one page-ready entry per item in daily_data, in order. Raises AIError on failure.

    on_progress(done, total) is called as batches finish; on_retry(seconds) before waiting out a
    rate limit or overload, so the caller can tell the user why nothing is moving.
    """
    timeline = "\n".join(f"Day {d['day']} ({d['date']}): {d['work']}" for d in daily_data)
    day_numbers = [d["day"] for d in daily_data]
    size = PROVIDERS[llm.provider]["batch_size"]
    batches = [day_numbers[i:i + size] for i in range(0, len(day_numbers), size)]

    results = {}
    workers = min(PROVIDERS[llm.provider]["parallel"] * len(llm.api_keys), MAX_PARALLEL_TOTAL)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_generate_batch, llm, timeline, batch, on_retry) for batch in batches]
        for future in as_completed(futures):
            results.update(future.result())
            if on_progress:
                on_progress(len(results), len(day_numbers))

    missing = [d for d in day_numbers if d not in results]
    if missing:
        raise AIError(
            f"{llm.label} couldn't write {len(missing)} of {len(day_numbers)} days "
            f"(day {', '.join(map(str, missing[:5]))}{'…' if len(missing) > 5 else ''}). Please try again."
        )
    return [_as_page_fields(results[d]) for d in day_numbers]
