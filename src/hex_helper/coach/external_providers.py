"""Additional AI Coach backends: Antigravity CLI (agy headless mode) and OpenAI-compatible APIs."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

OPENAI_DEFAULT_BASE_URL = "https://api.openai.com/v1"
OPENAI_PRESET_MODELS: tuple[str, ...] = (
    "deepseek-chat",
    "gemini-2.5-flash",
    "google/gemini-2.5-flash",
    "qwen-flash",
    "glm-4-flash",
    "gpt-4.1-mini",
    "gpt-4o-mini",
    "qwen-plus",
)
AGY_PRESET_MODELS: tuple[str, ...] = (
    "",
    "gemini-3-flash",
    "gemini-2.5-flash",
    "gemini-2.5-pro",
)

_THINK_TAG_RE = re.compile(r"<think>.*?</think>", flags=re.IGNORECASE | re.DOTALL)
_OPENAI_VERSION_SUFFIX_RE = re.compile(r"/v\d+(?:[a-z0-9._-]*)?$", flags=re.IGNORECASE)


@dataclass(frozen=True)
class ExternalCoachResponse:
    """Normalized structured JSON response from OpenAI-compatible or Antigravity CLI backends."""

    parsed: dict[str, Any]
    raw_text: str
    model: str
    latency_ms: int
    total_tokens: int = 0
    thought_tokens: int = 0
    output_tokens: int = 0
    input_tokens: int = 0


def strip_reasoning_and_fences(raw_text: str) -> str:
    """Remove <think>...</think> blocks and surrounding Markdown fences."""
    txt = _THINK_TAG_RE.sub("", raw_text or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.IGNORECASE)
        txt = re.sub(r"\s*```$", "", txt)
    return txt.strip()


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Parse a JSON object from model output, tolerating thinking tags or brief wrapper prose."""
    cleaned = strip_reasoning_and_fences(raw_text)
    if not cleaned:
        raise ValueError("模型未返回有效内容")
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    decoder = json.JSONDecoder()
    idx = 0
    while True:
        brace = cleaned.find("{", idx)
        if brace < 0:
            break
        try:
            obj, _end = decoder.raw_decode(cleaned, brace)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        idx = brace + 1
    raise ValueError(f"模型未返回合法 JSON 对象：{cleaned[:160]}")


def normalize_openai_chat_url(base_url: str) -> str:
    """Normalize a user-supplied OpenAI-compatible base URL into a chat completions endpoint."""
    raw = (base_url or "").strip().rstrip("/")
    if not raw:
        return f"{OPENAI_DEFAULT_BASE_URL}/chat/completions"
    low = raw.lower()
    if low.endswith("/chat/completions"):
        return raw
    parsed = urlparse(raw)
    path = (parsed.path or "").rstrip("/")
    if path.lower().endswith("/openai") or _OPENAI_VERSION_SUFFIX_RE.search(path):
        return f"{raw}/chat/completions"
    return f"{raw}/v1/chat/completions"


def is_local_openai_base_url(base_url: str) -> bool:
    """Return True iff base_url targets localhost/loopback (e.g. Ollama / LM Studio without an API key)."""
    raw = (base_url or "").strip()
    if not raw:
        return False
    try:
        host = (urlparse(raw).hostname or "").strip().lower()
    except Exception:
        return False
    return host in ("localhost", "127.0.0.1", "::1", "0.0.0.0")


def _schema_contract_hint(response_schema: dict[str, Any] | None) -> str:
    if not isinstance(response_schema, dict):
        return ""
    props = response_schema.get("properties")
    if not isinstance(props, dict) or not props:
        return ""
    required = list(response_schema.get("required") or props.keys())
    fields: list[str] = []
    for k in required:
        spec = props.get(k) if isinstance(props.get(k), dict) else {}
        t = str(spec.get("type") or "any")
        enum_vals = spec.get("enum")
        if isinstance(enum_vals, list) and enum_vals:
            fields.append(f'"{k}": {"|".join(repr(v) for v in enum_vals)}')
        else:
            fields.append(f'"{k}": <{t}>')
    return "仅输出单个合法 JSON 对象（严禁 Markdown 代码块或多余文字），必须包含字段：" + ", ".join(fields) + "。"


