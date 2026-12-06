"""LLM providers: Anthropic API, OpenAI-compatible endpoints, and the claude CLI.

The layer is self-healing on purpose: models get retired, endpoints throttle and
credentials expire. When a model is gone we fall back to a provider-maintained
alias (CLI) or discover the newest one (API), instead of quietly degrading.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

PROVIDERS = {
    "anthropic": {
        "base_url": "https://api.anthropic.com",
        "model": "claude-sonnet-5-5",
        "key_env": "ANTHROPIC_API_KEY",
        "style": "anthropic",
        "alias": "claude-sonnet-latest",
    },
    "openai": {
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4.1",
        "key_env": "OPENAI_API_KEY",
        "style": "openai",
        "alias": "",
    },
    "deepseek": {
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "key_env": "DEEPSEEK_API_KEY",
        "style": "openai",
        "alias": "",
    },
    "gemini": {
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": "gemini-2.5-pro",
        "key_env": "GEMINI_API_KEY",
        "style": "openai",
        "alias": "",
    },
    "openrouter": {
        "base_url": "https://openrouter.ai/api/v1",
        "model": "anthropic/claude-sonnet-4.5",
        "key_env": "OPENROUTER_API_KEY",
        "style": "openai",
        "alias": "",
    },
    "claude_cli": {
        "base_url": "",
        "model": "sonnet",
        "key_env": "",
        "style": "cli",
        "alias": "sonnet",
    },
}

# A retired or renamed model answers with one of these.
MODEL_ERROR_HINTS = (
    "retired",
    "not found",
    "not exist",
    "no longer available",
    "not available",
    "invalid model",
    "unknown model",
    "unsupported model",
    "selected model",
    "different model",
    "no access to it",
    "model_not_found",
)
# Worth another attempt after a pause.
TRANSIENT_HINTS = (
    "rate limit",
    "overloaded",
    "timed out",
    "timeout",
    "temporarily",
    "try again",
    "502",
    "503",
    "504",
    "connection reset",
    "connection refused",
)

RETRY_DELAYS = (10, 30)


class LlmError(RuntimeError):
    """Raised when the model call fails."""


@dataclass
class Completion:
    """Model output plus what actually produced it."""

    text: str
    provider: str
    model: str
    attempted: str = ""

    def __str__(self) -> str:  # convenience for callers that only want the text
        return self.text


def resolve(cfg, provider: str | None = None) -> dict:
    name = (provider or cfg.get("llm.provider", "anthropic")).lower()
    if name not in PROVIDERS:
        raise LlmError(f"unknown llm provider: {name} (choose from {', '.join(PROVIDERS)})")
    spec = dict(PROVIDERS[name])
    spec["name"] = name
    if spec["style"] == "cli":
        model = cfg.get("llm.claude_cli_model") or cfg.get("llm.model")
    else:
        model = cfg.get("llm.model")
    if cfg.get("llm.base_url"):
        spec["base_url"] = cfg.get("llm.base_url")
    if model:
        spec["model"] = model
    if cfg.get("llm.api_key_env"):
        spec["key_env"] = cfg.get("llm.api_key_env")
    return spec


def _looks_like(error: BaseException, hints: tuple[str, ...]) -> bool:
    message = str(error).lower()
    return any(hint in message for hint in hints)


def complete(cfg, system: str, user: str, provider: str | None = None) -> Completion:
    spec = resolve(cfg, provider)
    timeout = int(cfg.get("llm.timeout", 180))
    if spec["style"] == "cli":
        return _claude_cli(cfg, spec, system, user, timeout)

    key = cfg.secret(spec["key_env"])
    if not key:
        raise LlmError(
            f"no API key for {spec['name']}: set {spec['key_env']} in the environment, "
            "~/.config/agent-monitor/env, or the login keychain"
        )
    call = _anthropic if spec["style"] == "anthropic" else _openai
    model = spec["model"]
    tried_alias = False
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            text = call(cfg, {**spec, "model": model}, key, system, user, timeout)
            return Completion(text=text, provider=spec["name"], model=model)
        except LlmError as exc:
            if _looks_like(exc, MODEL_ERROR_HINTS) and not tried_alias:
                tried_alias = True
                replacement = _replacement_model(cfg, spec, key, timeout)
                if replacement and replacement != model:
                    model = replacement
                    continue
                alias = spec.get("alias")
                if alias and alias != model:
                    model = alias
                    continue
                raise
            if _looks_like(exc, TRANSIENT_HINTS) and attempt < len(RETRY_DELAYS):
                time.sleep(RETRY_DELAYS[attempt])
                continue
            raise
    raise LlmError("model call failed after retries")


def _replacement_model(cfg, spec: dict, key: str, timeout: int) -> str:
    """Ask the provider which models exist and pick the newest preferred one."""
    try:
        if spec["style"] == "anthropic":
            request = urllib.request.Request(
                f"{spec['base_url'].rstrip('/')}/v1/models?limit=100",
                headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
            )
            name_key, created_key = "id", "created_at"
        else:
            request = urllib.request.Request(
                f"{spec['base_url'].rstrip('/')}/models",
                headers={"Authorization": f"Bearer {key}"},
            )
            name_key, created_key = "id", "created"
        with urllib.request.urlopen(request, timeout=min(timeout, 30)) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
        return ""

    wanted = spec.get("model", "")
    family = wanted.split("-")[1] if "-" in wanted else "sonnet"
    choices = []
    for entry in data.get("data") or []:
        name = str(entry.get(name_key) or "")
        if not name or "embed" in name:
            continue
        score = 0
        if family and family in name:
            score += 2
        if "sonnet" in name:
            score += 1
        choices.append((score, str(entry.get(created_key) or ""), name))
    if not choices:
        return ""
    choices.sort(reverse=True)
    return choices[0][2]


def _post_json(url: str, payload: dict, headers: dict, timeout: int) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
            message = parsed.get("error", {}).get("message") or parsed.get("message") or body
        except json.JSONDecodeError:
            message = body
        raise LlmError(f"HTTP {exc.code}: {str(message)[:500]}") from exc
    except urllib.error.URLError as exc:
        raise LlmError(f"network error: {exc.reason}") from exc
    except TimeoutError as exc:
        raise LlmError(f"request timed out after {timeout}s") from exc


def _anthropic(cfg, spec: dict, key: str, system: str, user: str, timeout: int) -> str:
    payload = {
        "model": spec["model"],
        "max_tokens": int(cfg.get("llm.max_tokens", 4000)),
        "temperature": float(cfg.get("llm.temperature", 0.2)),
        "system": system,
        "messages": [{"role": "user", "content": user}],
    }
    data = _post_json(
        f"{spec['base_url'].rstrip('/')}/v1/messages",
        payload,
        {"x-api-key": key, "anthropic-version": "2023-06-01"},
        timeout,
    )
    blocks = [block.get("text", "") for block in data.get("content", []) if isinstance(block, dict)]
    text = "".join(blocks).strip()
    if not text:
        raise LlmError("anthropic returned no text")
    return text


def _openai(cfg, spec: dict, key: str, system: str, user: str, timeout: int) -> str:
    payload = {
        "model": spec["model"],
        "max_tokens": int(cfg.get("llm.max_tokens", 4000)),
        "temperature": float(cfg.get("llm.temperature", 0.2)),
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }
    data = _post_json(
        f"{spec['base_url'].rstrip('/')}/chat/completions",
        payload,
        {"Authorization": f"Bearer {key}"},
        timeout,
    )
    choices = data.get("choices") or []
    text = ((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
    if not text:
        raise LlmError(f"{spec['name']} returned no text")
    return text


def _claude_cli_argv(cfg, spec: dict, model: str) -> list[str]:
    """Prefer a real `claude` install; fall back to npx only when it is absent."""
    binary = str(cfg.get("llm.claude_cli_bin") or "claude")
    if shutil.which(binary):
        args = [binary, *[str(arg) for arg in cfg.get("llm.claude_cli_args") or []]]
    elif shutil.which("claude"):
        args = ["claude", *[str(arg) for arg in cfg.get("llm.claude_cli_args") or []]]
    elif shutil.which("npx"):
        args = ["npx", "-y", "@anthropic-ai/claude-code@latest", *[
            str(arg) for arg in cfg.get("llm.claude_cli_args") or [] if not str(arg).startswith("-y")
        ]]
    else:
        raise LlmError("neither claude nor npx is available for the claude_cli provider")
    if "--output-format" not in args:
        args.extend(["--output-format", "json"])
    if model:
        args.extend(["--model", str(model)])
    return args


def _run_cli(args: list[str], prompt: str, timeout: int) -> Completion:
    try:
        proc = subprocess.run(args, input=prompt, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise LlmError(f"claude CLI timed out after {timeout}s") from exc
    stdout = (proc.stdout or "").strip()
    payload = None
    if stdout.startswith("{"):
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            payload = None
    if payload:
        result = str(payload.get("result") or "").strip()
        model = ""
        usage = payload.get("modelUsage") or {}
        if isinstance(usage, dict) and usage:
            model = next(iter(usage))
        if payload.get("credential_expires_at"):
            remember_expiry(str(payload["credential_expires_at"]))
        if payload.get("is_error") or proc.returncode != 0:
            raise LlmError(result[:500] or "claude CLI reported an error")
        if not result:
            raise LlmError("claude CLI returned no text")
        return Completion(text=result, provider="claude_cli", model=model or "sonnet")
    text = stdout
    if proc.returncode != 0:
        raise LlmError((proc.stderr or text or "claude CLI failed").strip()[:500])
    if not text:
        raise LlmError("claude CLI returned no text")
    return Completion(text=text, provider="claude_cli", model="unknown")


def _claude_cli(cfg, spec: dict, system: str, user: str, timeout: int) -> Completion:
    timeout = int(cfg.get("llm.claude_cli_timeout", 600))
    model = spec.get("model") or "sonnet"
    prompt = f"{system}\n\n---\n\n{user}"
    tried = [model]
    try:
        return _run_cli(_claude_cli_argv(cfg, spec, model), prompt, timeout)
    except LlmError as exc:
        if not _looks_like(exc, MODEL_ERROR_HINTS):
            raise
        for fallback in (spec.get("alias") or "sonnet", ""):
            if fallback in tried:
                continue
            tried.append(fallback)
            try:
                done = _run_cli(_claude_cli_argv(cfg, spec, fallback), prompt, timeout)
                done.attempted = ", ".join(fallback or "CLI default" for fallback in tried[:-1])
                return done
            except LlmError:
                continue
        raise


_EXPIRY: dict[str, str] = {}


def remember_expiry(value: str) -> None:
    if value:
        _EXPIRY["value"] = value


def credential_expiry() -> str:
    """CLI credential expiry, learned from the last CLI call (ISO date or empty)."""
    return _EXPIRY.get("value", "")


def ping(cfg, provider: str | None = None) -> dict:
    """Tiny round trip used by `llm-check`: which provider, which model, how slow."""
    started = time.monotonic()
    done = complete(cfg, "Answer with a single word.", "Reply with exactly: OK", provider=provider)
    return {
        "provider": done.provider,
        "model": done.model,
        "attempted": done.attempted,
        "seconds": round(time.monotonic() - started, 1),
        "reply": done.text.strip()[:80],
    }

