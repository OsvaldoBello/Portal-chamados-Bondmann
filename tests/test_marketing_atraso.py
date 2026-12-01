"""Testes de unidade para regras de negócio e validação de atraso do Marketing.

Sprint 2 / Fase 4 (Marketing) — Obrigatoriedade de causa de atraso para conclusão.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.domain.marketing import (
    CAUSAS_ATRASO_MARKETING,
    chamado_marketing_com_retorno_usuario,
    demanda_marketing_atrasada,
    dias_atraso_marketing,
    validar_conclusao_marketing,
)


def test_constantes_causas_marketing():
    assert CAUSAS_ATRASO_MARKETING == (
        "SEM CAUSA REGISTRADA",
        "AGUARDANDO DEFINIÇÃO INTERNA",
        "DEPENDÊNCIA DE EXECUÇÃO INTERNA",
        "DEPENDÊNCIA DE TERCEIROS",
    )


def test_nao_marketing_nunca_atrasa_por_esta_regra():
    agora = datetime.now(UTC)
    chamado_ti = {
        "departamento": "TI",
        "limite_resolucao": agora - timedelta(days=2),
        "sem_prazo": False,
    }
    assert demanda_marketing_atrasada(chamado_ti, agora=agora) is False
    assert validar_conclusao_marketing(chamado_ti, agora=agora) is None


def test_marketing_sem_prazo_nunca_atrasa():
    agora = datetime.now(UTC)
    chamado = {
        "departamento": "Marketing",
        "sem_prazo": True,
        "limite_resolucao": None,
    }
    assert demanda_marketing_atrasada(chamado, agora=agora) is False
    assert validar_conclusao_marketing(chamado, agora=agora) is None


def test_marketing_com_limite_futuro_nao_atrasado():
    agora = datetime.now(UTC)
    chamado = {
        "departamento": "Marketing",
        "sem_prazo": False,
        "limite_resolucao": agora + timedelta(hours=4),
    }
    assert demanda_marketing_atrasada(chamado, agora=agora) is False
    assert validar_conclusao_marketing(chamado, agora=agora) is None


def test_marketing_com_limite_passado_atrasado():
    agora = datetime.now(UTC)
    chamado = {
        "departamento": "Marketing",
        "sem_prazo": False,
        "limite_resolucao": agora - timedelta(hours=1),
    }
    assert demanda_marketing_atrasada(chamado, agora=agora) is True


def test_validar_conclusao_marketing_atrasado_sem_causa():
    agora = datetime.now(UTC)
    chamado = {
        "departamento": "Marketing",
        "sem_prazo": False,
        "limite_resolucao": agora - timedelta(days=1),
        "causa_atraso": None,
    }
    erro = validar_conclusao_marketing(chamado, causa_atraso="", agora=agora)
    assert erro is not None
    assert "obrigatório" in erro.lower()
    assert "causa" in erro.lower()


def test_validar_conclusao_marketing_atrasado_com_causa_invalida():
    agora = datetime.now(UTC)
    chamado = {
        "departamento": "Marketing",
        "sem_prazo": False,
        "limite_resolucao": agora - timedelta(days=1),
    }
    erro = validar_conclusao_marketing(chamado, causa_atraso="MOTIVO DESCONHECIDO", agora=agora)
    assert erro is not None
    assert "inválida" in erro.lower() or "permitidas" in erro.lower()


@pytest.mark.parametrize("causa", CAUSAS_ATRASO_MARKETING)
def test_validar_conclusao_marketing_atrasado_com_causas_validas(causa):
    agora = datetime.now(UTC)
    chamado = {
        "departamento": "Marketing",
        "sem_prazo": False,
        "limite_resolucao": agora - timedelta(days=1),
        "causa_atraso": None,
    }
    erro = validar_conclusao_marketing(chamado, causa_atraso=causa, agora=agora)
    assert erro is None


def test_validar_conclusao_marketing_usa_causa_previa_se_nao_enviada():
    agora = datetime.now(UTC)
    chamado = {
        "departamento": "Marketing",
        "sem_prazo": False,
        "limite_resolucao": agora - timedelta(days=1),
        "causa_atraso": "DEPENDÊNCIA DE TERCEIROS",
    }
    erro = validar_conclusao_marketing(chamado, causa_atraso=None, agora=agora)
    assert erro is None


def test_demanda_prazo_longo_novembro_criada_em_julho_nao_atrasada():
    """Cenário relatado pelo usuário: chamado aberto em julho com entrega para novembro.

    Em outubro, mais de 5 dias se passaram desde a criação, mas o prazo
    ainda não venceu. Não deve ser considerada atrasada nem computar dias de atraso.
    """
    julho = datetime(2026, 7, 10, 10, 0, tzinfo=UTC)
    novembro = datetime(2026, 11, 20, 18, 0, tzinfo=UTC)
    outubro = datetime(2026, 10, 8, 14, 0, tzinfo=UTC)

    chamado = {
        "departamento": "Marketing",
        "created_at": julho,
        "limite_resolucao": novembro,
        "sem_prazo": False,
        "resolvido_em": None,
    }

    assert demanda_marketing_atrasada(chamado, agora=outubro) is False
    assert dias_atraso_marketing(chamado, agora=outubro) == 0


def test_demanda_concluida_no_prazo_mesmo_com_ciclo_longo_nao_atrasa():
    """Demanda que levou 60 dias para ser feita, mas foi entregue dentro da data acordada."""
    criacao = datetime(2026, 5, 1, 10, 0, tzinfo=UTC)
    prazo = datetime(2026, 7, 1, 18, 0, tzinfo=UTC)
    conclusao = datetime(2026, 6, 28, 15, 0, tzinfo=UTC)

    chamado = {
        "departamento": "Marketing",
        "created_at": criacao,
        "limite_resolucao": prazo,
        "sem_prazo": False,
        "resolvido_em": conclusao,
    }

    assert demanda_marketing_atrasada(chamado) is False
    assert dias_atraso_marketing(chamado) == 0


def test_demanda_concluida_com_atraso_calcula_dias_sobre_limite():
    """Demanda criada há 120 dias, com prazo há 3 dias e concluída hoje: atraso é de 3 dias, não 120."""
    criacao = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
    prazo = datetime(2026, 10, 5, 18, 0, tzinfo=UTC)
    conclusao = datetime(2026, 10, 8, 18, 0, tzinfo=UTC)

    chamado = {
        "departamento": "Marketing",
        "created_at": criacao,
        "limite_resolucao": prazo,
        "sem_prazo": False,
        "resolvido_em": conclusao,
    }

    assert demanda_marketing_atrasada(chamado, agora=conclusao) is True
    assert dias_atraso_marketing(chamado, agora=conclusao) == 3


def test_demanda_sem_prazo_nunca_computa_dias_atraso():
    """Demandas marcadas como sem_prazo nunca acumulam dias de atraso."""
    criacao = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    agora = datetime(2026, 10, 8, 14, 0, tzinfo=UTC)

    chamado = {
        "departamento": "Marketing",
        "created_at": criacao,
        "limite_resolucao": None,
        "sem_prazo": True,
        "resolvido_em": None,
    }

    assert demanda_marketing_atrasada(chamado, agora=agora) is False
    assert dias_atraso_marketing(chamado, agora=agora) == 0


def test_status_pausado_e_avaliacao_nao_contam_como_atrasados():
    """Status AGUARDANDO (prazo pausado) e RESOLVIDO (aguardando avaliacao) nunca contam como atrasados."""
    passado = datetime(2026, 8, 1, 18, 0, tzinfo=UTC)
    agora = datetime(2026, 10, 8, 14, 0, tzinfo=UTC)

    chamado_pausado = {
        "departamento": "Marketing",
        "status": "AGUARDANDO",
        "limite_resolucao": passado,
        "sem_prazo": False,
        "resolvido_em": None,
    }
    assert demanda_marketing_atrasada(chamado_pausado, agora=agora) is False
    assert dias_atraso_marketing(chamado_pausado, agora=agora) == 0

    chamado_resolvido = {
        "departamento": "Marketing",
        "status": "RESOLVIDO",
        "limite_resolucao": passado,
        "sem_prazo": False,
        "resolvido_em": agora,
    }
    assert demanda_marketing_atrasada(chamado_resolvido, agora=agora) is False
    assert dias_atraso_marketing(chamado_resolvido, agora=agora) == 0


def test_status_ativos_contam_como_atrasados_quando_vencidos():
    """NOVO, A_FAZER, EM_ATENDIMENTO e AGUARDANDO_TERCEIROS contam como atrasados se vencidos."""
    passado = datetime(2026, 10, 1, 18, 0, tzinfo=UTC)
    agora = datetime(2026, 10, 8, 18, 0, tzinfo=UTC)

    for st in ("NOVO", "A_FAZER", "EM_ATENDIMENTO", "AGUARDANDO_TERCEIROS"):
        chamado = {
            "departamento": "Marketing",
            "status": st,
            "limite_resolucao": passado,
            "sem_prazo": False,
            "resolvido_em": None,
        }
        assert demanda_marketing_atrasada(chamado, agora=agora) is True, f"Falhou para status {st}"
        assert dias_atraso_marketing(chamado, agora=agora) == 7, f"Dias incorretos para status {st}"


# ---------------------------------------------------------------------------
# Destaque visual "Retorno do usuário" (Marketing — cards pendentes)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "st", ("A_FAZER", "EM_ATENDIMENTO", "AGUARDANDO_TERCEIROS", "AGUARDANDO")
)
def test_retorno_usuario_marketing_ativo_com_ultima_mensagem_do_demandante(st):
    criado = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    chamado = {
        "departamento": "Marketing",
        "status": st,
        "created_at": criado,
        "respondido_em": criado + timedelta(hours=1),
        "ultima_msg_publica_demandante": True,
        "ultima_msg_publica_em": criado + timedelta(hours=2),
        "ultima_msg_publica_conteudo": "Segue ajuste solicitado.",
    }
    assert chamado_marketing_com_retorno_usuario(chamado) is True


def test_retorno_usuario_marketing_em_novo_com_resposta_previa_do_staff():
    criado = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    chamado = {
        "departamento": "Marketing",
        "status": "NOVO",
        "created_at": criado,
        "respondido_em": criado + timedelta(minutes=15),
        "ultima_msg_publica_demandante": True,
        "ultima_msg_publica_em": criado + timedelta(minutes=30),
        "ultima_msg_publica_conteudo": "Pode seguir com o formato A4.",
    }
    assert chamado_marketing_com_retorno_usuario(chamado) is True


def test_retorno_usuario_marketing_em_novo_sem_resposta_do_staff_eh_falso():
    criado = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    chamado = {
        "departamento": "Marketing",
        "status": "NOVO",
        "created_at": criado,
        "respondido_em": None,
        "ultima_msg_publica_demandante": True,
        "ultima_msg_publica_em": criado + timedelta(minutes=10),
        "ultima_msg_publica_conteudo": "Esqueci de informar o tamanho.",
    }
    assert chamado_marketing_com_retorno_usuario(chamado) is False


def test_retorno_usuario_marketing_ignora_anexo_automatico_da_abertura():
    criado = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    chamado = {
        "departamento": "Marketing",
        "status": "A_FAZER",
        "created_at": criado,
        "respondido_em": None,
        "ultima_msg_publica_demandante": True,
        "ultima_msg_publica_em": criado + timedelta(seconds=3),
        "ultima_msg_publica_conteudo": "",
    }
    assert chamado_marketing_com_retorno_usuario(chamado) is False


def test_retorno_usuario_marketing_aceita_anexo_posterior_como_retorno():
    criado = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    chamado = {
        "departamento": "Marketing",
        "status": "AGUARDANDO",
        "created_at": criado,
        "respondido_em": None,
        "ultima_msg_publica_demandante": True,
        "ultima_msg_publica_em": criado + timedelta(hours=1),
        "ultima_msg_publica_conteudo": "",
    }
    assert chamado_marketing_com_retorno_usuario(chamado) is True


def test_retorno_usuario_marketing_falso_quando_resolvido_ou_staff_falou_por_ultimo():
    criado = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    resolvido = {
        "departamento": "Marketing",
        "status": "RESOLVIDO",
        "created_at": criado,
        "respondido_em": criado + timedelta(hours=1),
        "ultima_msg_publica_demandante": True,
        "ultima_msg_publica_em": criado + timedelta(hours=2),
        "ultima_msg_publica_conteudo": "Obrigado!",
    }
    staff_ultimo = {
        "departamento": "Marketing",
        "status": "AGUARDANDO",
        "created_at": criado,
        "respondido_em": criado + timedelta(hours=1),
        "ultima_msg_publica_demandante": False,
        "ultima_msg_publica_em": criado + timedelta(hours=2),
        "ultima_msg_publica_conteudo": "Arte atualizada enviada.",
    }
    assert chamado_marketing_com_retorno_usuario(resolvido) is False
    assert chamado_marketing_com_retorno_usuario(staff_ultimo) is False


@pytest.mark.parametrize("dept", ("TI", "RH", "Manutenção", "Dpto Químico", ""))
def test_retorno_usuario_exclusivo_do_marketing(dept):
    criado = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    chamado = {
        "departamento": dept,
        "status": "AGUARDANDO",
        "created_at": criado,
        "respondido_em": criado + timedelta(hours=1),
        "ultima_msg_publica_demandante": True,
        "ultima_msg_publica_em": criado + timedelta(hours=2),
        "ultima_msg_publica_conteudo": "Retorno do solicitante.",
    }
    assert chamado_marketing_com_retorno_usuario(chamado) is False


async def test_fila_repo_inclui_lateral_ultima_mensagem_publica_marketing(monkeypatch):
    """Garante que FilaRepo.fila e fila_assinatura consultam a última mensagem pública
    no escopo restrito ao Marketing em aberto, preservando parâmetros e assinatura."""
    from contextlib import asynccontextmanager

    from app.repositories import fila as fila_module

    capturado: list[tuple[str, tuple]] = []

    class _FakeConn:
        async def fetch(self, sql, *args):
            capturado.append((sql, args))
            return []

        async def fetchrow(self, sql, *args):
            capturado.append((sql, args))
            return {"n": 0, "mx": None}

    @asynccontextmanager
    async def _fake_rls(claims):
        yield _FakeConn()

    monkeypatch.setattr(fila_module, "rls_connection", _fake_rls)
    repo = fila_module.FilaRepo()

    await repo.fila({"sub": "u1"}, departamento_id="d3")
    await repo.fila_assinatura({"sub": "u1"}, departamento_id="d3", status="AGUARDANDO")

    assert len(capturado) == 2
    sql_fila, args_fila = capturado[0]
    assert "ultima_msg_publica_demandante" in sql_fila
    assert "ultima_msg_publica_em" in sql_fila
    assert "ultima_msg_publica_conteudo" in sql_fila
    assert "dep.nome = 'Marketing'" in sql_fila
    assert "c.status <> 'RESOLVIDO'" in sql_fila
    assert "m.is_interna = false" in sql_fila
    assert "chamados_observadores" in sql_fila
    assert "IS DISTINCT FROM c.operador_id" in sql_fila
    assert len(args_fila) == 10

    sql_ass, args_ass = capturado[1]
    assert "GREATEST(max(c.updated_at), max(ult_msg.created_at))" in sql_ass
    assert "dep.nome = 'Marketing'" in sql_ass
    assert args_ass == ("AGUARDANDO", "d3")
