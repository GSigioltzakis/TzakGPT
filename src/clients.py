import os

import httpx
from openai import OpenAI
from dotenv import load_dotenv

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(SCRIPT_DIR, "../.env"))


# ---------------------------------------------------------------------------
# Model registry
#
# Every capability assumption about a model lives here.  To pick up a new
# DeepSeek release, change the id (or set TZAK_MODEL_FLASH_ID /
# TZAK_MODEL_PRO_ID in .env) -- no other code needs to change.
# ---------------------------------------------------------------------------

DEFAULT_CONTEXT_WINDOW = 600_000
FALLBACK_CONTEXT_WINDOW = 128_000


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or "").strip() or default


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _build_models() -> dict:
    context = _env_int("TZAK_CONTEXT_WINDOW", DEFAULT_CONTEXT_WINDOW)
    return {
        "flash": {
            "key": "flash",
            "id": _env("TZAK_MODEL_FLASH_ID", "deepseek-v4-flash"),
            "display": "Flash",
            "context_window": context,
            "max_output_tokens": _env_int("TZAK_MAX_OUTPUT_TOKENS", 0),
            "supports_stream_usage": True,
            "supports_reasoning": True,
            "known": True,
        },
        "pro": {
            "key": "pro",
            "id": _env("TZAK_MODEL_PRO_ID", "deepseek-v4-pro"),
            "display": "Pro",
            "context_window": context,
            "max_output_tokens": _env_int("TZAK_MAX_OUTPUT_TOKENS", 0),
            "supports_stream_usage": True,
            "supports_reasoning": True,
            "known": True,
        },
    }


MODELS = _build_models()

BASE_URL = _env("DEEPSEEK_BASE_URL", "https://api.deepseek.com")


def _synthetic_spec(model_id: str) -> dict:
    """Build a conservative spec for a model we have no table entry for.

    This is the escape hatch that makes a brand-new DeepSeek release usable
    without touching code: point TZAK_MODEL / set_model() at the new id.
    """
    return {
        "key": model_id,
        "id": model_id,
        "display": model_id,
        "context_window": _env_int("TZAK_CONTEXT_WINDOW", FALLBACK_CONTEXT_WINDOW),
        "max_output_tokens": _env_int("TZAK_MAX_OUTPUT_TOKENS", 0),
        "supports_stream_usage": True,
        "supports_reasoning": True,
        "known": False,
    }


def resolve_spec(value: str) -> dict:
    """Resolve a registry key, display name or full model id into a spec dict."""
    if not value or not value.strip():
        return dict(MODELS["flash"])
    raw = value.strip()
    low = raw.lower()

    if low in MODELS:
        return dict(MODELS[low])

    for spec in MODELS.values():
        if spec["id"].lower() == low or spec["display"].lower() == low:
            return dict(spec)

    return _synthetic_spec(raw)


# Default model -- override with TZAK_MODEL, or at runtime via set_model()
_current = resolve_spec(_env("TZAK_MODEL", "flash"))

# Reusable API client -- created once, shared across calls
_client: OpenAI | None = None
_timeout = httpx.Timeout(60.0, connect=15.0)


def _get_client() -> OpenAI:
    """Return a lazily-initialised OpenAI client pointed at DeepSeek."""
    global _client
    if _client is None:
        api_key = os.getenv("DEEP_KEY")
        if not api_key:
            raise RuntimeError("DEEP_KEY not found in environment.")
        _client = OpenAI(
            base_url=BASE_URL,
            api_key=api_key,
            timeout=_timeout,
        )
    return _client


def set_model(model: str):
    """Change the model used for all subsequent API calls.

    Accepts a registry key ('flash' / 'pro'), a display name, or a full id.
    """
    global _current
    _current = resolve_spec(model)


def get_model() -> str:
    """Return the current model id (e.g. 'deepseek-v4-pro')."""
    return _current["id"]


def get_model_display() -> str:
    """Return a short display name for the current model ('Pro', 'Flash', ...)."""
    return _current["display"]


def get_model_spec() -> dict:
    """Return a copy of the active model's capability spec."""
    return dict(_current)


def get_context_window() -> int:
    """Return the active model's context window in tokens."""
    return int(_current.get("context_window") or DEFAULT_CONTEXT_WINDOW)


def _request_kwargs(messages, tools, spec, stream=False) -> dict:
    kwargs = {"model": spec["id"], "messages": messages}
    if stream:
        kwargs["stream"] = True
        if spec.get("supports_stream_usage"):
            kwargs["stream_options"] = {"include_usage": True}
    if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = "auto"
    max_out = spec.get("max_output_tokens") or 0
    if max_out > 0:
        kwargs["max_tokens"] = max_out
    return kwargs


