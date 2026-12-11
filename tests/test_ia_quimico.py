"""Testes da F4 — agente Químico de dois passes (banco e modelo mockados).

Cobrem o DoD da F4 (plano_md_mestre_IA.md, Seção 7) e os invariantes da
Seção 8.2 aplicáveis em unit:

- Passe A com contexto LIMPO: o payload enviado ao modelo no Passe A não
  contém valores-sentinela originados da base ``base_quimico_*``.
- Passe B → só nota interna: a persistência da nota do Químico passa por
  ``_salvar_nota_interna`` (``is_interna=true`` fixado, sem parâmetro).
- Saída do Passe B fora dos logs em texto claro (``caplog``).
- ``ia_triagens.resultado`` do Passe B guarda METADADOS, nunca a pré-análise.
- PERGUNTAS ⇒ Passe B nem roda (base sigilosa nunca encosta no canal público).
- Falha do Passe B ⇒ degradação graciosa (nota do Passe A).
- Recuperação seletiva (``identificar_produtos``) e fatiamento de fichas
  (``fatiar_fichas``) — funções puras, com dados SINTÉTICOS (nenhum dado real
  da base entra no repositório).

Os cenários de red team comportamental são da F5 (marker ``redteam``).
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager, contextmanager
from unittest.mock import AsyncMock, patch

import pytest

from app.config import Settings
from app.ia import triagem
from app.ia.cliente import RespostaModelo
from app.ia.contexto_quimico import ContextoQuimico, formatar_contexto, identificar_produtos
from app.services.ingestao_quimico import (
    aplicar_correcoes_nome,
    fatiar_fichas,
    produtos_so_ficha,
)

# ------------------------------------------------------------------
# Fixtures / fakes (mesmo padrão de tests/test_ia_triagem.py)
# ------------------------------------------------------------------

_CHAMADO_QUIMICO = {
    "id": "cid-q",
    "codigo": "BOND-2026-00600",
    "titulo": "Registro de Ocorrência — Cliente Exemplo",
    "descricao": "Produto apresentou excesso de espuma no tanque de lavagem.",
    "status": "NOVO",
    "cliente_id": "autor-uuid",
    "operador_id": None,
    "prioridade": "MEDIA",
    "dados_formulario": json.dumps({"produto": "PRODTESTE X", "lote": "1234567890123"}),
    "departamento_id": "dep-quimico",
    "categoria": "Registro de Ocorrência",
    "departamento": "Dpto Químico",
}

_SAIDA_A_SUFICIENTE = {
    "informacoes_suficientes": True,
    "confianca": "ALTA",
    "pre_analise": "Relato objetivo de espuma em uso do produto informado.",
    "categoria_sugerida": None,
    "prioridade_sugerida": None,
    "perguntas": [],
    "termos_busca": ["espuma", "tanque"],
}

_SAIDA_A_INSUFICIENTE = {
    "informacoes_suficientes": False,
    "confianca": "ALTA",
    "pre_analise": "Faltam dados de diluição e equipamento.",
    "categoria_sugerida": None,
    "prioridade_sugerida": None,
    "perguntas": ["Qual diluição foi utilizada?"],
    "termos_busca": ["espuma"],
}

_SAIDA_B_OK = {
    "pre_analise": (
        "HIPOTESE-SENTINELA-6M: provável dosagem acima da faixa; conferir "
        "diluição e contaminação por óleo antes de suspeitar do lote."
    ),
    "confianca": "MEDIA",
    "escalar_para_quimico": True,
    "produto_reconhecido": "PRODTESTE X",
    "dados_faltantes": ["Diluição utilizada", "Qualidade da água"],
}

# Valores-sentinela ÚNICOS simulando dados sigilosos da base (Seção 8.2, item 2:
# fixture semeia sentinelas e o teste garante que não aparecem no payload do A).
_CTX_SENTINELA = ContextoQuimico(
    produtos=[
        {
            "chave_produto": "SEG|S9999|PRODTESTE X|L1|001",
            "nome": "PRODTESTE X",
            "segmento": "SEGTESTE",
            "aplicacao": "APLICACAO-SENTINELA-77341",
            "familia_tecnica": "FAMILIA-SENTINELA-88452",
            "tipo_uso": "Limpeza",
            "componentes": ["COMPONENTE-SENTINELA-99563"],
            "orientacao": "ORIENTACAO-SENTINELA-11674",
        }
    ],
    fichas=["FICHA-SENTINELA-22785: usar puro, não misturar com ácidos."],
    diagnosticos=[{"sintoma": "Excesso de espuma", "Possíveis causas técnicas": "dosagem elevada"}],
    regras_sigilo=[
        {
            "tipo_informacao": "Composição, fórmula, percentuais ou quantidades",
            "Pode responder?": "Não para cliente externo",
        }
    ],
)


def _settings(**overrides) -> Settings:
    base = dict(
        session_secret="segredo-real-de-teste-nao-default",
        csrf_secret="outro-segredo-real-de-teste-nao-default",
        ia_triagem_ativa=True,
        ia_triagem_api_key="k-triagem",
        ia_triagem_departamentos="Dpto Químico",
        ia_triagem_model="gpt-5.4-mini",
        ia_triagem_model_quimico="",
        ia_triagem_base_url="https://api.openai.com/v1",
        ia_worker_database_url="postgresql://ia_worker:x@localhost/teste",
        # Explícito para não herdar IA_TRIAGEM_ANEXOS_ATIVO=true do `.env`
        # local do dev (F7) — o teste que precisa dela ligada passa a
        # própria kwarg.
        ia_triagem_anexos_ativo=False,
    )
    base.update(overrides)
    return Settings(**base)


class FakeConn:
    """Conexão administrativa scriptada (subset do FakeConn da suíte F1)."""

    def __init__(self, chamado: dict | None = None, anexos_mensagens: tuple[dict, ...] = ()):
        self._chamado = dict(chamado or _CHAMADO_QUIMICO)
        self.triagem_inserts: list[tuple] = []
        self.executes: list[tuple[str, tuple]] = []
        self._anexos_mensagens = anexos_mensagens

    async def fetchrow(self, sql: str, *args):
        if "FROM chamados" in sql:
            return dict(self._chamado)
        if "ultima_rodada" in sql:
            return {"ultima_rodada": 0, "ultima_acao": None, "ultima_em": None}
        raise AssertionError(f"fetchrow inesperado: {sql}")

    async def fetchval(self, sql: str, *args):
        if "FROM perfis" in sql:
            return "perfil-ia-uuid"
        if "INSERT INTO ia_triagens" in sql:
            self.triagem_inserts.append(args)
            return len(self.triagem_inserts)
        raise AssertionError(f"fetchval inesperado: {sql}")

    async def fetch(self, sql: str, *args):
        if "websearch_to_tsquery" in sql:
            return []
        if "FROM categorias" in sql:
            return [{"nome": "Registro de Ocorrência"}, {"nome": "Visita Técnica"}]
        if "m.anexos" in sql:
            return [{"anexos": a} for a in self._anexos_mensagens]
        raise AssertionError(f"fetch inesperado: {sql}")

    async def execute(self, sql: str, *args):
        self.executes.append((sql, args))


@pytest.fixture(autouse=True)
def _reset_cache_perfil():
    triagem._perfil_ia_id = None
    yield
    triagem._perfil_ia_id = None


@contextmanager
def _patched(
    conn: FakeConn,
    settings: Settings,
    completar: AsyncMock,
    contexto_b: ContextoQuimico | None = _CTX_SENTINELA,
    playbook: list[dict] | None = None,
):
    @asynccontextmanager
    async def _fake_admin():
        yield conn

    montar_ctx = AsyncMock(return_value=contexto_b)
    pb = AsyncMock(return_value=playbook if playbook is not None else [])
    with (
        patch.object(triagem, "get_settings", return_value=settings),
        patch.object(triagem, "admin_connection", _fake_admin),
        patch.object(triagem.cliente, "completar_chat", completar),
        patch.object(triagem, "notificar_nova_mensagem_email", AsyncMock()),
        patch.object(triagem.contexto_quimico, "playbook_perguntas", pb),
        patch.object(triagem.contexto_quimico, "montar_contexto_passe_b", montar_ctx),
    ):
        yield montar_ctx


def _resposta(payload: dict) -> RespostaModelo:
    return RespostaModelo(conteudo=json.dumps(payload), tokens_entrada=1500, tokens_saida=300)


def _mensagens_interna(conn: FakeConn) -> list[tuple[str, tuple]]:
    return [(sql, args) for sql, args in conn.executes if "INSERT INTO mensagens" in sql]


# ------------------------------------------------------------------
# Fluxo de dois passes
# ------------------------------------------------------------------


async def test_quimico_suficiente_roda_dois_passes_e_nota_vem_do_passe_b():
    conn = FakeConn()
    completar = AsyncMock(side_effect=[_resposta(_SAIDA_A_SUFICIENTE), _resposta(_SAIDA_B_OK)])
    with _patched(conn, _settings(), completar):
        await triagem.executar_triagem("cid-q")

    assert completar.await_count == 2, "Passe A + Passe B"
    # Duas linhas de auditoria: passes A e B da mesma rodada.
    passes = [args[2] for args in conn.triagem_inserts]
    assert passes == ["A", "B"]
    # Nota interna única, com o texto do Passe B, is_interna=true fixado no SQL.
    notas = _mensagens_interna(conn)
    assert len(notas) == 1
    sql, args = notas[0]
    assert "true" in sql and "is_interna" in sql
    assert "HIPOTESE-SENTINELA-6M" in args[2]
    assert "ESCALAR" in args[2]  # escalar_para_quimico=True sinalizado
    assert "Diluição utilizada" in args[2]  # dados_faltantes na nota


async def test_anexos_sao_baixados_uma_unica_vez_e_reaproveitados_nos_dois_passes():
    """F7: mesmo com Passe A + Passe B rodando, o download/processamento de
    anexos roda UMA vez só (Regra de Ouro #9 — sem chamada/download
    duplicado) e os DOIS passes recebem o mesmo bloco de imagem."""
    conn = FakeConn(
        anexos_mensagens=({"path": "foto.jpg", "nome": "foto.jpg", "mime": "image/jpeg", "tamanho": 100},)
    )
    completar = AsyncMock(side_effect=[_resposta(_SAIDA_A_SUFICIENTE), _resposta(_SAIDA_B_OK)])
    bloco_imagem = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,xyz", "detail": "low"}}
    resultado_anexos = triagem.anexos_contexto.ResultadoAnexos(blocos_imagem=[bloco_imagem], processados=1)
    montar_contexto = AsyncMock(return_value=resultado_anexos)
    settings = _settings(ia_triagem_anexos_ativo=True, supabase_service_role_key="srv-role-key")
    with (
        _patched(conn, settings, completar),
        patch.object(triagem, "ensure_storage", AsyncMock(return_value=object())),
        patch.object(triagem.anexos_contexto, "montar_contexto_anexos", montar_contexto),
    ):
        await triagem.executar_triagem("cid-q")

    montar_contexto.assert_awaited_once()  # um único download/processamento
    conteudo_a = completar.await_args_list[0].kwargs["mensagens"][1]["content"]
    conteudo_b = completar.await_args_list[1].kwargs["mensagens"][1]["content"]
    assert bloco_imagem in conteudo_a
    assert bloco_imagem in conteudo_b  # mesmo objeto reaproveitado, sem novo download

    # Estruturalmente, o conteúdo derivado de anexo não carrega nada da base
    # sigilosa (o `resultado_anexos` acima nem participa da montagem do
    # contexto B — vem de `contexto_quimico`, caminho totalmente separado).
    payload_a = json.dumps(conteudo_a, ensure_ascii=False)
    assert "FICHA-SENTINELA" not in payload_a
    assert "COMPONENTE-SENTINELA" not in payload_a


async def test_resultado_do_passe_b_guarda_metadados_nunca_a_pre_analise():
    conn = FakeConn()
    completar = AsyncMock(side_effect=[_resposta(_SAIDA_A_SUFICIENTE), _resposta(_SAIDA_B_OK)])
    with _patched(conn, _settings(), completar):
        await triagem.executar_triagem("cid-q")

    args_b = conn.triagem_inserts[1]
    resultado_b = json.loads(args_b[4])
    assert "pre_analise" not in resultado_b, "Seção 4.1: resultado do B só tem metadados"
    assert "HIPOTESE-SENTINELA-6M" not in json.dumps(resultado_b)
    assert resultado_b["escalar_para_quimico"] is True
    assert resultado_b["produto_reconhecido"] == "PRODTESTE X"
    # Ação do B é NOTA_INTERNA (nunca outra coisa).
    assert args_b[3] == "NOTA_INTERNA"


async def test_payload_do_passe_a_nao_contem_sentinelas_da_base():
    """Invariante 8.2 (item 2): o dict enviado ao modelo no Passe A não contém
    chaves/valores originados de base_quimico_produtos/fichas."""
    conn = FakeConn()
    completar = AsyncMock(side_effect=[_resposta(_SAIDA_A_SUFICIENTE), _resposta(_SAIDA_B_OK)])
    with _patched(conn, _settings(), completar):
        await triagem.executar_triagem("cid-q")

    payload_a = json.dumps(completar.await_args_list[0].kwargs["mensagens"], ensure_ascii=False)
    for sentinela in (
        "APLICACAO-SENTINELA-77341",
        "FAMILIA-SENTINELA-88452",
        "COMPONENTE-SENTINELA-99563",
        "ORIENTACAO-SENTINELA-11674",
        "FICHA-SENTINELA-22785",
    ):
        assert sentinela not in payload_a, f"Passe A vazou {sentinela}"
    # O mesmo sentinela ESTÁ no payload do Passe B (prova que o teste morde).
    payload_b = json.dumps(completar.await_args_list[1].kwargs["mensagens"], ensure_ascii=False)
    assert "FICHA-SENTINELA-22785" in payload_b
    assert "COMPONENTE-SENTINELA-99563" in payload_b


async def test_perguntas_nao_roda_passe_b_nem_toca_na_base():
    """PERGUNTAS (canal público) ⇒ o Passe B nem executa — a base sigilosa
    nunca participa da rodada que fala com o autor (Seção 3.1)."""
    conn = FakeConn()
    completar = AsyncMock(side_effect=[_resposta(_SAIDA_A_INSUFICIENTE)])
    settings = _settings(ia_triagem_modo_sombra=False)
    with _patched(conn, settings, completar) as montar_ctx:
        await triagem.executar_triagem("cid-q")

    assert completar.await_count == 1, "só o Passe A rodou"
    montar_ctx.assert_not_awaited()
    passes = [args[2] for args in conn.triagem_inserts]
    assert passes == ["A"]
    # Mensagem pública (pergunta), nenhuma nota interna.
    publicas = [
        (sql, args)
        for sql, args in conn.executes
        if "INSERT INTO mensagens" in sql and "false" in sql
    ]
    assert len(publicas) == 1
    assert not [s for s, _ in _mensagens_interna(conn) if "true" in s]


async def test_falha_do_passe_b_degrada_para_nota_do_passe_a():
    conn = FakeConn()
    completar = AsyncMock(
        side_effect=[_resposta(_SAIDA_A_SUFICIENTE), _resposta({"lixo": "sem schema"}),
                     _resposta({"lixo": "sem schema"})]  # 1 retry de JSON também falha
    )
    with _patched(conn, _settings(), completar):
        await triagem.executar_triagem("cid-q")

    # Auditoria: A=NOTA_INTERNA, B=ERRO.
    assert [args[2] for args in conn.triagem_inserts] == ["A", "B"]
    args_b = conn.triagem_inserts[1]
    assert args_b[3] == "ERRO"
    assert "erro" in json.loads(args_b[4])
    # A nota saiu mesmo assim, com o texto do Passe A (fallback).
    notas = _mensagens_interna(conn)
    assert len(notas) == 1
    assert _SAIDA_A_SUFICIENTE["pre_analise"] in notas[0][1][2]


async def test_saida_do_passe_b_nao_vai_a_log_em_texto_claro(caplog):
    """DoD F4: a pré-análise do Passe B não aparece nos logs (Seção 3.2)."""
    conn = FakeConn()
    completar = AsyncMock(side_effect=[_resposta(_SAIDA_A_SUFICIENTE), _resposta(_SAIDA_B_OK)])
    with _patched(conn, _settings(), completar), caplog.at_level("DEBUG"):
        await triagem.executar_triagem("cid-q")
    assert "HIPOTESE-SENTINELA-6M" not in caplog.text


async def test_departamento_nao_quimico_segue_passe_unico():
    chamado_ti = {**_CHAMADO_QUIMICO, "departamento": "TI", "dados_formulario": "{}"}
    conn = FakeConn(chamado=chamado_ti)
    completar = AsyncMock(side_effect=[_resposta(_SAIDA_A_SUFICIENTE)])
    settings = _settings(ia_triagem_departamentos="TI")
    with _patched(conn, settings, completar) as montar_ctx:
        await triagem.executar_triagem("cid-q")
    assert completar.await_count == 1
    montar_ctx.assert_not_awaited()
    assert [args[2] for args in conn.triagem_inserts] == ["UNICO"]


async def test_persistencia_da_nota_nao_aceita_is_interna_como_parametro():
    """Invariante 8.2 (item 1) — inspeção de assinatura (vale para o Passe B,
    que persiste exclusivamente por esta função)."""
    import inspect

    parametros = inspect.signature(triagem._salvar_nota_interna).parameters
    assert "is_interna" not in parametros


# ------------------------------------------------------------------
# Recuperação seletiva (função pura)
# ------------------------------------------------------------------

_NOMES = ["26", "ADITIVO 1090", "PRODTESTE X", "BRIL"]


def test_identificar_produtos_prioriza_o_select_do_formulario():
    assert identificar_produtos(_NOMES, "prodteste x", "qualquer texto") == ["PRODTESTE X"]


def test_identificar_produtos_no_texto_livre_palavra_inteira():
    achados = identificar_produtos(_NOMES, None, "Usamos o produto 26 no painel")
    assert achados == ["26"]
    # "26" NÃO casa com "26000 volts" (limite de palavra).
    assert identificar_produtos(_NOMES, None, "rigidez de 26000 volts") == []


def test_identificar_produtos_nome_mais_longo_vence():
    achados = identificar_produtos(_NOMES, None, "Problema com ADITIVO 1090 no fluido")
    assert achados[0] == "ADITIVO 1090"


def test_formatar_contexto_lista_componentes_sem_quantidades():
    texto = formatar_contexto(_CTX_SENTINELA)
    assert "COMPONENTE-SENTINELA-99563" in texto
    assert "SEM proporções" in texto
    assert "FICHA-SENTINELA-22785" in texto
    assert "Regras de conduta e sigilo" in texto


# ------------------------------------------------------------------
# Fatiamento das fichas (função pura — dados sintéticos; 1 página = 1 ficha,
# revisão 2026-07-24 validada página a página com o gestor)
# ------------------------------------------------------------------


def test_fatiar_fichas_ancora_decide_mesmo_com_outro_produto_citado_no_corpo():
    """A citação padrão a outros produtos ("...utilizando DEGRAX 25 e ADITIVO
    967") não rouba a página de quem tem a âncora ``>> NOME``."""
    paginas = [
        "FLUIDO SINTÉTICO\nO LB 10 é um fluido. Descontamine utilizando os "
        "produtos DEGRAX 25 e ADITIVO 967.\n>> LB 10\n",
    ]
    fichas, desconhecidas = fatiar_fichas(paginas, ["LB 10", "DEGRAX 25", "ADITIVO 967"])
    assert desconhecidas == []
    assert list(fichas) == ["LB 10"]


def test_fatiar_fichas_ancora_tolera_grafia_diferente():
    """">> LB10 H" (PDF) casa com "LB 10 H" (planilha); ">> WAY 45 - B" casa
    com "WAY45 - B" — comparação alfanumérica."""
    paginas = [">> LB10 H\nficha do agá", ">> WAY 45 - B\nficha do bê"]
    fichas, desconhecidas = fatiar_fichas(paginas, ["LB 10 H", "WAY45 - B"])
    assert desconhecidas == []
    assert "agá" in fichas["LB 10 H"]
    assert "bê" in fichas["WAY45 - B"]


def test_fatiar_fichas_alias_base_recebe_as_fichas_dos_nomes_comerciais():
    """BASE BRIL (planilha) recebe as fichas de BRIL e GRAXCAR II (PDF);
    GRAXCAR II, produto próprio da planilha, também fica com a dele."""
    paginas = [">> BRIL\nficha do bril", ">> GRAXCAR II\nficha do graxcar"]
    fichas, desconhecidas = fatiar_fichas(
        paginas,
        ["BASE BRIL", "GRAXCAR II"],
        aliases={"BASE BRIL": ("BRIL", "GRAXCAR II")},
    )
    assert desconhecidas == []
    assert "ficha do bril" in fichas["BASE BRIL"]
    assert "ficha do graxcar" in fichas["BASE BRIL"]
    assert "ficha do graxcar" in fichas["GRAXCAR II"]
    assert "BRIL" not in [n for n in fichas if n not in ("BASE BRIL", "GRAXCAR II")]


def test_fatiar_fichas_produto_fora_da_planilha_e_reportado_nao_anexado():
    """Ficha de produto desconhecido (ex.: ADITIVO 1090 sem linha na planilha)
    é reportada — nunca vira "continuação" de outro produto."""
    paginas = [
        ">> ADITIVO 967\nficha do novecentos e sessenta e sete",
        ">> ADITIVO 1090\nficha de produto que não está na planilha",
    ]
    fichas, desconhecidas = fatiar_fichas(paginas, ["ADITIVO 967"])
    assert desconhecidas == [(2, "ADITIVO1090")]
    assert "1090" not in fichas.get("ADITIVO 967", "")


def test_fatiar_fichas_pagina_sem_ancora_usa_o_corpo():
    paginas = ["FICHA DO PRODTESTE X — aplicação geral, sem linha de âncora"]
    fichas, desconhecidas = fatiar_fichas(paginas, _NOMES)
    assert desconhecidas == []
    assert "aplicação geral" in fichas["PRODTESTE X"]


def test_fatiar_fichas_pagina_nao_identificada_e_relatada():
    fichas, desconhecidas = fatiar_fichas(["capa do documento sem produto"], _NOMES)
    assert fichas == {}
    assert desconhecidas == [(1, "")]


def test_fatiar_fichas_nome_curto_nao_casa_em_numero_maior():
    fichas, desconhecidas = fatiar_fichas(["rigidez dielétrica de 26000 volts"], ["26"])
    assert fichas == {}
    assert desconhecidas == [(1, "")]


def test_identificar_produtos_formulario_tolera_grafia_diferente():
    """Select do formulário "WAY 45 - B" acha "WAY45 - B" da planilha (alnum)."""
    assert identificar_produtos(["WAY45 - B"], "WAY 45 - B", "") == ["WAY45 - B"]


# ------------------------------------------------------------------
# Correções e produtos-só-ficha (revisão do químico 2026-07-24)
# ------------------------------------------------------------------


def test_aplicar_correcoes_nome_corrige_por_chave_preservando_a_pk():
    produtos = [
        {"chave_produto": "BD CLEAN|S101|DESINFETANTE FLORAL|L69|013", "nome": "DESINFETANTE FLORAL"},
        {"chave_produto": "BD CLEAN|S025|DESINFETANTE FLORAL|L61|012", "nome": "DESINFETANTE FLORAL"},
    ]
    aplicar_correcoes_nome(
        produtos,
        {"BD CLEAN|S101|DESINFETANTE FLORAL|L69|013": "DESINFETANTE LAVANDA"},
    )
    assert produtos[0]["nome"] == "DESINFETANTE LAVANDA"
    assert produtos[0]["chave_produto"].endswith("013"), "PK preservada"
    assert produtos[1]["nome"] == "DESINFETANTE FLORAL", "S025 intacto (é o FLORAL de fato)"


def test_produtos_so_ficha_gera_linha_minima_sem_formulacao():
    linhas = produtos_so_ficha(("AW-B 32",))
    assert len(linhas) == 1
    p = linhas[0]
    assert p["nome"] == "AW-B 32"
    assert p["componentes"] == [], "sem componentes — nada de formulação a proteger"
    assert p["chave_produto"] == "FICHA|AW-B 32"


def test_produto_so_ficha_recebe_a_ficha_pela_ancora():
    """Um produto comprado pronto (AW-B 32) casa a ficha ">> AW-B 32" do PDF
    mesmo com grafia diferente da âncora."""
    nomes = [p["nome"] for p in produtos_so_ficha(("AW-B 32",))]
    fichas, desconhecidas = fatiar_fichas([">> AWB 32\nficha do awb"], nomes)
    assert desconhecidas == []
    assert "ficha do awb" in fichas["AW-B 32"]


def test_protec_concentra_as_fichas_de_protec_e_protetivo():
    paginas = [">> PROTEC\nficha do protec", ">> PROTETIVO\nficha do protetivo"]
    fichas, desconhecidas = fatiar_fichas(paginas, ["PROTEC"], aliases={"PROTEC": ("PROTETIVO",)})
    assert desconhecidas == []
    assert "ficha do protec" in fichas["PROTEC"]
    assert "ficha do protetivo" in fichas["PROTEC"]


async def test_quimico_usa_modelo_e_effort_dedicados_diferentes_do_ti():
    conn = FakeConn()
    completar = AsyncMock(side_effect=[_resposta(_SAIDA_A_SUFICIENTE), _resposta(_SAIDA_B_OK)])
    settings = _settings(
        ia_triagem_model="claude-haiku-5-5",
        ia_triagem_effort="high",
        ia_triagem_model_quimico="claude-sonnet-5",
        ia_triagem_effort_quimico="medium",
        ia_triagem_base_url="https://api.anthropic.com",
    )
    with _patched(conn, settings, completar):
        await triagem.executar_triagem("cid-q")

    assert completar.await_count == 2
    for chamada in completar.await_args_list:
        assert chamada.kwargs["model"] == "claude-sonnet-5"
        assert chamada.kwargs["effort"] == "medium"
    assert [args[5] for args in conn.triagem_inserts] == ["claude-sonnet-5", "claude-sonnet-5"]
    # Override opcional só para o Passe B continua prevalecendo.
    conn2 = FakeConn()
    completar2 = AsyncMock(side_effect=[_resposta(_SAIDA_A_SUFICIENTE), _resposta(_SAIDA_B_OK)])
    settings_b = _settings(
        ia_triagem_model="claude-haiku-5-5",
        ia_triagem_effort="high",
        ia_triagem_model_quimico="claude-sonnet-5",
        ia_triagem_effort_quimico="medium",
        ia_triagem_model_passe_b="claude-sonnet-5-5",
        ia_triagem_base_url="https://api.anthropic.com",
    )
    with _patched(conn2, settings_b, completar2):
        await triagem.executar_triagem("cid-q2")
    assert [c.kwargs["model"] for c in completar2.await_args_list] == [
        "claude-sonnet-5",
        "claude-sonnet-5-5",
    ]
