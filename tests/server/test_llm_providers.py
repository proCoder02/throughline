"""AI providers (llm/): one place decides which provider and model does each job
(chat, fast, vision); .env lines can switch them; failover skips a provider that
ran out of credit; the resolver and summary go through the same place. No real
model calls -- a fake HTTP client stands in for the providers."""
import os, sys, time
sys.path.insert(0, os.getcwd())
for k in ("NVIDIA_API_KEY", "GROQ_API_KEY", "LLM_PROVIDERS", "LLM_CHAT_PROVIDERS", "LLM_FAST_PROVIDERS",
          "LLM_VISION_PROVIDERS", "GROQ_VISION_MODEL", "NVIDIA_MODEL", "GROQ_CHAT_MODEL", "CHAT_RESOLVER_MODEL",
          "LLM_MODEL_GROQ_VISION"):
    os.environ.pop(k, None)
os.environ.update(NVIDIA_API_KEY="test-n", GROQ_API_KEY="test-g", PYTHONIOENCODING="utf-8")
import requests  # noqa: E402
import llm  # noqa: E402
from llm import config, failover  # noqa: E402
import chat_followup, chat_summary  # noqa: E402

results = []
def check(n, c, x=""):
    results.append(bool(c)); print(("PASS " if c else "FAIL ") + n + (f"  -- {x}" if x != "" and not c else ""))

calls = []
class Resp:
    def __init__(self, code, content): self.status_code, self._content = code, content
    def raise_for_status(self):
        if self.status_code >= 400: raise requests.HTTPError(f"{self.status_code} error", response=self)
    def json(self): return {"choices": [{"message": {"content": self._content}}]}
def fake(*codes, content="hi"):
    script = list(codes)
    def post(url, json=None, timeout=None, headers=None):
        calls.append({"host": url.split("/")[2], "model": json["model"], "body": json, "timeout": timeout})
        return Resp(script.pop(0), content)
    return post
def reset():
    calls.clear(); failover._down_until.clear()
MSG = [{"role": "user", "content": "x"}]

check("chat: NVIDIA first, Groq backup", config.providers("chat") == ["nvidia", "groq"], config.providers("chat"))
check("fast: Groq first", config.providers("fast") == ["groq", "nvidia"])
check("vision: Groq first", config.providers("vision") == ["groq", "nvidia"])
check("Ollama and OpenRouter are gone", set(config.PROVIDERS) == {"nvidia", "groq"})
os.environ["LLM_FAST_PROVIDERS"] = "nvidia"
check("one .env line switches a job's provider", config.providers("fast") == ["nvidia"])
del os.environ["LLM_FAST_PROVIDERS"]
os.environ["LLM_PROVIDERS"] = "groq"
check("LLM_PROVIDERS still sets chat", config.providers("chat") == ["groq"])
del os.environ["LLM_PROVIDERS"]
os.environ["GROQ_VISION_MODEL"] = "legacy/vision"
check("older .env model names still honoured", config.model("groq", "vision") == "legacy/vision")
os.environ["LLM_MODEL_GROQ_VISION"] = "new/vision"
check("LLM_MODEL_<PROVIDER>_<JOB> wins", config.model("groq", "vision") == "new/vision")
del os.environ["GROQ_VISION_MODEL"], os.environ["LLM_MODEL_GROQ_VISION"]
os.environ.pop("NVIDIA_API_KEY")
check("a provider without a key is skipped", config.providers("chat") == ["groq"])
os.environ["NVIDIA_API_KEY"] = "test-n"

reset()
out = llm.text(MSG, post=fake(402, 200))
check("out of credit (402) -> the next provider answers", out == "hi" and failover.last_provider() == "groq"
      and [c["host"] for c in calls] == ["integrate.api.nvidia.com", "api.groq.com"], calls)
calls.clear(); llm.text(MSG, post=fake(200))
check("then it's skipped for that job", calls[0]["host"] == "api.groq.com")
calls.clear(); llm.text(MSG, job="vision", post=fake(200))
check("but not for other jobs", calls[0]["host"] == "api.groq.com" and calls[0]["model"] == config.model("groq", "vision"))
reset()
try:
    llm.text(MSG, job="fast", post=fake(413, 200))
except Exception:
    pass
calls.clear(); llm.text(MSG, job="fast", post=fake(200))
check("a too-big request (413) doesn't bench the provider", calls[0]["host"] == "api.groq.com")
reset()
def slow(url, json=None, timeout=None, headers=None):
    calls.append({"timeout": timeout}); time.sleep(0.4); raise requests.Timeout("slow")
try:
    llm.text(MSG, job="fast", timeout=0.6, post=slow)
except Exception:
    pass
check("a time budget covers all providers together", len(calls) == 1 and calls[0]["timeout"] <= 0.6, calls)

reset()
r = chat_followup.resolve_with_llm([{"role": "user", "content": "talk about Rahul"}], "and what did he say?",
                                   ["Rahul"], post=fake(200, content='{"standalone": "What did Rahul say?", "people": ["Rahul"]}'))
c = calls[0]
check("resolver goes through llm/ (fast job)", r and r["standalone"] == "What did Rahul say?" and c["host"] == "api.groq.com"
      and c["model"] == "openai/gpt-oss-20b" and c["body"].get("response_format") == {"type": "json_object"}
      and c["timeout"] <= 2.5, (r, c))
reset()
s = chat_summary.summarize("", [{"role": "user", "content": "hi"}], post=fake(200, content="A summary."))
check("thread summary goes through llm/ (fast job)", s == "A summary." and calls and calls[0]["model"] == "openai/gpt-oss-20b", (s, calls))
reset()
check("resolver returns None (never raises) when every provider fails",
      chat_followup.resolve_with_llm([], "and him?", post=fake(500, 500)) is None)

print(f"\n{sum(results)}/{len(results)} passed")
