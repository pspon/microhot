import json
from datetime import UTC, datetime

import httpx
from conftest import NOW, FakeLLM

from microhot.llm import Router, UsageLog
from microhot.llm.adapters import LLMError, LLMResult, call_openai
from microhot.llm.usage import same_model
from microhot.pipeline import summary_lines
from microhot.render import SiteBuilder
from microhot.store import Store


def _router(project, fake, environ):
    usage = UsageLog(project.data_dir / "usage", project.tz)
    return Router(project, usage, NOW, adapter=fake, environ=environ, sleep=lambda s: None)


def _ok(data):
    return None


def test_unconfigured_providers_are_never_called(project):
    fake = FakeLLM()
    router = _router(project, fake, {"ANTHROPIC_API_KEY": "k"})
    assert router.chain("triage") == ["claude"]
    assert "gemini" in router.unconfigured and "GEMINI_API_KEY" in router.unconfigured["gemini"]
    # Cloudflare needs both its token and the account id in the URL.
    assert "CLOUDFLARE_ACCOUNT_ID" in router.unconfigured["cloudflare"]
    result = router.complete_json("triage", "sys", "[1] published x\nTitle: Acme releases model", {}, "triage", _ok, 100)
    assert result.provider == "claude"
    assert {c[0] for c in fake.calls} == {"claude"}


def test_rate_limit_tries_next_model_then_next_provider(project):
    # Each Gemini model gets one try and one retry; two failures switch the provider off for the run.
    fake = FakeLLM(fail={"gemini": [LLMError("rate", "429")] * 4})
    router = _router(project, fake, {"GEMINI_API_KEY": "g", "ANTHROPIC_API_KEY": "a"})
    result = router.complete_json("triage", "sys", "[1] published x\nTitle: t", {}, "triage", _ok, 100)
    assert result.provider == "claude"
    assert [c[1] for c in fake.calls if c[0] == "gemini"] == ["gemini-3.5-flash-lite"] * 2 + ["gemini-3.1-flash-lite"] * 2
    # Later calls in the same run skip Gemini entirely.
    router.complete_json("triage", "sys", "x", {}, "triage", _ok, 100)
    assert [c[0] for c in fake.calls].count("gemini") == 4


def test_rate_limit_on_one_model_falls_back_to_the_next_model(project):
    fake = FakeLLM(fail={"gemini": [LLMError("rate", "429"), LLMError("rate", "429")]})
    router = _router(project, fake, {"GEMINI_API_KEY": "g"})
    result = router.complete_json("triage", "sys", "x", {}, "triage", _ok, 100)
    assert (result.provider, result.model) == ("gemini", "gemini-3.1-flash-lite")


def test_invalid_json_gets_one_repair_attempt(project):
    fake = FakeLLM(fail={"gemini": ["not json at all"]})
    router = _router(project, fake, {"GEMINI_API_KEY": "g"})
    result = router.complete_json("triage", "sys", "[1] published x\nTitle: t", {}, "triage", _ok, 100)
    assert result.provider == "gemini"
    assert len(fake.calls) == 2


def test_rejected_key_turns_provider_off_for_the_run(project):
    fake = FakeLLM(fail={"gemini": [LLMError("auth", "401")]})
    router = _router(project, fake, {"GEMINI_API_KEY": "bad", "DEEPSEEK_API_KEY": "d"})
    first = router.complete_json("triage", "sys", "x", {}, "triage", _ok, 100)
    assert first.provider == "deepseek" and router.disabled["gemini"] == "key rejected"
    router.complete_json("triage", "sys", "x", {}, "triage", _ok, 100)
    assert [c[0] for c in fake.calls].count("gemini") == 1


def test_unknown_model_moves_to_the_providers_next_model(project):
    fake = FakeLLM(fail={"gemini": [LLMError("not_found", "404")]})
    router = _router(project, fake, {"GEMINI_API_KEY": "g"})
    result = router.complete_json("triage", "sys", "x", {}, "triage", _ok, 100)
    assert result.model == "gemini-3.1-flash-lite"


def test_bad_request_steps_json_mode_down(project):
    fake = FakeLLM(fail={"gemini": [LLMError("bad_request", "400 response_format")]})
    router = _router(project, fake, {"GEMINI_API_KEY": "g"})
    router.complete_json("triage", "sys", "x", {}, "triage", _ok, 100)
    assert [c[3] for c in fake.calls] == ["schema", "object"]


def test_bad_request_about_an_extra_parameter_drops_it_first(project):
    fake = FakeLLM(fail={"gemini": [LLMError("bad_request", "HTTP 400: unknown field reasoning_effort")]})
    router = _router(project, fake, {"GEMINI_API_KEY": "g"})
    router.complete_json("triage", "sys", "x", {}, "triage", _ok, 100)
    assert [c[3] for c in fake.calls] == ["schema", "schema"]  # same JSON mode, extras removed
    assert ("gemini", "gemini-3.5-flash-lite") in router.no_extra


