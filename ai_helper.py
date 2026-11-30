"""Journal writing for OJT Maker, backed by Gemini, OpenRouter or Groq.

Both providers get the same prompts and the same validation; only the transport differs.
"""
import json
import math
import os
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime

import httpx
from google import genai
from google.genai import errors, types
from pydantic import BaseModel

# The Gemini SDK uses httpx2 instead of httpx when it is installed.
_TIMEOUTS, _NETWORK_ERRORS = (httpx.TimeoutException,), (httpx.HTTPError,)
try:
    import httpx2
    _TIMEOUTS += (httpx2.TimeoutException,)
    _NETWORK_ERRORS += (httpx2.HTTPError,)
except ImportError:
    pass

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash")
# Used automatically while the default model is overloaded. A model the user typed in is never swapped.
GEMINI_ALT_MODEL = os.environ.get("GEMINI_ALT_MODEL", "gemini-3.5-flash-lite")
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

# batch_size: most days written per request. Small batches keep each reply well under the
# output limit; one request for a whole month got cut off and produced no entries.
# parallel: requests in flight for the whole run. Not multiplied by the number of keys: limits are
# per account/project, so keys from one account share a quota and more requests only means more 429s.
PROVIDERS = {
    "gemini": {"label": "Gemini", "default_model": GEMINI_MODEL, "batch_size": 7, "parallel": 2},
    "openrouter": {"label": "OpenRouter", "default_model": OPENROUTER_MODEL, "batch_size": 7, "parallel": 2},
    "groq": {"label": "Groq", "default_model": GROQ_MODEL, "batch_size": 5, "parallel": 1},
}

# Off by default: not every model accepts a thinking level. "low" or "minimal" can be much faster.
GEMINI_THINKING_LEVEL = os.environ.get("GEMINI_THINKING_LEVEL", "").strip().upper()
GEMINI_TIMEOUT = 90  # seconds per request

# Groq counts prompt + max_tokens against a per-minute limit (8,000 on gpt-oss-120b). Batches are
# sized to stay under this with some slack; a 413 halves the batch if the account's limit is lower.
GROQ_REQUEST_BUDGET = 7600

MAX_ATTEMPTS = 3  # requests for days that come back missing or unusable
MAX_THIN_ATTEMPTS = 2  # requests for days that are usable but short (the original plus one retry)
MAX_CALL_FAILURES = 4  # failed tries per request, per usable key
MAX_TIMEOUTS = 2  # each one already cost a full timeout
RETRY_DELAYS = [5, 15, 30]  # seconds to wait when the provider doesn't say how long
MAX_WAIT = 180  # seconds one request may spend waiting out limits while writing entries
MAX_SPLIT_WAIT = 65  # same, per planning request: just enough to outlast a per-minute limit
SPLIT_CHUNK_DAYS = 15
OUTLINE_CHARS = 60
MAX_OUTPUT_TOKENS = 16384

# Filler the model sometimes falls back to; never acceptable in a journal.
PLACEHOLDER_RE = re.compile(r"^\s*(n/?a|none|nil|-+|various( tools)?|tbd|not applicable)\s*\.?\s*$", re.IGNORECASE)


