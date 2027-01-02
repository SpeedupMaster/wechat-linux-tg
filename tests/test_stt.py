"""Tests for generic speech-to-text component (`tg_bridge.stt`) and built-in providers."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest


async def test_audio_container_detection_and_prepare_audio_for_stt(monkeypatch: pytest.MonkeyPatch) -> None:
    from tg_bridge.stt import (
        PreparedAudio,
        STTError,
        detect_audio_format,
        is_standard_audio_container,
        prepare_audio_for_stt,
    )

    cases: list[tuple[bytes, str, str]] = [
        (b"OggS" + b"\x00" * 32, "audio/ogg", "ogg"),
        (b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 24, "audio/wav", "wav"),
        (b"fLaC" + b"\x00" * 32, "audio/flac", "flac"),
        (b"#!AMR\n" + b"\x00" * 32, "audio/amr", "amr"),
        (b"ID3\x03\x00" + b"\x00" * 32, "audio/mpeg", "mp3"),
        (b"\xff\xfb\x90\x64" + b"\x00" * 32, "audio/mpeg", "mp3"),
        (b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 24, "audio/mp4", "m4a"),
        (b"\x1a\x45\xdf\xa3" + b"\x00" * 32, "audio/webm", "webm"),
    ]
    for raw, want_mime, want_ext in cases:
        assert detect_audio_format(raw) == (want_mime, want_ext)
        assert is_standard_audio_container(raw) is True
        prepared = await prepare_audio_for_stt(raw)
        assert isinstance(prepared, PreparedAudio)
        assert prepared == PreparedAudio(data=raw, mime_type=want_mime, ext=want_ext)
        assert prepared.to_data_uri() == f"data:{want_mime};base64,{base64.b64encode(raw).decode('ascii')}"

    assert detect_audio_format(b"") is None
    assert detect_audio_format(b"abc") is None
    assert is_standard_audio_container(b"\x02#!SILK_V3fake") is False

    with pytest.raises(STTError) as empty_exc:
        await prepare_audio_for_stt(b"")
    assert empty_exc.value.code == "empty_audio"

    silk_calls: list[bytes] = []

    async def _fake_silk_to_opus(raw: bytes, **_kw: Any) -> tuple[bytes, float]:
        silk_calls.append(raw)
        return (b"OggS-converted-from-silk", 3.5)

    monkeypatch.setattr("tg_bridge.stt.silk_to_opus", _fake_silk_to_opus)
    silk_bytes = b"\x02#!SILK_V3\x01\x02\x03\x04"
    converted = await prepare_audio_for_stt(silk_bytes)
    assert converted == PreparedAudio(data=b"OggS-converted-from-silk", mime_type="audio/ogg", ext="ogg")
    assert silk_calls == [silk_bytes]


async def test_dashscope_asr_provider_compatible_and_native_routes() -> None:
    from tg_bridge.stt import (
        DASHSCOPE_DEFAULT_MODEL,
        DASHSCOPE_DOMESTIC_BASE_URL,
        MAX_DASHSCOPE_AUDIO_BYTES,
        DashScopeASRProvider,
        PreparedAudio,
        STTError,
    )

    assert DASHSCOPE_DEFAULT_MODEL == "qwen-audio-4-asr"
    assert DASHSCOPE_DOMESTIC_BASE_URL == "https://dashscope.aliyuncs.com/compatible-mode/v1"

    ogg_audio = PreparedAudio(data=b"OggS-test-voice", mime_type="audio/ogg", ext="ogg")

    # 1. Unconfigured provider fails fast
    unconf = DashScopeASRProvider(api_key="")
    assert unconf.is_configured is False
    with pytest.raises(STTError) as unconf_exc:
        await unconf.transcribe(ogg_audio)
    assert unconf_exc.value.code == "not_configured"

    # 2. Empty & oversized audio guards
    ready_guard = DashScopeASRProvider(api_key="sk-dash-test")
    with pytest.raises(STTError) as empty_exc:
        await ready_guard.transcribe(b"")
    assert empty_exc.value.code == "empty_audio"

    with pytest.raises(STTError) as huge_exc:
        await ready_guard.transcribe(b"OggS" + b"\x00" * MAX_DASHSCOPE_AUDIO_BYTES)
    assert huge_exc.value.code == "audio_too_large"

    captured: list[dict[str, Any]] = []
    responses: list[httpx.Response] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                "method": request.method,
                "url": str(request.url),
                "auth": request.headers.get("authorization"),
                "sse": request.headers.get("x-dashscope-sse"),
                "content_type": request.headers.get("content-type"),
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        return responses.pop(0)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http:
        # 3. Default domestic compatible-mode call with auto language detection & ITN enabled, no prompt
        default_provider = DashScopeASRProvider(api_key="sk-bailian-123", retry_backoff_sec=0.0)
        assert default_provider.is_configured is True
        assert "Qwen-Audio-4-ASR" in default_provider.display_name
        responses.append(
            httpx.Response(
                200,
                json={
                    "id": "chatcmpl-1",
                    "object": "chat.completion",
                    "model": "qwen-audio-4-asr",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "  明天下午三点在杭州开会。  "},
                            "finish_reason": "stop",
                        }
                    ],
                },
            )
        )
        text1 = await default_provider.transcribe(ogg_audio, http_client=http)
        assert text1 == "明天下午三点在杭州开会。"
        assert captured[-1]["url"] == "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
        assert captured[-1]["auth"] == "Bearer sk-bailian-123"
        assert captured[-1]["sse"] is None
        assert captured[-1]["body"] == {
            "model": "qwen-audio-4-asr",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_audio",
                            "input_audio": {
                                "data": f"data:audio/ogg;base64,{base64.b64encode(ogg_audio.data).decode('ascii')}"
                            },
                        }
                    ],
                }
            ],
            "stream": False,
            "asr_options": {"enable_itn": True},
        }

        # 4. Workspace domain + custom prompt (system context) + explicit language + multimodal list content
        ws_provider = DashScopeASRProvider(
            api_key="sk-ws-999",
            base_url="https://ws-abc.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/",
            language="zh",
            prompt="通义百炼 WeChatd SQLCipher",
            enable_itn=False,
            retry_backoff_sec=0.0,
        )
        responses.append(
            httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": [
                                    {"type": "text", "text": "使用通义百炼和 "},
                                    {"type": "text", "text": "SQLCipher 完成同步。"},
                                ],
                            },
                        }
                    ]
                },
            )
        )
        text2 = await ws_provider.transcribe(b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 16, http_client=http)
        assert text2 == "使用通义百炼和 SQLCipher 完成同步。"
        assert captured[-1]["url"] == "https://ws-abc.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/chat/completions"
        assert captured[-1]["body"]["messages"][0] == {
            "role": "system",
            "content": [{"type": "text", "text": "通义百炼 WeChatd SQLCipher"}],
        }
        assert captured[-1]["body"]["messages"][1]["content"][0]["input_audio"]["data"].startswith(
            "data:audio/wav;base64,"
        )
        assert captured[-1]["body"]["asr_options"] == {"enable_itn": False, "language": "zh"}

        # 5. Native DashScope `/api/v1` workspace route auto-adaptation + response parsing + silent audio
        native_provider = DashScopeASRProvider(
            api_key="sk-native-777",
            base_url="https://ws-abc.cn-beijing.maas.aliyuncs.com/api/v1",
            language="auto",
            prompt="热词表",
            retry_backoff_sec=0.0,
        )
        responses.append(
            httpx.Response(
                200,
                json={
                    "request_id": "req-1",
                    "output": {"text": "  原生多模态路由识别成功 ", "finish_reason": "stop"},
                },
            )
        )
        text_native = await native_provider.transcribe(ogg_audio, http_client=http)
        assert text_native == "原生多模态路由识别成功"
        assert (
            captured[-1]["url"]
            == "https://ws-abc.cn-beijing.maas.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation"
        )
        assert captured[-1]["sse"] == "disable"
        assert captured[-1]["body"]["model"] == "qwen-audio-4-asr"
        assert captured[-1]["body"]["input"]["messages"][0]["role"] == "system"
        assert captured[-1]["body"]["parameters"] == {
            "format": "ogg",
            "asr_options": {"enable_itn": True},
        }

        # Silent audio returns empty string cleanly instead of raising invalid_response
        responses.append(
            httpx.Response(
                200,
                json={"choices": [{"index": 0, "message": {"role": "assistant", "content": None}}]},
            )
        )
        assert await default_provider.transcribe(ogg_audio, http_client=http) == ""

        # 6. Retry on 503 -> 200, fail-fast on 401 without retry, rate-limit on 429
        responses.extend(
            [
                httpx.Response(503, json={"error": {"message": "Service temporarily overloaded"}}),
                httpx.Response(200, json={"choices": [{"message": {"content": "重试成功"}}]}),
            ]
        )
        before_retry = len(captured)
        assert await default_provider.transcribe(ogg_audio, http_client=http) == "重试成功"
        assert len(captured) == before_retry + 2

        responses.append(httpx.Response(401, json={"error": {"message": "Invalid API-key provided"}}))
        before_auth = len(captured)
        with pytest.raises(STTError) as auth_exc:
            await default_provider.transcribe(ogg_audio, http_client=http)
        assert auth_exc.value.code == "auth_failed"
        assert len(captured) == before_auth + 1

        responses.extend(
            [
                httpx.Response(429, json={"error": {"message": "Rate limit exceeded"}}),
                httpx.Response(429, json={"error": {"message": "Rate limit exceeded"}}),
            ]
        )
        with pytest.raises(STTError) as rl_exc:
            await default_provider.transcribe(ogg_audio, http_client=http)
        assert rl_exc.value.code == "rate_limited"


async def test_cloudflare_whisper_and_openai_providers_and_custom_registry() -> None:
    from tg_bridge.stt import (
        CF_WHISPER_MODEL,
        CloudflareWhisperProvider,
        OpenAITranscriptionsProvider,
        PreparedAudio,
        STTError,
        register_stt_provider,
        resolve_stt_provider,
    )

    assert CF_WHISPER_MODEL == "@cf/openai/whisper-large-v3-turbo"
    ogg_payload = b"OggS" + b"\x00" * 48

    # 1. CloudflareWhisperProvider preserves exact REST contract & CF 3030 retry
    cf_captured: list[dict[str, Any]] = []
    cf_responses: list[httpx.Response] = [
        httpx.Response(
            500,
            json={"success": False, "errors": [{"code": 3030, "message": "Internal GPU timeout"}], "result": None},
        ),
        httpx.Response(
            200,
            json={"success": True, "errors": [], "result": {"text": "  CF Whisper 兼容回归通过 "}},
        ),
    ]

    def _cf_handler(req: httpx.Request) -> httpx.Response:
        cf_captured.append(
            {
                "url": str(req.url),
                "auth": req.headers.get("authorization"),
                "body": json.loads(req.content.decode("utf-8")),
            }
        )
        return cf_responses.pop(0)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_cf_handler)) as cf_http:
        cf = CloudflareWhisperProvider(
            account_id="acc_12345",
            api_token="tok_secret_99",
            language="zh",
            prompt="普通话对话",
            retry_backoff_sec=0.0,
        )
        assert cf.is_configured is True
        assert await cf.transcribe(ogg_payload, http_client=cf_http) == "CF Whisper 兼容回归通过"
        assert len(cf_captured) == 2
        assert (
            cf_captured[0]["url"]
            == "https://api.cloudflare.com/client/v4/accounts/acc_12345/ai/run/@cf/openai/whisper-large-v3-turbo"
        )
        assert cf_captured[0]["auth"] == "Bearer tok_secret_99"
        assert cf_captured[0]["body"] == {
            "audio": base64.b64encode(ogg_payload).decode("ascii"),
            "task": "transcribe",
            "language": "zh",
            "initial_prompt": "普通话对话",
        }

    # 2. OpenAITranscriptionsProvider supports keyless custom local vLLM base_url & multipart upload
    oa_unconf = OpenAITranscriptionsProvider(api_key="", base_url="")
    assert oa_unconf.is_configured is False

    oa_captured: list[dict[str, Any]] = []

    def _oa_handler(req: httpx.Request) -> httpx.Response:
        oa_captured.append(
            {
                "url": str(req.url),
                "auth": req.headers.get("authorization"),
                "content_type": req.headers.get("content-type") or "",
                "raw_body": req.content,
            }
        )
        return httpx.Response(200, json={"text": " 本地 vLLM 转写成功 "})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_oa_handler)) as oa_http:
        oa = OpenAITranscriptionsProvider(
            api_key="",
            base_url="http://vllm.internal:8000/v1/",
            model="Qwen/Qwen3-ASR-1.7B",
            language="zh",
            prompt="专有名词",
            retry_backoff_sec=0.0,
        )
        assert oa.is_configured is True
        res_oa = await oa.transcribe(
            PreparedAudio(data=ogg_payload, mime_type="audio/ogg", ext="ogg"),
            http_client=oa_http,
        )
        assert res_oa == "本地 vLLM 转写成功"
        assert oa_captured[0]["url"] == "http://vllm.internal:8000/v1/audio/transcriptions"
        assert oa_captured[0]["auth"] == "Bearer EMPTY"
        assert "multipart/form-data" in oa_captured[0]["content_type"]
        assert b"voice.ogg" in oa_captured[0]["raw_body"]
        assert b"Qwen/Qwen3-ASR-1.7B" in oa_captured[0]["raw_body"]

    # 3. Dynamic custom provider registration (`register_stt_provider`)
    class _DummyCustomProvider:
        provider_id = "custom_asr"
        display_name = "Custom ASR"
        not_configured_hint = "未配置 Custom ASR"

        def __init__(self, key: str) -> None:
            self._key = key

        @property
        def is_configured(self) -> bool:
            return bool(self._key)

        async def transcribe(self, audio: PreparedAudio | bytes, *, http_client: httpx.AsyncClient | None = None) -> str:
            return "custom-ok"

    from tg_bridge.stt import _PROVIDER_REGISTRY

    register_stt_provider("custom_asr", lambda cfg: _DummyCustomProvider(getattr(cfg, "stt_api_key", "")))
    try:
        fake_cfg = SimpleNamespace(voice_stt_provider="custom_asr", stt_api_key="k1")
        resolved = resolve_stt_provider(fake_cfg)
        assert resolved is not None
        assert resolved.provider_id == "custom_asr"
        assert await resolved.transcribe(ogg_payload) == "custom-ok"

        unconf_err = STTError("not_configured", resolved.not_configured_hint)
        assert unconf_err.code == "not_configured"
    finally:
        _PROVIDER_REGISTRY.pop("custom_asr", None)


def test_config_stt_section_env_precedence_auto_priority_and_validation(tmp_path: Any) -> None:
    from tg_bridge.config import load_config
    from tg_bridge.stt import (
        CloudflareWhisperProvider,
        DashScopeASRProvider,
        OpenAITranscriptionsProvider,
        resolve_stt_provider,
    )

    base_env = {"TG_BOT_TOKEN": "123:tok"}

    # 1. Legacy [bridge] + [cloudflare] TOML remains 100% compatible under default `provider = "auto"`
    legacy_toml = tmp_path / "legacy.toml"
    legacy_toml.write_text(
        """
