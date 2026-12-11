"""Fail-fast de segredos default em produção (Sprint 0 / item 0.2)."""

import pytest
from pydantic import ValidationError

from app.config import _DEFAULT_CSRF_SECRET, _DEFAULT_SESSION_SECRET, Settings

# Passa os dois segredos explicitamente em todo teste: o `.env` local do dev
# (nunca commitado) pode ter valores reais, que teriam precedência sobre o
# default da classe e mascarariam o comportamento sob teste.


def test_producao_recusa_boot_com_session_secret_default():
    with pytest.raises(ValidationError, match="SESSION_SECRET"):
        Settings(
            environment="production",
            session_secret=_DEFAULT_SESSION_SECRET,
            csrf_secret="algo-real-gerado-com-openssl",
        )


def test_producao_recusa_boot_com_csrf_secret_default():
    with pytest.raises(ValidationError, match="CSRF_SECRET"):
        Settings(
            environment="production",
            session_secret="algo-real-gerado-com-openssl",
            csrf_secret=_DEFAULT_CSRF_SECRET,
        )


def test_producao_recusa_boot_com_ambos_defaults():
    with pytest.raises(ValidationError, match="SESSION_SECRET.*CSRF_SECRET|CSRF_SECRET.*SESSION_SECRET"):
        Settings(
            environment="production",
            session_secret=_DEFAULT_SESSION_SECRET,
            csrf_secret=_DEFAULT_CSRF_SECRET,
        )


def test_producao_sobe_normal_com_segredos_reais():
    settings = Settings(
        environment="production",
        session_secret="segredo-real-de-producao",
        csrf_secret="outro-segredo-real-de-producao",
    )
    assert settings.is_production


def test_dev_sobe_normal_com_defaults():
    settings = Settings(environment="development")
    assert not settings.is_production


# ============================================================
# Flags da frente de IA de triagem (F0 — plano_md_mestre_IA.md, Seção 2.4).
# Defaults DESLIGADOS: deploy da F0 não muda comportamento algum sem env.
# ============================================================

_ENVS_IA = (
    "IA_TRIAGEM_ATIVA",
    "IA_TRIAGEM_DEPARTAMENTOS",
    "IA_TRIAGEM_MODO_SOMBRA",
    "IA_TRIAGEM_MODEL",
    "IA_TRIAGEM_MODEL_QUIMICO",
    "IA_TRIAGEM_MODEL_PASSE_B",
    "IA_TRIAGEM_EFFORT",
    "IA_TRIAGEM_EFFORT_QUIMICO",
    "IA_TRIAGEM_BASE_URL",
    "IA_TRIAGEM_API_KEY",
    "IA_TRIAGEM_TIMEOUT_S",
    "IA_TRIAGEM_MAX_RODADAS",
    "IA_WORKER_DATABASE_URL",
    "WHATSAPP_INTAKE_MODEL",
    "GROQ_API_KEY",
    "GROQ_MODEL",
    "GROQ_BASE_URL",
)


def _settings_ia(monkeypatch: pytest.MonkeyPatch, **overrides) -> Settings:
    """Settings sem interferência do `.env` local nem de env vars de IA do dev."""
    for env in _ENVS_IA:
        monkeypatch.delenv(env, raising=False)
    return Settings(_env_file=None, **overrides)


def test_ia_triagem_defaults_desligados(monkeypatch: pytest.MonkeyPatch):
    s = _settings_ia(monkeypatch)
    assert s.ia_triagem_ativa is False  # kill switch geral: nasce desligado
    assert s.ia_triagem_departamentos == "" and s.ia_triagem_departamentos_lista == []
    assert s.ia_triagem_modo_sombra is True  # sombra é o default seguro
    # Saída da sombra por departamento (F2): default vazio = ninguém sai.
    assert s.ia_triagem_perguntas_departamentos == ""
    assert s.ia_triagem_perguntas_departamentos_lista == []
    assert s.ia_triagem_em_sombra("TI") is True
    # Limiar de confiança das perguntas: BAIXA (decisão do usuário 2026-07-24).
    assert s.ia_triagem_perguntas_confianca_minima == "BAIXA"
    assert s.ia_triagem_model == "claude-haiku-5-5"
    assert s.ia_triagem_model_quimico == "claude-sonnet-5"
    assert s.ia_triagem_model_passe_b == ""
    assert s.ia_triagem_effort == "high"
    assert s.ia_triagem_effort_normalizado == "high"
    assert s.ia_triagem_effort_quimico == "medium"
    assert s.ia_triagem_effort_quimico_normalizado == "medium"
    assert s.ia_triagem_base_url == "https://api.anthropic.com"
    assert s.whatsapp_intake_model == "claude-haiku-5-5"
    assert s.ia_triagem_modelo_para(eh_quimico=False) == "claude-haiku-5-5"
    assert s.ia_triagem_modelo_para(eh_quimico=True) == "claude-sonnet-5"
    assert s.ia_triagem_effort_para(eh_quimico=False) == "high"
    assert s.ia_triagem_effort_para(eh_quimico=True) == "medium"
    assert s.ia_triagem_api_key == "" and s.ia_resumo_ativo is False
    assert s.ia_triagem_timeout_s == 30.0  # C6
    assert s.ia_triagem_max_rodadas == 3
    assert s.ia_worker_database_url == ""