class AIError(Exception):
    """A provider failure with a message that can be shown to the user as-is."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class LLM:
    """Which provider, keys and model to write with.

    With several keys, a run switches to another when one hits a limit.
    """
    provider: str
    api_keys: tuple
    model: str

    @property
    def label(self) -> str:
        return PROVIDERS[self.provider]["label"]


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

DAILY_QUOTA_RE = re.compile(
    r"per[ _-]?day|\b(?:TPD|RPD)\b|free-models-per-day|daily (?:limit|quota)|limit: 0\b", re.IGNORECASE)

# What the user is told while a request waits.
WAIT_REASONS = {
    "rate_limit": "{name} per-minute limit reached on your key",
    "pacing": "Staying under {name}'s per-minute token limit",
    "overloaded": "{name}'s servers are overloaded",
    "timeout": "{name} took too long to answer",
    "network": "Could not reach {name}",
}


def wait_message(llm: "LLM", seconds: int, kind: str) -> str:
    return f"{WAIT_REASONS[kind].format(name=llm.label)}, continuing in {seconds} s..."


def _failure_kind(code, text: str) -> str:
    if code == 429:
        if DAILY_QUOTA_RE.search(text):
            return "daily_quota"
        # OpenRouter passes on its upstream's 429: the free model is crowded, not your key's limit.
        return "overloaded" if "upstream" in text.lower() else "rate_limit"
    if code == 408:
        return "timeout"
    if code is not None and code >= 500:
        return "overloaded"
    return "fatal"


class _APIFailure(Exception):
    """A failed request, normalised across providers."""

    def __init__(self, code, message, retry_after=None, kind=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_after = retry_after  # seconds, when the provider says how long to wait
        self.kind = kind or _failure_kind(code, message)


class _Stopped(Exception):
    """Another request already failed the run for good."""


class _Run:
    """State shared by every request of one split or generation."""

    def __init__(self, llm: "LLM", max_wait: float, on_retry=None):
        self.llm = llm
        self.max_wait = max_wait
        self.on_retry = on_retry
        self.stop = threading.Event()
        self.last_failure = None
        self._lock = threading.Lock()
        self._ready_at = [0.0] * len(llm.api_keys)
        self._usable = set(range(len(llm.api_keys)))
        self._clients = {}
        self.model = llm.model
        self._alternates = []
        if llm.provider == "gemini" and llm.model == GEMINI_MODEL and GEMINI_ALT_MODEL not in ("", GEMINI_MODEL):
            self._alternates = [GEMINI_MODEL, GEMINI_ALT_MODEL]
        self._overloaded = set()
        self._tokens = {}  # key index -> (remaining, limit, time read), Groq only

    def pick_key(self):
        """(key index, seconds until it may be used); (None, 0) when no key has quota left."""
        with self._lock:
            if not self._usable:
                return None, 0
            key = min(sorted(self._usable), key=lambda k: self._ready_at[k])
            return key, max(0.0, self._ready_at[key] - time.monotonic())

    def switch_model(self, failed_model: str) -> bool:
        """Move off an overloaded model. True when the other one has not been overloaded yet (try it now)."""
        with self._lock:
            if not self._alternates:
                return False
            self._overloaded.add(failed_model)
            other = next(m for m in self._alternates if m != failed_model)
            self.model = other
            return other not in self._overloaded

    def drop_alternate(self, model: str) -> bool:
        """Go back to the chosen model when the stand-in isn't available to this key."""
        with self._lock:
            if model == self.llm.model:
                return False
            self._alternates, self.model = [], self.llm.model
            return True

    def usable_keys(self) -> int:
        return len(self._usable)

    def failed(self, key: int, failure: _APIFailure, delay: float):
        with self._lock:
            self.last_failure = failure
            if failure.kind == "daily_quota":
                self._usable.discard(key)
            else:
                self._ready_at[key] = max(self._ready_at[key], time.monotonic() + delay)

    def sleep(self, seconds: float, kind: str):
        if self.stop.is_set():
            raise _Stopped()
        if self.on_retry and seconds >= 1:
            self.on_retry(math.ceil(seconds), kind)
        if self.stop.wait(seconds):
            raise _Stopped()

    def gemini_client(self, key: int):
        with self._lock:
            if key not in self._clients:
                self._clients[key] = genai.Client(
                    api_key=self.llm.api_keys[key],
                    http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT * 1000),
                )
            return self._clients[key]

    def note_tokens(self, key: int, headers):
        try:
            remaining = float(headers["x-ratelimit-remaining-tokens"])
            limit = float(headers["x-ratelimit-limit-tokens"])
        except (KeyError, ValueError):
            return
        if limit > 0:
            self._tokens[key] = (remaining, limit, time.monotonic())

    def pacing_delay(self, key: int, needed: int) -> float:
        """Seconds until the key's per-minute token allowance has refilled enough for this request."""
        if key not in self._tokens:
            return 0.0
        remaining, limit, read_at = self._tokens[key]
        short = min(needed, limit) - remaining
        return max(0.0, short / limit * 60 - (time.monotonic() - read_at))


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
            "Try a shorter work description, fewer days, or a model with a higher limit.", e.code
        )
    if e.code == 402:
        return AIError(f"Your {name} account is out of credits. Add credits, or pick a free model (one ending in ':free').")
    if e.kind == "daily_quota":
        which = "every key you entered" if len(llm.api_keys) > 1 else "your key"
        return AIError(
            f"The daily quota for {name} model '{llm.model}' is used up (or the model has no free quota) on {which}. "
            "Waiting a minute will not help: switch model or provider, or try again after the quota resets. "
            "Another key only helps if it belongs to a different account or project.", e.code)
    if e.kind == "rate_limit":
        return AIError(f"{name}'s per-minute limit was reached and did not clear in time. "
                       "Wait a minute and try again, or switch provider.", e.code)
    if e.kind == "timeout":
        return AIError(f"{name} model '{llm.model}' took too long to answer. Try again, or pick a faster model.", e.code)
    if e.kind == "network":
        return AIError(f"Could not reach {name}. Check the server's internet connection and try again.", e.code)
    if e.code == 404 or (e.code == 400 and "model" in msg.lower() and "valid" in msg.lower()):
        return AIError(f"The {name} model '{llm.model}' is not available. Pick a current model.")
    if e.kind == "overloaded":
        if llm.provider == "gemini":
            if llm.model == GEMINI_MODEL:
                return AIError("Gemini's servers are overloaded right now, and switching to its backup model did not help. "
                               "Try again in a few minutes, or pick Groq or OpenRouter.")
            other = GEMINI_ALT_MODEL if llm.model != GEMINI_ALT_MODEL else GEMINI_MODEL
            return AIError(
                f"Gemini model '{llm.model}' is overloaded right now. Change the model "
                f"(for example to '{other}') in the Model field, or try again in a minute."
            )
        return AIError(f"{name} is overloaded right now. Please try again in a minute.")
    return AIError(f"{name} request failed: {msg}")


