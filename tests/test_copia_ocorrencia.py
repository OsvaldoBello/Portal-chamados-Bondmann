from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from app.services import copia_ocorrencia as svc


def test_normalizar_chave_regiao():
    assert svc.normalizar_chave_regiao("001-COLOMBO") == "001"
    assert svc.normalizar_chave_regiao("106- FRANCISCO BELTRAO") == "106"
    assert svc.normalizar_chave_regiao("106-FRANCISCO BELTRAO") == "106"
    assert svc.normalizar_chave_regiao("DIRETA MG") == "DIRETA MG"
    assert svc.normalizar_chave_regiao("VENDA DIRETA") is None
    assert svc.normalizar_chave_regiao("  venda direta ") is None
    assert svc.normalizar_chave_regiao(None) is None


def test_selecionar_regiao_e_escopo_representante_uma_e_multiplas_regioes():
    rep_uma = {"tipo": "representante", "regioes": ["057-VACARIA"]}
    assert svc.selecionar_regiao_e_escopo(rep_uma, "001-COLOMBO") == ("057", True)

    rep_multi = {"tipo": "representante", "regioes": ["057-VACARIA", "033-POA (ZONA NORTE)"]}
    assert svc.selecionar_regiao_e_escopo(rep_multi, "033-POA (ZONA NORTE)") == ("033", True)
    assert svc.selecionar_regiao_e_escopo(rep_multi, "001-COLOMBO") == ("057", True)


def test_selecionar_regiao_e_escopo_supervisor():
    sup = {"tipo": "supervisor", "regioes": ["007-GRAVATAI", "008-SAO LEOPOLDO"]}
    assert svc.selecionar_regiao_e_escopo(sup, "008-SAO LEOPOLDO") == ("008", False)
    assert svc.selecionar_regiao_e_escopo(sup, "999-OUTRA") == ("007", False)
    assert svc.selecionar_regiao_e_escopo(sup, "VENDA DIRETA") == ("007", False)


def test_selecionar_regiao_e_escopo_usuario_interno_e_venda_direta():
    assert svc.selecionar_regiao_e_escopo(None, "106-FRANCISCO BELTRAO") == ("106", True)
    assert svc.selecionar_regiao_e_escopo(None, "VENDA DIRETA") == (None, True)


def test_selecionar_lideranca_por_regiao_desempata_mais_recente_e_normaliza_espaco():
    lideres = [
        {
            "perfil_id": "sup-novo",
            "tipo": "supervisor",
            "regioes": ["001-COLOMBO"],
            "atualizado_em": datetime(2026, 11, 24, tzinfo=UTC),
        },
        {
            "perfil_id": "sup-antigo",
            "tipo": "supervisor",
            "regioes": ["001-COLOMBO"],
            "atualizado_em": datetime(2026, 10, 26, tzinfo=UTC),
        },
        {
            "perfil_id": "ger-sul",
            "tipo": "gerente",
            "regioes": ["001-COLOMBO", "106- FRANCISCO BELTRAO"],
            "atualizado_em": datetime(2026, 11, 24, tzinfo=UTC),
        },
    ]

    assert svc.selecionar_lideranca_por_regiao(lideres, "001", incluir_supervisor=True) == [
        "sup-novo",
        "ger-sul",
    ]
    assert svc.selecionar_lideranca_por_regiao(lideres, "106", incluir_supervisor=True) == [
        "ger-sul",
    ]
    assert svc.selecionar_lideranca_por_regiao(lideres, "001", incluir_supervisor=False) == [
        "ger-sul",
    ]
    assert svc.selecionar_lideranca_por_regiao(lideres, None, incluir_supervisor=True) == []


def test_montar_resumo_ocorrencia():
    resumo = svc.montar_resumo_ocorrencia(
        {
            "regiao": "001-COLOMBO",
            "nome_empresa_cliente": "Indústria ABC",
            "cidade": "Colombo",
            "produto": "ALLIMP",
            "lote": "1234567890123",
            "descricao_situacao": "Espuma excessiva no tanque",
            "codigo_cliente": "",
        }
    )
    assert resumo == [
        ("Região", "001-COLOMBO"),
        ("Cliente", "Indústria ABC"),
        ("Cidade", "Colombo"),
        ("Produto", "ALLIMP"),
        ("Lote", "1234567890123"),
        ("Descrição", "Espuma excessiva no tanque"),
    ]


class _FakeConn:
    def __init__(self, *, fixos, email_autor, autor_sap, lideres):
        self._fixos = fixos
        self._email_autor = email_autor
        self._autor_sap = autor_sap
        self._lideres = lideres

    async def fetch(self, query, *args):
        if "FROM perfis p" in query and "ANY($1::text[])" in query:
            return self._fixos
        if "FROM public.sap_regioes_autores s" in query:
            return self._lideres
        return []

    async def fetchval(self, query, *args):
        if "SELECT lower(email) FROM auth.users" in query:
            return self._email_autor
        return None

    async def fetchrow(self, query, *args):
        if "FROM public.sap_regioes_autores" in query:
            return self._autor_sap
        return None


@pytest.mark.asyncio
async def test_resolver_observadores_ocorrencia_exclui_autor_e_deduplica():
    autor_id = "11111111-1111-1111-1111-111111111111"
    conn = _FakeConn(
        fixos=[
            {"id": "ernani-id", "email": "ernani@bondmann.com.br"},
            {"id": "william-id", "email": "william@bondmann.com.br"},
            {"id": autor_id, "email": "patricia.alves@bondmann.com.br"},
        ],
        email_autor="rep@bondmann.com.br",
        autor_sap={"tipo": "representante", "regioes": ["001-COLOMBO"]},
        lideres=[
            {"perfil_id": "sup-id", "tipo": "supervisor", "regioes": ["001-COLOMBO"], "atualizado_em": None},
            {"perfil_id": "ger-id", "tipo": "gerente", "regioes": ["001-COLOMBO"], "atualizado_em": None},
            {"perfil_id": "ernani-id", "tipo": "gerente", "regioes": ["999-OUTRA"], "atualizado_em": None},
        ],
    )

    @asynccontextmanager
    async def _fake_admin_conn():
        yield conn

    with patch.object(svc, "admin_connection", _fake_admin_conn):
        ids = await svc.resolver_observadores_ocorrencia(autor_id, {"regiao": "001-COLOMBO"})

    assert ids == ["ernani-id", "william-id", "sup-id", "ger-id"]


@pytest.mark.asyncio
async def test_resolver_observadores_ocorrencia_fail_safe_em_erro():
    @asynccontextmanager
    async def _boom():
        raise RuntimeError("pool offline")
        yield  # pragma: no cover

    with patch.object(svc, "admin_connection", _boom):
        ids = await svc.resolver_observadores_ocorrencia(
            "11111111-1111-1111-1111-111111111111", {"regiao": "001-COLOMBO"}
        )

    assert ids == []
