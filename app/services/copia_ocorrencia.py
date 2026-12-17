"""Resolução automática de destinatários em cópia para chamados de Registro de Ocorrência."""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any

from app.config import get_settings
from app.db import admin_connection

log = logging.getLogger("app.services.copia_ocorrencia")

_PREFIXO_NUMERICO_RE = re.compile(r"^\s*(\d+)\s*-")


def _eh_uuid_valido(val: Any) -> bool:
    try:
        uuid.UUID(str(val).strip())
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def normalizar_chave_regiao(valor: str | None) -> str | None:
    """Normaliza um rótulo de região comercial para comparação entre formulário e SAP.

    Regiões numeradas (ex.: ``"106- FRANCISCO BELTRAO"`` e ``"106-FRANCISCO BELTRAO"``)
    convergem pelo código numérico com 3 dígitos (``"106"``).
    ``"VENDA DIRETA"`` e valores vazios retornam ``None``.
    """
    texto = re.sub(r"\s+", " ", (valor or "").strip())
    if not texto or texto.casefold() == "venda direta":
        return None
    m = _PREFIXO_NUMERICO_RE.match(texto)
    if m:
        return m.group(1).zfill(3)
    return texto.upper()


def selecionar_regiao_e_escopo(
    autor_sap: dict[str, Any] | None, regiao_form: str | None
) -> tuple[str | None, bool]:
    """Determina ``(chave_regiao_alvo, incluir_supervisor)`` com base no papel do autor no SAP."""
    chave_form = normalizar_chave_regiao(regiao_form)
    tipo = ((autor_sap or {}).get("tipo") or "").strip().lower()
    chaves_autor = [
        k
        for r in ((autor_sap or {}).get("regioes") or [])
        if (k := normalizar_chave_regiao(r))
    ]

    if tipo == "representante":
        if chave_form and chave_form in chaves_autor:
            return chave_form, True
        if chaves_autor:
            return chaves_autor[0], True
        return chave_form, True

    if tipo == "supervisor":
        if chave_form and (not chaves_autor or chave_form in chaves_autor):
            return chave_form, False
        if chaves_autor:
            return chaves_autor[0], False
        return chave_form, False

    return chave_form, True


def selecionar_lideranca_por_regiao(
    lideres_sap: list[dict[str, Any]],
    chave_regiao: str | None,
    *,
    incluir_supervisor: bool,
) -> list[str]:
    """Seleciona supervisor (se solicitado) e gerente regional para ``chave_regiao``.

    ``lideres_sap`` deve estar ordenado do vínculo mais recente ao mais antigo
    (``atualizado_em DESC``) e conter apenas perfis ativos.
    """
    if not chave_regiao:
        return []

    supervisor_id: str | None = None
    gerente_id: str | None = None

    for lider in lideres_sap:
        tipo = (lider.get("tipo") or "").strip().lower()
        perfil_id = str(lider.get("perfil_id") or "").strip()
        if not perfil_id:
            continue
        chaves_lider = {
            k
            for r in (lider.get("regioes") or [])
            if (k := normalizar_chave_regiao(r))
        }
        if chave_regiao not in chaves_lider:
            continue
        if tipo == "supervisor" and incluir_supervisor and supervisor_id is None:
            supervisor_id = perfil_id
        elif tipo == "gerente" and gerente_id is None:
            gerente_id = perfil_id

    resultado: list[str] = []
    if supervisor_id:
        resultado.append(supervisor_id)
    if gerente_id and gerente_id not in resultado:
        resultado.append(gerente_id)
    return resultado


def montar_resumo_ocorrencia(dados_formulario: dict[str, Any] | None) -> list[tuple[str, str]]:
    """Extrai os campos principais do Registro de Ocorrência para exibição no e-mail."""
    if not dados_formulario:
        return []
    campos = (
        ("Região", "regiao"),
        ("Cliente", "nome_empresa_cliente"),
        ("Cidade", "cidade"),
        ("Produto", "produto"),
        ("Lote", "lote"),
        ("Descrição", "descricao_situacao"),
    )
    resumo: list[tuple[str, str]] = []
    for rotulo, chave in campos:
        valor = str(dados_formulario.get(chave) or "").strip()
        if valor:
            resumo.append((rotulo, valor))
    return resumo