def _salvage_items(text: str) -> list:
    """The complete objects at the start of a JSON array that was cut off part-way."""
    pos, items, decoder = text.find("[") + 1, [], json.JSONDecoder()
    if not pos:
        return []
    while True:
        while pos < len(text) and text[pos] in " \t\r\n,":
            pos += 1
        try:
            item, pos = decoder.raw_decode(text, pos)
        except json.JSONDecodeError:
            return items
        if isinstance(item, dict):
            items.append(item)


def _parse_json_reply(text: str) -> list:
    """Pull the list of items out of a model's JSON reply; [] when it isn't usable."""
    text = (text or "").strip()
    text = re.sub(r'^```(?:json)?\s*', '', text)
    text = re.sub(r'\s*```$', '', text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return _salvage_items(text)
    if isinstance(data, dict):
        data = data.get("items", next((v for v in data.values() if isinstance(v, list)), []))
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def _gemini_failure(e) -> _APIFailure:
    """Read the quota that was hit and the suggested wait out of a Gemini error."""
    body = e.details if isinstance(e.details, dict) else {}
    err = body.get("error") if isinstance(body.get("error"), dict) else body
    details = err.get("details")
    retry_after, kind = None, None
    for d in details if isinstance(details, list) else []:
        if not isinstance(d, dict):
            continue
        if m := re.fullmatch(r"([\d.]+)s", str(d.get("retryDelay", ""))):
            retry_after = float(m.group(1))
        for v in d.get("violations") or []:
            if isinstance(v, dict) and "PerDay" in str(v.get("quotaId", "")):
                kind = "daily_quota"
    return _APIFailure(e.code, str(e), retry_after, kind if e.code == 429 else None)


def _gemini_request(run: _Run, key: int, prompt: str, item_model, max_tokens=None, model=None) -> list:
    thinking = types.ThinkingConfig(thinking_level=GEMINI_THINKING_LEVEL) if GEMINI_THINKING_LEVEL else None
    try:
        response = run.gemini_client(key).models.generate_content(
            model=model or run.llm.model,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0.7,
                top_p=0.95,
                max_output_tokens=MAX_OUTPUT_TOKENS,
                response_mime_type="application/json",
                response_schema=list[item_model],
                thinking_config=thinking,
            ),
        )
    except errors.APIError as e:
        raise _gemini_failure(e) from e
    except _TIMEOUTS as e:
        raise _APIFailure(408, "The request timed out.") from e
    except _NETWORK_ERRORS as e:
        raise _APIFailure(503, f"Could not reach Gemini: {e}", kind="network") from e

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