def _extract_openai_message_text(data: dict[str, Any]) -> str:
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0] if isinstance(choices[0], dict) else {}
    msg = first.get("message") if isinstance(first.get("message"), dict) else {}
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for blk in content:
            if isinstance(blk, dict) and isinstance(blk.get("text"), str):
                parts.append(blk["text"])
            elif isinstance(blk, str):
                parts.append(blk)
        return "".join(parts)
    if isinstance(first.get("text"), str):
        return first["text"]
    return ""


def _should_retry_without_response_format(status_code: int, body_text: str) -> bool:
    if status_code not in (400, 422):
        return False
    low = (body_text or "").lower()
    return "response_format" in low or "json_object" in low


def call_openai_compat_json(
    *,
    api_key: str,
    base_url: str,
    model: str,
    system_instruction: str,
    prompt_text: str,
    response_schema: dict[str, Any] | None = None,
    proxy_url: str = "",
    timeout_s: float = 30.0,
    http_post: Callable[[str, dict[str, str], dict[str, Any], float, str], tuple[int, str]] | None = None,
) -> ExternalCoachResponse:
    """Call any OpenAI-compatible /v1/chat/completions endpoint and return parsed JSON + usage."""
    clean_key = (api_key or "").strip()
    clean_base = (base_url or "").strip()
    clean_model = (model or "").strip()
    if not clean_model:
        raise ValueError("未配置 OpenAI 兼容模型名（例如 deepseek-chat / gpt-4.1-mini）")
    if not clean_key and not is_local_openai_base_url(clean_base):
        raise ValueError("未配置 OpenAI 兼容 API Key（本地 Ollama 等可填 http://127.0.0.1:11434/v1 免 Key）")

    url = normalize_openai_chat_url(clean_base)
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if clean_key:
        headers["Authorization"] = f"Bearer {clean_key}"

    schema_hint = _schema_contract_hint(response_schema)
    full_sys = f"{system_instruction.strip()}\n{schema_hint}".strip() if schema_hint else system_instruction.strip()

    payload: dict[str, Any] = {
        "model": clean_model,
        "messages": [
            {"role": "system", "content": full_sys},
            {"role": "user", "content": prompt_text},
        ],
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
    }

    def _default_post(
        target_url: str,
        req_headers: dict[str, str],
        req_payload: dict[str, Any],
        req_timeout: float,
        req_proxy: str,
    ) -> tuple[int, str]:
        clean_proxy = (req_proxy or "").strip() or None
        with httpx.Client(
            proxy=clean_proxy,
            trust_env=False,
            timeout=max(5.0, float(req_timeout)),
            follow_redirects=True,
        ) as client:
            resp = client.post(target_url, headers=req_headers, json=req_payload)
            return int(resp.status_code), resp.text

    poster = http_post or _default_post
    t0 = time.monotonic()
    status_code, body_text = poster(url, headers, payload, float(timeout_s), proxy_url)
    if _should_retry_without_response_format(status_code, body_text):
        retry_payload = dict(payload)
        retry_payload.pop("response_format", None)
        logger.info("OpenAI-compatible endpoint %s rejected response_format=json_object; retrying plain JSON prompt", url)
        status_code, body_text = poster(url, headers, retry_payload, float(timeout_s), proxy_url)
    latency_ms = int((time.monotonic() - t0) * 1000)

    if status_code < 200 or status_code >= 300:
        snippet = (body_text or "").strip().replace("\n", " ")[:220]
        if status_code in (401, 403):
            raise RuntimeError(f"OpenAI 兼容接口鉴权失败 (HTTP {status_code})，请检查 API Key：{snippet}")
        if status_code == 404:
            raise RuntimeError(f"OpenAI 兼容接口路径或模型不存在 (HTTP 404, url={url}, model={clean_model})：{snippet}")
        if status_code == 429:
            raise RuntimeError(f"OpenAI 兼容接口触发限流/余额不足 (HTTP 429)：{snippet}")
        raise RuntimeError(f"OpenAI 兼容接口请求失败 (HTTP {status_code})：{snippet}")

    try:
        data = json.loads(body_text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"OpenAI 兼容接口返回非 JSON 响应：{body_text[:180]}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("OpenAI 兼容接口返回格式异常（顶层非 JSON 对象）")

    raw_text = _extract_openai_message_text(data)
    if not raw_text.strip():
        raise RuntimeError("OpenAI 兼容接口未返回有效文本")
    parsed = extract_json_object(raw_text)

    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    in_tok = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    out_tok = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    total_tok = int(usage.get("total_tokens") or (in_tok + out_tok))
    details = usage.get("completion_tokens_details") if isinstance(usage.get("completion_tokens_details"), dict) else {}
    thought_tok = int(details.get("reasoning_tokens") or usage.get("reasoning_tokens") or 0)
    resp_model = str(data.get("model") or clean_model)

    return ExternalCoachResponse(
        parsed=parsed,
        raw_text=raw_text,
        model=resp_model,
        latency_ms=latency_ms,
        total_tokens=total_tok,
        thought_tokens=thought_tok,
        output_tokens=out_tok,
        input_tokens=in_tok,
    )


def resolve_agy_cli_executable(configured_path: str = "") -> str:
    """Locate the official Antigravity CLI (`agy`) executable via config, env, PATH, or standard install dirs."""
    candidates_raw = [
        (configured_path or "").strip(),
        os.environ.get("AGY_CLI_PATH", "").strip(),
    ]
    for raw in candidates_raw:
        if not raw:
            continue
        p = Path(raw).expanduser()
        if p.is_file():
            return str(p)
        found = shutil.which(raw)
        if found:
            return found

    found_path = shutil.which("agy")
    if found_path:
        return found_path

    # Check common Windows & POSIX installation directories if PATH wasn't updated in GUI launch context
    home = Path.home()
    fallback_paths: list[Path] = []
    if os.name == "nt":
        local_app = Path(os.environ.get("LOCALAPPDATA", "")) if os.environ.get("LOCALAPPDATA") else None
        app_data = Path(os.environ.get("APPDATA", "")) if os.environ.get("APPDATA") else None
        if local_app:
            fallback_paths.extend(
                [
                    local_app / "agy" / "bin" / "agy.exe",
                    local_app / "Programs" / "antigravity" / "agy.exe",
                    local_app / "antigravity" / "agy.exe",
                    local_app / "Antigravity" / "agy.exe",
                    local_app / "Programs" / "Antigravity" / "bin" / "agy.exe",
                ]
            )
        if app_data:
            fallback_paths.extend([app_data / "npm" / "agy.cmd", app_data / "npm" / "agy.exe"])
        fallback_paths.extend(
            [
                home / ".antigravity" / "bin" / "agy.exe",
                home / ".local" / "bin" / "agy.exe",
            ]
        )
    else:
        fallback_paths.extend(
            [
                home / ".local" / "bin" / "agy",
                home / ".antigravity" / "bin" / "agy",
                Path("/opt/homebrew/bin/agy"),
                Path("/usr/local/bin/agy"),
            ]
        )

    for cand in fallback_paths:
        if cand.is_file():
            return str(cand)
    return ""


def map_thinking_to_agy_effort(thinking_level: str) -> str:
    """Map HexHelper thinking levels to official `agy --effort` levels (capped at medium for live ARAM speed)."""
    lvl = (thinking_level or "low").strip().lower()
    if lvl in ("minimal", "low"):
        return "low"
    return "medium"


def _parse_agy_envelope(stdout_text: str) -> dict[str, Any]:
    raw = (stdout_text or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    for line in reversed(raw.splitlines()):
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            parsed = json.loads(s)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    return {}


def call_agy_cli_json(
    *,
    agy_cli_path: str = "",
    model: str = "",
    thinking_level: str = "low",
    system_instruction: str,
    prompt_text: str,
    response_schema: dict[str, Any] | None = None,
    proxy_url: str = "",
    timeout_s: float = 35.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> ExternalCoachResponse:
    """Invoke official Antigravity CLI (`agy -p ... --output-format json`) in isolated headless mode."""
    exe = resolve_agy_cli_executable(agy_cli_path)
    if not exe:
        raise RuntimeError(
            "未检测到 Antigravity CLI (agy)。请先在本机安装并运行 `agy` 完成登录，或在配置中手动填写 agy.exe 路径。"
        )

    effort = map_thinking_to_agy_effort(thinking_level)
    schema_hint = _schema_contract_hint(response_schema)
    combined_prompt = (
        "【纯JSON直出模式】不要调用任何工具、不要读写本地文件、不要联网搜索，直接一步输出最终 JSON。\n"
        f"{system_instruction.strip()}\n"
        f"{schema_hint}\n\n"
        f"{prompt_text.strip()}"
    ).strip()

    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="hex_agy_") as tmpdir:
        tmp_path = Path(tmpdir)
        cmd: list[str] = [
            exe,
            "-p",
            combined_prompt,
            "--output-format",
            "json",
            "--disable-slash-commands",
            "--effort",
            effort,
            "--print-timeout",
            f"{max(5, int(round(timeout_s)))}s",
        ]
        clean_model = (model or "").strip()
        if clean_model:
            cmd.extend(["--model", clean_model])
        if isinstance(response_schema, dict) and response_schema:
            schema_file = tmp_path / "schema.json"
            schema_file.write_text(json.dumps(response_schema, ensure_ascii=False), encoding="utf-8")
            cmd.extend(["--json-schema", str(schema_file)])

        env = os.environ.copy()
        clean_proxy = (proxy_url or "").strip()
        if clean_proxy:
            env.setdefault("HTTPS_PROXY", clean_proxy)
            env.setdefault("HTTP_PROXY", clean_proxy)

        run_kwargs: dict[str, Any] = {
            "cwd": str(tmp_path),
            "env": env,
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": max(8.0, float(timeout_s) + 5.0),
        }
        if os.name == "nt":
            create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if create_no_window:
                run_kwargs["creationflags"] = create_no_window

        exec_fn = runner or subprocess.run
        try:
            proc = exec_fn(cmd, **run_kwargs)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"Antigravity CLI (agy) 响应超时（>{int(timeout_s)}s）") from exc
        except FileNotFoundError as exc:
            raise RuntimeError(f"无法执行 Antigravity CLI：{exe}") from exc

    latency_ms = int((time.monotonic() - t0) * 1000)
    stdout_text = proc.stdout or ""
    stderr_text = (proc.stderr or "").strip()
    envelope = _parse_agy_envelope(stdout_text)

    status = str(envelope.get("status") or "").strip().upper()
    err_detail = str(envelope.get("error") or stderr_text or "").strip()
    if proc.returncode != 0 or (status and status != "SUCCESS"):
        low_err = err_detail.lower()
        if "auth" in low_err or "login" in low_err or "credential" in low_err:
            raise RuntimeError("Antigravity CLI 未登录或凭证已过期，请先在终端运行 `agy` 完成登录。")
        detail = err_detail[:220] or f"exit_code={proc.returncode}, status={status or 'UNKNOWN'}"
        raise RuntimeError(f"Antigravity CLI (agy) 调用失败：{detail}")

    structured = envelope.get("structured_output")
    raw_resp = str(envelope.get("response") or "")
    if isinstance(structured, dict) and structured:
        parsed = structured
        raw_text = raw_resp or json.dumps(structured, ensure_ascii=False)
    elif raw_resp.strip():
        parsed = extract_json_object(raw_resp)
        raw_text = raw_resp
    elif stdout_text.strip():
        parsed = extract_json_object(stdout_text)
        raw_text = stdout_text
    else:
        raise RuntimeError("Antigravity CLI 未返回有效输出")

    usage = envelope.get("usage") if isinstance(envelope.get("usage"), dict) else {}
    in_tok = int(usage.get("input_tokens") or 0)
    out_tok = int(usage.get("output_tokens") or 0)
    thought_tok = int(usage.get("thinking_tokens") or 0)
    total_tok = int(usage.get("total_tokens") or (in_tok + out_tok))
    used_model = clean_model or "agy-default"

    return ExternalCoachResponse(
        parsed=parsed,
        raw_text=raw_text,
        model=used_model,
        latency_ms=latency_ms,
        total_tokens=total_tok,
        thought_tokens=thought_tok,
        output_tokens=out_tok,
        input_tokens=in_tok,
    )
