"""Offline tests for the AI layer (no network, no keys). Run: python -m unittest test_ai_helper"""
import json
import threading
import time
import unittest
from unittest import mock

import httpx
from google.genai import errors

import ai_helper as ah


def entry(day, short=False):
    return {"day": day, "my_space": "word " * (20 if short else 120), "tasks_carried_out": ["did a thing"] * 5,
            "key_learnings": ["learned it"] * 4, "tools_used": ["Git – commits"] * 5,
            "special_achievements": "done " * 40}


def days(n, work="Built the login form. " * 10):
    return [{"day": i, "date": f"{i} June", "work": f"{i} {work}"} for i in range(1, n + 1)]


def asked(prompt):
    line = next(l for l in prompt.splitlines() if l.startswith("Write the journal entries"))
    return [int(x) for x in ah.re.findall(r"Day (\d+)", line)]


class Base(unittest.TestCase):
    def setUp(self):
        self.calls, self.sleeps = [], []
        self.clock = 0.0
        test = self

        def sleep(run, seconds, kind):
            if run.stop.is_set():
                raise ah._Stopped()
            test.sleeps.append((seconds, kind))
            test.clock += seconds

        for p in (mock.patch.object(ah._Run, "sleep", sleep), mock.patch("builtins.print"),
                  mock.patch.object(ah.time, "monotonic", lambda: test.clock),
                  mock.patch.object(ah.random, "uniform", lambda a, b: 0)):
            p.start()
            self.addCleanup(p.stop)

    def backend(self, fn, provider="gemini"):
        def wrapped(run, key, prompt, model, max_tokens):
            self.calls.append((key, prompt, max_tokens))
            return fn(key, prompt, len(self.calls))
        p = mock.patch.dict(ah._BACKENDS, {provider: wrapped})
        p.start()
        self.addCleanup(p.stop)


class Failures(Base):
    def test_daily_quota_never_sleeps(self):
        def fail(*_):
            raise ah._APIFailure(429, "Rate limit reached on tokens per day (TPD)")
        for provider in ah.PROVIDERS:
            self.calls.clear()
            self.backend(fail, provider)
            with self.assertRaisesRegex(ah.AIError, "daily quota"):
                ah.generate_all_journals(ah.make_llm(provider, "k"), days(30))
            self.assertLessEqual(len(self.calls), 2)
        self.assertEqual(self.sleeps, [])

    def test_daily_quota_moves_to_next_key(self):
        def fn(key, prompt, n):
            if key == 0:
                raise ah._APIFailure(429, "x", kind="daily_quota")
            return [entry(d) for d in asked(prompt)]
        self.backend(fn, "groq")
        self.assertEqual(len(ah.generate_all_journals(ah.make_llm("groq", "a,b"), days(10))), 10)
        self.assertEqual([c[0] for c in self.calls].count(0), 1)

    def test_retry_hint_honoured(self):
        def fn(key, prompt, n):
            if n == 1:
                raise ah._APIFailure(429, "per minute", 12)
            return [entry(d) for d in asked(prompt)]
        self.backend(fn, "groq")
        ah.generate_all_journals(ah.make_llm("groq", "k"), days(2))
        self.assertEqual(self.sleeps, [(12, "rate_limit")])

    def test_hint_longer_than_budget_fails_at_once(self):
        def fn(*_):
            raise ah._APIFailure(429, "per minute", 3000)
        self.backend(fn, "groq")
        with self.assertRaisesRegex(ah.AIError, "per-minute"):
            ah.generate_all_journals(ah.make_llm("groq", "k"), days(2))
        self.assertEqual(self.sleeps, [])

    def test_cooldown_shared_between_requests(self):
        run = ah._Run(ah.make_llm("gemini", "a"), 100)
        run.failed(0, ah._APIFailure(429, "x"), 20)
        self.assertEqual(run.pick_key(), (0, 20))

    def test_timeouts_give_up_after_two(self):
        def fn(*_):
            raise ah._APIFailure(408, "slow")
        self.backend(fn, "groq")
        with self.assertRaisesRegex(ah.AIError, "too long"):
            ah.generate_all_journals(ah.make_llm("groq", "k"), days(2))
        self.assertEqual(len(self.calls), 2)

    def test_kinds(self):
        for code, text, kind in [(429, "free-models-per-day", "daily_quota"), (429, "free-models-per-min", "rate_limit"),
                                 (429, "temporarily rate-limited upstream", "overloaded"), (503, "", "overloaded"),
                                 (429, "requests per day (RPD): Limit 1000", "daily_quota"), (401, "bad", "fatal")]:
            self.assertEqual(ah._failure_kind(code, text), kind, text)

    def test_gemini_error_details(self):
        def make(quota):
            return ah._gemini_failure(errors.ClientError(429, {"error": {"code": 429, "message": "Quota", "details": [
                {"violations": [{"quotaId": quota}]}, {"retryDelay": "17.5s"}]}}))
        minute, day = make("GenerateRequestsPerMinutePerProject"), make("GenerateRequestsPerDayPerProject")
        self.assertEqual((minute.kind, minute.retry_after), ("rate_limit", 17.5))
        self.assertEqual(day.kind, "daily_quota")

    def test_chat_http_errors(self):
        run = ah._Run(ah.make_llm("openrouter", "k"), 10)
        body = {"error": {"code": 429, "message": "Provider returned error", "metadata": {"raw": "rate-limited upstream"}}}
        with mock.patch.object(ah.httpx, "post", return_value=httpx.Response(200, json=body)):
            with self.assertRaises(ah._APIFailure) as c:
                ah._openrouter_request(run, 0, "p", ah.DayWork)
        self.assertEqual(c.exception.kind, "overloaded")

    def test_gemini_timeout_and_client_reuse(self):
        run = ah._Run(ah.make_llm("gemini", "k"), 10)
        client = run.gemini_client(0)
        self.assertIs(client, run.gemini_client(0))
        with mock.patch.object(client.models, "generate_content", side_effect=httpx.ReadTimeout("x")):
            with self.assertRaises(ah._APIFailure) as c:
                ah._gemini_request(run, 0, "p", ah.DayWork)
        self.assertEqual(c.exception.kind, "timeout")