def _chat_completions_request(run, key, url, name, headers, payload) -> list:
    """POST to an OpenAI-compatible chat completions endpoint and parse the JSON reply."""
    try:
        res = httpx.post(url, json=payload, headers=headers, timeout=OPENROUTER_TIMEOUT)
    except httpx.TimeoutException as e:
        raise _APIFailure(408, "The request timed out.") from e
    except httpx.HTTPError as e:
        raise _APIFailure(503, f"Could not reach {name}: {e}", kind="network") from e

    run.note_tokens(key, res.headers)
    try:
        body = res.json()
    except ValueError:
        body = {}
    # Errors come as {"error": {"code", "message"}}; OpenRouter sometimes sends them with HTTP 200.
    err = body.get("error") if isinstance(body, dict) else None
    if res.status_code >= 400 or err:
        err = err if isinstance(err, dict) else {}
        code = err.get("code") if isinstance(err.get("code"), int) else res.status_code
        code = code if code >= 400 else 502
        message = err.get("message") or res.text[:300] or "Unknown error"
        raise _APIFailure(code, message, _retry_after(res),
                          _failure_kind(code, f"{message} {json.dumps(err.get('metadata') or {})}"))

    choices = body.get("choices") or []
    if not choices:
        return []
    return _parse_json_reply((choices[0].get("message") or {}).get("content"))


def _json_prompt(prompt: str) -> list:
    return [{
        "role": "user",
        "content": prompt + '\nReply with JSON only: an object whose "items" array holds one object per day.',
    }]


def _openrouter_request(run: _Run, key: int, prompt: str, item_model, max_tokens=None) -> list:
    llm, api_key = run.llm, run.llm.api_keys[key]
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
    return _chat_completions_request(run, key, OPENROUTER_URL, "OpenRouter", headers, payload)


def _groq_request(run: _Run, key: int, prompt: str, item_model, max_tokens=None) -> list:
    llm, api_key = run.llm, run.llm.api_keys[key]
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
    return _chat_completions_request(run, key, GROQ_URL, "Groq", headers, payload)


_BACKENDS = {"gemini": _gemini_request, "openrouter": _openrouter_request, "groq": _groq_request}


def _request_tokens(prompt: str, max_tokens: int) -> int:
    """Rough size of a request as Groq bills it: prompt, schema and reserved reply."""
    return len(prompt) // 4 + 300 + max_tokens