[bridge]
voice_stt_auto = "direct"
voice_stt_language = "zh"
voice_stt_prompt = "微信语音"

[cloudflare]
account_id = "toml_acc"
api_token = "toml_tok"
""",
        encoding="utf-8",
    )
    cfg_legacy = load_config(env=base_env, dotenv_path=None, toml_path=legacy_toml)
    assert cfg_legacy.voice_stt_provider == "auto"
    assert cfg_legacy.voice_stt_auto == "direct"
    assert cfg_legacy.voice_stt_language == "zh"
    assert cfg_legacy.voice_stt_prompt == "微信语音"
    p_legacy = resolve_stt_provider(cfg_legacy)
    assert isinstance(p_legacy, CloudflareWhisperProvider)
    assert p_legacy.is_configured is True

    # 2. Setting STT_API_KEY or DASHSCOPE_API_KEY under `provider = "auto"` prefers Bailian `qwen-audio-4-asr` over CF!
    cfg_auto_ds = load_config(
        env={**base_env, "DASHSCOPE_API_KEY": "sk-dash-only"},
        dotenv_path=None,
        toml_path=legacy_toml,
    )
    p_ds = resolve_stt_provider(cfg_auto_ds)
    assert isinstance(p_ds, DashScopeASRProvider)
    assert p_ds.api_key == "sk-dash-only"
    assert p_ds.model == "qwen-audio-4-asr"
    assert p_ds.language == "zh"
    assert p_ds.prompt == "微信语音"

    # STT_API_KEY takes precedence over DASHSCOPE_API_KEY
    cfg_both_keys = load_config(
        env={**base_env, "STT_API_KEY": "sk-primary", "DASHSCOPE_API_KEY": "sk-secondary"},
        dotenv_path=None,
        toml_path=legacy_toml,
    )
    p_both = resolve_stt_provider(cfg_both_keys)
    assert isinstance(p_both, DashScopeASRProvider)
    assert p_both.api_key == "sk-primary"

    # 3. `[stt]` section overrides `[bridge].voice_stt_*`, and env vars override `[stt]`
    stt_toml = tmp_path / "stt.toml"
    stt_toml.write_text(
        """
