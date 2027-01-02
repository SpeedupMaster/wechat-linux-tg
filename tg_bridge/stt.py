"""Generic pluggable Speech-to-Text (STT) engine and built-in ASR providers."""

from __future__ import annotations

import asyncio
import base64
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable
from urllib.parse import quote, urlsplit

import httpx

from .media import MediaConversionError, silk_to_opus

log = logging.getLogger(__name__)

DEFAULT_STT_TIMEOUT_SEC = 60.0

# Alibaba Cloud Bailian (domestic DashScope) defaults
DASHSCOPE_DOMESTIC_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DASHSCOPE_DEFAULT_MODEL = "qwen-audio-4-asr"
MAX_DASHSCOPE_AUDIO_BYTES = 10 * 1024 * 1024

# Cloudflare Workers AI Whisper defaults
CF_API_BASE_URL = "https://api.cloudflare.com/client/v4"
CF_WHISPER_MODEL = "@cf/openai/whisper-large-v3-turbo"
MAX_WHISPER_AUDIO_BYTES = 25 * 1024 * 1024
_RETRYABLE_CF_ERROR_CODES = frozenset({3030})

# Generic OpenAI-compatible `/audio/transcriptions` defaults
OPENAI_DEFAULT_BASE_URL = "https://api.openai.com/v1"
OPENAI_DEFAULT_MODEL = "Qwen/Qwen3-ASR-1.7B"
MAX_OPENAI_AUDIO_BYTES = 25 * 1024 * 1024