def _looks_like_option_rejection(exc: Exception) -> bool:
    text = str(exc).lower()
    return "stream_options" in text or "unrecognized" in text or "unknown parameter" in text


def ask_deepseek(history, tools=None):
    """Non-streaming call -- used for summaries and internal tasks."""
    spec = get_model_spec()
    try:
        client = _get_client()
        kwargs = _request_kwargs(history, tools, spec, stream=False)
        try:
            completion = client.chat.completions.create(**kwargs)
        except Exception as exc:
            if "stream_options" in kwargs and _looks_like_option_rejection(exc):
                kwargs.pop("stream_options", None)
                completion = client.chat.completions.create(**kwargs)
            else:
                raise

        message = completion.choices[0].message

        usage = {"input": 0, "output": 0}
        if getattr(completion, "usage", None):
            usage = {
                "input": getattr(completion.usage, "prompt_tokens", 0) or 0,
                "output": getattr(completion.usage, "completion_tokens", 0) or 0,
            }

        if getattr(message, "tool_calls", None):
            return "tool_call", message, usage
        return "text", message.content, usage

    except Exception as e:
        return None, f"DeepSeek Error: {e}", {"input": 0, "output": 0}


def ask_deepseek_stream(history, tools=None):
    """Stream tokens from DeepSeek. Generator yields event tuples.

    Events:
        ("text", str)              -- text chunk to display as it arrives
        ("reasoning", str)         -- reasoning/thinking chunk (not assistant text)
        ("tool_calls", list, dict) -- accumulated tool calls + usage dict
        ("done", str, dict)        -- final full text + usage dict
        ("error", str)             -- error message
    """
    spec = get_model_spec()

    try:
        client = _get_client()
    except RuntimeError as e:
        yield ("error", str(e))
        return

    kwargs = _request_kwargs(history, tools, spec, stream=True)

    try:
        stream = client.chat.completions.create(**kwargs)
    except Exception as e:
        if "stream_options" in kwargs and _looks_like_option_rejection(e):
            kwargs.pop("stream_options", None)
            try:
                stream = client.chat.completions.create(**kwargs)
            except Exception as retry_exc:
                yield ("error", f"DeepSeek Error: {retry_exc}")
                return
        else:
            yield ("error", f"DeepSeek Error: {e}")
            return

    collected_content = ""
    collected_tool_calls = []
    usage = {"input": 0, "output": 0}

    try:
        for chunk in stream:
            # Usage can arrive on a final chunk that carries no choices at all,
            # so it has to be read before the empty-choices guard.
            chunk_usage = getattr(chunk, "usage", None)
            if chunk_usage:
                usage["input"] = getattr(chunk_usage, "prompt_tokens", 0) or usage["input"]
                usage["output"] = getattr(chunk_usage, "completion_tokens", 0) or usage["output"]

            choices = getattr(chunk, "choices", None)
            if not choices:
                continue

            delta = getattr(choices[0], "delta", None)
            if delta is None:
                continue

            # Reasoning models stream thinking separately -- never treat it as answer text.
            reasoning = getattr(delta, "reasoning_content", None)
            if reasoning:
                yield ("reasoning", reasoning)

            content = getattr(delta, "content", None)
            if content:
                collected_content += content
                yield ("text", content)

            tool_calls_delta = getattr(delta, "tool_calls", None)
            if tool_calls_delta:
                for tc_delta in tool_calls_delta:
                    idx = getattr(tc_delta, "index", 0) or 0
                    while len(collected_tool_calls) <= idx:
                        collected_tool_calls.append({
                            "id": "",
                            "type": "function",
                            "function": {"name": "", "arguments": ""},
                        })
                    if getattr(tc_delta, "id", None):
                        collected_tool_calls[idx]["id"] = tc_delta.id
                    fn = getattr(tc_delta, "function", None)
                    if fn:
                        if getattr(fn, "name", None):
                            collected_tool_calls[idx]["function"]["name"] = fn.name
                        if getattr(fn, "arguments", None):
                            collected_tool_calls[idx]["function"]["arguments"] += fn.arguments
    except Exception as e:
        yield ("error", f"Stream error: {e}")
        return

    # Drop any placeholder entries that never received a name.
    collected_tool_calls = [
        tc for tc in collected_tool_calls if tc["function"]["name"]
    ]

    if collected_tool_calls:
        yield ("tool_calls", collected_tool_calls, usage)
    else:
        yield ("done", collected_content, usage)
