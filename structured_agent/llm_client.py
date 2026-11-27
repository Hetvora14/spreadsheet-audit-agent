"""Mistral transport for the orchestrator: retry with backoff, reasoning-chunk
handling, outbound thinking-strip, and a deterministic prompt_cache_key. Pure
transport — never interprets tool calls or touches audit state. Redaction
happens in the caller so exactly one choke point builds every outbound
payload.
"""
import hashlib
import json
import os

_MISTRAL_URL = "https://api.mistral.ai/v1/chat/completions"
_MAX_RETRIES = 6                # total attempts on a throttled/transient call
# leaves margin under Mistral's 262,144-token window once the context
# budget (default 220,000) is reserved, well above ordinary completion length
_MAX_TOKENS = 16000


def load_env() -> None:
    """Load KEY=VALUE lines (never overriding the real environment) from
    structured_agent/.env, so no `export` is needed for MISTRAL_API_KEY."""
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, ".env")
    if not os.path.exists(path):
        return
    for line in open(path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


def post_with_retry(payload, timeout=180, max_retries=_MAX_RETRIES):
    """POST to Mistral with retry + backoff + jitter on 429/5xx, honoring
    Retry-After. A 4xx error raises immediately with the response body."""
    import random
    import time
    import requests
    headers = {"Authorization": "Bearer %s" % os.environ["MISTRAL_API_KEY"]}
    last = None
    for attempt in range(max_retries):
        retry_after = None
        try:
            r = requests.post(_MISTRAL_URL, headers=headers, json=payload,
                              timeout=timeout)
        except requests.exceptions.RequestException as e:
            last = e                                   # network hiccup -> retry
        else:
            if r.status_code == 429 or 500 <= r.status_code < 600:
                last = requests.exceptions.HTTPError(
                    "%s: %s" % (r.status_code, r.text[:120]))
                ra = r.headers.get("Retry-After")
                if ra and ra.replace(".", "", 1).isdigit():
                    retry_after = float(ra)
            else:
                if 400 <= r.status_code < 500:
                    raise requests.exceptions.HTTPError(
                        "%s: %s" % (r.status_code, r.text[:300]), response=r)
                return r
        if attempt == max_retries - 1:
            break
        delay = retry_after if retry_after is not None else min(2 ** attempt, 30)
        time.sleep(delay + random.uniform(0, 0.5))
    raise last if last else RuntimeError("Mistral request failed")


def content_text(content):
    """Normalize an assistant message's content to plain text — reasoning
    models return a list of chunks; only type=="text" chunks are the answer."""
    if isinstance(content, list):
        return "\n".join(c.get("text") or "" for c in content
                         if isinstance(c, dict) and c.get("type") == "text")
    return content


def extract_reasoning(message):
    """Read-side mirror of strip_thinking(): joins a response message's
    type=="thinking" chunks before they're dropped on the next round. Each
    thinking chunk nests its text one level deeper than a plain text chunk:
      {"type": "thinking", "thinking": [{"type": "text", "text": "..."}]}
    """
    content = message.get("content")
    if not isinstance(content, list):
        return ""
    parts = []
    for chunk in content:
        if not (isinstance(chunk, dict) and chunk.get("type") == "thinking"):
            continue
        for sub in chunk.get("thinking") or []:
            if isinstance(sub, dict) and sub.get("type") == "text":
                parts.append(sub.get("text") or "")
    return "\n".join(parts)


def strip_thinking(messages):
    """Drop "thinking" chunks from prior assistant turns before POSTing, so
    the request prefix stays byte-stable and prompt caching keeps hitting.
    Never mutates the caller's `messages` list."""
    out = []
    for m in messages:
        if m.get("role") == "assistant" and isinstance(m.get("content"), list):
            kept = [c for c in m["content"]
                    if not (isinstance(c, dict) and c.get("type") == "thinking")]
            if not kept and not m.get("tool_calls"):
                # the API rejects an assistant message with neither content
                # nor tool_calls — keep the rare thinking-only turn verbatim
                out.append(m)
                continue
            m = dict(m)
            m["content"] = kept if kept else ""
        out.append(m)
    return out


def cache_key(model, prompt):
    """Deterministic prompt_cache_key: same model + same goal prompt -> the
    identical prompt+schema prefix bills at the cached input rate."""
    return "orchestrator-" + hashlib.sha256(
        ("%s\n%s" % (model, prompt)).encode("utf-8")).hexdigest()[:32]


def build_payload(model, messages, tools, goal_prompt,
                  reasoning_effort=None, temperature=0.0):
    payload = {
        "model": model,
        "temperature": temperature,
        "max_tokens": _MAX_TOKENS,
        "prompt_cache_key": cache_key(model, goal_prompt),
        "tools": tools,
        "tool_choice": "any",           # the run advances ONLY via actions
        # lets several independent checks share one round instead of each
        # paying a full conversation re-send
        "parallel_tool_calls": True,
        "messages": strip_thinking(messages),
    }
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
        # reasoning mode defaults top_p to 0.95, rejected under greedy sampling
        payload["top_p"] = 1
    return payload


def was_truncated(response_json):
    """True when the model hit the max_tokens ceiling mid-completion — the
    round then arrives with no tool call, which otherwise looks identical
    to the model simply failing to call a tool."""
    try:
        return (response_json.get("choices") or [{}])[0].get(
            "finish_reason") == "length"
    except (AttributeError, IndexError, TypeError):
        return False


def tally_usage(usage, response_json):
    u = response_json.get("usage") or {}
    usage["requests"] = usage.get("requests", 0) + 1
    usage["prompt_tokens"] = usage.get("prompt_tokens", 0) + (u.get("prompt_tokens") or 0)
    usage["completion_tokens"] = (usage.get("completion_tokens", 0)
                                  + (u.get("completion_tokens") or 0))
    usage["cached_tokens"] = usage.get("cached_tokens", 0) + (
        (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
    return usage


def parse_tool_calls(message):
    """[(call_id, name, raw_arguments_string_or_dict), ...] — no salvage from
    prose, no near-match execution; the caller validates names/args."""
    calls = []
    for call in message.get("tool_calls") or []:
        function = call.get("function") if isinstance(call, dict) else None
        function = function if isinstance(function, dict) else {}
        calls.append((
            call.get("id"),
            str(function.get("name") or ""),
            function.get("arguments") or "{}",
        ))
    return calls


def is_malformed_tool_call_name(name, all_actions):
    """True if `name` is a registered action name with a stray JSON object
    glued directly onto the front, no separator — a Mistral API-side
    tool-call corruption. Detection is structural: the suffix must exactly
    match a real action name, and the prefix must itself parse as JSON."""
    for action in all_actions:
        if name.endswith(action) and len(name) > len(action):
            prefix = name[:-len(action)]
            try:
                json.loads(prefix)
            except (TypeError, ValueError):
                continue
            return True
    return False


def has_malformed_tool_call(message, all_actions):
    """True if any tool_call in `message` has the corruption shape above."""
    for call in message.get("tool_calls") or []:
        function = call.get("function") if isinstance(call, dict) else None
        name = (function or {}).get("name") or "" if isinstance(function, dict) else ""
        if is_malformed_tool_call_name(name, all_actions):
            return True
    return False


def dump_result(result):
    return json.dumps(result, ensure_ascii=False, default=str)