class ModelFallback(Base):
    def use(self, bad):
        self.models = []

        def fn(run, key, prompt, item, max_tokens, model=None):
            model = model or run.llm.model
            self.models.append(model)
            if model in bad:
                raise ah._APIFailure(bad[model], "failed")
            return [entry(d) for d in asked(prompt)]
        p = mock.patch.dict(ah._BACKENDS, {"gemini": fn})
        p.start()
        self.addCleanup(p.stop)

    def write(self, model=""):
        return ah.generate_all_journals(ah.make_llm("gemini", "k", model), days(5))

    def test_overload_switches_without_waiting(self):
        self.use({ah.GEMINI_MODEL: 503})
        self.assertEqual(len(self.write()), 5)
        self.assertEqual((self.models, self.sleeps), ([ah.GEMINI_MODEL, ah.GEMINI_ALT_MODEL], []))

    def test_both_overloaded_alternates_then_fails(self):
        self.use({ah.GEMINI_MODEL: 503, ah.GEMINI_ALT_MODEL: 503})
        with self.assertRaisesRegex(ah.AIError, "backup model did not help"):
            self.write()
        self.assertEqual(len(self.models), 1 + ah.MAX_CALL_FAILURES)

    def test_missing_alternate_goes_back(self):
        self.use({ah.GEMINI_MODEL: 503, ah.GEMINI_ALT_MODEL: 404})
        with self.assertRaisesRegex(ah.AIError, "overloaded"):
            self.write()
        self.assertEqual(self.models.count(ah.GEMINI_ALT_MODEL), 1)

    def test_typed_model_is_never_swapped(self):
        self.use({"my-model": 503})
        with self.assertRaises(ah.AIError):
            self.write("my-model")
        self.assertEqual(set(self.models), {"my-model"})