def test_ia_triagem_effort_normalizado(monkeypatch: pytest.MonkeyPatch):
    for nivel in ("LOW", "medium", " High ", "xhigh", "max"):
        norm = nivel.strip().lower()
        assert _settings_ia(monkeypatch, ia_triagem_effort=nivel).ia_triagem_effort_normalizado == norm
        assert _settings_ia(monkeypatch, ia_triagem_effort_quimico=nivel).ia_triagem_effort_quimico_normalizado == norm
    assert _settings_ia(monkeypatch, ia_triagem_effort="").ia_triagem_effort_normalizado == ""
    assert _settings_ia(monkeypatch, ia_triagem_effort_quimico="").ia_triagem_effort_quimico_normalizado == ""
    assert _settings_ia(monkeypatch, ia_triagem_effort="invalido").ia_triagem_effort_normalizado == "high"
    assert _settings_ia(monkeypatch, ia_triagem_effort_quimico="invalido").ia_triagem_effort_quimico_normalizado == "medium"
    s_herda = _settings_ia(monkeypatch, ia_triagem_model="claude-haiku-5-5", ia_triagem_model_quimico="")
    assert s_herda.ia_triagem_modelo_para(eh_quimico=True) == "claude-haiku-5-5"


def test_ia_triagem_anexos_defaults_desligados(monkeypatch: pytest.MonkeyPatch):
    s = _settings_ia(monkeypatch)
    assert s.ia_triagem_anexos_ativo is False  # kill switch estreito: nasce desligado
    assert s.ia_triagem_anexos_max_arquivos_imagem == 2
    assert s.ia_triagem_anexos_max_arquivos_documento == 2
    assert s.ia_triagem_anexos_max_bytes == 8 * 1024 * 1024
    # Químico igual ao teto de upload (100MB) desde o pedido do gestor 2026-07-30.
    assert s.ia_triagem_anexos_max_bytes_quimico == 100 * 1024 * 1024
    assert s.ia_triagem_anexos_max_bytes_para(eh_quimico=False) == 8 * 1024 * 1024
    assert s.ia_triagem_anexos_max_bytes_para(eh_quimico=True) == 100 * 1024 * 1024
    assert s.ia_triagem_anexos_detail == "low"
    assert s.ia_triagem_anexos_detail_normalizado == "low"
    assert s.ia_triagem_anexos_pdf_max_paginas == 5
    assert s.ia_triagem_anexos_documento_max_chars == 6000


def test_ia_triagem_anexos_detail_invalido_degrada_para_low(monkeypatch: pytest.MonkeyPatch):
    s = _settings_ia(monkeypatch, ia_triagem_anexos_detail="algo-invalido")
    assert s.ia_triagem_anexos_detail == "algo-invalido"  # valor cru preservado
    assert s.ia_triagem_anexos_detail_normalizado == "low"  # normalizado degrada
    assert _settings_ia(monkeypatch, ia_triagem_anexos_detail="HIGH").ia_triagem_anexos_detail_normalizado == "high"


def test_ia_triagem_sombra_por_departamento(monkeypatch: pytest.MonkeyPatch):
    """F2 (2026-07-24): departamento em IA_TRIAGEM_PERGUNTAS_DEPARTAMENTOS sai
    da sombra mesmo com a global ligada; MODO_SOMBRA=false tira todos (F6)."""
    s = _settings_ia(monkeypatch, ia_triagem_perguntas_departamentos="TI, Dpto Químico")
    assert s.ia_triagem_perguntas_departamentos_lista == ["TI", "Dpto Químico"]
    s_ti = _settings_ia(monkeypatch, ia_triagem_perguntas_departamentos="TI")
    assert s_ti.ia_triagem_em_sombra("TI") is False  # liberado: pergunta ao autor
    assert s_ti.ia_triagem_em_sombra("Dpto Químico") is True  # gate F5: segue em sombra
    assert s_ti.ia_triagem_em_sombra(None) is True
    s_off = _settings_ia(monkeypatch, ia_triagem_modo_sombra=False)
    assert s_off.ia_triagem_em_sombra("Dpto Químico") is False  # F6: ninguém em sombra


def test_ia_triagem_aceita_alias_groq_na_transicao(monkeypatch: pytest.MonkeyPatch):
    """C5: rename groq_* → ia_triagem_* com fallback — o env antigo do Railway
    continua funcionando até o gestor migrar os nomes."""
    for env in _ENVS_IA:
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "chave-legada")
    monkeypatch.setenv("GROQ_MODEL", "modelo-legado")
    monkeypatch.setenv("GROQ_BASE_URL", "https://provedor-legado.test/v1")
    s = Settings(_env_file=None)
    assert s.ia_triagem_api_key == "chave-legada" and s.ia_resumo_ativo is True
    assert s.ia_triagem_model == "modelo-legado"
    assert s.ia_triagem_base_url == "https://provedor-legado.test/v1"


def test_ia_triagem_nome_novo_prevalece_sobre_alias(monkeypatch: pytest.MonkeyPatch):
    for env in _ENVS_IA:
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "chave-legada")
    monkeypatch.setenv("IA_TRIAGEM_API_KEY", "chave-nova")
    s = Settings(_env_file=None)
    assert s.ia_triagem_api_key == "chave-nova"


def test_ia_triagem_departamentos_lista_parseia_csv(monkeypatch: pytest.MonkeyPatch):
    s = _settings_ia(monkeypatch, ia_triagem_departamentos=" TI , Dpto Químico ,")
    assert s.ia_triagem_departamentos_lista == ["TI", "Dpto Químico"]