class STTError(RuntimeError):
    """Unified typed error raised across all speech-to-text providers."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class PreparedAudio:
    """Normalized audio payload with container MIME type and file extension."""

    data: bytes
    mime_type: str
    ext: str

    def to_data_uri(self) -> str:
        b64 = base64.b64encode(self.data).decode("ascii")
        return f"data:{self.mime_type};base64,{b64}"


def detect_audio_format(data: bytes) -> tuple[str, str] | None:
    """Inspect magic bytes and return `(mime_type, ext)` for supported standard audio containers."""
    if len(data) < 4:
        return None
    if data[:4] == b"OggS":
        return ("audio/ogg", "ogg")
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return ("audio/wav", "wav")
    if data[:4] == b"fLaC":
        return ("audio/flac", "flac")
    if len(data) >= 5 and data[:5] == b"#!AMR":
        return ("audio/amr", "amr")
    if data[:3] == b"ID3" or (data[0] == 0xFF and (data[1] & 0xE0) == 0xE0):
        return ("audio/mpeg", "mp3")
    if len(data) >= 8 and data[4:8] == b"ftyp":
        return ("audio/mp4", "m4a")
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return ("audio/webm", "webm")
    return None


def is_standard_audio_container(data: bytes) -> bool:
    """Return True if `data` starts with a standard audio container header."""
    return detect_audio_format(data) is not None


def coerce_prepared_audio(audio: PreparedAudio | bytes) -> PreparedAudio:
    """Accept either a `PreparedAudio` or raw audio bytes (defaulting unknown headers to `audio/ogg`)."""
    if isinstance(audio, PreparedAudio):
        if not audio.data:
            raise STTError("empty_audio", "语音音频内容为空")
        return audio
    raw = bytes(audio)
    if not raw:
        raise STTError("empty_audio", "语音音频内容为空")
    detected = detect_audio_format(raw)
    mime_type, ext = detected if detected is not None else ("audio/ogg", "ogg")
    return PreparedAudio(data=raw, mime_type=mime_type, ext=ext)


async def prepare_audio_for_stt(
    raw: bytes,
    *,
    pilk_module: Any = None,
    ffmpeg_bin: str = "ffmpeg",
    silk_decoder_bin: str = "silk_decoder",
) -> PreparedAudio:
    """Ensure audio bytes are in a standard container (passing OGG/WAV/MP3/etc. through, decoding SILK v3)."""
    if not raw:
        raise STTError("empty_audio", "语音音频内容为空")
    detected = detect_audio_format(raw)
    if detected is not None:
        return PreparedAudio(data=raw, mime_type=detected[0], ext=detected[1])
    try:
        ogg_bytes, _duration = await silk_to_opus(
            raw,
            pilk_module=pilk_module,
            ffmpeg_bin=ffmpeg_bin,
            silk_decoder_bin=silk_decoder_bin,
        )
    except MediaConversionError as exc:
        raise STTError("audio_decode_failed", f"微信语音解码失败：{exc}") from exc
    if not ogg_bytes:
        raise STTError("audio_decode_failed", "微信语音转码输出为空")
    return PreparedAudio(data=ogg_bytes, mime_type="audio/ogg", ext="ogg")


@runtime_checkable
class STTProvider(Protocol):
    """Protocol implemented by all pluggable speech-to-text providers."""

    provider_id: str
    display_name: str
    not_configured_hint: str

    @property
    def is_configured(self) -> bool: ...

    async def transcribe(
        self,
        audio: PreparedAudio | bytes,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> str: ...


class _BaseHTTPSTTProvider:
    """Shared HTTP client lifecycle, timeout, and bounded linear-backoff retry execution."""

    provider_id: str = "base"
    display_name: str = "STT"
    not_configured_hint: str = "未配置语音转文字服务"

    def __init__(
        self,
        *,
        timeout_sec: float = DEFAULT_STT_TIMEOUT_SEC,
        max_retries: int = 1,
        retry_backoff_sec: float = 0.6,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.timeout_sec = max(5.0, float(timeout_sec))
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff_sec = max(0.0, float(retry_backoff_sec))
        self._http_client = http_client

    async def _execute_with_retries(
        self,
        *,
        http_client: httpx.AsyncClient | None,
        service_label: str,
        send_fn: Callable[[httpx.AsyncClient, httpx.Timeout], Awaitable[httpx.Response]],
        parse_fn: Callable[[httpx.Response], tuple[str | None, STTError | None, bool]],
    ) -> str:
        timeout = httpx.Timeout(self.timeout_sec, connect=10.0)
        client = http_client or self._http_client
        owns_client = client is None
        if client is None:
            client = httpx.AsyncClient(follow_redirects=True, timeout=timeout, trust_env=False)

        try:
            attempts = self.max_retries + 1
            for attempt in range(attempts):
                retryable = False
                last_err: STTError | None = None
                try:
                    resp = await send_fn(client, timeout)
                except httpx.TimeoutException as exc:
                    last_err = STTError("timeout", f"{service_label} 语音转文字超时，请稍后重试")
                    retryable = True
                    log.warning("%s STT timeout (attempt %d/%d): %s", service_label, attempt + 1, attempts, exc)
                except httpx.HTTPError as exc:
                    last_err = STTError("network_error", f"{service_label} 网络请求失败：{exc}")
                    retryable = True
                    log.warning("%s STT network error (attempt %d/%d): %s", service_label, attempt + 1, attempts, exc)
                else:
                    transcript, err, retryable = parse_fn(resp)
                    if err is None and transcript is not None:
                        return transcript
                    last_err = err or STTError("upstream_error", f"{service_label} 转写失败")

                assert last_err is not None
                if retryable and attempt + 1 < attempts:
                    if self.retry_backoff_sec > 0:
                        await asyncio.sleep(self.retry_backoff_sec * (attempt + 1))
                    continue
                raise last_err
        finally:
            if owns_client:
                await client.aclose()

        raise STTError("upstream_error", f"{service_label} 转写失败")


_BENIGN_SUCCESS_CODES = frozenset({"", "0", "200", "ok", "success"})


def _extract_openai_or_dashscope_error(payload: Any) -> tuple[str, str]:
    """Return `(error_code, error_message)` from OpenAI-compatible or native DashScope HTTP error JSON."""
    if not isinstance(payload, dict):
        return "", ""
    err_obj = payload.get("error")
    if isinstance(err_obj, dict) and err_obj:
        code = str(err_obj.get("code") or err_obj.get("type") or "").strip()
        msg = str(err_obj.get("message") or "").strip()
        return code, msg
    if isinstance(err_obj, str) and err_obj.strip():
        return "", err_obj.strip()
    raw_code = payload.get("code")
    code = "" if raw_code is None else str(raw_code).strip()
    if code.lower() in _BENIGN_SUCCESS_CODES:
        code = ""
    msg = str(payload.get("message") or "").strip()
    return code, msg


def _extract_http200_business_error(payload: dict[str, Any]) -> tuple[bool, str, str]:
    """Detect genuine business error envelopes inside HTTP 200 responses while ignoring `"error": null` or `"code": 200`."""
    err_obj = payload.get("error")
    if isinstance(err_obj, dict) and err_obj:
        code = str(err_obj.get("code") or err_obj.get("type") or "").strip()
        msg = str(err_obj.get("message") or "").strip()
        return True, code, msg
    if isinstance(err_obj, str) and err_obj.strip():
        return True, "", err_obj.strip()
    if isinstance(err_obj, bool) and err_obj is True:
        return True, "", str(payload.get("message") or "").strip()
    raw_code = payload.get("code")
    code = "" if raw_code is None else str(raw_code).strip()
    if code and code.lower() not in _BENIGN_SUCCESS_CODES:
        return True, code, str(payload.get("message") or "").strip()
    return False, "", ""


def _content_to_text(content: Any) -> str | None:
    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                if "text" in item and item.get("text") is not None:
                    parts.append(str(item["text"]))
            elif isinstance(item, str):
                parts.append(item)
        return "".join(parts).strip()
    return None


class DashScopeASRProvider(_BaseHTTPSTTProvider):
    """Alibaba Cloud Bailian (domestic DashScope) speech-to-text provider (`qwen-audio-4-asr`)."""

    provider_id = "dashscope"
    not_configured_hint = "未配置阿里云百炼语音转文字（请设置 STT_API_KEY 或 DASHSCOPE_API_KEY）"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "",
        base_url: str = "",
        language: str = "",
        prompt: str = "",
        enable_itn: bool = True,
        timeout_sec: float = DEFAULT_STT_TIMEOUT_SEC,
        max_retries: int = 1,
        retry_backoff_sec: float = 0.6,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(
            timeout_sec=timeout_sec,
            max_retries=max_retries,
            retry_backoff_sec=retry_backoff_sec,
            http_client=http_client,
        )
        self.api_key = (api_key or "").strip()
        self.model = (model or "").strip() or DASHSCOPE_DEFAULT_MODEL
        self.base_url = (base_url or "").strip().rstrip("/") or DASHSCOPE_DOMESTIC_BASE_URL
        self.language = (language or "").strip()
        self.prompt = (prompt or "").strip()
        self.enable_itn = bool(enable_itn)

    @property
    def display_name(self) -> str:
        if self.model.lower() == "qwen-audio-4-asr":
            return "Qwen-Audio-4-ASR · 百炼"
        return f"{self.model} · 百炼"

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key)

    @property
    def _is_native_multimodal_route(self) -> bool:
        path = (urlsplit(self.base_url).path or "").rstrip("/")
        return path == "/api/v1" or path.startswith("/api/v1/")

    @property
    def endpoint_url(self) -> str:
        base = self.base_url.rstrip("/")
        parts = urlsplit(base)
        path = (parts.path or "").rstrip("/")
        if self._is_native_multimodal_route:
            if path in (
                "/api/v1",
                "/api/v1/services",
                "/api/v1/services/aigc",
                "/api/v1/services/aigc/multimodal-generation",
                "/api/v1/services/aigc/multimodal-generation/generation",
            ):
                return f"{parts.scheme}://{parts.netloc}/api/v1/services/aigc/multimodal-generation/generation"
            return base
        if not path:
            return f"{base}/compatible-mode/v1/chat/completions"
        if base.endswith("/compatible-mode"):
            return f"{base}/v1/chat/completions"
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"

    @staticmethod
    def _extract_choice_text(choice: Any) -> str | None:
        if not isinstance(choice, dict):
            return None
        msg = choice.get("message")
        if isinstance(msg, dict):
            if "content" in msg:
                txt = _content_to_text(msg.get("content"))
                if txt is not None:
                    return txt
            elif "role" in msg or "finish_reason" in choice:
                return ""
        if "text" in choice and (choice.get("text") is None or isinstance(choice.get("text"), str)):
            return str(choice.get("text") or "").strip()
        return None

    @classmethod
    def _extract_transcript(cls, payload: dict[str, Any]) -> str | None:
        choices = payload.get("choices")
        if isinstance(choices, list):
            if not choices:
                return ""
            txt = cls._extract_choice_text(choices[0])
            if txt is not None:
                return txt

        output = payload.get("output")
        if isinstance(output, dict):
            if "text" in output and (output.get("text") is None or isinstance(output.get("text"), str)):
                return str(output.get("text") or "").strip()
            out_choices = output.get("choices")
            if isinstance(out_choices, list):
                if not out_choices:
                    return ""
                txt = cls._extract_choice_text(out_choices[0])
                if txt is not None:
                    return txt
            sentences = output.get("sentences")
            if isinstance(sentences, list):
                return "".join(
                    str(s.get("text") or "").strip() for s in sentences if isinstance(s, dict)
                ).strip()

        if "text" in payload and (payload.get("text") is None or isinstance(payload.get("text"), str)):
            return str(payload.get("text") or "").strip()

        root_sentences = payload.get("sentences")
        if isinstance(root_sentences, list):
            return "".join(
                str(s.get("text") or "").strip() for s in root_sentences if isinstance(s, dict)
            ).strip()

        return None

    async def transcribe(
        self,
        audio: PreparedAudio | bytes,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> str:
        if not self.is_configured:
            raise STTError("not_configured", self.not_configured_hint)
        prepared = coerce_prepared_audio(audio)
        if len(prepared.data) > MAX_DASHSCOPE_AUDIO_BYTES:
            raise STTError("audio_too_large", "语音文件超过 10 MB 同步转写限制")

        messages: list[dict[str, Any]] = []
        if self.prompt:
            messages.append(
                {
                    "role": "system",
                    "content": [{"type": "text", "text": self.prompt}],
                }
            )
        messages.append(
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_audio",
                        "input_audio": {"data": prepared.to_data_uri()},
                    }
                ],
            }
        )

        asr_options: dict[str, Any] = {"enable_itn": self.enable_itn}
        if self.language and self.language.lower() != "auto":
            asr_options["language"] = self.language

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        if self._is_native_multimodal_route:
            headers["X-DashScope-SSE"] = "disable"
            body: dict[str, Any] = {
                "model": self.model,
                "input": {"messages": messages},
                "parameters": {
                    "format": prepared.ext,
                    "asr_options": asr_options,
                },
            }
        else:
            body = {
                "model": self.model,
                "messages": messages,
                "stream": False,
                "asr_options": asr_options,
            }

        url = self.endpoint_url

        async def _send(client: httpx.AsyncClient, timeout: httpx.Timeout) -> httpx.Response:
            return await client.post(url, headers=headers, json=body, timeout=timeout)

        def _parse(resp: httpx.Response) -> tuple[str | None, STTError | None, bool]:
            parsed: Any = None
            try:
                parsed = resp.json()
            except Exception:
                parsed = None

            err_code, err_msg = _extract_openai_or_dashscope_error(parsed)
            detail = err_msg or err_code or f"HTTP {resp.status_code}"

            if resp.status_code in (401, 403):
                return (
                    None,
                    STTError(
                        "auth_failed",
                        "阿里云百炼鉴权失败，请检查 STT_API_KEY / DASHSCOPE_API_KEY 及国内站业务空间配置",
                    ),
                    False,
                )
            if resp.status_code == 429:
                return (
                    None,
                    STTError("rate_limited", "阿里云百炼语音识别请求频率受限，请稍后重试"),
                    True,
                )
            if resp.status_code >= 500:
                return (
                    None,
                    STTError("upstream_error", f"阿里云百炼服务异常：{detail}"),
                    True,
                )
            if resp.status_code >= 400:
                return (
                    None,
                    STTError("upstream_error", f"阿里云百炼请求失败：{detail}"),
                    False,
                )
            if not isinstance(parsed, dict):
                return (
                    None,
                    STTError("invalid_response", "阿里云百炼返回格式异常"),
                    False,
                )
            has_biz_err, biz_code, biz_msg = _extract_http200_business_error(parsed)
            if has_biz_err:
                low_code = biz_code.lower()
                if any(k in low_code for k in ("apikey", "auth", "accessdenied", "permission")):
                    return (
                        None,
                        STTError(
                            "auth_failed",
                            "阿里云百炼鉴权失败，请检查 STT_API_KEY / DASHSCOPE_API_KEY 及国内站业务空间配置",
                        ),
                        False,
                    )
                if any(k in low_code for k in ("throttling", "ratequota", "limit")):
                    return (
                        None,
                        STTError("rate_limited", "阿里云百炼语音识别请求频率受限，请稍后重试"),
                        True,
                    )
                return (
                    None,
                    STTError("upstream_error", f"阿里云百炼转写失败：{biz_msg or biz_code or '未知错误'}"),
                    any(k in low_code for k in ("internal", "system", "timeout", "unavailable")),
                )

            transcript = self._extract_transcript(parsed)
            if transcript is None:
                return (
                    None,
                    STTError("invalid_response", "阿里云百炼响应缺少转写文本"),
                    False,
                )
            return transcript, None, False

        return await self._execute_with_retries(
            http_client=http_client,
            service_label="阿里云百炼",
            send_fn=_send,
            parse_fn=_parse,
        )


class CloudflareWhisperProvider(_BaseHTTPSTTProvider):
    """Cloudflare Workers AI Whisper (`@cf/openai/whisper-large-v3-turbo`) speech-to-text provider."""

    provider_id = "cloudflare"
    display_name = "CF Whisper"
    not_configured_hint = "未配置 Cloudflare Workers AI（请设置 CF_ACCOUNT_ID 和 CF_API_TOKEN）"

    def __init__(
        self,
        account_id: str,
        api_token: str,
        *,
        model: str = "",
        base_url: str = "",
        language: str = "",
        prompt: str = "",
        timeout_sec: float = DEFAULT_STT_TIMEOUT_SEC,
        max_retries: int = 1,
        retry_backoff_sec: float = 0.6,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(
            timeout_sec=timeout_sec,
            max_retries=max_retries,
            retry_backoff_sec=retry_backoff_sec,
            http_client=http_client,
        )
        self.account_id = (account_id or "").strip()
        self.api_token = (api_token or "").strip()
        self.model = (model or "").strip() or CF_WHISPER_MODEL
        self.base_url = (base_url or "").strip().rstrip("/") or CF_API_BASE_URL
        self.language = (language or "").strip()
        self.prompt = (prompt or "").strip()

    @property
    def is_configured(self) -> bool:
        return bool(self.account_id and self.api_token)

    @property
    def endpoint_url(self) -> str:
        safe_account = quote(self.account_id, safe="")
        return f"{self.base_url}/accounts/{safe_account}/ai/run/{self.model}"

    @staticmethod
    def _extract_cf_error(payload: Any) -> tuple[int | None, str]:
        if not isinstance(payload, dict):
            return None, ""
        errors = payload.get("errors")
        if isinstance(errors, list) and errors:
            first = errors[0]
            if isinstance(first, dict):
                raw_code = first.get("code")
                err_code = int(raw_code) if isinstance(raw_code, int) else None
                err_msg = str(first.get("message") or "").strip()
                return err_code, err_msg
            return None, str(first).strip()
        return None, ""

    async def transcribe(
        self,
        audio: PreparedAudio | bytes,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> str:
        if not self.is_configured:
            raise STTError("not_configured", self.not_configured_hint)
        prepared = coerce_prepared_audio(audio)
        if len(prepared.data) > MAX_WHISPER_AUDIO_BYTES:
            raise STTError("audio_too_large", "语音文件超过 25 MB 限制")

        body: dict[str, Any] = {
            "audio": base64.b64encode(prepared.data).decode("ascii"),
            "task": "transcribe",
        }
        if self.language and self.language.lower() != "auto":
            body["language"] = self.language
        if self.prompt:
            body["initial_prompt"] = self.prompt

        headers = {
            "Authorization": f"Bearer {self.api_token}",
            "Content-Type": "application/json",
        }
        url = self.endpoint_url

        async def _send(client: httpx.AsyncClient, timeout: httpx.Timeout) -> httpx.Response:
            return await client.post(url, headers=headers, json=body, timeout=timeout)

        def _parse(resp: httpx.Response) -> tuple[str | None, STTError | None, bool]:
            parsed: Any = None
            try:
                parsed = resp.json()
            except Exception:
                parsed = None

            cf_code, cf_msg = self._extract_cf_error(parsed)

            if resp.status_code in (401, 403):
                return (
                    None,
                    STTError(
                        "auth_failed",
                        "Cloudflare Workers AI 鉴权失败，请检查 CF_ACCOUNT_ID 和 CF_API_TOKEN",
                    ),
                    False,
                )
            if resp.status_code == 429:
                return (
                    None,
                    STTError("rate_limited", "Cloudflare Workers AI 请求频率受限，请稍后重试"),
                    True,
                )
            if resp.status_code >= 500:
                detail = cf_msg or f"HTTP {resp.status_code}"
                return (
                    None,
                    STTError("upstream_error", f"Cloudflare Workers AI 服务异常：{detail}"),
                    True,
                )
            if resp.status_code >= 400:
                detail = cf_msg or f"HTTP {resp.status_code}"
                return (
                    None,
                    STTError("upstream_error", f"Cloudflare Workers AI 请求失败：{detail}"),
                    False,
                )
            if not isinstance(parsed, dict):
                return (
                    None,
                    STTError("invalid_response", "Cloudflare Workers AI 返回格式异常"),
                    False,
                )
            if parsed.get("success") is False:
                detail = cf_msg or "未知错误"
                return (
                    None,
                    STTError("upstream_error", f"Cloudflare Workers AI 转写失败：{detail}"),
                    cf_code in _RETRYABLE_CF_ERROR_CODES,
                )

            result = parsed.get("result")
            if isinstance(result, dict):
                return str(result.get("text") or "").strip(), None, False
            if isinstance(result, str):
                return result.strip(), None, False
            if isinstance(parsed.get("text"), str):
                return str(parsed.get("text") or "").strip(), None, False
            return (
                None,
                STTError("invalid_response", "Cloudflare Workers AI 响应缺少转写文本"),
                False,
            )

        return await self._execute_with_retries(
            http_client=http_client,
            service_label="Cloudflare Workers AI",
            send_fn=_send,
            parse_fn=_parse,
        )


class OpenAITranscriptionsProvider(_BaseHTTPSTTProvider):
    """Generic OpenAI-compatible `/audio/transcriptions` provider (OpenAI, vLLM, SiliconFlow, Groq, etc.)."""

    provider_id = "openai"
    not_configured_hint = "未配置 OpenAI 兼容语音转文字（请设置 STT_API_KEY 或自定义 [stt].base_url）"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "",
        base_url: str = "",
        language: str = "",
        prompt: str = "",
        timeout_sec: float = DEFAULT_STT_TIMEOUT_SEC,
        max_retries: int = 1,
        retry_backoff_sec: float = 0.6,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(
            timeout_sec=timeout_sec,
            max_retries=max_retries,
            retry_backoff_sec=retry_backoff_sec,
            http_client=http_client,
        )
        self.api_key = (api_key or "").strip()
        self._has_custom_base_url = bool((base_url or "").strip())
        self.base_url = (base_url or "").strip().rstrip("/") or OPENAI_DEFAULT_BASE_URL
        self.model = (model or "").strip() or OPENAI_DEFAULT_MODEL
        self.language = (language or "").strip()
        self.prompt = (prompt or "").strip()

    @property
    def display_name(self) -> str:
        return f"OpenAI ASR ({self.model})"

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key or self._has_custom_base_url)

    @property
    def endpoint_url(self) -> str:
        base = self.base_url.rstrip("/")
        if base.endswith("/audio/transcriptions"):
            return base
        return f"{base}/audio/transcriptions"

    async def transcribe(
        self,
        audio: PreparedAudio | bytes,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> str:
        if not self.is_configured:
            raise STTError("not_configured", self.not_configured_hint)
        prepared = coerce_prepared_audio(audio)
        if len(prepared.data) > MAX_OPENAI_AUDIO_BYTES:
            raise STTError("audio_too_large", "语音文件超过 25 MB 限制")

        token = self.api_key or "EMPTY"
        headers = {"Authorization": f"Bearer {token}"}
        form_data: dict[str, str] = {"model": self.model}
        if self.language and self.language.lower() != "auto":
            form_data["language"] = self.language
        if self.prompt:
            form_data["prompt"] = self.prompt

        url = self.endpoint_url
        file_name = f"voice.{prepared.ext}"

        async def _send(client: httpx.AsyncClient, timeout: httpx.Timeout) -> httpx.Response:
            return await client.post(
                url,
                headers=headers,
                data=form_data,
                files={"file": (file_name, prepared.data, prepared.mime_type)},
                timeout=timeout,
            )

        def _parse(resp: httpx.Response) -> tuple[str | None, STTError | None, bool]:
            parsed: Any = None
            try:
                parsed = resp.json()
            except Exception:
                parsed = None

            err_code, err_msg = _extract_openai_or_dashscope_error(parsed)
            detail = err_msg or err_code or f"HTTP {resp.status_code}"

            if resp.status_code in (401, 403):
                return (
                    None,
                    STTError("auth_failed", "OpenAI 兼容语音服务鉴权失败，请检查 STT_API_KEY"),
                    False,
                )
            if resp.status_code == 429:
                return (
                    None,
                    STTError("rate_limited", "OpenAI 兼容语音服务请求频率受限，请稍后重试"),
                    True,
                )
            if resp.status_code >= 500:
                return (
                    None,
                    STTError("upstream_error", f"OpenAI 兼容语音服务异常：{detail}"),
                    True,
                )
            if resp.status_code >= 400:
                return (
                    None,
                    STTError("upstream_error", f"OpenAI 兼容语音请求失败：{detail}"),
                    False,
                )
            if not isinstance(parsed, dict) or "text" not in parsed:
                return (
                    None,
                    STTError("invalid_response", "OpenAI 兼容语音服务响应缺少 text 字段"),
                    False,
                )
            return str(parsed.get("text") or "").strip(), None, False

        return await self._execute_with_retries(
            http_client=http_client,
            service_label="OpenAI ASR",
            send_fn=_send,
            parse_fn=_parse,
        )


STTProviderFactory = Callable[[Any], STTProvider]

_PROVIDER_ALIASES: dict[str, str] = {
    "": "auto",
    "auto": "auto",
    "dashscope": "dashscope",
    "qwen": "dashscope",
    "bailian": "dashscope",
    "aliyun": "dashscope",
    "cloudflare": "cloudflare",
    "cf": "cloudflare",
    "cf_whisper": "cloudflare",
    "whisper": "cloudflare",
    "openai": "openai",
    "openai_compatible": "openai",
    "vllm": "openai",
    "off": "off",
    "none": "off",
    "false": "off",
    "0": "off",
    "disabled": "off",
}

_PROVIDER_REGISTRY: dict[str, STTProviderFactory] = {}
_AUTO_PRIORITY: tuple[str, ...] = ("dashscope", "cloudflare")


def register_stt_provider(provider_id: str, factory: STTProviderFactory) -> None:
    """Register a speech-to-text provider factory under `provider_id`."""
    pid = (provider_id or "").strip().lower()
    if not pid or pid in ("auto", "off"):
        raise ValueError(f"Invalid STT provider_id: {provider_id!r}")
    _PROVIDER_REGISTRY[pid] = factory


def normalize_stt_provider_name(raw: str) -> str:
    """Normalize `[stt].provider` / `VOICE_STT_PROVIDER` values and validate against registered providers."""
    val = (raw or "").strip().lower()
    if val in _PROVIDER_ALIASES:
        return _PROVIDER_ALIASES[val]
    if val in _PROVIDER_REGISTRY:
        return val
    allowed = sorted({"auto", "off", *_PROVIDER_REGISTRY.keys()})
    raise ValueError(f"[stt].provider must be one of {allowed}, got {raw!r}")


def _cfg_str(config: Any, attr: str, default: str = "") -> str:
    return str(getattr(config, attr, default) or "").strip()


def _build_dashscope_from_config(config: Any) -> STTProvider:
    api_key = _cfg_str(config, "stt_api_key") or _cfg_str(config, "dashscope_api_key")
    return DashScopeASRProvider(
        api_key=api_key,
        model=_cfg_str(config, "voice_stt_model"),
        base_url=_cfg_str(config, "voice_stt_base_url"),
        language=_cfg_str(config, "voice_stt_language"),
        prompt=_cfg_str(config, "voice_stt_prompt"),
        enable_itn=bool(getattr(config, "voice_stt_enable_itn", True)),
        timeout_sec=float(getattr(config, "voice_stt_timeout_sec", DEFAULT_STT_TIMEOUT_SEC) or DEFAULT_STT_TIMEOUT_SEC),
    )


def _build_cloudflare_from_config(config: Any) -> STTProvider:
    try:
        is_explicit_cf = normalize_stt_provider_name(_cfg_str(config, "voice_stt_provider") or "auto") == "cloudflare"
    except ValueError:
        is_explicit_cf = False
    raw_model = _cfg_str(config, "voice_stt_model")
    cf_model = raw_model if (is_explicit_cf or raw_model.startswith("@cf/")) else ""
    cf_base_url = _cfg_str(config, "voice_stt_base_url") if is_explicit_cf else ""
    return CloudflareWhisperProvider(
        account_id=_cfg_str(config, "cf_account_id"),
        api_token=_cfg_str(config, "cf_api_token"),
        model=cf_model,
        base_url=cf_base_url,
        language=_cfg_str(config, "voice_stt_language"),
        prompt=_cfg_str(config, "voice_stt_prompt"),
        timeout_sec=float(getattr(config, "voice_stt_timeout_sec", DEFAULT_STT_TIMEOUT_SEC) or DEFAULT_STT_TIMEOUT_SEC),
    )


def _build_openai_from_config(config: Any) -> STTProvider:
    api_key = _cfg_str(config, "stt_api_key")
    return OpenAITranscriptionsProvider(
        api_key=api_key,
        model=_cfg_str(config, "voice_stt_model"),
        base_url=_cfg_str(config, "voice_stt_base_url"),
        language=_cfg_str(config, "voice_stt_language"),
        prompt=_cfg_str(config, "voice_stt_prompt"),
        timeout_sec=float(getattr(config, "voice_stt_timeout_sec", DEFAULT_STT_TIMEOUT_SEC) or DEFAULT_STT_TIMEOUT_SEC),
    )


register_stt_provider("dashscope", _build_dashscope_from_config)
register_stt_provider("cloudflare", _build_cloudflare_from_config)
register_stt_provider("openai", _build_openai_from_config)


def resolve_stt_provider(config: Any) -> STTProvider | None:
    """Resolve the active `STTProvider` for `config` (or `None` when disabled or unconfigured in `auto` mode)."""
    raw = _cfg_str(config, "voice_stt_provider") or "auto"
    prov = normalize_stt_provider_name(raw)
    if prov == "off":
        return None
    if prov == "auto":
        for pid in _AUTO_PRIORITY:
            factory = _PROVIDER_REGISTRY.get(pid)
            if factory is None:
                continue
            candidate = factory(config)
            if candidate.is_configured:
                return candidate
        return None
    factory = _PROVIDER_REGISTRY.get(prov)
    if factory is None:
        return None
    return factory(config)
