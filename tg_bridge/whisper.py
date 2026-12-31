"""Cloudflare Workers AI Whisper (`@cf/openai/whisper-large-v3-turbo`) speech-to-text client."""

from __future__ import annotations

import asyncio
import base64
import logging
from typing import Any
from urllib.parse import quote

import httpx

from .media import MediaConversionError, silk_to_opus

log = logging.getLogger(__name__)

CF_WHISPER_MODEL = "@cf/openai/whisper-large-v3-turbo"
CF_API_BASE_URL = "https://api.cloudflare.com/client/v4"
DEFAULT_WHISPER_TIMEOUT_SEC = 60.0
MAX_WHISPER_AUDIO_BYTES = 25 * 1024 * 1024

_RETRYABLE_CF_ERROR_CODES = frozenset({3030})


class WhisperError(RuntimeError):
    """Typed error raised by Cloudflare Workers AI Whisper transcription."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def is_standard_audio_container(data: bytes) -> bool:
    """Return True if `data` already starts with a standard audio container header accepted by Whisper."""
    if len(data) < 4:
        return False
    if data[:4] == b"OggS":
        return True
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return True
    if data[:4] == b"fLaC":
        return True
    if data[:3] == b"ID3" or (data[0] == 0xFF and (data[1] & 0xE0) == 0xE0):
        return True
    if len(data) >= 8 and data[4:8] == b"ftyp":
        return True
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return True
    return False


async def prepare_audio_for_whisper(
    raw: bytes,
    *,
    pilk_module: Any = None,
    ffmpeg_bin: str = "ffmpeg",
    silk_decoder_bin: str = "silk_decoder",
) -> bytes:
    """Ensure audio bytes are in a Whisper-compatible format (passing OGG/WAV/MP3 through, decoding SILK v3)."""
    if not raw:
        raise WhisperError("empty_audio", "语音音频内容为空")
    if is_standard_audio_container(raw):
        return raw
    try:
        ogg_bytes, _duration = await silk_to_opus(
            raw,
            pilk_module=pilk_module,
            ffmpeg_bin=ffmpeg_bin,
            silk_decoder_bin=silk_decoder_bin,
        )
    except MediaConversionError as exc:
        raise WhisperError("audio_decode_failed", f"微信语音解码失败：{exc}") from exc
    if not ogg_bytes:
        raise WhisperError("audio_decode_failed", "微信语音转码输出为空")
    return ogg_bytes


class CloudflareWhisperClient:
    """Direct REST API client for Cloudflare Workers AI `@cf/openai/whisper-large-v3-turbo`."""

    def __init__(
        self,
        account_id: str,
        api_token: str,
        *,
        language: str = "",
        initial_prompt: str = "",
        timeout_sec: float = DEFAULT_WHISPER_TIMEOUT_SEC,
        max_retries: int = 1,
        retry_backoff_sec: float = 0.6,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.account_id = (account_id or "").strip()
        self.api_token = (api_token or "").strip()
        self.language = (language or "").strip()
        self.initial_prompt = (initial_prompt or "").strip()
        self.timeout_sec = max(5.0, float(timeout_sec))
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff_sec = max(0.0, float(retry_backoff_sec))
        self._http_client = http_client

    @property
    def is_configured(self) -> bool:
        return bool(self.account_id and self.api_token)

    @property
    def endpoint_url(self) -> str:
        safe_account = quote(self.account_id, safe="")
        return f"{CF_API_BASE_URL}/accounts/{safe_account}/ai/run/{CF_WHISPER_MODEL}"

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

    async def transcribe_audio(
        self,
        audio_bytes: bytes,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> str:
        """Send Whisper-compatible audio bytes as Base64 JSON to Cloudflare Workers AI and return transcript text."""
        if not self.is_configured:
            raise WhisperError(
                "not_configured",
                "未配置 Cloudflare Workers AI（请设置 CF_ACCOUNT_ID 和 CF_API_TOKEN）",
            )
        if not audio_bytes:
            raise WhisperError("empty_audio", "语音音频内容为空")
        if len(audio_bytes) > MAX_WHISPER_AUDIO_BYTES:
            raise WhisperError("audio_too_large", "语音文件超过 25 MB 限制")

        body: dict[str, Any] = {
            "audio": base64.b64encode(audio_bytes).decode("ascii"),
            "task": "transcribe",
        }
        if self.language:
            body["language"] = self.language
        if self.initial_prompt:
            body["initial_prompt"] = self.initial_prompt

        headers = {
            "Authorization": f"Bearer {self.api_token}",
            "Content-Type": "application/json",
        }
        timeout = httpx.Timeout(self.timeout_sec, connect=10.0)

        client = http_client or self._http_client
        owns_client = client is None
        if client is None:
            client = httpx.AsyncClient(follow_redirects=True, timeout=timeout)

        try:
            attempts = self.max_retries + 1
            for attempt in range(attempts):
                retryable = False
                last_err: WhisperError | None = None
                try:
                    resp = await client.post(
                        self.endpoint_url,
                        headers=headers,
                        json=body,
                        timeout=timeout,
                    )
                except httpx.TimeoutException as exc:
                    last_err = WhisperError("timeout", "Cloudflare Workers AI 语音转文字超时，请稍后重试")
                    retryable = True
                    log.warning("Cloudflare Whisper timeout (attempt %d/%d): %s", attempt + 1, attempts, exc)
                except httpx.HTTPError as exc:
                    last_err = WhisperError("network_error", f"Cloudflare Workers AI 网络请求失败：{exc}")
                    retryable = True
                    log.warning("Cloudflare Whisper network error (attempt %d/%d): %s", attempt + 1, attempts, exc)
                else:
                    parsed: Any = None
                    try:
                        parsed = resp.json()
                    except Exception:
                        parsed = None

                    cf_code, cf_msg = self._extract_cf_error(parsed)

                    if resp.status_code in (401, 403):
                        raise WhisperError(
                            "auth_failed",
                            "Cloudflare Workers AI 鉴权失败，请检查 CF_ACCOUNT_ID 和 CF_API_TOKEN",
                        )
                    if resp.status_code == 429:
                        last_err = WhisperError("rate_limited", "Cloudflare Workers AI 请求频率受限，请稍后重试")
                        retryable = True
                    elif resp.status_code >= 500:
                        detail = cf_msg or f"HTTP {resp.status_code}"
                        last_err = WhisperError("upstream_error", f"Cloudflare Workers AI 服务异常：{detail}")
                        retryable = True
                    elif resp.status_code >= 400:
                        detail = cf_msg or f"HTTP {resp.status_code}"
                        raise WhisperError("upstream_error", f"Cloudflare Workers AI 请求失败：{detail}")
                    elif not isinstance(parsed, dict):
                        raise WhisperError("invalid_response", "Cloudflare Workers AI 返回格式异常")
                    elif parsed.get("success") is False:
                        detail = cf_msg or "未知错误"
                        last_err = WhisperError("upstream_error", f"Cloudflare Workers AI 转写失败：{detail}")
                        retryable = cf_code in _RETRYABLE_CF_ERROR_CODES
                    else:
                        result = parsed.get("result")
                        if isinstance(result, dict):
                            return str(result.get("text") or "").strip()
                        if isinstance(result, str):
                            return result.strip()
                        if isinstance(parsed.get("text"), str):
                            return str(parsed.get("text") or "").strip()
                        raise WhisperError("invalid_response", "Cloudflare Workers AI 响应缺少转写文本")

                assert last_err is not None
                if retryable and attempt + 1 < attempts:
                    if self.retry_backoff_sec > 0:
                        await asyncio.sleep(self.retry_backoff_sec * (attempt + 1))
                    continue
                raise last_err
        finally:
            if owns_client:
                await client.aclose()

        raise WhisperError("upstream_error", "Cloudflare Workers AI 转写失败")
