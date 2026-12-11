"""Testes do cliente de modelo (Anthropic Messages API e compatível-OpenAI) — F0, C2.

O cliente é provedor-agnóstico e não lê settings: tudo chega por parâmetro.
Trava-se aqui o contrato HTTP (URL, payload, headers, timeout), o parsing da
resposta (texto com strip + tokens do ``usage``), a tradução multimodal para
Anthropic e a propagação de erro — a política de falha silenciosa é do CHAMADOR
(Regra de Ouro #5), não do cliente.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from pydantic import BaseModel

from app.ia import cliente
from app.ia.chamada_estruturada import chamar_modelo_estruturado


class _FakeResp:
    def __init__(self, payload: dict):
        self._payload = payload

    def raise_for_status(self) -> None:  # noqa: D401 - stub
        return None

    def json(self) -> dict:
        return self._payload


class _FakeClient:
    def __init__(self, payload: dict, capture: dict):
        self._payload = payload
        self._capture = capture

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json=None, headers=None):
        self._capture["url"] = url
        self._capture["json"] = json
        self._capture["headers"] = headers
        return _FakeResp(self._payload)


_MENSAGENS = [{"role": "user", "content": "olá"}]


async def test_completar_chat_monta_request_e_parseia_usage():
    payload = {
        "choices": [{"message": {"content": "  resposta  "}}],
        "usage": {"prompt_tokens": 120, "completion_tokens": 45},
    }
    capture: dict = {}
    factory = MagicMock(return_value=_FakeClient(payload, capture))
    with patch.object(cliente.httpx, "AsyncClient", factory):
        resposta = await cliente.completar_chat(
            mensagens=_MENSAGENS,
            model="gpt-5.4-mini",
            api_key="k-abc",
            base_url="https://api.openai.com/v1/",  # barra final é normalizada
            timeout_s=30.0,
            max_tokens=400,
        )
    assert resposta.conteudo == "resposta"
    assert resposta.tokens_entrada == 120 and resposta.tokens_saida == 45
    assert capture["url"] == "https://api.openai.com/v1/chat/completions"
    assert capture["json"]["model"] == "gpt-5.4-mini"
    assert capture["json"]["messages"] == _MENSAGENS
    assert capture["json"]["max_completion_tokens"] == 400
    assert "max_tokens" not in capture["json"]  # legado rejeitado pela família GPT-5
    assert capture["headers"]["Authorization"] == "Bearer k-abc"
    assert factory.call_args.kwargs["timeout"] == 30.0


async def test_completar_chat_sem_max_tokens_omite_o_campo():
    payload = {"choices": [{"message": {"content": "ok"}}]}
    capture: dict = {}
    with patch.object(cliente.httpx, "AsyncClient", MagicMock(return_value=_FakeClient(payload, capture))):
        resposta = await cliente.completar_chat(
            mensagens=_MENSAGENS,
            model="m",
            api_key="k",
            base_url="https://x.test/v1",
            timeout_s=5.0,
        )
    assert "max_completion_tokens" not in capture["json"]
    # Sem `usage` na resposta: tokens ficam None (não inventa números).
    assert resposta.tokens_entrada is None and resposta.tokens_saida is None


async def test_completar_chat_propaga_erro_http():
    fake = _FakeClient({}, {})
    fake.post = AsyncMock(side_effect=httpx.HTTPError("timeout"))
    with (
        patch.object(cliente.httpx, "AsyncClient", MagicMock(return_value=fake)),
        pytest.raises(httpx.HTTPError),
    ):
        await cliente.completar_chat(
            mensagens=_MENSAGENS,
            model="m",
            api_key="k",
            base_url="https://x.test/v1",
            timeout_s=5.0,
        )


async def test_json_mode_envia_response_format():
    payload = {"choices": [{"message": {"content": "{}"}}]}
    capture: dict = {}
    with patch.object(
        cliente.httpx, "AsyncClient", MagicMock(return_value=_FakeClient(payload, capture))
    ):
        await cliente.completar_chat(
            mensagens=_MENSAGENS,
            model="m",
            api_key="k",
            base_url="https://x.test/v1",
            timeout_s=5.0,
            json_mode=True,
        )
    assert capture["json"]["response_format"] == {"type": "json_object"}


def test_custo_usd_conhecido_e_desconhecido():
    assert cliente.custo_usd("gpt-5.4-mini", 1_000_000, 0) == 0.75
    assert cliente.custo_usd("gpt-5.4-mini", 0, 1_000_000) == 4.50
    assert cliente.custo_usd("modelo-fora-da-tabela", 100, 100) is None
    assert cliente.custo_usd("gpt-5.4-mini", None, 100) is None


def test_custo_usd_anthropic_sonnet_5():
    assert cliente.custo_usd("claude-haiku-5-5", 1_000_000, 0) == 0.10
    assert cliente.custo_usd("claude-haiku-5-5", 0, 1_000_000) == 0.50
    assert cliente.custo_usd("claude-sonnet-5", 1_000_000, 0) == 2.00
    assert cliente.custo_usd("claude-sonnet-5", 0, 1_000_000) == 10.00
    assert cliente.custo_usd("claude-sonnet-5-5", 500_000, 200_000) == pytest.approx(3.00)


async def test_completar_chat_anthropic_monta_request_effort_e_parseia_thinking_e_usage():
    payload = {
        "content": [
            {"type": "thinking", "thinking": "raciocínio interno", "signature": "sig"},
            {"type": "text", "text": "  {\"ok\": true}  "},
        ],
        "usage": {
            "input_tokens": 1000,
            "cache_read_input_tokens": 200,
            "cache_creation_input_tokens": 50,
            "output_tokens": 300,
        },
    }
    capture: dict = {}
    factory = MagicMock(return_value=_FakeClient(payload, capture))
    mensagens = [
        {"role": "system", "content": "Instrução do sistema"},
        {"role": "user", "content": "Analise este chamado"},
    ]
    with patch.object(cliente.httpx, "AsyncClient", factory):
        resposta = await cliente.completar_chat(
            mensagens=mensagens,
            model="claude-sonnet-5",
            api_key="sk-ant-teste",
            base_url="https://api.anthropic.com",
            timeout_s=30.0,
            temperature=0.2,
            max_tokens=900,
            json_mode=True,
            effort="medium",
        )
    assert resposta.conteudo == '{"ok": true}'
    assert resposta.tokens_entrada == 1250
    assert resposta.tokens_saida == 300
    assert capture["url"] == "https://api.anthropic.com/v1/messages"
    assert capture["headers"] == {
        "x-api-key": "sk-ant-teste",
        "anthropic-version": "2026-10-21",
        "content-type": "application/json",
    }
    assert "Authorization" not in capture["headers"]
    assert capture["json"]["model"] == "claude-sonnet-5"
    assert capture["json"]["system"] == "Instrução do sistema"
    assert capture["json"]["messages"] == [{"role": "user", "content": "Analise este chamado"}]
    assert capture["json"]["max_tokens"] == 4096
    assert capture["json"]["output_config"] == {"effort": "medium"}
    assert "temperature" not in capture["json"]
    assert "response_format" not in capture["json"]
    assert factory.call_args.kwargs["timeout"] == 30.0


async def test_completar_chat_anthropic_normaliza_base_url_com_v1():
    payload = {"content": [{"type": "text", "text": "ok"}]}
    capture: dict = {}
    with patch.object(
        cliente.httpx, "AsyncClient", MagicMock(return_value=_FakeClient(payload, capture))
    ):
        await cliente.completar_chat(
            mensagens=_MENSAGENS,
            model="claude-sonnet-5",
            api_key="sk-ant",
            base_url="https://api.anthropic.com/v1/",
            timeout_s=10.0,
        )
    assert capture["url"] == "https://api.anthropic.com/v1/messages"
    assert "output_config" not in capture["json"]


async def test_completar_chat_anthropic_traduz_imagem_data_uri_e_mescla_system():
    payload = {"content": [{"type": "text", "text": "lido"}]}
    capture: dict = {}
    mensagens = [
        {"role": "system", "content": "Prompt principal"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Veja a imagem"},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/jpeg;base64,QUJD", "detail": "low"},
                },
            ],
        },
        {"role": "user", "content": "Mais um detalhe"},
        {"role": "system", "content": "Reforço final"},
    ]
    with patch.object(
        cliente.httpx, "AsyncClient", MagicMock(return_value=_FakeClient(payload, capture))
    ):
        await cliente.completar_chat(
            mensagens=mensagens,
            model="claude-sonnet-5",
            api_key="sk-ant",
            base_url="https://api.anthropic.com",
            timeout_s=10.0,
        )
    assert capture["json"]["system"] == "Prompt principal\n\nReforço final"
    assert len(capture["json"]["messages"]) == 1
    msg_user = capture["json"]["messages"][0]
    assert msg_user["role"] == "user"
    assert msg_user["content"] == [
        {"type": "text", "text": "Veja a imagem"},
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/jpeg", "data": "QUJD"},
        },
        {"type": "text", "text": "Mais um detalhe"},
    ]


async def test_completar_chat_anthropic_erro_sem_content():
    payload: dict = {"content": []}
    capture: dict = {}
    with (
        patch.object(
            cliente.httpx, "AsyncClient", MagicMock(return_value=_FakeClient(payload, capture))
        ),
        pytest.raises(ValueError, match="content"),
    ):
        await cliente.completar_chat(
            mensagens=_MENSAGENS,
            model="claude-sonnet-5",
            api_key="sk-ant",
            base_url="https://api.anthropic.com",
            timeout_s=10.0,
        )


class _SchemaSimples(BaseModel):
    ok: bool
    motivo: str


async def test_chamar_modelo_estruturado_remove_cerca_markdown_e_repassa_effort():
    resposta_cercada = cliente.RespostaModelo(
        conteudo='```json\n{"ok": true, "motivo": "valido"}\n```',
        tokens_entrada=100,
        tokens_saida=50,
    )
    completar = AsyncMock(return_value=resposta_cercada)
    with patch.object(cliente, "completar_chat", completar):
        saida, erro, tokens_in, tokens_out = await chamar_modelo_estruturado(
            _MENSAGENS,
            model="claude-sonnet-5",
            api_key="sk-ant",
            base_url="https://api.anthropic.com",
            timeout_s=30.0,
            max_tokens=900,
            schema=_SchemaSimples,
            effort="medium",
        )
    assert erro is None
    assert saida == _SchemaSimples(ok=True, motivo="valido")
    assert tokens_in == 100 and tokens_out == 50
    assert completar.await_args.kwargs["effort"] == "medium"
