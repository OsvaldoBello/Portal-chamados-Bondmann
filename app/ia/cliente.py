"""Cliente de modelo (Anthropic Messages API e compatível-OpenAI) — F0, C2.

Extraído de ``app/services/ia_resumo.py`` para ser o ponto único de chamada
HTTP a provedores de IA (resumo do Químico, motor de triagem e intake WhatsApp).
Provedor-agnóstico por construção: recebe ``base_url``/``api_key``/``model``
como parâmetros — trocar de provedor é só env, nunca código.

Suporta dois protocolos HTTP via ``httpx`` (sem dependência extra de SDK):
- **Anthropic Messages API** (``POST /v1/messages``, ativado quando ``base_url``
  contém ``anthropic.com`` ou ``model`` inicia com ``claude-``); suporta
  ``output_config.effort`` (adaptive thinking do Claude Sonnet 5) e blocos
  multimodais ``image``/``text``.
- **Compatível-OpenAI** (``POST /chat/completions``) preservado integralmente
  para rollback via env.

Contrato:
- **Não lê settings nem engole erro**: quem chama decide a política de falha
  (o padrão do projeto é falha silenciosa — Regra de Ouro #5 do plano IA).
- Devolve :class:`RespostaModelo` com o texto e a contagem de tokens reportada
  pelo provedor (``usage``) — insumo do custo auditável em ``ia_triagens``
  (Regra de Ouro #9).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

# Tabela de preços US$/M tokens (entrada, saída) — atualizada junto com trocas
# de modelo (Seção 6 do plano IA). Alimenta `ia_triagens.custo_usd` (custo
# auditável, Regra de Ouro #9). Modelo fora da tabela ⇒ custo None (não inventa).
PRECOS_USD_POR_MTOK: dict[str, tuple[float, float]] = {
    "gpt-5.4-mini": (0.75, 4.50),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-sonnet-5-5": (2.00, 10.00),
}

_ANTHROPIC_VERSION = "2026-10-21"
# No Claude Sonnet 5, adaptive thinking consome tokens do mesmo teto `max_tokens`.
# Garantimos um piso de 4096 para evitar truncamento de JSON com `effort=medium`.
_ANTHROPIC_MIN_MAX_TOKENS = 4096
_EFFORTS_VALIDOS = frozenset({"low", "medium", "high", "xhigh", "max"})


def custo_usd(model: str, tokens_entrada: int | None, tokens_saida: int | None) -> float | None:
    """Custo estimado da chamada, ou ``None`` se faltar preço/contagem."""
    precos = PRECOS_USD_POR_MTOK.get(model)
    if precos is None or tokens_entrada is None or tokens_saida is None:
        return None
    entrada, saida = precos
    return (tokens_entrada * entrada + tokens_saida * saida) / 1_000_000


@dataclass(frozen=True)
class RespostaModelo:
    """Saída de uma chamada de chat: texto + metadados de uso."""

    conteudo: str
    tokens_entrada: int | None = None
    tokens_saida: int | None = None


def _usar_protocolo_anthropic(base_url: str, model: str) -> bool:
    """Detecta se a chamada deve usar a Anthropic Messages API."""
    return "anthropic.com" in base_url.lower() or model.strip().lower().startswith("claude-")


def _url_anthropic_messages(base_url: str) -> str:
    """Normaliza a base URL para o endpoint ``/v1/messages`` da Anthropic."""
    base = base_url.rstrip("/")
    if base.endswith("/messages"):
        return base
    if base.endswith("/v1"):
        return f"{base}/messages"
    return f"{base}/v1/messages"


def _converter_bloco_para_anthropic(bloco: dict[str, Any]) -> dict[str, Any]:
    """Traduz bloco multimodal OpenAI (``image_url``) para bloco ``image`` Anthropic."""
    if bloco.get("type") == "image_url":
        url = (bloco.get("image_url") or {}).get("url") or ""
        if url.startswith("data:") and ";base64," in url:
            cabecalho, data = url.split(";base64,", 1)
            media_type = cabecalho[5:] or "image/jpeg"
            return {
                "type": "image",
                "source": {"type": "base64", "media_type": media_type, "data": data},
            }
        return {"type": "image", "source": {"type": "url", "url": url}}
    return bloco


def _normalizar_conteudo_anthropic(content: Any) -> str | list[dict[str, Any]]:
    """Normaliza ``content`` (str ou lista de blocos) para o formato Anthropic."""
    if isinstance(content, list):
        return [_converter_bloco_para_anthropic(b) for b in content if isinstance(b, dict)]
    return str(content or "")


def _para_lista_blocos(content: str | list[dict[str, Any]]) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return list(content)


def _mensagens_para_anthropic(
    mensagens: list[dict[str, Any]],
) -> tuple[str | None, list[dict[str, Any]]]:
    """Separa ``system`` top-level e garante alternância estrita em ``messages``."""
    partes_system: list[str] = []
    msgs: list[dict[str, Any]] = []
    for msg in mensagens:
        role = msg.get("role")
        content = msg.get("content")
        if role == "system":
            if isinstance(content, list):
                texto = "\n".join(
                    str(b.get("text", ""))
                    for b in content
                    if isinstance(b, dict) and b.get("type") == "text"
                )
            else:
                texto = str(content or "")
            if texto.strip():
                partes_system.append(texto.strip())
            continue
        papel = "assistant" if role == "assistant" else "user"
        conteudo_norm = _normalizar_conteudo_anthropic(content)
        if msgs and msgs[-1]["role"] == papel:
            msgs[-1]["content"] = _para_lista_blocos(msgs[-1]["content"]) + _para_lista_blocos(
                conteudo_norm
            )
        else:
            msgs.append({"role": papel, "content": conteudo_norm})
    system_prompt = "\n\n".join(partes_system) if partes_system else None
    return system_prompt, msgs


def _extrair_resposta_anthropic(data: dict[str, Any]) -> RespostaModelo:
    """Extrai texto (ignorando blocos ``thinking``) e usage da resposta Anthropic."""
    blocos = data.get("content")
    if not isinstance(blocos, list) or not blocos:
        raise ValueError("Resposta Anthropic sem blocos em 'content'")
    partes_texto = [
        str(b.get("text", ""))
        for b in blocos
        if isinstance(b, dict) and b.get("type") == "text"
    ]
    conteudo = "".join(partes_texto).strip()
    usage = data.get("usage") or {}
    tokens_in = usage.get("input_tokens")
    if tokens_in is not None:
        tokens_in = (
            int(tokens_in)
            + int(usage.get("cache_read_input_tokens") or 0)
            + int(usage.get("cache_creation_input_tokens") or 0)
        )
    tokens_out = usage.get("output_tokens")
    return RespostaModelo(
        conteudo=conteudo,
        tokens_entrada=tokens_in,
        tokens_saida=int(tokens_out) if tokens_out is not None else None,
    )


async def completar_chat(
    *,
    mensagens: list[dict[str, Any]],
    model: str,
    api_key: str,
    base_url: str,
    timeout_s: float,
    temperature: float = 0.2,
    max_tokens: int | None = None,
    json_mode: bool = False,
    effort: str | None = None,
) -> RespostaModelo:
    """Uma chamada de chat com resposta em texto (sem loop de agente).

    Seleciona automaticamente entre Anthropic Messages API e o formato
    compatível-OpenAI com base em ``base_url`` e ``model``.

    ``json_mode=True`` pede saída JSON ao provedor OpenAI (``response_format``);
    na Anthropic a conformidade JSON vem do prompt + validação Pydantic.

    Levanta ``httpx.HTTPError`` (rede/timeout/status) ou ``KeyError``/
    ``IndexError``/``ValueError`` (payload inesperado) — o chamador trata.
    """
    if _usar_protocolo_anthropic(base_url, model):
        url = _url_anthropic_messages(base_url)
        system_prompt, msgs_anthropic = _mensagens_para_anthropic(mensagens)
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": max(max_tokens or _ANTHROPIC_MIN_MAX_TOKENS, _ANTHROPIC_MIN_MAX_TOKENS),
            "messages": msgs_anthropic,
        }
        if system_prompt:
            payload["system"] = system_prompt
        if effort:
            effort_norm = effort.strip().lower()
            if effort_norm in _EFFORTS_VALIDOS:
                payload["output_config"] = {"effort": effort_norm}
        headers = {
            "x-api-key": api_key,
            "anthropic-version": _ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()
        return _extrair_resposta_anthropic(data)

    url = f"{base_url.rstrip('/')}/chat/completions"
    payload = {
        "model": model,
        "messages": mensagens,
        "temperature": temperature,
    }
    if max_tokens is not None:
        # Nome moderno do parâmetro no formato OpenAI: a família GPT-5 rejeita
        # o legado `max_tokens` (400 unsupported_parameter — visto em produção
        # com gpt-5.4-mini, 2026-07-22); `max_completion_tokens` é aceito
        # também pelos demais provedores compatíveis (ex.: Groq).
        payload["max_completion_tokens"] = max_tokens
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    headers = {"Authorization": f"Bearer {api_key}"}
    async with httpx.AsyncClient(timeout=timeout_s) as client:
        resp = await client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
    conteudo = (data["choices"][0]["message"]["content"] or "").strip()
    usage = data.get("usage") or {}
    return RespostaModelo(
        conteudo=conteudo,
        tokens_entrada=usage.get("prompt_tokens"),
        tokens_saida=usage.get("completion_tokens"),
    )