def call_model(run: _Run, prompt: str, item_model, max_tokens=None) -> list:
    """Send one request and return the parsed JSON (list of dicts).

    max_tokens is the expected reply size; only providers whose rate limits count it (Groq) use it.

    A rate limit or overload rests that key for every request in the run and moves on to another.
    A used-up daily quota drops the key, since waiting cannot help.
    """
    llm = run.llm
    waited = 0.0
    failures = timeouts = 0
    while True:
        if run.stop.is_set():
            raise _Stopped()
        key, delay = run.pick_key()
        if key is None:
            raise _friendly_error(llm, run.last_failure)
        if delay > 0:
            if waited + delay > run.max_wait:
                raise _friendly_error(llm, run.last_failure, key)
            waited += delay
            run.sleep(delay, run.last_failure.kind)
            continue
        if max_tokens and (pace := run.pacing_delay(key, _request_tokens(prompt, max_tokens))) > 0:
            run.sleep(pace, "pacing")  # normal working speed, so not counted as waiting

        started = time.monotonic()
        try:
            model = run.model
            extra = {} if model == llm.model else {"model": model}
            items = _BACKENDS[llm.provider](run, key, prompt, item_model, max_tokens, **extra)
            print(f"[AI] {llm.provider} {model} key #{key + 1}: ok in {time.monotonic() - started:.1f}s")
            return items
        except _APIFailure as e:
            print(f"[AI] {llm.provider} {model} key #{key + 1}: {e.kind} ({e.code}) after "
                  f"{time.monotonic() - started:.1f}s, retry_after={e.retry_after}")
            if e.code in (400, 404) and run.drop_alternate(model):
                continue
            if e.kind == "overloaded" and run.switch_model(model):
                continue
            if e.kind == "fatal":
                raise _friendly_error(llm, e, key) from e
            failures += 1
            timeouts += e.kind == "timeout"
            backoff = RETRY_DELAYS[min((failures - 1) // len(llm.api_keys), len(RETRY_DELAYS) - 1)]
            run.failed(key, e, (e.retry_after or backoff) + random.uniform(0, 2))
            if timeouts >= MAX_TIMEOUTS or failures >= MAX_CALL_FAILURES * max(1, run.usable_keys()):
                raise _friendly_error(llm, e, key) from e


def split_work_into_days(llm: LLM, work_description: str, dates: list, num_days: int, on_retry=None) -> list:
    """Plan the days in chunks, so a long journal stays under reply and per-minute limits."""
    run = _Run(llm, MAX_SPLIT_WAIT, on_retry)
    by_day = {}
    for first in range(1, num_days + 1, SPLIT_CHUNK_DAYS):
        last = min(first + SPLIT_CHUNK_DAYS - 1, num_days)
        before = "\n".join(f"Day {d}: {by_day[d]}" for d in range(max(1, first - 2), first))
        _split_chunk(run, work_description, first, last, num_days, before, by_day)
    return [
        {"day": i, "date": format_date(dates[i - 1]) if i - 1 < len(dates) else "", "work": by_day[i]}
        for i in range(1, num_days + 1)
    ]


def _split_chunk(run: _Run, work_description: str, first: int, last: int, num_days: int, before: str, by_day: dict):
    llm = run.llm
    if first == 1 and last == num_days:
        position = ""
    else:
        position = (
            f"\nThese are days {first} to {last} of a {num_days}-day internship. Cover only the part of the work "
            "that belongs to this stretch, in proportion, leaving the rest for the other days.\n"
        )
    if before:
        position += f"\nThe days just before, to continue from without repeating:\n{before}\n"

    prompt = f"""
You are a professional OJT training supervisor.

Divide the following work into EXACTLY {last - first + 1} day-wise entries, numbered {first} to {last}.
{position}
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

    pending = list(range(first, last + 1))
    for _ in range(MAX_ATTEMPTS):
        ask = prompt
        if len(pending) < last - first + 1:
            ask += f"\nReturn only these days: {', '.join(map(str, pending))}.\n"
        for item in call_model(run, ask, DayWork, max_tokens=len(pending) * 160 + 1000):
            day, work = item.get("day"), str(item.get("work", "")).strip()
            if isinstance(day, int) and day in pending and work and not PLACEHOLDER_RE.match(work):
                by_day.setdefault(day, work)
        pending = [d for d in pending if d not in by_day]
        if not pending:
            return
    raise AIError(
        f"{llm.label} only planned {last - first + 1 - len(pending)} of days {first} to {last}. "
        "Please try again, or add more detail to your work description."
    )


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


def _reply_tokens(days: int) -> int:
    return days * 900 + 1000


def _batch_prompt(daily_data: list, day_numbers: list) -> str:
    """Full text for the days being written, a short outline of the rest for context."""
    lines = []
    for d in daily_data:
        work = " ".join(str(d["work"]).split())
        if d["day"] not in day_numbers and len(work) > OUTLINE_CHARS:
            work = work[:OUTLINE_CHARS].rsplit(" ", 1)[0] + "…"
        lines.append(f"Day {d['day']} ({d['date']}): {work}")
    return JOURNAL_PROMPT.format(timeline="\n".join(lines), days=", ".join(f"Day {n}" for n in day_numbers))


def _make_batches(llm: LLM, daily_data: list, day_numbers: list) -> list:
    size = PROVIDERS[llm.provider]["batch_size"]
    batches, rest = [], list(day_numbers)
    while rest:
        n = min(size, len(rest))
        if llm.provider == "groq":
            while n > 1 and _request_tokens(_batch_prompt(daily_data, rest[:n]), _reply_tokens(n)) > GROQ_REQUEST_BUDGET:
                n -= 1
        batches.append(rest[:n])
        rest = rest[n:]
    return batches


def _generate_batch(run: _Run, daily_data: list, day_numbers: list, save):
    """Write the given days, calling save(day, entry) as each is accepted.

    Missing or unusable days are asked for again; days that are only short get one more try.
    """
    fallback = {}
    pending = list(day_numbers)
    try:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                reply = call_model(run, _batch_prompt(daily_data, pending), JournalEntry, _reply_tokens(len(pending)))
            except AIError as e:
                if e.code != 413 or len(pending) < 2:
                    raise
                # Over the account's per-request limit. Bank the short versions first; better ones replace them.
                for day in pending:
                    if day in fallback:
                        save(day, _as_page_fields(fallback[day]))
                todo, pending = pending, []
                half = len(todo) // 2
                _generate_batch(run, daily_data, todo[:half], save)
                _generate_batch(run, daily_data, todo[half:], save)
                return
            for raw in reply:
                day = raw.get("day")
                if day not in pending:
                    continue
                entry, too_short = _check_entry(raw)
                if not entry:
                    continue
                if too_short:
                    fallback[day] = entry
                    continue
                pending.remove(day)
                save(day, _as_page_fields(entry))
            if attempt >= MAX_THIN_ATTEMPTS:
                for day in [d for d in pending if d in fallback]:
                    pending.remove(day)
                    save(day, _as_page_fields(fallback[day]))
            if not pending:
                return
    finally:
        # A failed retry must not cost the usable text already in hand.
        for day in pending:
            if day in fallback:
                save(day, _as_page_fields(fallback[day]))


def entry_key(item: dict) -> tuple:
    """Identifies an entry by what it was written from, so edited days are written again."""
    return item["day"], item["date"], item["work"]


def generate_all_journals(llm: LLM, daily_data: list, on_progress=None, on_retry=None, saved=None) -> list:
    """Return one page-ready entry per item in daily_data, in order. Raises AIError on failure.

    on_progress(done, total) is called as days finish; on_retry(seconds, kind) before waiting, so the
    caller can tell the user why nothing is moving. Finished entries go into `saved` (a dict) as they
    arrive; pass the same dict again after a failure to write only what is still missing.
    """
    saved = {} if saved is None else saved
    keys = {d["day"]: entry_key(d) for d in daily_data}
    run = _Run(llm, MAX_WAIT, on_retry)

    def missing():
        return [day for day, key in keys.items() if key not in saved]

    def save(day, entry):
        saved[keys[day]] = entry
        if on_progress and not run.stop.is_set():
            on_progress(len(keys) - len(missing()), len(keys))

    if on_progress and len(missing()) < len(keys):
        on_progress(len(keys) - len(missing()), len(keys))

    batches = _make_batches(llm, daily_data, missing())
    pool = ThreadPoolExecutor(max_workers=PROVIDERS[llm.provider]["parallel"])
    try:
        for future in as_completed([pool.submit(_generate_batch, run, daily_data, b, save) for b in batches]):
            future.result()
    except BaseException:
        run.stop.set()  # wakes waiting requests, so the failure is reported at once
        raise
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    if days := missing():
        raise AIError(
            f"{llm.label} couldn't write {len(days)} of {len(keys)} days "
            f"(day {', '.join(map(str, days[:5]))}{'…' if len(days) > 5 else ''}). Please try again."
        )
    return [saved[key] for key in keys.values()]