def test_daily_call_cap_stops_everything(project):
    project.llm["max_calls_per_day"] = 1
    fake = FakeLLM()
    router = _router(project, fake, {"GEMINI_API_KEY": "g"})
    assert router.complete_json("triage", "sys", "x", {}, "triage", _ok, 100) is not None
    assert router.complete_json("triage", "sys", "x", {}, "triage", _ok, 100) is None
    assert router.exhausted and len(fake.calls) == 1


def test_paid_provider_respects_its_dollar_cap(project):
    usage = UsageLog(project.data_dir / "usage", project.tz)
    usage.append({"ts": "2026-10-20T10:00:00Z", "day": "2026-10-20", "provider": "claude", "usd": 0.05, "ok": True})
    fake = FakeLLM()
    router = Router(project, usage, NOW, adapter=fake, environ={"ANTHROPIC_API_KEY": "a"}, sleep=lambda s: None)
    assert router.complete_json("triage", "sys", "x", {}, "triage", _ok, 100) is None
    assert fake.calls == [] and "claude" in router.budget_skips


def test_usage_is_logged_with_cost(project):
    fake = FakeLLM()
    router = _router(project, fake, {"ANTHROPIC_API_KEY": "a"})
    router.complete_json("triage", "sys", "x", {}, "triage", _ok, 100)
    rows = UsageLog(project.data_dir / "usage", project.tz).rows_for_day(NOW)
    assert len(rows) == 1 and rows[0]["provider"] == "claude" and rows[0]["usd"] > 0
    assert json.loads(json.dumps(rows[0]))["ok"] is True


def test_a_run_that_crosses_into_the_next_month_still_counts_its_calls(project):
    usage = UsageLog(project.data_dir / "usage", project.tz)
    started = datetime(2026, 11, 1, 3, 59, tzinfo=UTC)  # 23:59 on October 31 in Toronto
    usage.append({"ts": "2026-11-01T04:01:00Z", "day": "2026-10-31", "provider": "claude", "usd": 0.02, "ok": True})
    assert usage.today_totals(started) == (1, {"claude": 0.02})


def test_usage_shows_each_model_its_errors_and_who_answered(project):
    def fake(provider, model, *args, **kwargs):
        if provider.name == "gemini":
            raise LLMError("timeout", "timeout: secret detail")
        return LLMResult(text="{}", input_tokens=5, output_tokens=2, served="vendor/surprise-model")

    router = _router(project, fake, {"GEMINI_API_KEY": "a", "GROQ_API_KEY": "b"})
    asked = project.providers["groq"].models[0]
    assert router.complete_json("triage", "sys", "x", {}, "triage", _ok, 100).model == asked

    rows = UsageLog(project.data_dir / "usage", project.tz).rows_for_day(NOW)
    table = {(r["provider"], r["model"]): r for r in UsageLog.summarize(rows)}
    first = table["gemini", project.providers["gemini"].models[0]]
    assert first["calls"] == first["failed"] == 2 and first["errors"] == {"timeout": 2}
    assert table["groq", asked]["errors"] == {} and table["groq", asked]["served"] == ["vendor/surprise-model"]
    assert UsageLog.recent_errors(rows)[0]["kind"] == "timeout"

    # The run log can be public: it names the model and the kind of error, never the error's text.
    log = "\n".join(summary_lines({"llm": router.summary()}))
    assert f"gemini/{first['model']}: 0 ok, failed: 2 timeout" in log and "secret detail" not in log

    SiteBuilder(project, Store(project.data_dir, project.tz), {}, {}, NOW, run_summary={}).build()
    about = (project.public_dir / "about.html").read_text(encoding="utf-8")
    assert first["model"] in about and "2 × timed out" in about and "answered by vendor/surprise-model" in about
    assert "2 × 逾時" in (project.public_dir / "zh-tw" / "about.html").read_text(encoding="utf-8")


def test_same_model_ignores_prefixes_free_and_dates():
    assert same_model("gemini-3.8-flash", "models/gemini-3.8-flash")
    assert same_model("z-ai/glm-5.3:free", "z-ai/glm-5.3")
    assert same_model("claude-haiku-5-5", "claude-haiku-5-5-20261001")
    assert not same_model("gemini-3.8-flash", "gemini-3.8-flash-lite")
    assert not same_model("openrouter/free", "z-ai/glm-5.3:free")


def test_the_configured_model_is_sent_and_the_served_one_recorded(project):
    sent = {}

    def handler(request):
        sent.update(json.loads(request.content))
        return httpx.Response(200, json={"model": "models/served", "choices": [{"message": {"content": "{}"}}]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = call_openai(
            project.providers["gemini"], "gemini-x", "s", "u", 10, "object", {}, "n", True, client, environ={"GEMINI_API_KEY": "k"}
        )
    assert sent["model"] == "gemini-x" and result.served == "models/served"