[bridge]
voice_stt_auto = "off"
voice_stt_language = "en"

[stt]
provider = "bailian"
auto = "all"
button = false
model = "qwen-audio-4-asr"
base_url = "https://ws-1.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/"
language = "zh"
prompt = "专有名词热词"
enable_itn = false
timeout_sec = 45.0
""",
        encoding="utf-8",
    )
    cfg_stt = load_config(env={**base_env, "STT_API_KEY": "sk-bailian"}, dotenv_path=None, toml_path=stt_toml)
    assert cfg_stt.voice_stt_provider == "dashscope"
    assert cfg_stt.voice_stt_auto == "all"
    assert cfg_stt.voice_stt_button is False
    assert cfg_stt.voice_stt_model == "qwen-audio-4-asr"
    assert cfg_stt.voice_stt_base_url == "https://ws-1.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
    assert cfg_stt.voice_stt_language == "zh"
    assert cfg_stt.voice_stt_prompt == "专有名词热词"
    assert cfg_stt.voice_stt_enable_itn is False
    assert cfg_stt.voice_stt_timeout_sec == pytest.approx(45.0)

    # Explicit `provider = "openai"` with local vLLM base_url
    cfg_oa = load_config(
        env={
            **base_env,
            "VOICE_STT_PROVIDER": "vllm",
            "VOICE_STT_BASE_URL": "http://127.0.0.1:8000/v1/",
            "VOICE_STT_MODEL": "Qwen/Qwen3-ASR-0.6B",
        },
        dotenv_path=None,
        toml_path=stt_toml,
    )
    assert cfg_oa.voice_stt_provider == "openai"
    p_oa = resolve_stt_provider(cfg_oa)
    assert isinstance(p_oa, OpenAITranscriptionsProvider)
    assert p_oa.is_configured is True
    assert p_oa.endpoint_url == "http://127.0.0.1:8000/v1/audio/transcriptions"

    # Explicit `provider = "off"` disables STT even when keys are present
    cfg_off = load_config(
        env={**base_env, "STT_API_KEY": "sk-bailian", "VOICE_STT_PROVIDER": "off"},
        dotenv_path=None,
        toml_path=legacy_toml,
    )
    assert cfg_off.voice_stt_provider == "off"
    assert resolve_stt_provider(cfg_off) is None

    # 4. Invalid provider or malformed base_url fails fast at startup with ValueError
    with pytest.raises(ValueError, match="provider"):
        load_config(env={**base_env, "VOICE_STT_PROVIDER": "unknown_engine"}, dotenv_path=None, toml_path=None)

    with pytest.raises(ValueError, match="base_url"):
        load_config(env={**base_env, "VOICE_STT_BASE_URL": "ftp://bad.host/v1"}, dotenv_path=None, toml_path=None)