async def resolver_observadores_ocorrencia(
    cliente_id: str, dados_formulario: dict[str, Any] | None = None
) -> list[str]:
    """Resolve automaticamente os perfil_ids que devem entrar em cópia no Registro de Ocorrência.

    Inclui:
    - Direção e Gerência Comercial Interna configurados em ``ocorrencia_copia_fixos_emails``;
    - Supervisor e Gerente Comercial Regional da região, via espelho ``sap_regioes_autores``.

    Fail-safe: nunca propaga exceção para não bloquear a abertura do chamado.
    """
    settings = get_settings()
    fixos_emails = settings.ocorrencia_copia_fixos_emails_list
    regiao_form = (dados_formulario or {}).get("regiao")

    try:
        async with admin_connection() as conn:
            fixos_ids: list[str] = []
            if fixos_emails:
                rows_fixos = await conn.fetch(
                    """
                    SELECT p.id::text AS id, lower(u.email) AS email
                      FROM perfis p
                      JOIN auth.users u ON u.id = p.id
                     WHERE p.ativo = true
                       AND lower(u.email) = ANY($1::text[])
                    """,
                    fixos_emails,
                )
                por_email = {r["email"]: str(r["id"]) for r in rows_fixos}
                for email in fixos_emails:
                    if email in por_email:
                        fixos_ids.append(por_email[email])
                    else:
                        log.warning(
                            "[COPIA OCORRENCIA] E-mail fixo %s não encontrado em perfil ativo.",
                            email,
                        )

            autor_sap: dict[str, Any] | None = None
            if _eh_uuid_valido(cliente_id):
                email_autor = await conn.fetchval(
                    "SELECT lower(email) FROM auth.users WHERE id = $1::uuid",
                    str(cliente_id),
                )
                if email_autor:
                    row_autor = await conn.fetchrow(
                        """
                        SELECT tipo, regioes
                          FROM public.sap_regioes_autores
                         WHERE lower(email) = $1
                        """,
                        email_autor,
                    )
                    if row_autor:
                        autor_sap = dict(row_autor)

            chave_regiao, incluir_supervisor = selecionar_regiao_e_escopo(autor_sap, regiao_form)
            lideranca_ids: list[str] = []
            if chave_regiao:
                rows_lideres = await conn.fetch(
                    """
                    SELECT p.id::text AS perfil_id, s.tipo, s.regioes, s.atualizado_em
                      FROM public.sap_regioes_autores s
                      JOIN auth.users u ON lower(u.email) = lower(s.email)
                      JOIN perfis p ON p.id = u.id AND p.ativo = true
                     WHERE s.tipo IN ('supervisor', 'gerente')
                     ORDER BY s.atualizado_em DESC
                    """
                )
                lideres_sap = [dict(r) for r in rows_lideres]
                lideranca_ids = selecionar_lideranca_por_regiao(
                    lideres_sap,
                    chave_regiao,
                    incluir_supervisor=incluir_supervisor,
                )
    except Exception as exc:  # noqa: BLE001 — fail-safe para nunca travar abertura
        log.warning(
            "[COPIA OCORRENCIA] Falha ao resolver observadores automáticos (cliente_id=%s): %s",
            cliente_id,
            exc,
        )
        return []

    autor_str = str(cliente_id or "").strip()
    vistos: set[str] = set()
    resultado: list[str] = []
    for pid in [*fixos_ids, *lideranca_ids]:
        pid_str = str(pid).strip()
        if not pid_str or pid_str == autor_str or pid_str in vistos:
            continue
        vistos.add(pid_str)
        resultado.append(pid_str)
    return resultado