class Writing(Base):
    def test_resume_writes_only_missing_and_edited(self):
        def fn(key, prompt, n):
            if n == 2:
                raise ah._APIFailure(429, "x", kind="daily_quota")
            return [entry(d) for d in asked(prompt)]
        self.backend(fn, "groq")
        saved, data, llm = {}, days(10), ah.make_llm("groq", "k")
        with self.assertRaises(ah.AIError):
            ah.generate_all_journals(llm, data, saved=saved)
        kept = len(saved)
        self.assertGreater(kept, 0)
        data[0] = {**data[0], "work": "edited"}
        self.calls.clear()
        self.backend(lambda key, prompt, n: [entry(d) for d in asked(prompt)], "groq")
        ah.generate_all_journals(llm, data, saved=saved)
        self.assertEqual([d for c in self.calls for d in asked(c[1])], [1] + list(range(kept + 1, 11)))

    def test_thin_day_retried_once_then_accepted(self):
        self.backend(lambda k, p, n: [entry(d, short=True) for d in asked(p)])
        self.assertEqual(len(ah.generate_all_journals(ah.make_llm("gemini", "k"), days(3))), 3)
        self.assertEqual(len(self.calls), 2)

    def test_413_halves_batch(self):
        def fn(key, prompt, n):
            if len(asked(prompt)) > 2:
                raise ah._APIFailure(413, "too large")
            return [entry(d) for d in asked(prompt)]
        self.backend(fn, "groq")
        self.assertEqual(len(ah.generate_all_journals(ah.make_llm("groq", "k"), days(9))), 9)

    def test_413_on_thin_retry_keeps_the_better_text(self):
        def fn(key, prompt, n):
            if n == 2:
                raise ah._APIFailure(413, "too large")
            return [entry(d, short=n == 1) for d in asked(prompt)]
        self.backend(fn, "groq")
        out = ah.generate_all_journals(ah.make_llm("groq", "k"), days(2))
        self.assertTrue(all(len(e["my_space"].split()) == 120 for e in out))

    def test_groq_requests_fit_the_limit(self):
        llm = ah.make_llm("groq", "k")
        for n in (22, 30, 45, 60, 90):
            data = days(n)
            batches = ah._make_batches(llm, data, [d["day"] for d in data])
            self.assertEqual([d for b in batches for d in b], list(range(1, n + 1)))
            for b in batches:
                self.assertLess(ah._request_tokens(ah._batch_prompt(data, b), ah._reply_tokens(len(b))), 8000)

    def test_groq_pacing(self):
        run = ah._Run(ah.make_llm("groq", "k"), 10)
        run.note_tokens(0, {"x-ratelimit-remaining-tokens": "2000", "x-ratelimit-limit-tokens": "8000"})
        self.assertEqual(run.pacing_delay(0, 6000), 30)
        self.assertEqual(run.pacing_delay(0, 1000), 0)

    def test_cut_off_json_salvaged(self):
        text = json.dumps({"items": [entry(1), entry(2)]})[:-40]
        self.assertEqual([i["day"] for i in ah._parse_json_reply(text)], [1])
        self.assertEqual(ah._parse_json_reply("sorry"), [])

    def test_split_in_chunks_asks_only_for_missing(self):
        def fn(key, prompt, n):
            lo, hi = map(int, ah.re.search(r"numbered (\d+) to (\d+)", prompt).groups())
            return [{"day": d, "work": f"work {d}"} for d in range(lo, hi + 1) if not (n == 1 and d == 3)]
        self.backend(fn)
        out = ah.split_work_into_days(ah.make_llm("gemini", "k"), "w", [], 40)
        self.assertEqual([d["day"] for d in out], list(range(1, 41)))
        self.assertEqual(len(self.calls), 4)
        self.assertIn("Return only these days: 3.", self.calls[1][1])


class RealThreads(unittest.TestCase):
    def test_fatal_error_wakes_waiters_and_cancels_queue(self):
        calls, lock = [], threading.Lock()

        def fn(run, key, prompt, model, max_tokens):
            with lock:
                calls.append(1)
                n = len(calls)
            if n == 1:
                raise ah._APIFailure(429, "minute", 60)  # this request would wait a minute
            time.sleep(0.2)
            raise ah._APIFailure(401, "bad key")

        with mock.patch.dict(ah._BACKENDS, {"gemini": fn}), mock.patch("builtins.print"):
            started = time.monotonic()
            llm = ah.make_llm("gemini", "a,b")
            with self.assertRaisesRegex(ah.AIError, "rejected"):
                ah.generate_all_journals(llm, days(60))
        self.assertLess(time.monotonic() - started, 5)
        self.assertLess(len(calls), 6)


class Server(unittest.TestCase):
    def test_second_generate_is_refused(self):
        import asyncio
        import main
        main.tasks["t"] = {"running": True}
        self.addCleanup(main.tasks.pop, "t")
        req = main.GenerateRequest(task_id="t", api_key="k", daily_work=[])
        self.assertEqual(asyncio.run(main.generate(req)).status_code, 409)


if __name__ == "__main__":
    unittest.main()
