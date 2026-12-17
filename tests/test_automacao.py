"""Automação de criação/desligamento de usuários — F2 (fila, gate, API do worker).

Sem banco: as funções ``admin_*`` do repositório são substituídas por fakes
(monkeypatch) e o repositório do staff por um fake em memória. Cobre:
domínio puro (payload, agendamento, classificação, textos), a API do worker
(token fail-closed, claim, heartbeat, resultado + efeitos) e o card/ações do
TI na tela de atendimento.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.auth.dependencies import get_current_user
from app.config import get_settings
from app.domain import automacao as dom, formularios_acessos as ac, gerencias_internas as gi
from app.main import app
from app.ratelimit import limiter
from app.repositories import automacao as repo_admin
from app.repositories.automacao import JobAtivoExistente, get_automacao_repo
from app.repositories.chamados import get_chamados_repo
from app.services import automacao as svc
from tests.test_workspace import NOW, OP, FakeRepo, _operador

TOKEN = "tok-de-teste-com-tamanho-razoavel"
CHAMADO = {"id": "c1", "codigo": "BD-2026-00001"}

DADOS_CRIACAO = {
    "nome_completo": "João Pedro Souza",
    "email": "joao.souza@bondmann.com.br",
    "perfil": ac.PERFIL_REPRESENTANTE,
    "telefone": "11988887777",
    "regiao_wmw": "082-ARARAQUARA",
    "dispositivo_wmw": "IOS (iPhone / iPad)",
    "data_inicio": "2026-09-21",  # segunda-feira
}
DADOS_INTERNO = {
    "nome_completo": "Maria da Silva",
    "email": "maria.silva@bondmann.com.br",
    "perfil": ac.PERFIL_INTERNO,
    "telefone": "51999998888",
    "cargo": "Assistente Financeira",
    "portal_papel": "Operador de setor (atende a fila)",
    "portal_setor": "Financeiro",
    "licencas_sap": ["PROFESSIONAL"],
}
DADOS_DESLIG = {
    "email": "joao.souza@bondmann.com.br",
    "nome_completo": "João Pedro Souza",
    "perfil": ac.PERFIL_SUPERVISOR,
    "data_desligamento": "2026-09-30",
    "equipe": "RH2021 — EQUIPE MG 2",
    "motivo": "Encerramento de Contrato",
    "encaminhar_para": "pedidos@bondmann.com.br",
}


@pytest.fixture(autouse=True)
def _sem_rate_limit():
    anterior = limiter.enabled
    limiter.enabled = False
    try:
        yield
    finally:
        limiter.enabled = anterior


@pytest.fixture
def settings_automacao(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "automacao_ativa", True)
    monkeypatch.setattr(s, "automacao_worker_token", TOKEN)
    monkeypatch.setattr(s, "automacao_tipos", "CRIACAO,DESLIGAMENTO,REVOGAR_LICENCA")
    monkeypatch.setattr(s, "automacao_alerta_email", "")
    monkeypatch.setattr(s, "site_url", "https://portal.test")
    monkeypatch.setattr(s, "mailgun_api_key", "")
    monkeypatch.setattr(s, "smtp_host", "")
    return s


# --------------------------------------------------------------------------
# Domínio
# --------------------------------------------------------------------------
def test_payload_criacao_normaliza_enums_e_regiao():
    p = dom.montar_payload(dom.TIPO_CRIACAO, DADOS_CRIACAO, CHAMADO)
    assert p["versao"] == dom.VERSAO_CONTRATO and p["tipo"] == "CRIACAO"
    assert p["chamado"] == {"id": "c1", "codigo": "BD-2026-00001"}
    assert p["perfil"] == "REPRESENTANTE"
    assert p["regiao"] == {"codigo": "082", "nome": "ARARAQUARA", "completo": "082-ARARAQUARA"}
    assert p["dispositivo_wmw"] == "IOS"
    assert p["cargo"] is None and p["licencas_sap"] == [] and p["pular_etapas"] == []


def test_payload_interno_mapeia_papel_e_licencas():
    p = dom.montar_payload(dom.TIPO_CRIACAO, DADOS_INTERNO, CHAMADO)
    assert p["perfil"] == "INTERNO" and p["portal_papel"] == "OPERADOR"
    assert p["portal_setor"] == "Financeiro" and p["licencas_sap"] == ["PROFESSIONAL"]
    assert p["regiao"] is None and p["dispositivo_wmw"] is None


def test_payload_desligamento_sem_motivo_usa_padrao():
    p = dom.montar_payload(dom.TIPO_DESLIGAMENTO, {**DADOS_DESLIG, "motivo": ""}, CHAMADO)
    assert p["motivo"] == ac.MOTIVO_DESLIGAMENTO_PADRAO
    p = dom.montar_payload(dom.TIPO_DESLIGAMENTO, {k: v for k, v in DADOS_DESLIG.items() if k != "motivo"}, CHAMADO)
    assert p["motivo"] == ac.MOTIVO_DESLIGAMENTO_PADRAO


def test_payload_desligamento():
    p = dom.montar_payload(dom.TIPO_DESLIGAMENTO, DADOS_DESLIG, CHAMADO)
    assert p["perfil"] == "SUPERVISOR" and p["regiao"] is None
    assert p["vaga"] == {"tipo": "EQUIPE", "codigo": "RH2021", "nome": "EQUIPE MG 2"}
    assert p["data_desligamento"] == "2026-09-30" and p["encaminhar_para"] == "pedidos@bondmann.com.br"
    with pytest.raises(ValueError):
        dom.montar_payload(dom.TIPO_REVOGAR_LICENCA, {}, CHAMADO)


def test_payload_criacao_gerente_leva_vaga_de_gerencia():
    dados = {**DADOS_CRIACAO, "perfil": ac.PERFIL_GERENTE, "regiao_wmw": "", "gerencia": "RH2005 — GERENTE SP"}
    p = dom.montar_payload(dom.TIPO_CRIACAO, dados, CHAMADO)
    assert p["perfil"] == "GERENTE" and p["regiao"] is None
    assert p["vaga"] == {"tipo": "GERENCIA", "codigo": "RH2005", "nome": "GERENTE SP"}
    assert p["dispositivo_wmw"] == "IOS"
    assert ("Vaga", "RH2005 — GERENTE SP") in dom.resumo_payload(p)


def test_payload_criacao_supervisor_e_gerente_levam_dispositivo_wmw():
    dados_sup = {
        **DADOS_CRIACAO,
        "perfil": ac.PERFIL_SUPERVISOR,
        "regiao_wmw": "",
        "equipe": "RH2018 — EQUIPE SP 1",
        "dispositivo_wmw": "ANDROID (Celular / Tablet)",
    }
    p_sup = dom.montar_payload(dom.TIPO_CRIACAO, dados_sup, CHAMADO)
    assert p_sup["dispositivo_wmw"] == "ANDROID"


def test_payload_interno_resolve_gestor_pela_gerencia():
    dados = {**DADOS_CRIACAO, "perfil": ac.PERFIL_INTERNO, "regiao_wmw": "",
             "gerencia_interna": "RH — Mariana Silva", "gestor_email": ""}
    p = dom.montar_payload(dom.TIPO_CRIACAO, dados, CHAMADO)
    assert p["gestor_email"] == "mariana.silva@bondmann.com.br"
    outra = {**dados, "gerencia_interna": gi.OUTRA, "gestor_email": "Chefe.X@bondmann.com.br"}
    assert dom.montar_payload(dom.TIPO_CRIACAO, outra, CHAMADO)["gestor_email"] == "chefe.x@bondmann.com.br"


def test_payload_representante_nao_leva_vaga():
    assert dom.montar_payload(dom.TIPO_CRIACAO, DADOS_CRIACAO, CHAMADO)["vaga"] is None


def test_dia_util_anterior_pula_fim_de_semana_e_feriado():
    # 2026-09-21 é segunda → sexta 18; com 18 feriado → quinta 17
    assert dom.dia_util_anterior(date(2026, 9, 21), set()) == date(2026, 9, 18)
    assert dom.dia_util_anterior(date(2026, 9, 21), {date(2026, 9, 18)}) == date(2026, 9, 17)


def test_executar_apos_criacao_e_sempre_imediato_com_data_futura():
    agora = datetime(2026, 9, 14, 12, 0, tzinfo=UTC)
    p = dom.montar_payload(dom.TIPO_CRIACAO, DADOS_CRIACAO, CHAMADO)
    assert p["data_inicio"] == "2026-09-21"
    alvo = dom.calcular_executar_apos(dom.TIPO_CRIACAO, p, agora=agora, feriados=set())
    assert alvo == agora


def test_executar_apos_sem_data_ou_passada_e_imediato():
    agora = datetime(2026, 9, 25, 12, 0, tzinfo=UTC)
    p = dom.montar_payload(dom.TIPO_CRIACAO, {**DADOS_CRIACAO, "data_inicio": ""}, CHAMADO)
    assert dom.calcular_executar_apos(dom.TIPO_CRIACAO, p, agora=agora, feriados=set()) == agora
    p2 = dom.montar_payload(dom.TIPO_CRIACAO, DADOS_CRIACAO, CHAMADO)  # início 21/09 já passou
    assert dom.calcular_executar_apos(dom.TIPO_CRIACAO, p2, agora=agora, feriados=set()) == agora
    with pytest.raises(ValueError):
        dom.calcular_executar_apos(dom.TIPO_CRIACAO, p, agora=datetime(2026, 1, 1), feriados=set())  # noqa: DTZ001 — naive de propósito


def test_executar_apos_desligamento_17h_e_licenca_15_dias():
    agora = datetime(2026, 9, 14, 12, 0, tzinfo=UTC)
    p = dom.montar_payload(dom.TIPO_DESLIGAMENTO, DADOS_DESLIG, CHAMADO)
    assert dom.calcular_executar_apos(dom.TIPO_DESLIGAMENTO, p, agora=agora, feriados=set()) == datetime(
        2026, 9, 30, 20, 0, tzinfo=UTC
    )
    lic = dom.montar_payload_revogar_licenca(
        {"email": "x@bondmann.com.br", "ms_user_id": "guid", "offboard_date": "2026-09-30"}, CHAMADO
    )
    assert lic["tipo"] == "REVOGAR_LICENCA" and lic["ms_user_id"] == "guid"
    assert dom.calcular_executar_apos(dom.TIPO_REVOGAR_LICENCA, lic, agora=agora, feriados=set()) == datetime(
        2026, 10, 15, 10, 0, tzinfo=UTC
    )


def test_payload_desligamento_urgente_vira_booleano():
    assert dom.montar_payload(dom.TIPO_DESLIGAMENTO, DADOS_DESLIG, CHAMADO)["urgente"] is False
    p = dom.montar_payload(dom.TIPO_DESLIGAMENTO, {**DADOS_DESLIG, "urgente": "Sim"}, CHAMADO)
    assert p["urgente"] is True


def test_executar_apos_desligamento_urgente_ignora_a_data():
    agora = datetime(2026, 9, 14, 12, 0, tzinfo=UTC)
    p = dom.montar_payload(dom.TIPO_DESLIGAMENTO, {**DADOS_DESLIG, "urgente": "Sim"}, CHAMADO)
    assert dom.calcular_executar_apos(dom.TIPO_DESLIGAMENTO, p, agora=agora, feriados=set()) == agora


def test_resumo_mostra_urgencia_so_quando_marcada():
    p = dom.montar_payload(dom.TIPO_DESLIGAMENTO, {**DADOS_DESLIG, "urgente": "Sim"}, CHAMADO)
    assert ("Urgência", "Sim — executa ao aprovar") in dom.resumo_payload(p)
    p = dom.montar_payload(dom.TIPO_DESLIGAMENTO, DADOS_DESLIG, CHAMADO)
    assert all(r != "Urgência" for r, _ in dom.resumo_payload(p))


def test_padrao_de_horario_do_desligamento_e_17h():
    from app.config import Settings
    assert Settings.model_fields["automacao_hora_desligamento"].default == 17


def test_normalizar_etapas_mascara_segredos_e_tolera_lixo():
    etapas = dom.normalizar_etapas(
        [
            {"step_name": "M365", "status": "SUCCESS", "details": {"temp_password": "Abc123!", "email": "a@b", "nested": {"token": "t"}}},
            {"step_name": "WMW", "status": "banana", "error_message": None},
            {"status": "SUCCESS"},
            "lixo",
        ]
    )
    assert etapas[0]["detalhes"] == {"temp_password": "***", "email": "a@b", "nested": {"token": "***"}}
    assert etapas[1]["status"] == "FAILED" and "desconhecido" in etapas[1]["erro"]
    assert etapas[2]["nome"] == "(etapa sem nome)" and etapas[2]["status"] == "FAILED"
    assert len(etapas) == 3


def test_classificar_e_etapas_concluidas():
    ok = [{"nome": "a", "status": "SUCCESS"}, {"nome": "b", "status": "SUCCESS"}]
    misto = [{"nome": "a", "status": "SUCCESS"}, {"nome": "b", "status": "SKIPPED"}]
    ruim = [{"nome": "a", "status": "FAILED"}]
    assert dom.classificar(ok) == dom.STATUS_CONCLUIDO
    assert dom.classificar(misto) == dom.STATUS_COM_PENDENCIAS
    assert dom.classificar(ruim) == dom.STATUS_FALHOU
    assert dom.classificar([]) == dom.STATUS_FALHOU
    assert dom.classificar(ok, erro_geral="boom") == dom.STATUS_FALHOU
    assert dom.etapas_concluidas(misto) == ("a",)


def test_reexecucao_etapas_puladas_contam_como_concluidas():
    """Achado do e2e da F3 (2026-09-15): o worker devolve as etapas de
    `pular_etapas` como SKIPPED + mensagem fixa; sem esta regra a reexecução
    nunca chegava a CONCLUIDO e a nota listava a etapa como pendência."""
    pulada = {"nome": "M365", "status": "SKIPPED", "erro": dom.ETAPA_JA_CONCLUIDA_MSG, "detalhes": {}}
    feita = {"nome": "WMW", "status": "SUCCESS", "erro": None, "detalhes": {}}
    falha = {"nome": "SAP", "status": "FAILED", "erro": "timeout", "detalhes": {}}
    pulada_de_verdade = {"nome": "SIP", "status": "SKIPPED", "erro": "sem TTY", "detalhes": {}}
    assert dom.classificar([pulada, feita]) == dom.STATUS_CONCLUIDO
    assert dom.classificar([pulada, feita, falha]) == dom.STATUS_COM_PENDENCIAS
    assert dom.classificar([pulada, falha]) == dom.STATUS_FALHOU  # nada feito AGORA
    assert dom.classificar([pulada, pulada_de_verdade, feita]) == dom.STATUS_COM_PENDENCIAS
    assert dom.etapas_concluidas([pulada, feita, falha]) == ("M365", "WMW")
    nota = dom.texto_nota_interna({"tipo": "CRIACAO"}, [pulada, feita, falha])
    assert "Pendências para ação manual da TI: SAP" in nota and "TI: M365" not in nota


def test_mensagem_publica_concorda_com_o_tipo():
    etapas = [{"nome": "M365", "status": "SUCCESS", "erro": None, "detalhes": {}}]
    txt = dom.texto_mensagem_publica({"tipo": "DESLIGAMENTO"}, etapas, [], dom.STATUS_CONCLUIDO)
    assert txt.startswith("O desligamento de acessos foi concluído")
    txt = dom.texto_mensagem_publica({"tipo": "DESLIGAMENTO"}, etapas, [], dom.STATUS_COM_PENDENCIAS)
    assert txt.startswith("O desligamento de acessos foi executado parcialmente")
    txt = dom.texto_mensagem_publica({"tipo": "CRIACAO"}, etapas, [], dom.STATUS_COM_PENDENCIAS)
    assert txt.startswith("A criação de acessos foi executada parcialmente")


def test_email_alerta_ti_e_detalhado():
    """Regra do gestor (2026-09-15): o alerta precisa trazer o erro de cada etapa."""
    job = _job(tipo="DESLIGAMENTO", status=dom.STATUS_COM_PENDENCIAS, worker_id="railway-automacao-1",
               payload={"nome_completo": "Jonatã Brito", "email": "jonata.brito@bondmann.com.br", "perfil": "INTERNO"},
               claimed_at=datetime(2026, 9, 15, 20, 26, 0, tzinfo=UTC), finalizado_em=datetime(2026, 9, 15, 20, 26, 14, tzinfo=UTC))
    etapas = [
        {"nome": "Microsoft 365 (MS Graph) - Bloqueio e Encaminhamento", "status": "SUCCESS", "erro": None, "detalhes": {}},
        {"nome": "SAP Business One (Service Layer) - Bloqueio", "status": "FAILED",
         "erro": "SAP respondeu 503 ao consultar Users('jonata.brito'): Service Unavailable", "detalhes": {"tentativa": 2}},
        {"nome": "WMW", "status": "SKIPPED", "erro": "não executada — fluxo abortado após falha em 'SAP'", "detalhes": {}},
    ]
    txt = dom.texto_email_alerta_ti(job, etapas, dom.STATUS_COM_PENDENCIAS, erro_geral=None, link="https://p/x")
    assert "BD-1" in txt and "Jonatã Brito · jonata.brito@bondmann.com.br · INTERNO" in txt
    assert "railway-automacao-1" in txt and "17:26:00 → 15/09/2026 17:26:14" in txt
    assert "erro: SAP respondeu 503" in txt and "tentativa: 2" in txt
    assert "fluxo abortado após falha em 'SAP'" in txt
    assert "Ficou por fazer" in txt and "  - SAP Business One (Service Layer) - Bloqueio" in txt and "  - WMW" in txt
    assert "Microsoft 365" not in txt.split("Ficou por fazer")[1]
    assert txt.rstrip().endswith("Chamado no portal: https://p/x")
    txt2 = dom.texto_email_alerta_ti(job, [], dom.STATUS_FALHOU, erro_geral="payload inválido: perfil desconhecido", link="l")
    assert "ERRO FORA DO FLUXO" in txt2 and "payload inválido" in txt2


def test_alerta_vai_para_todos_os_admins_configurados(settings_automacao, monkeypatch):
    enviados = []

    async def fake_enviar(para, assunto, corpo, *a, **k):
        enviados.append((para, assunto))
        return True

    import app.notification as notif

    monkeypatch.setattr(notif, "enviar_email", fake_enviar)
    monkeypatch.setattr(settings_automacao, "automacao_alerta_email", "osvaldo.bello@bondmann.com.br, Giordano.Burtet@bondmann.com.br;osvaldo.bello@bondmann.com.br")
    assert svc.destinatarios_alerta(settings_automacao) == ["ti@bondmann.com.br", "osvaldo.bello@bondmann.com.br", "giordano.burtet@bondmann.com.br"]
    _run(svc._email_alerta_ti(settings_automacao, "assunto", "corpo"))
    assert [p for p, _ in enviados] == ["ti@bondmann.com.br", "osvaldo.bello@bondmann.com.br", "giordano.burtet@bondmann.com.br"]
    monkeypatch.setattr(settings_automacao, "automacao_alerta_email", "")
    enviados.clear()
    _run(svc._email_alerta_ti(settings_automacao, "assunto", "corpo"))
    assert [p for p, _ in enviados] == ["ti@bondmann.com.br"]



def test_textos_publico_com_credenciais_no_concluido_e_no_parcial():
    job = {"tipo": "CRIACAO", "dry_run": False, "worker_id": "w1"}
    etapas = [{"nome": "M365", "status": "SUCCESS", "erro": None, "detalhes": {}}]
    cred = dom.filtrar_credenciais({"senha_temporaria_m365": "S3nh@", "email": "a@bondmann.com.br", "ignorada": "x"})
    txt = dom.texto_mensagem_publica(job, etapas, cred, dom.STATUS_CONCLUIDO)
    assert "concluída" in txt and "S3nh@" in txt and "a@bondmann.com.br" in txt and "ignorada" not in txt
    # Gestor, 2026-09-30 (BD-2026-01011): o parcial leva as credenciais do que
    # já foi criado — a reexecução pula essas etapas e não as gera de novo.
    parcial = dom.texto_mensagem_publica(job, etapas, cred, dom.STATUS_COM_PENDENCIAS)
    assert "parcialmente" in parcial and "S3nh@" in parcial and "a@bondmann.com.br" in parcial
    assert "já foi criado" in parcial and "Guarde estas informações" in parcial
    sim = dom.texto_mensagem_publica({**job, "dry_run": True}, etapas, cred, dom.STATUS_CONCLUIDO)
    assert "Simulação" in sim and "S3nh@" not in sim
    nota = dom.texto_nota_interna(job, etapas + [{"nome": "WMW", "status": "FAILED", "erro": "timeout", "detalhes": {}}])
    assert "Pendências" in nota and "WMW" in nota and "timeout" in nota
    assert "senha" not in dom.texto_email_neutro("BD-1", dom.STATUS_CONCLUIDO).lower()


def test_parcial_so_com_email_nao_mostra_bloco_de_credenciais():
    job = {"tipo": "CRIACAO", "dry_run": False, "worker_id": "w1"}
    etapas = [{"nome": "M365", "status": "FAILED", "erro": "x", "detalhes": {}},
              {"nome": "WMW", "status": "SUCCESS", "erro": None, "detalhes": {}}]
    cred = dom.filtrar_credenciais({"email": "a@bondmann.com.br"})
    parcial = dom.texto_mensagem_publica(job, etapas, cred, dom.STATUS_COM_PENDENCIAS)
    assert "parcialmente" in parcial and "Credenciais" not in parcial and "a@bondmann.com.br" not in parcial


def test_credencial_senha_ubd_aparece_na_mensagem_logo_apos_o_email():
    """Pedido do gestor (2026-09-29): senha da UBD evidenciada ao RH."""
    cred = dom.filtrar_credenciais({"email": "a@bondmann.com.br", "senha_temporaria_m365": "S3nh@",
                                    "senha_ubd": "Bondmann@2026!", "senha_wmw": "001#colombo"})
    assert [r for r, _ in cred][:3] == ["E-mail corporativo",
                                        "Senha temporária do e-mail (troca obrigatória no 1º acesso)",
                                        "Senha da UBD Learning.rocks"]
    job = {"tipo": "CRIACAO", "dry_run": False, "worker_id": "w1"}
    txt = dom.texto_mensagem_publica(job, [], cred, dom.STATUS_CONCLUIDO)
    assert "Senha da UBD Learning.rocks: Bondmann@2026!" in txt


# --------------------------------------------------------------------------
# API do worker
# --------------------------------------------------------------------------
@contextmanager
def api_client():
    with TestClient(app, base_url="https://testserver") as c:
        yield c


def _h(worker="w1"):
    return {"X-Automacao-Token": TOKEN, "X-Automacao-Worker": worker}


def test_api_fail_closed_sem_token_configurado(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "automacao_worker_token", "")
    with api_client() as c:
        assert c.get("/api/automacao/saude", headers=_h()).status_code == 404


def test_api_token_errado_401(settings_automacao):
    with api_client() as c:
        r = c.get("/api/automacao/saude", headers={"X-Automacao-Token": "errado"})
    assert r.status_code == 401


def test_api_saude_e_estado_do_worker(settings_automacao, monkeypatch):
    async def _fila():
        return {"NA_FILA": 2}

    monkeypatch.setattr(repo_admin, "admin_contagem_fila", _fila)
    with api_client() as c:
        r = c.get("/api/automacao/saude", headers=_h("worker-x"))
    assert r.status_code == 200
    corpo = r.json()
    assert corpo["versao_contrato"] == "1" and corpo["fila"] == {"NA_FILA": 2}
    assert "REVOGAR_LICENCA" in corpo["tipos"]
    assert svc.estado_worker()["worker_id"] == "worker-x"


def test_api_proximo_204_com_kill_switch_e_quando_vazio(settings_automacao, monkeypatch):
    chamadas = []

    async def _claim(worker_id, tipos):
        chamadas.append((worker_id, tipos))
        return None

    monkeypatch.setattr(repo_admin, "admin_claim_proximo", _claim)
    with api_client() as c:
        monkeypatch.setattr(settings_automacao, "automacao_ativa", False)
        r = c.post("/api/automacao/jobs/proximo", headers=_h(), json={})
        assert r.status_code == 204 and r.headers.get("X-Automacao-Pausada") == "1"
        assert chamadas == []
        monkeypatch.setattr(settings_automacao, "automacao_ativa", True)
        monkeypatch.setattr(settings_automacao, "automacao_tipos", "CRIACAO")
        r = c.post("/api/automacao/jobs/proximo", headers=_h(), json={"tipos": ["CRIACAO", "DESLIGAMENTO"]})
    assert r.status_code == 204
    assert chamadas == [("w1", ["CRIACAO"])]  # interseção com AUTOMACAO_TIPOS


def test_api_proximo_entrega_job(settings_automacao, monkeypatch):
    async def _claim(worker_id, tipos):
        return {
            "id": "j1", "tipo": "CRIACAO", "dry_run": False, "tentativas": 1, "chamado_id": "c1",
            "chamado_codigo": "BD-2026-00001", "payload": {"versao": "1", "email": "a@bondmann.com.br"},
            "resultado": [], "status": "EXECUTANDO",
        }

    monkeypatch.setattr(repo_admin, "admin_claim_proximo", _claim)
    with api_client() as c:
        r = c.post("/api/automacao/jobs/proximo", headers=_h(), json={})
    assert r.status_code == 200
    assert r.json() == {
        "id": "j1", "tipo": "CRIACAO", "dry_run": False, "tentativa": 1,
        "chamado": {"id": "c1", "codigo": "BD-2026-00001"},
        "payload": {"versao": "1", "email": "a@bondmann.com.br"},
    }


def test_api_entrega_sync_sem_chamado(settings_automacao, monkeypatch):
    async def _claim(worker_id, tipos):
        return {"id": "s1", "tipo": "SINCRONIZAR_LIDERANCA", "dry_run": False, "tentativas": 1,
                "chamado_id": None, "chamado_codigo": None, "payload": {"modo": "relatorio"}}

    monkeypatch.setattr(settings_automacao, "automacao_tipos", "SINCRONIZAR_LIDERANCA")
    monkeypatch.setattr(repo_admin, "admin_claim_proximo", _claim)
    with api_client() as c:
        r = c.post("/api/automacao/jobs/proximo", headers=_h())
    assert r.status_code == 200 and r.json()["chamado"] is None


def test_api_heartbeat_409_quando_job_nao_e_do_worker(settings_automacao, monkeypatch):
    async def _hb(job_id, worker_id, etapa):
        return worker_id == "dono"

    monkeypatch.setattr(repo_admin, "admin_heartbeat", _hb)
    with api_client() as c:
        assert c.post("/api/automacao/jobs/j1/heartbeat", headers=_h("dono"), json={"etapa": "WMW"}).status_code == 200
        assert c.post("/api/automacao/jobs/j1/heartbeat", headers=_h("outro"), json={}).status_code == 409


def test_api_resultado_persiste_e_dispara_efeitos(settings_automacao, monkeypatch):
    finalizados = []
    processados = []

    async def _fin(job_id, worker_id, *, status, resultado, erro):
        finalizados.append((job_id, worker_id, status, resultado, erro))
        return {"id": job_id, "chamado_id": "c1", "tipo": "CRIACAO", "status": status,
                "dry_run": False, "aprovado_por": OP, "payload": {}, "resultado": resultado,
                "chamado_codigo": "BD-1", "worker_id": worker_id}

    async def _proc(job, etapas, credenciais, licenca, **kw):
        processados.append((job["status"], etapas, credenciais, licenca))

    monkeypatch.setattr(repo_admin, "admin_finalizar", _fin)
    monkeypatch.setattr(svc, "processar_resultado", _proc)
    with api_client() as c:
        r = c.post(
            "/api/automacao/jobs/j1/resultado", headers=_h(),
            json={
                "etapas": [
                    {"step_name": "M365", "status": "SUCCESS", "details": {"temp_password": "x"}},
                    {"step_name": "WMW", "status": "SKIPPED", "error_message": "timeout"},
                ],
                "credenciais": {"senha_temporaria_m365": "x"},
                "licenca": None,
            },
        )
    assert r.status_code == 200 and r.json()["status"] == "CONCLUIDO_COM_PENDENCIAS"
    job_id, worker, status_final, resultado, erro = finalizados[0]
    assert (job_id, worker, status_final, erro) == ("j1", "w1", "CONCLUIDO_COM_PENDENCIAS", None)
    assert resultado[0]["detalhes"]["temp_password"] == "***"  # nunca em claro na tabela
    assert processados and processados[0][2] == {"senha_temporaria_m365": "x"}


def test_api_resultado_duplicado_409(settings_automacao, monkeypatch):
    async def _fin(*a, **k):
        return None

    monkeypatch.setattr(repo_admin, "admin_finalizar", _fin)
    with api_client() as c:
        r = c.post("/api/automacao/jobs/j1/resultado", headers=_h(), json={"etapas": []})
    assert r.status_code == 409


# --------------------------------------------------------------------------
# Efeitos do resultado (service) — admin_* substituídos
# --------------------------------------------------------------------------
class _Admin:
    def __init__(self, monkeypatch):
        self.mensagens: list[tuple] = []
        self.resolvidos: list[str] = []
        self.agendados: list[dict] = []
        self.historico: list[tuple] = []
        self.emails: list[tuple] = []
        self.alertas: list[tuple[str, str]] = []

        async def gravar(chamado_id, remetente_id, conteudo, *, interna):
            self.mensagens.append((chamado_id, remetente_id, conteudo, interna))

        async def resolver(chamado_id, ator_id, job_id):
            self.resolvidos.append(chamado_id)
            return True

        async def agendar(**kw):
            self.agendados.append(kw)
            return {"id": "j-lic"}

        async def hist(chamado_id, ator_id, acao, detalhes):
            self.historico.append((acao, detalhes))

        async def notificar(chamado, remetente_id, conteudo, observadores=None):
            self.emails.append(("msg", chamado["id"], conteudo))

        async def conta(payload, aprovado_por):
            return True, "conta x criada"

        async def alerta(settings, assunto, corpo):
            self.alertas.append((assunto, corpo))

        monkeypatch.setattr(repo_admin, "admin_gravar_mensagem", gravar)
        monkeypatch.setattr(repo_admin, "admin_resolver_chamado", resolver)
        monkeypatch.setattr(repo_admin, "admin_agendar_job", agendar)
        monkeypatch.setattr(repo_admin, "admin_registrar_historico", hist)
        monkeypatch.setattr(svc, "_criar_conta_portal", conta)
        monkeypatch.setattr(svc, "_email_alerta_ti", alerta)
        import app.notification as notif

        monkeypatch.setattr(notif, "notificar_nova_mensagem_email", notificar)


def _job(**over):
    base = {
        "id": "j1", "chamado_id": "c1", "chamado_codigo": "BD-1", "chamado_titulo": "t",
        "chamado_cliente_id": "aaa", "chamado_operador_id": OP, "tipo": "CRIACAO",
        "status": "CONCLUIDO", "dry_run": False, "aprovado_por": OP, "worker_id": "w1", "erro": None,
        "payload": {"email": "a@bondmann.com.br", "nome_completo": "A", "perfil": "REPRESENTANTE"},
    }
    base.update(over)
    return base


def _run(coro):
    return asyncio.run(coro)


def test_processar_criacao_concluida_resolve_e_manda_credenciais(settings_automacao, monkeypatch):
    adm = _Admin(monkeypatch)
    etapas = [{"nome": "M365", "status": "SUCCESS", "erro": None, "detalhes": {}}]
    _run(svc.processar_resultado(_job(), etapas, {"senha_temporaria_m365": "S3nh@"}, None, settings=settings_automacao))
    internas = [m for m in adm.mensagens if m[3]]
    publicas = [m for m in adm.mensagens if not m[3]]
    assert len(internas) == 1 and "Portal de Chamados Bondmann" in internas[0][2]
    assert len(publicas) == 1 and "S3nh@" in publicas[0][2] and "Esqueci minha senha" in publicas[0][2]
    assert publicas[0][1] == OP  # remetente = quem aprovou
    assert adm.resolvidos == ["c1"]
    assert adm.emails and "S3nh@" not in adm.emails[0][2]  # e-mail neutro
    assert adm.agendados == []


def test_processar_com_pendencias_manda_credenciais_do_que_foi_criado_e_nao_resolve(settings_automacao, monkeypatch):
    adm = _Admin(monkeypatch)
    etapas = [
        {"nome": "M365", "status": "SUCCESS", "erro": None, "detalhes": {}},
        {"nome": "WMW", "status": "FAILED", "erro": "timeout", "detalhes": {}},
    ]
    _run(svc.processar_resultado(_job(status="CONCLUIDO_COM_PENDENCIAS"), etapas, {"senha_temporaria_m365": "S3nh@"}, None, settings=settings_automacao))
    publicas = [m for m in adm.mensagens if not m[3]]
    assert publicas and "parcialmente" in publicas[0][2] and "S3nh@" in publicas[0][2]
    assert adm.emails and "S3nh@" not in adm.emails[0][2]  # e-mail continua neutro
    assert adm.resolvidos == []


def test_processar_falhou_so_nota_interna(settings_automacao, monkeypatch):
    adm = _Admin(monkeypatch)
    _run(svc.processar_resultado(_job(status="FALHOU", erro="worker explodiu"), [], None, None, settings=settings_automacao))
    assert len(adm.mensagens) == 1 and adm.mensagens[0][3] is True and "worker explodiu" in adm.mensagens[0][2]
    assert adm.resolvidos == [] and adm.emails == []
    assert len(adm.alertas) == 1 and "worker explodiu" in adm.alertas[0][1]


ACAO_LICENCA = ("retirar a licença do usuário SAP PAOLAK (se houver) em Administração → Licença → "
                "Administração de licenças — a API do SAP não desatribui licença")
ETAPAS_COM_ACAO = [
    {"nome": "M365", "status": "SUCCESS", "erro": None, "detalhes": {}},
    {"nome": "SAP - Bloqueio", "status": "SUCCESS", "erro": None,
     "detalhes": {"user_code": "PAOLAK", "acoes_manuais": [ACAO_LICENCA]}},
    {"nome": "UBD", "status": "SKIPPED", "erro": "já concluída em execução anterior", "detalhes": {}},
]


def _alertas(monkeypatch):
    enviados: list[tuple[str, str]] = []

    async def alerta(settings, assunto, corpo):
        enviados.append((assunto, corpo))

    monkeypatch.setattr(svc, "_email_alerta_ti", alerta)
    return enviados


def test_acoes_manuais_das_etapas():
    assert dom.acoes_manuais(ETAPAS_COM_ACAO) == [ACAO_LICENCA]
    assert dom.acoes_manuais([{"nome": "x", "status": "FAILED", "erro": "e", "detalhes": {"acoes_manuais": ["y"]}}]) == []


def test_nota_interna_e_alerta_listam_as_acoes_manuais():
    job = {"tipo": "DESLIGAMENTO", "dry_run": False, "worker_id": "w1"}
    assert "Ações manuais para a TI:" in dom.texto_nota_interna(job, ETAPAS_COM_ACAO)
    assert ACAO_LICENCA in dom.texto_nota_interna(job, ETAPAS_COM_ACAO)
    alerta = dom.texto_email_alerta_ti(job, ETAPAS_COM_ACAO, dom.STATUS_CONCLUIDO, erro_geral=None, link="L")
    assert "AÇÃO MANUAL" in alerta and ACAO_LICENCA in alerta


def test_concluido_com_acao_manual_resolve_e_avisa_a_ti(settings_automacao, monkeypatch):
    adm = _Admin(monkeypatch)
    enviados = _alertas(monkeypatch)
    _run(svc.processar_resultado(_job(tipo="DESLIGAMENTO"), ETAPAS_COM_ACAO, None, None, settings=settings_automacao))
    assert adm.resolvidos == ["c1"]
    assert len(enviados) == 1 and "ação manual" in enviados[0][0] and ACAO_LICENCA in enviados[0][1]


def test_concluido_sem_acao_manual_nao_manda_alerta(settings_automacao, monkeypatch):
    _Admin(monkeypatch)
    enviados = _alertas(monkeypatch)
    etapas = [{"nome": "M365", "status": "SUCCESS", "erro": None, "detalhes": {}}]
    _run(svc.processar_resultado(_job(tipo="DESLIGAMENTO"), etapas, None, None, settings=settings_automacao))
    assert enviados == []


def test_simulacao_com_acao_manual_nao_manda_alerta(settings_automacao, monkeypatch):
    _Admin(monkeypatch)
    enviados = _alertas(monkeypatch)
    _run(svc.processar_resultado(_job(tipo="DESLIGAMENTO", dry_run=True), ETAPAS_COM_ACAO, None, None,
                                 settings=settings_automacao))
    assert enviados == []


def test_processar_desligamento_agenda_revogacao_de_licenca(settings_automacao, monkeypatch):
    adm = _Admin(monkeypatch)
    etapas = [{"nome": "M365", "status": "SUCCESS", "erro": None, "detalhes": {}}]
    _run(svc.processar_resultado(
        _job(tipo="DESLIGAMENTO"), etapas, {},
        {"email": "a@bondmann.com.br", "ms_user_id": "guid", "offboard_date": "2027-09-30"},
        settings=settings_automacao,
    ))
    assert len(adm.agendados) == 1
    ag = adm.agendados[0]
    assert ag["tipo"] == "REVOGAR_LICENCA" and ag["payload"]["ms_user_id"] == "guid" and ag["reexecucao_de"] == "j1"
    assert ag["executar_apos"] == datetime(2027, 10, 15, 10, 0, tzinfo=UTC)
    assert adm.resolvidos == ["c1"]


def test_processar_dry_run_nao_resolve_nem_cria_conta(settings_automacao, monkeypatch):
    adm = _Admin(monkeypatch)
    etapas = [{"nome": "M365", "status": "SUCCESS", "erro": None, "detalhes": {}}]
    _run(svc.processar_resultado(_job(dry_run=True), etapas, {"senha_temporaria_m365": "x"}, None, settings=settings_automacao))
    # Simulação (gestor, 2026-09-25): só a nota interna para a TI — nada para o
    # RH (mensagem pública mudava o status para "Resposta do cliente").
    assert [m for m in adm.mensagens if not m[3]] == []
    internas = [m for m in adm.mensagens if m[3]]
    assert len(internas) == 1 and "SIMULAÇÃO" in internas[0][2].upper()
    assert adm.resolvidos == []
    assert not any("Portal de Chamados Bondmann" in m[2] for m in adm.mensagens if m[3])


def test_vigilancia_marca_travado_e_requeue_so_fora_do_desligamento(settings_automacao, monkeypatch):
    adm = _Admin(monkeypatch)
    marcados = []

    async def travados(timeout):
        return [
            {"id": "j1", "tipo": "CRIACAO", "tentativas": 1, "worker_id": "w1", "etapa_atual": "WMW",
             "chamado_id": "c1", "aprovado_por": OP, "chamado_codigo": "BD-1"},
            {"id": "j2", "tipo": "DESLIGAMENTO", "tentativas": 1, "worker_id": "w1", "etapa_atual": None,
             "chamado_id": "c2", "aprovado_por": OP, "chamado_codigo": "BD-2"},
        ]

    async def marcar(job_id, motivo, *, requeue):
        marcados.append((job_id, requeue))
        return {"id": job_id}

    async def vencida():
        return None

    monkeypatch.setattr(repo_admin, "admin_jobs_travados", travados)
    monkeypatch.setattr(repo_admin, "admin_marcar_travado", marcar)
    monkeypatch.setattr(repo_admin, "admin_fila_vencida_desde", vencida)
    _run(svc.vigiar_uma_vez(settings_automacao))
    assert marcados == [("j1", True), ("j2", False)]
    assert len([m for m in adm.mensagens if m[3]]) == 2
    assert len(adm.alertas) == 2


# --------------------------------------------------------------------------
# Sincronização de liderança na UBD (v2, F5) — gatilhos e resultado
# --------------------------------------------------------------------------
class _AdminSync(_Admin):
    """_Admin + o que a sync usa (gerenciados, última sync, e-mails de alerta)."""

    def __init__(self, monkeypatch, *, gerenciados=(), ultima=None):
        super().__init__(monkeypatch)
        self.registrados: list[list[str]] = []

        async def lideres():
            return list(gerenciados)

        async def registrar(emails):
            self.registrados.append(list(emails))

        async def ultima_sync():
            return ultima

        monkeypatch.setattr(repo_admin, "admin_lideres_gerenciados", lideres)
        monkeypatch.setattr(repo_admin, "admin_registrar_lideres_comerciais", registrar)
        monkeypatch.setattr(repo_admin, "admin_ultima_sync_criada_em", ultima_sync)


def _etapa_sync(**detalhes):
    base = {"modo": "relatorio", "verificados": 1, "corrigidos": [], "nao_encontrados": [], "divergentes": [],
            "erros": [], "avisos": [], "regioes_nao_confirmadas": 0, "lideres_comerciais": ["sup@bondmann.com.br"]}
    base.update(detalhes)
    return [{"nome": dom.ETAPA_SYNC, "status": "SUCCESS", "erro": None, "detalhes": base}]


def _job_sync(**over):
    base = {"id": "s1", "chamado_id": None, "tipo": "SINCRONIZAR_LIDERANCA", "status": "CONCLUIDO",
            "dry_run": False, "aprovado_por": None, "worker_id": "w1", "erro": None,
            "payload": dom.montar_payload_sync("relatorio", [])}
    base.update(over)
    return base


def test_resultado_da_sync_registra_comerciais_e_manda_relatorio(settings_automacao, monkeypatch):
    adm = _AdminSync(monkeypatch)
    _run(svc.processar_resultado(_job_sync(), _etapa_sync(), None, None, settings=settings_automacao))
    assert adm.registrados == [["sup@bondmann.com.br"]]
    assert len(adm.alertas) == 1 and "MODO RELATÓRIO" in adm.alertas[0][1]
    assert adm.mensagens == [] and adm.resolvidos == []  # sem chamado de origem: nada no portal


def test_sync_aplicada_limpa_nao_manda_email_mas_anota_no_chamado_de_origem(settings_automacao, monkeypatch):
    adm = _AdminSync(monkeypatch)
    job = _job_sync(aprovado_por=OP, payload=dom.montar_payload_sync("aplicar", [], {"id": "c9", "codigo": "BD-9"}))
    _run(svc.processar_resultado(job, _etapa_sync(modo="aplicar"), None, None, settings=settings_automacao))
    assert adm.alertas == []
    assert [(m[0], m[3]) for m in adm.mensagens] == [("c9", True)]


def test_vaga_real_de_supervisor_agenda_sync_com_atraso(settings_automacao, monkeypatch):
    adm = _AdminSync(monkeypatch, gerenciados=["velho@bondmann.com.br"])
    monkeypatch.setattr(settings_automacao, "automacao_tipos", "CRIACAO,SINCRONIZAR_LIDERANCA")
    monkeypatch.setattr(settings_automacao, "automacao_sync_modo", "aplicar")
    etapas = [{"nome": dom.ETAPAS_VAGA[0], "status": "SUCCESS", "erro": None, "detalhes": {}}]
    job = _job(status="CONCLUIDO_COM_PENDENCIAS", payload={"perfil": "SUPERVISOR", "email": "s@bondmann.com.br"})
    antes = datetime.now(UTC)
    _run(svc.processar_resultado(job, etapas, None, None, settings=settings_automacao))
    sync = [a for a in adm.agendados if a["tipo"] == "SINCRONIZAR_LIDERANCA"]
    assert len(sync) == 1 and sync[0]["chamado_id"] is None and sync[0]["aprovado_por"] == OP
    assert sync[0]["payload"]["modo"] == "aplicar" and sync[0]["payload"]["chamado"]["codigo"] == "BD-1"
    assert sync[0]["payload"]["lideres_gerenciados"] == ["velho@bondmann.com.br"]
    assert sync[0]["executar_apos"] >= antes + timedelta(minutes=59)


def test_sync_nao_e_agendada_sem_o_tipo_liberado(settings_automacao, monkeypatch):
    adm = _AdminSync(monkeypatch)
    etapas = [{"nome": dom.ETAPAS_VAGA[1], "status": "SUCCESS", "erro": None, "detalhes": {}}]
    job = _job(tipo="DESLIGAMENTO", payload={"perfil": "GERENTE", "email": "g@bondmann.com.br"})
    _run(svc.processar_resultado(job, etapas, None, None, settings=settings_automacao))
    assert not [a for a in adm.agendados if a["tipo"] == "SINCRONIZAR_LIDERANCA"]


def test_vigilancia_agenda_a_sync_diaria(settings_automacao, monkeypatch):
    adm = _AdminSync(monkeypatch, ultima=None)
    monkeypatch.setattr(settings_automacao, "automacao_tipos", "SINCRONIZAR_LIDERANCA")
    monkeypatch.setattr(settings_automacao, "automacao_sync_hora", 0)

    async def nada(*a, **k):
        return []

    async def vencida():
        return None

    monkeypatch.setattr(repo_admin, "admin_jobs_travados", nada)
    monkeypatch.setattr(repo_admin, "admin_fila_vencida_desde", vencida)
    _run(svc.vigiar_uma_vez(settings_automacao))
    assert [a["tipo"] for a in adm.agendados] == ["SINCRONIZAR_LIDERANCA"]
    assert adm.agendados[0]["payload"]["modo"] == "relatorio"


def test_sync_travada_nao_tenta_anotar_em_chamado(settings_automacao, monkeypatch):
    adm = _AdminSync(monkeypatch)
    marcados = []

    async def travados(timeout):
        return [{"id": "s1", "tipo": "SINCRONIZAR_LIDERANCA", "tentativas": 1, "worker_id": "w1",
                 "etapa_atual": dom.ETAPA_SYNC, "chamado_id": None, "aprovado_por": None, "chamado_codigo": None}]

    async def marcar(job_id, motivo, *, requeue):
        marcados.append((job_id, requeue))
        return {"id": job_id}

    async def vencida():
        return None

    monkeypatch.setattr(repo_admin, "admin_jobs_travados", travados)
    monkeypatch.setattr(repo_admin, "admin_marcar_travado", marcar)
    monkeypatch.setattr(repo_admin, "admin_fila_vencida_desde", vencida)
    _run(svc.vigiar_uma_vez(settings_automacao))
    assert marcados == [("s1", True)] and adm.mensagens == []
    assert len(adm.alertas) == 1
    assunto, corpo = adm.alertas[0]
    assert assunto == "[Automação de acessos] Sincronização de liderança travada"
    assert "(sincronização de liderança — sem chamado)" in corpo


def test_sync_do_evento_descartada_por_ja_haver_ativa_fica_no_log(settings_automacao, monkeypatch, caplog):
    _AdminSync(monkeypatch)
    monkeypatch.setattr(settings_automacao, "automacao_tipos", "SINCRONIZAR_LIDERANCA")

    async def ja_ativa(**kw):
        return None  # UniqueViolation no índice da 0093

    monkeypatch.setattr(repo_admin, "admin_agendar_job", ja_ativa)
    origem = {"chamado_id": "c9", "chamado_codigo": "BD-9", "aprovado_por": OP}
    with caplog.at_level("INFO", logger=svc.log.name):
        r = _run(svc.agendar_sincronizacao(settings_automacao, executar_apos=datetime.now(UTC), origem_job=origem))
    assert r is None
    assert any(rec.levelname == "WARNING" and "BD-9" in rec.getMessage() and "já há uma ativa" in rec.getMessage()
               for rec in caplog.records)


def test_resultado_da_sync_isola_cada_efeito(settings_automacao, monkeypatch):
    adm = _AdminSync(monkeypatch)

    def texto_quebrado(*a, **k):
        raise KeyError("detalhes inesperados")

    async def gravar_quebrado(*a, **k):
        raise RuntimeError("banco fora")

    monkeypatch.setattr(dom, "texto_relatorio_sync", texto_quebrado)
    monkeypatch.setattr(repo_admin, "admin_gravar_mensagem", gravar_quebrado)
    job = _job_sync(aprovado_por=OP, payload=dom.montar_payload_sync("relatorio", [], {"id": "c9", "codigo": "BD-9"}))
    _run(svc.processar_resultado(job, _etapa_sync(), None, None, settings=settings_automacao))
    assert adm.registrados == [["sup@bondmann.com.br"]]
    assert len(adm.alertas) == 1 and "relatório não pôde ser montado" in adm.alertas[0][1]

    async def alerta_quebrado(*a, **k):
        raise RuntimeError("SMTP fora")

    monkeypatch.setattr(svc, "_email_alerta_ti", alerta_quebrado)
    _run(svc.processar_resultado(job, _etapa_sync(), None, None, settings=settings_automacao))  # não levanta


# --------------------------------------------------------------------------
# Card e ações do TI na tela de atendimento
# --------------------------------------------------------------------------
class _RepoAcessos(FakeRepo):
    """Chamado da TI em "Criação de Novo Usuário" com dados estruturados."""

    def __init__(self, *, subcategoria=ac.SUB_CRIACAO_USUARIO, dados=None, **kw):
        super().__init__(**kw)
        self._sub = subcategoria
        self._dados = dados if dados is not None else DADOS_CRIACAO

    async def obter(self, claims, cid):
        base = await super().obter(claims, cid)
        base.update({"subcategoria": self._sub, "dados_formulario": self._dados,
                     "categoria": ac.CAT_USUARIOS_E_ACESSOS})
        return base


class FakeAutomacaoRepo:
    def __init__(self, jobs=None, *, ativo_existente=False):
        self.jobs = jobs or []
        self.criados: list[dict] = []
        self.cancelados: list[tuple] = []
        self._ativo_existente = ativo_existente

    async def jobs_do_chamado(self, claims, chamado_id):
        return list(self.jobs)

    async def criar_job(self, claims, **kw):
        if self._ativo_existente:
            raise JobAtivoExistente()
        self.criados.append(kw)
        return {"id": "novo", **kw, "status": "NA_FILA"}

    async def cancelar_job(self, claims, chamado_id, job_id, ator_id):
        self.cancelados.append((chamado_id, job_id))
        return job_id == "j-fila"

    async def feriados_entre(self, claims, de, ate):
        return set()


@contextmanager
def ws(repo, arepo):
    app.dependency_overrides[get_current_user] = _operador
    app.dependency_overrides[get_chamados_repo] = lambda: repo
    app.dependency_overrides[get_automacao_repo] = lambda: arepo
    try:
        with TestClient(app, base_url="https://testserver") as c:
            yield c
    finally:
        for dep in (get_current_user, get_chamados_repo, get_automacao_repo):
            app.dependency_overrides.pop(dep, None)


def _csrf(c):
    c.get("/workspace")
    return c.cookies.get("csrf_token")


def _job_row(**over):
    base = {
        "id": "j-fila", "chamado_id": "c1", "tipo": "CRIACAO", "status": "NA_FILA", "dry_run": False,
        "payload": dom.montar_payload("CRIACAO", DADOS_CRIACAO, CHAMADO), "resultado": [],
        "executar_apos": NOW + timedelta(days=1), "aprovado_por": OP, "aprovado_em": NOW,
        "aprovado_por_nome": "Op TI", "worker_id": None, "claimed_at": None, "heartbeat_at": None,
        "etapa_atual": None, "finalizado_em": None, "tentativas": 0, "reexecucao_de": None, "erro": None,
    }
    base.update(over)
    return base


def test_card_aguardando_aprovacao_com_resumo_e_botoes(settings_automacao):
    repo = _RepoAcessos(status="EM_ATENDIMENTO", operador_id=OP)
    with ws(repo, FakeAutomacaoRepo()) as c:
        r = c.get("/workspace/chamados/c1")
    assert r.status_code == 200
    html = r.text
    assert "Automação de acessos — Criação de acessos" in html
    assert "Aguardando aprovação da TI" in html
    assert "082-ARARAQUARA" in html and "REPRESENTANTE" in html
    assert 'value="real"' in html and 'value="simulacao"' in html
    assert "Cancelar execução" not in html


def test_card_sem_atendimento_iniciado_nao_mostra_botoes(settings_automacao):
    repo = _RepoAcessos(status="NOVO", operador_id=None)
    with ws(repo, FakeAutomacaoRepo()) as c:
        html = c.get("/workspace/chamados/c1").text
    assert "Inicie o atendimento para poder executar" in html
    assert 'value="real"' not in html


def test_card_nao_aparece_fora_das_subcategorias(settings_automacao):
    repo = _RepoAcessos(subcategoria="Redefinição de Senha", status="EM_ATENDIMENTO", operador_id=OP)
    with ws(repo, FakeAutomacaoRepo()) as c:
        html = c.get("/workspace/chamados/c1").text
    assert "automacao-card" not in html


def test_card_pausado_desabilita_botoes(settings_automacao, monkeypatch):
    monkeypatch.setattr(settings_automacao, "automacao_ativa", False)
    repo = _RepoAcessos(status="EM_ATENDIMENTO", operador_id=OP)
    with ws(repo, FakeAutomacaoRepo()) as c:
        html = c.get("/workspace/chamados/c1").text
    assert "Automação pausada" in html
    assert 'value="real" disabled' in html


def test_card_job_na_fila_mostra_cancelar_e_esconde_executar(settings_automacao):
    repo = _RepoAcessos(status="EM_ATENDIMENTO", operador_id=OP)
    with ws(repo, FakeAutomacaoRepo([_job_row()])) as c:
        html = c.get("/workspace/chamados/c1").text
    assert "Na fila" in html and "Cancelar execução" in html and "Op TI" in html
    assert 'value="real"' not in html


def test_card_com_pendencias_oferece_reexecucao(settings_automacao):
    job = _job_row(
        status="CONCLUIDO_COM_PENDENCIAS", finalizado_em=NOW, worker_id="w1",
        resultado=[{"nome": "M365", "status": "SUCCESS", "erro": None, "detalhes": {}},
                   {"nome": "WMW", "status": "FAILED", "erro": "timeout", "detalhes": {}}],
    )
    repo = _RepoAcessos(status="EM_ATENDIMENTO", operador_id=OP)
    with ws(repo, FakeAutomacaoRepo([job])) as c:
        html = c.get("/workspace/chamados/c1").text
    assert "Concluída com pendências" in html and "timeout" in html
    assert 'value="reexecutar"' in html and "Executar do zero" in html


def test_card_desligamento_urgente_mostra_selo_e_botao(settings_automacao):
    repo = _RepoAcessos(subcategoria=ac.SUB_DESLIGAMENTO, dados={**DADOS_DESLIG, "urgente": "Sim"},
                        status="EM_ATENDIMENTO", operador_id=OP)
    with ws(repo, FakeAutomacaoRepo()) as c:
        html = c.get("/workspace/chamados/c1").text
    assert "Urgente — roda ao aprovar" in html
    assert "Executar agora (urgente)" in html
    assert "Sim — executa ao aprovar" in html


def test_card_desligamento_sem_urgencia_nao_mostra_selo(settings_automacao):
    repo = _RepoAcessos(subcategoria=ac.SUB_DESLIGAMENTO, dados=DADOS_DESLIG, status="EM_ATENDIMENTO", operador_id=OP)
    with ws(repo, FakeAutomacaoRepo()) as c:
        html = c.get("/workspace/chamados/c1").text
    assert "Urgente — roda ao aprovar" not in html and "Executar automação" in html


def test_executar_cria_job_na_fila_com_agendamento(settings_automacao):
    repo = _RepoAcessos(status="EM_ATENDIMENTO", operador_id=OP)
    arepo = FakeAutomacaoRepo()
    with ws(repo, arepo) as c:
        t = _csrf(c)
        r = c.post("/workspace/chamados/c1/automacao/executar", data={"modo": "real"},
                   headers={"X-CSRF-Token": t}, follow_redirects=False)
    assert r.status_code == 303
    assert len(arepo.criados) == 1
    job = arepo.criados[0]
    assert job["tipo"] == "CRIACAO" and job["dry_run"] is False and job["aprovado_por"] == OP
    assert job["payload"]["perfil"] == "REPRESENTANTE"
    assert job["executar_apos"].tzinfo is not None


def test_executar_simulacao_roda_ja(settings_automacao):
    repo = _RepoAcessos(status="EM_ATENDIMENTO", operador_id=OP)
    arepo = FakeAutomacaoRepo()
    with ws(repo, arepo) as c:
        t = _csrf(c)
        c.post("/workspace/chamados/c1/automacao/executar", data={"modo": "simulacao"},
               headers={"X-CSRF-Token": t}, follow_redirects=False)
    job = arepo.criados[0]
    assert job["dry_run"] is True
    assert job["executar_apos"] <= datetime.now(UTC) + timedelta(seconds=5)


def test_executar_desligamento_urgente_roda_ja(settings_automacao):
    repo = _RepoAcessos(subcategoria=ac.SUB_DESLIGAMENTO, dados={**DADOS_DESLIG, "urgente": "Sim"},
                        status="EM_ATENDIMENTO", operador_id=OP)
    arepo = FakeAutomacaoRepo()
    with ws(repo, arepo) as c:
        t = _csrf(c)
        r = c.post("/workspace/chamados/c1/automacao/executar", data={"modo": "real"},
                   headers={"X-CSRF-Token": t}, follow_redirects=False)
    assert r.status_code == 303
    job = arepo.criados[0]
    assert job["tipo"] == "DESLIGAMENTO" and job["dry_run"] is False and job["payload"]["urgente"] is True
    assert job["executar_apos"] <= datetime.now(UTC) + timedelta(seconds=5)


def test_executar_reexecutar_pula_etapas_concluidas(settings_automacao):
    anterior = _job_row(
        id="j-old", status="CONCLUIDO_COM_PENDENCIAS",
        resultado=[{"nome": "M365", "status": "SUCCESS"}, {"nome": "WMW", "status": "FAILED"}],
    )
    repo = _RepoAcessos(status="EM_ATENDIMENTO", operador_id=OP)
    arepo = FakeAutomacaoRepo([anterior])
    with ws(repo, arepo) as c:
        t = _csrf(c)
        r = c.post("/workspace/chamados/c1/automacao/executar", data={"modo": "reexecutar"},
                   headers={"X-CSRF-Token": t}, follow_redirects=False)
    assert r.status_code == 303
    job = arepo.criados[0]
    assert job["reexecucao_de"] == "j-old" and job["payload"]["pular_etapas"] == ["M365"]


def test_executar_recusa_quando_ja_ha_job_ativo(settings_automacao):
    repo = _RepoAcessos(status="EM_ATENDIMENTO", operador_id=OP)
    arepo = FakeAutomacaoRepo([_job_row()])
    with ws(repo, arepo) as c:
        t = _csrf(c)
        r = c.post("/workspace/chamados/c1/automacao/executar", data={"modo": "real"},
                   headers={"X-CSRF-Token": t})
    assert r.status_code == 200 and "Já existe uma execução" in r.text
    assert arepo.criados == []


def test_executar_exige_pode_atender(settings_automacao):
    repo = _RepoAcessos(status="NOVO", operador_id=None)  # ninguém iniciou o atendimento
    with ws(repo, FakeAutomacaoRepo()) as c:
        t = _csrf(c)
        r = c.post("/workspace/chamados/c1/automacao/executar", data={"modo": "real"},
                   headers={"X-CSRF-Token": t})
    assert r.status_code == 403


def test_cancelar_job_na_fila(settings_automacao):
    repo = _RepoAcessos(status="EM_ATENDIMENTO", operador_id=OP)
    arepo = FakeAutomacaoRepo([_job_row()])
    with ws(repo, arepo) as c:
        t = _csrf(c)
        r = c.post("/workspace/chamados/c1/automacao/j-fila/cancelar", headers={"X-CSRF-Token": t},
                   follow_redirects=False)
        r2 = c.post("/workspace/chamados/c1/automacao/j-outro/cancelar", headers={"X-CSRF-Token": t})
    assert r.status_code == 303 and arepo.cancelados[0] == ("c1", "j-fila")
    assert r2.status_code == 200 and "não está mais na fila" in r2.text


# --------------------------------------------------------------------------
# Sincronização de liderança (v2, F5)
# --------------------------------------------------------------------------
ETAPA_OCUPAR = "SAP Business One (Service Layer) - Ocupar Vaga (Equipe/Gerência)"


def test_payload_sync_normaliza_modo_e_emails():
    p = dom.montar_payload_sync("APLICAR", [" B@bondmann.com.br", "a@bondmann.com.br", ""], {"id": "c1", "codigo": "BD-1"})
    assert p["tipo"] == "SINCRONIZAR_LIDERANCA" and p["modo"] == "aplicar"
    assert p["lideres_gerenciados"] == ["a@bondmann.com.br", "b@bondmann.com.br"]
    assert p["chamado"] == {"id": "c1", "codigo": "BD-1"} and p["pular_etapas"] == []
    assert dom.montar_payload_sync("qualquer coisa", [])["modo"] == "relatorio"
    assert dom.montar_payload_sync("aplicar", [])["chamado"] is None


def test_sync_por_evento_so_para_vaga_real_de_supervisor_ou_gerente():
    etapas = [{"nome": ETAPA_OCUPAR, "status": "SUCCESS"}]
    job = {"tipo": "CRIACAO", "dry_run": False, "payload": {"perfil": "SUPERVISOR"}}
    assert dom.dispara_sync_por_evento(job, etapas)
    assert not dom.dispara_sync_por_evento({**job, "dry_run": True}, etapas)
    assert not dom.dispara_sync_por_evento({**job, "payload": {"perfil": "REPRESENTANTE"}}, etapas)
    assert not dom.dispara_sync_por_evento(job, [{"nome": ETAPA_OCUPAR, "status": "FAILED"}])
    assert not dom.dispara_sync_por_evento({**job, "tipo": "REVOGAR_LICENCA"}, etapas)


def test_sync_diaria_a_partir_das_6h_uma_vez_por_dia():
    # 2026-09-30 09:00 UTC = 06:00 em Brasília
    seis = datetime(2026, 9, 30, 9, 0, tzinfo=UTC)
    assert not dom.sync_diaria_devida(seis - timedelta(minutes=1), 6, None)
    assert dom.sync_diaria_devida(seis, 6, None)
    assert dom.sync_diaria_devida(seis, 6, datetime(2026, 9, 29, 9, 30, tzinfo=UTC))
    assert not dom.sync_diaria_devida(seis, 6, datetime(2026, 9, 30, 3, 5, tzinfo=UTC))  # 00:05 BR do mesmo dia


def test_alerta_da_sync_sempre_no_relatorio_e_so_com_problema_no_aplicar():
    limpo = {"modo": "aplicar", "nao_encontrados": [], "divergentes": [], "erros": []}
    assert dom.sync_precisa_alerta("CONCLUIDO", {"modo": "relatorio"})
    assert not dom.sync_precisa_alerta("CONCLUIDO", limpo)
    assert dom.sync_precisa_alerta("CONCLUIDO", {**limpo, "erros": [{"email": "x", "erro": "y"}]})
    assert dom.sync_precisa_alerta("FALHOU", limpo)


def test_texto_do_relatorio_da_sync():
    etapas = [{"nome": dom.ETAPA_SYNC, "status": "SUCCESS", "erro": None, "detalhes": {
        "modo": "relatorio", "verificados": 3, "regioes_nao_confirmadas": 1,
        "corrigidos": [{"email": "rep@bondmann.com.br", "adicionados": ["sup@bondmann.com.br"], "removidos": ["velho@bondmann.com.br"]}],
        "nao_encontrados": ["fulano@bondmann.com.br"], "divergentes": [], "erros": [], "avisos": []}}]
    txt = dom.texto_relatorio_sync({"worker_id": "w1", "payload": {"chamado": {"id": "c1", "codigo": "BD-9"}}}, etapas, "CONCLUIDO")
    assert "MODO RELATÓRIO" in txt and "BD-9" in txt and "Usuários verificados: 3" in txt
    assert "rep@bondmann.com.br: + sup@bondmann.com.br; − velho@bondmann.com.br" in txt
    assert "fulano@bondmann.com.br" in txt


def test_destinatarios_alerta_sempre_inclui_ti_bondmann(settings_automacao, monkeypatch):
    monkeypatch.setattr(settings_automacao, "automacao_alerta_email", "")
    destinos = svc.destinatarios_alerta(settings_automacao)
    assert "ti@bondmann.com.br" in destinos


def test_destinatarios_alerta_combina_com_env(settings_automacao, monkeypatch):
    monkeypatch.setattr(settings_automacao, "automacao_alerta_email", "admin@bondmann.com.br;outro@bondmann.com.br")
    destinos = svc.destinatarios_alerta(settings_automacao)
    assert "ti@bondmann.com.br" in destinos
    assert "admin@bondmann.com.br" in destinos
    assert "outro@bondmann.com.br" in destinos


@pytest.mark.asyncio
async def test_admin_obter_perfil_ti_id_mock(monkeypatch):
    queries_executadas = []

    class FakeConn:
        async def fetchval(self, query, *args):
            queries_executadas.append(query)
            if "auth.users" in query and "ti@bondmann.com.br" in query:
                return "perfil-ti-uuid"
            return None

    @asynccontextmanager
    async def fake_admin_conn():
        yield FakeConn()

    monkeypatch.setattr(repo_admin, "admin_connection", fake_admin_conn)
    perfil_id = await repo_admin.admin_obter_perfil_ti_id()
    assert perfil_id == "perfil-ti-uuid"
    assert any("auth.users" in q for q in queries_executadas)


@pytest.mark.asyncio
async def test_enfileirar_automatico_criacao(monkeypatch, settings_automacao):
    chamado = {
        "id": "c1",
        "codigo": "BD-2026-00001",
        "subcategoria": ac.SUB_CRIACAO_USUARIO,
        "dados_formulario": DADOS_CRIACAO,
        "cliente_id": "usr-rh-1",
    }
    agendado = {}

    async def fake_agendar(**kwargs):
        agendado.update(kwargs)
        return {"id": "job-1", "status": "NA_FILA", **kwargs}

    async def fake_historico(*args, **kwargs):
        pass

    async def fake_perfil_ti():
        return "ti-profile-id"

    async def fake_feriados(*a):
        return set()

    monkeypatch.setattr(repo_admin, "admin_agendar_job", fake_agendar)
    monkeypatch.setattr(repo_admin, "admin_feriados_entre", fake_feriados)
    monkeypatch.setattr(repo_admin, "admin_obter_perfil_ti_id", fake_perfil_ti)
    monkeypatch.setattr(repo_admin, "admin_registrar_historico", fake_historico)

    job = await svc.enfileirar_automatico(chamado, settings=settings_automacao)
    assert job is not None
    assert job["tipo"] == "CRIACAO"
    assert agendado["aprovado_por"] == "ti-profile-id"
    assert agendado["chamado_id"] == "c1"
    assert agendado["payload"]["perfil"] == "REPRESENTANTE"


@pytest.mark.asyncio
async def test_enfileirar_automatico_supervisor(monkeypatch, settings_automacao):
    dados_supervisor = {
        "email": "fabio.pereira@bondmann.com.br",
        "equipe": "RH2021 — EQUIPE MG 2",
        "perfil": ac.PERFIL_SUPERVISOR,
        "telefone": "12 99209-1374",
        "data_inicio": "2026-10-19",
        "nome_completo": "Fábio Pereira",
    }
    chamado = {
        "id": "c-sup-1",
        "codigo": "BD-2026-01129",
        "subcategoria": ac.SUB_CRIACAO_USUARIO,
        "dados_formulario": dados_supervisor,
        "cliente_id": "usr-rh-1",
    }
    agendado = {}

    async def fake_agendar(**kwargs):
        agendado.update(kwargs)
        return {"id": "job-sup-1", "status": "NA_FILA", **kwargs}

    async def fake_historico(*args, **kwargs):
        pass

    async def fake_perfil_ti():
        return "ti-profile-id"

    async def fake_feriados(*a):
        return set()

    monkeypatch.setattr(repo_admin, "admin_agendar_job", fake_agendar)
    monkeypatch.setattr(repo_admin, "admin_feriados_entre", fake_feriados)
    monkeypatch.setattr(repo_admin, "admin_obter_perfil_ti_id", fake_perfil_ti)
    monkeypatch.setattr(repo_admin, "admin_registrar_historico", fake_historico)

    job = await svc.enfileirar_automatico(chamado, settings=settings_automacao)
    assert job is not None
    assert job["tipo"] == "CRIACAO"
    assert agendado["aprovado_por"] == "ti-profile-id"
    assert agendado["chamado_id"] == "c-sup-1"
    assert agendado["payload"]["perfil"] == "SUPERVISOR"
    assert agendado["payload"]["vaga"] == {"tipo": "EQUIPE", "codigo": "RH2021", "nome": "EQUIPE MG 2"}


@pytest.mark.asyncio
async def test_enfileirar_automatico_fallback_erro_ti(monkeypatch, settings_automacao):
    chamado = {
        "id": "c1",
        "codigo": "BD-2026-00001",
        "subcategoria": ac.SUB_CRIACAO_USUARIO,
        "dados_formulario": DADOS_CRIACAO,
        "cliente_id": "usr-rh-1",
    }
    agendado = {}

    async def fake_agendar(**kwargs):
        agendado.update(kwargs)
        return {"id": "job-1", "status": "NA_FILA", **kwargs}

    async def fake_historico(*args, **kwargs):
        pass

    async def fake_perfil_ti_com_erro():
        raise RuntimeError("Erro temporario no banco ao buscar perfil TI")

    async def fake_feriados(*a):
        return set()

    monkeypatch.setattr(repo_admin, "admin_agendar_job", fake_agendar)
    monkeypatch.setattr(repo_admin, "admin_feriados_entre", fake_feriados)
    monkeypatch.setattr(repo_admin, "admin_obter_perfil_ti_id", fake_perfil_ti_com_erro)
    monkeypatch.setattr(repo_admin, "admin_registrar_historico", fake_historico)

    job = await svc.enfileirar_automatico(chamado, settings=settings_automacao)
    assert job is not None
    assert agendado["aprovado_por"] == "usr-rh-1"  # Fallback para o cliente_id


@pytest.mark.asyncio
async def test_enfileirar_automatico_respeita_kill_switch(monkeypatch, settings_automacao):
    monkeypatch.setattr(settings_automacao, "automacao_ativa", False)
    chamado = {
        "id": "c1",
        "codigo": "BD-2026-00001",
        "subcategoria": ac.SUB_CRIACAO_USUARIO,
        "dados_formulario": DADOS_CRIACAO,
        "cliente_id": "usr-rh-1",
    }
    job = await svc.enfileirar_automatico(chamado, settings=settings_automacao)
    assert job is None


@pytest.mark.asyncio
async def test_enfileirar_automatico_ignora_subcategoria_comum(monkeypatch, settings_automacao):
    chamado = {
        "id": "c1",
        "codigo": "BD-2026-00001",
        "subcategoria": "Outros Problemas",
        "dados_formulario": {},
        "cliente_id": "usr-rh-1",
    }
    job = await svc.enfileirar_automatico(chamado, settings=settings_automacao)
    assert job is None


@pytest.mark.asyncio
async def test_enfileirar_automatico_criacao_data_futura_roda_imediato(monkeypatch, settings_automacao):
    dados_futuros = {**DADOS_CRIACAO, "data_inicio": "2027-01-05"}
    chamado = {
        "id": "c-fut-1",
        "codigo": "BD-2026-01433",
        "subcategoria": ac.SUB_CRIACAO_USUARIO,
        "dados_formulario": dados_futuros,
        "cliente_id": "usr-rh-1",
    }
    agendado = {}

    async def fake_agendar(**kwargs):
        agendado.update(kwargs)
        return {"id": "job-fut-1", "status": "NA_FILA", **kwargs}

    async def fake_historico(*args, **kwargs):
        pass

    async def fake_perfil_ti():
        return "ti-profile-id"

    async def fake_feriados(*a):
        return set()

    monkeypatch.setattr(repo_admin, "admin_agendar_job", fake_agendar)
    monkeypatch.setattr(repo_admin, "admin_feriados_entre", fake_feriados)
    monkeypatch.setattr(repo_admin, "admin_obter_perfil_ti_id", fake_perfil_ti)
    monkeypatch.setattr(repo_admin, "admin_registrar_historico", fake_historico)

    job = await svc.enfileirar_automatico(chamado, settings=settings_automacao)
    assert job is not None
    assert agendado["payload"]["data_inicio"] == "2027-01-05"
    assert agendado["executar_apos"] <= datetime.now(UTC) + timedelta(seconds=5)





