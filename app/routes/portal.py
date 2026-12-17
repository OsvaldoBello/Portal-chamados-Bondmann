"""Portal do Cliente (Fase 3) — dashboard, abertura e detalhe de chamados.

Área do papel CLIENTE. A abertura de chamado é por **Categoria + Assunto**
(não há dimensão de "produto" — decisão de produto na aprovação do protótipo).
Quando o chamado está RESOLVIDO, o autor pode **avaliá-lo de 1 a 5 estrelas**
(fonte do CSAT, Seção 6). Todo acesso a dados passa por RLS (Seção 3.1).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from urllib.parse import urlencode

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import RedirectResponse, Response

from app.anexos import (
    access_token as _access_token,
    assinar_anexos as _assinar_anexos,
    enviar_uploads as _enviar_uploads,
    processar_uploads as _processar_uploads,
    validar_uploads as _validar_uploads,
)
from app.auth.dependencies import CurrentUser, get_current_user
from app.config import get_settings
from app.db import commit_now, rls_request_scope
from app.domain import automacao as dom_automacao
from app.domain.formularios_dinamicos import layout_para, rotular_chamado
from app.domain.formularios_quimico import CAT_OCORRENCIA
from app.domain.formularios_rh import formulario_da_subcategoria
from app.domain.periodo import periodo_invertido
from app.domain.projetos import calcular_estimativa_novo_projeto, ordenar_chamados_sla_prioridade
from app.domain.sla_visual import estado_sla
from app.ia import triagem
from app.ratelimit import limiter
from app.repositories.chamados import (
    PRIORIDADES,
    STATUS_CHAMADO,
    ChamadosRepo,
    get_chamados_repo,
    validar_comentario_avaliacao,
    validar_nota,
    validar_telefone_contato,
)
from app.routes.transacao import CommitBeforeResponseRoute
from app.security.csrf import get_csrf
from app.security.uploads import UploadInvalido
from app.services import automacao as automacao_svc
from app.services.copia_ocorrencia import montar_resumo_ocorrencia, resolver_observadores_ocorrencia
from app.services.ia_resumo import gerar_e_salvar_resumo
from app.services.portal import PortalService
from app.services.sap_regiao import obter_regiao_do_autor
from app.templating import portal_base_template, render

log = logging.getLogger("app.portal")

router = APIRouter(prefix="/portal", tags=["portal"], route_class=CommitBeforeResponseRoute)


@dataclass(frozen=True)
class PortalCtx:
    user: CurrentUser
    perfil: dict


async def portal_context(
    user: CurrentUser = Depends(get_current_user),
    repo: ChamadosRepo = Depends(get_chamados_repo),
):
    """Contexto do portal (abertura + "meus chamados").

    Aberto a **qualquer usuário autenticado**: funcionários e também staff
    (RH/Marketing/TI) podem abrir chamados para qualquer departamento. A fila
    de atendimento por departamento é o Workspace do operador (Fase 4).
    Exige perfil com org interna associada (`empresa_id`).

    Dependência ``yield``: abre **uma** conexão RLS por request; todas as queries
    do request a reusam (performance — Seção 2.1).
    """
    async with rls_request_scope(user.claims):
        perfil = await repo.perfil(user.claims)
        if not perfil or perfil.get("empresa_id") is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Perfil sem organização associada. Contate o administrador.",
            )
        yield PortalCtx(user=user, perfil=perfil)


async def _csrf_guard(request: Request) -> None:
    await get_csrf().validate(request)


def _stats_de(chamados: list[dict]) -> dict[str, int]:
    """Contagem por status a partir dos chamados já buscados — evita uma query
    extra no dashboard (o funcionário tem poucos chamados; escopo é o próprio)."""
    por: dict[str, int] = {}
    for c in chamados:
        por[c["status"]] = por.get(c["status"], 0) + 1
    return {
        "total": len(chamados),
        "novo": por.get("NOVO", 0),
        "em_atendimento": por.get("EM_ATENDIMENTO", 0),
        "aguardando": por.get("AGUARDANDO", 0),
        "resolvido": por.get("RESOLVIDO", 0),
    }


def _parse_filtros_meus(status_: str, busca: str, data_de: str, data_ate: str) -> dict:
    """Normaliza os filtros do histórico de "Meus chamados" (2026-08-04).

    Valor inválido (status fora do enum, data que não é ISO) é tratado como
    "sem filtro" em vez de erro 422: a querystring é editável pelo usuário e
    voltar a lista inteira é mais útil do que uma tela de erro. As versões
    ``*_raw`` preservam o que veio para reexibir no formulário.
    """

    def _data(v: str) -> date | None:
        v = (v or "").strip()
        try:
            return date.fromisoformat(v) if v else None
        except ValueError:
            return None

    st = (status_ or "").strip().upper()
    de, ate = _data(data_de), _data(data_ate)
    return {
        "status": st if st in STATUS_CHAMADO else None,
        "busca": (busca or "").strip() or None,
        "data_de": de,
        "data_ate": ate,
        "data_de_raw": (data_de or "").strip(),
        "data_ate_raw": (data_ate or "").strip(),
        # Início depois do fim devolve lista vazia legitimamente — sem aviso, é
        # indistinguível de "não tenho chamado nenhum nesse período" (mesmo
        # tratamento do Kanban).
        "periodo_invertido": periodo_invertido(de, ate),
    }


def _qs_meus(f: dict, *, com_status: bool = True) -> str:
    """Querystring com os filtros ativos. ``com_status=False`` omite o status —
    é o sufixo usado pelos cartões, que são justamente o seletor de status."""
    pares: dict[str, str] = {}
    if com_status and f["status"]:
        pares["status"] = f["status"]
    if f["busca"]:
        pares["busca"] = f["busca"]
    if f["data_de_raw"]:
        pares["data_de"] = f["data_de_raw"]
    if f["data_ate_raw"]:
        pares["data_ate"] = f["data_ate_raw"]
    return urlencode(pares)


@router.get("")
async def dashboard(
    request: Request,
    status_: str = Query("", alias="status"),
    busca: str = "",
    data_de: str = "",
    data_ate: str = "",
    ctx: PortalCtx = Depends(portal_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
):
    # `status_`/alias (e não um parâmetro `status`): o módulo `fastapi.status`
    # é usado dentro desta rota-módulo e um parâmetro homônimo o sombrearia.
    f = _parse_filtros_meus(status_, busca, data_de, data_ate)
    # Busca e período vão ao banco; o status é aplicado aqui embaixo, DEPOIS de
    # contar — assim os cartões mostram quantos chamados existem em cada status
    # dentro do recorte atual (mesma lição do contador do Kanban, 2026-08-03) e
    # continuam servindo de atalho para filtrar por status.
    chamados = await repo.listar(
        ctx.user.claims, busca=f["busca"], data_de=f["data_de"], data_ate=f["data_ate"]
    )
    stats = _stats_de(chamados)
    # Só os status que a pessoa realmente tem no recorte entram no select (não
    # faz sentido oferecer "Aguardando terceiros" a quem nunca teve um) — mais o
    # status selecionado, para o filtro ativo nunca sumir da própria lista.
    presentes = {c["status"] for c in chamados}
    status_opcoes = [s for s in STATUS_CHAMADO if s in presentes or s == f["status"]]
    if f["status"]:
        chamados = [c for c in chamados if c["status"] == f["status"]]
    # Líder de setor (ADMIN com departamento_id — migration 0028) acompanha,
    # nesta mesma página, os chamados abertos por colegas do seu setor (mesmo
    # que destinados a outro departamento); a RLS já restringe quem realmente
    # recebe essas linhas, então OPERADOR/CLIENTE não veem nada aqui mesmo que
    # a query rode. Unifica o que antes era a aba separada "Chamados do
    # Departamento" (`/workspace/departamento`, removida).
    chamados_colegas = None
    if ctx.perfil.get("role") == "ADMIN":
        chamados_colegas = await repo.chamados_departamento(
            ctx.user.claims,
            departamento_id=str(ctx.perfil.get("departamento_id") or "") or None,
        )
    # "Em cópia" (Fase 8): chamados em que a pessoa foi adicionada como
    # observadora, mas não é a autora — sem isso, cópia só era visível pelo
    # link direto (sino/e-mail), nunca pela própria listagem (bug relatado
    # pelo RH, 2026-08-07: cópia "não aparecia" para quem foi adicionado).
    chamados_copia = await repo.chamados_em_copia(ctx.user.claims)
    return render(
        request,
        "portal/dashboard.html",
        {
            "perfil": ctx.perfil,
            "chamados": chamados,
            "stats": stats,
            "chamados_colegas": chamados_colegas,
            "chamados_copia": chamados_copia,
            "base_template": portal_base_template(ctx.perfil),
            "status_sel": f["status"] or "",
            "status_opcoes": status_opcoes,
            "busca_sel": f["busca"] or "",
            "data_de_sel": f["data_de_raw"],
            "data_ate_sel": f["data_ate_raw"],
            "tem_filtro": bool(f["status"] or f["busca"] or f["data_de_raw"] or f["data_ate_raw"]),
            "periodo_invertido": f["periodo_invertido"],
            "qs_sem_status": _qs_meus(f, com_status=False),
        },
    )


async def _render_form(
    request: Request,
    ctx: PortalCtx,
    repo: ChamadosRepo,
    *,
    erro: str | None = None,
    form: dict | None = None,
    status_code: int = status.HTTP_200_OK,
):
    """Renderiza o formulário de abertura (usado no GET e no re-render de erro).
    Preserva o que o usuário digitou em ``form`` e recarrega as subcategorias da
    categoria escolhida (para o select vir preenchido no erro)."""
    form = form or {}
    # Telefone de contato (2026-07-29): pré-preenchido com o do perfil
    # (`perfis.telefone`, migration 0062) para ninguém redigitar o mesmo número
    # a cada chamado. `setdefault`, não atribuição: no re-render de erro a chave
    # já existe e vale o que a pessoa digitou (inclusive vazio, se apagou).
    form.setdefault("telefone_contato", ctx.perfil.get("telefone") or "")
    # Catálogo unificado (0027): todo setor da empresa é um "departamento"; só os
    # que RECEBEM chamado (têm fila/staff) entram no destino do roteamento.
    setores_ativos = await repo.departamentos_ativos(ctx.user.claims)
    departamentos = [d for d in setores_ativos if d.get("recebe_chamados")]
    # Representantes não abrem chamado para o Marketing (2026-08-06) — só
    # Supervisão de Vendas e Gerentes de vendas escalam demandas pra lá. Tira
    # da lista em vez de só desabilitar: some do <select> e o front nem chega
    # a tratar Marketing como destino selecionável pra quem é Representante.
    if not PortalService.representante_pode_marketing(ctx.perfil.get("departamento")):
        departamentos = [
            d for d in departamentos if (d.get("nome") or "").strip().lower() != "marketing"
        ]
    # Categorias pertencem ao departamento (0019): só carregam após escolher o setor.
    dep_sel = form.get("departamento_id") or ""
    categorias = (
        await repo.categorias_ativas(ctx.user.claims, dep_sel, filtrar_publico=True)
        if dep_sel
        else []
    )
    subcategorias: list[dict] = []
    if form.get("categoria_id"):
        subcategorias = await repo.subcategorias_ativas(ctx.user.claims, form["categoria_id"])
    # Id do departamento "Marketing" — o front usa para exibir o aviso de prazo (48h)
    # e o texto de ajuda específico da descrição (ver novo_chamado.js).
    marketing_dep_id = PortalService.marketing_dep_id(departamentos)
    # Id do departamento Químico — o front usa para exibir o bloco de campos
    # dinâmicos por categoria (novo_chamado.js).
    quimico_dep_id = PortalService.quimico_dep_id(departamentos)
    # Re-render de erro: se a escolha (departamento/categoria/subcategoria) tem
    # um layout dinâmico (Químico por categoria; TI "Usuários e Acessos" por
    # subcategoria — F1 da automação de acessos), reexibe os campos já
    # preenchidos (para o usuário não perder o que digitou).
    layout = None
    dados_form: dict = {}
    if dep_sel and form.get("categoria_id"):
        layout = await _layout_da_escolha(
            ctx,
            repo,
            setores_ativos,
            departamento_id=dep_sel,
            categoria_id=form["categoria_id"],
            subcategoria_id=form.get("subcategoria_id") or "",
            subcategorias=subcategorias,
        )
        if layout:
            dados_form = layout.prefill(form.get("dados_formulario") or {})
    pendencias_por_dep = await repo.avaliacoes_pendentes_por_departamento(ctx.user.claims)
    usuarios_copia = await repo.usuarios_para_copia(ctx.user.claims, excluir_id=ctx.user.id)
    return render(
        request,
        "portal/novo_chamado.html",
        {
            "perfil": ctx.perfil,
            "categorias": categorias,
            "departamentos": departamentos,
            "pendencias_por_dep": pendencias_por_dep,
            "subcategorias": subcategorias,
            "marketing_dep_id": marketing_dep_id,
            "quimico_dep_id": quimico_dep_id,
            "layout": layout,
            "dados_form": dados_form,
            "prioridades": PRIORIDADES,
            "data_entrega_min": PortalService.data_entrega_min().isoformat(),
            "form": form,
            "erro": erro,
            "setores": [d["nome"] for d in setores_ativos],
            "usuarios_copia": usuarios_copia,
            "base_template": portal_base_template(ctx.perfil),
        },
        status_code=status_code,
    )


@router.get("/chamados/novo")
async def novo_chamado_form(
    request: Request,
    departamento_id: str = "",
    ctx: PortalCtx = Depends(portal_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
):
    # Trava por setor (2026-10-21): só bloqueia se o departamento de destino
    # tiver avaliação pendente (ex.: Marketing pendente não trava chamado pra TI).
    # Se acessado diretamente sem departamento pré-selecionado, renderiza o form.
    dep_id = departamento_id.strip()
    if dep_id:
        pendente = await repo.avaliacao_pendente(ctx.user.claims, departamento_id=dep_id)
        if pendente is not None:
            return RedirectResponse(
                f"/portal/chamados/{pendente['id']}?avaliar_pendente=1",
                status_code=status.HTTP_303_SEE_OTHER,
            )
    return await _render_form(
        request, ctx, repo, form={"departamento_id": dep_id} if dep_id else None
    )


@router.get("/chamados/categorias")
async def categorias_fragmento(
    request: Request,
    departamento_id: str = "",
    ctx: PortalCtx = Depends(portal_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
):
    """Cascade da abertura: <option>s de categoria do departamento escolhido
    (carregado via HTMX quando o usuário troca o departamento). Se o departamento
    escolhido tiver chamado resolvido aguardando avaliação pelo autor, redireciona
    via HX-Redirect para avaliá-lo (2026-10-21). Declarado ANTES
    da rota dinâmica ``/chamados/{chamado_id}``."""
    departamento_id = departamento_id.strip()
    if departamento_id:
        pendente = await repo.avaliacao_pendente(ctx.user.claims, departamento_id=departamento_id)
        if pendente is not None:
            return Response(
                "",
                status_code=status.HTTP_200_OK,
                headers={"HX-Redirect": f"/portal/chamados/{pendente['id']}?avaliar_pendente=1"},
            )
    cats = (
        await repo.categorias_ativas(ctx.user.claims, departamento_id, filtrar_publico=True)
        if departamento_id
        else []
    )
    return render(request, "portal/_categorias_options.html", {"categorias": cats})


@router.get("/chamados/subcategorias")
async def subcategorias_fragmento(
    request: Request,
    categoria_id: str = "",
    ctx: PortalCtx = Depends(portal_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
):
    """Cascade da abertura: <option>s de subcategoria para a categoria escolhida
    (carregado via HTMX quando o usuário muda a categoria). Declarado ANTES da
    rota dinâmica ``/chamados/{chamado_id}``."""
    categoria_id = categoria_id.strip()
    subs = await repo.subcategorias_ativas(ctx.user.claims, categoria_id) if categoria_id else []
    return render(request, "portal/_subcategorias_options.html", {"subcategorias": subs})


@router.get("/chamados/fila-projetos")
async def fila_projetos_fragmento(
    request: Request,
    categoria_id: str = "",
    ctx: PortalCtx = Depends(portal_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
):
    """Fragmento HTMX da fila de projetos de TI exibido no aside da abertura de
    chamado. Restrito estritamente a líderes de setor (ADMIN) e disparado
    quando a categoria selecionada é Desenvolvimento."""
    if ctx.perfil.get("role") != "ADMIN" or not categoria_id.strip():
        return Response("", media_type="text/html")

    nome_cat = await repo.nome_categoria(ctx.user.claims, categoria_id.strip())
    if not nome_cat or "desenvolvimento" not in nome_cat.lower():
        return Response("", media_type="text/html")

    projetos = await repo.fila_projetos_desenvolvimento(ctx.user.claims)
    projetos_ordenados = ordenar_chamados_sla_prioridade(projetos)

    metricas = await repo.metricas_projetos_desenvolvimento(ctx.user.claims)
    estimativa = calcular_estimativa_novo_projeto(projetos_ordenados, metricas)

    for p in projetos_ordenados:
        p["sla_estado"] = estado_sla(
            p.get("created_at"), p.get("limite_resolucao"), status=p.get("status")
        )

    return render(
        request,
        "portal/_fila_projetos_aside.html",
        {
            "projetos": projetos_ordenados,
            "estimativa": estimativa,
        },
    )


async def _layout_da_escolha(
    ctx: PortalCtx,
    repo: ChamadosRepo,
    setores_ativos: list[dict],
    *,
    departamento_id: str,
    categoria_id: str,
    subcategoria_id: str,
    subcategorias: list[dict] | None = None,
):
    """Resolve o layout dinâmico da combinação escolhida na abertura (nomes do
    catálogo → `formularios_dinamicos.layout_para`). ``subcategorias`` = lista
    ativa da categoria, se já carregada (evita nova query); a subcategoria só
    conta se pertencer à categoria — no cascade da tela, a troca de categoria
    dispara o fragmento com o id da subcategoria ANTIGA ainda no select."""
    if not categoria_id:
        return None
    # Departamento opcional: o Químico resolve só pela categoria; os layouts da
    # TI exigem o departamento (conferido pelo nome dentro de `layout_para`).
    dep_nome = next((d["nome"] for d in setores_ativos if str(d["id"]) == departamento_id), None)
    nome_cat = await repo.nome_categoria(ctx.user.claims, categoria_id)
    if not nome_cat:
        return None
    nome_sub = None
    if subcategoria_id:
        if subcategorias is None:
            subcategorias = await repo.subcategorias_ativas(ctx.user.claims, categoria_id)
        nome_sub = next((s["nome"] for s in subcategorias if str(s["id"]) == subcategoria_id), None)
    return layout_para(
        departamento=dep_nome,
        categoria=nome_cat,
        subcategoria=nome_sub,
        perfil_autor=ctx.perfil,
        setores_portal=tuple(d["nome"] for d in setores_ativos),
    )


@router.get("/chamados/campos")
async def campos_fragmento(
    request: Request,
    departamento_id: str = "",
    categoria_id: str = "",
    subcategoria_id: str = "",
    ctx: PortalCtx = Depends(portal_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
):
    """Cascade da abertura: campos dinâmicos da escolha atual (carregado via
    HTMX quando o usuário muda a categoria OU a subcategoria). Escolhas sem
    layout devolvem fragmento vazio. Declarado ANTES da rota dinâmica
    ``/chamados/{chamado_id}``."""
    setores_ativos = await repo.departamentos_ativos(ctx.user.claims)
    layout = await _layout_da_escolha(
        ctx,
        repo,
        setores_ativos,
        departamento_id=departamento_id.strip(),
        categoria_id=categoria_id.strip(),
        subcategoria_id=subcategoria_id.strip(),
    )
    return render(
        request,
        "portal/_campos_dinamicos.html",
        {"layout": layout, "dados_form": {}},
    )


@router.post("/chamados")
@limiter.limit("15/minute")
async def criar_chamado(
    request: Request,
    # Assunto/Descrição são obrigatórios, mas a exigência é do SERVIDOR (linha
    # `if not titulo or not descricao` mais abaixo), não do FastAPI: no fluxo do
    # Químico (2026-07-22) a tela ESCONDE os dois campos e o navegador manda
    # ambos vazios — eles são derivados do formulário dinâmico. Com `Form(...)`
    # isso funcionava por acidente da versão: das dependências bumpadas em diante
    # (FastAPI 0.140/python-multipart 0.0.32) campo vazio conta como AUSENTE e o
    # POST morria num 422 de JSON, antes de chegar na derivação — a abertura do
    # Químico quebrava inteira. Com default explícito, a validação é sempre a
    # nossa, que re-renderiza o formulário com mensagem em português.
    titulo: str = Form(""),  # "Assunto"
    descricao: str = Form(""),
    departamento_id: str = Form(""),  # destino: TI / RH / Marketing
    categoria_id: str = Form(""),
    subcategoria_id: str = Form(""),
    prioridade: str = Form("MEDIA"),
    setor: str = Form(""),  # setor demandante
    telefone_contato: str = Form(""),  # contato direto (0058)
    data_entrega: str = Form(""),  # fluxo por demanda (Marketing)
    sem_prazo: str = Form(""),  # Marketing: demanda sem urgência/prazo (0040)
    ctx: PortalCtx = Depends(portal_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    _: None = Depends(_csrf_guard),
):
    titulo = titulo.strip()
    descricao = descricao.strip()
    departamento_id = departamento_id.strip()
    categoria_id = categoria_id.strip()
    subcategoria_id = subcategoria_id.strip()
    setor = setor.strip()
    telefone_contato = telefone_contato.strip()
    data_entrega = data_entrega.strip()
    sem_prazo_marcado = sem_prazo.strip().lower() in {"on", "1", "true"}
    prioridade = prioridade.upper()
    if prioridade not in PRIORIDADES:
        prioridade = "MEDIA"

    form = {
        "departamento_id": departamento_id,
        "categoria_id": categoria_id,
        "subcategoria_id": subcategoria_id,
        "titulo": titulo,
        "descricao": descricao,
        "prioridade": prioridade,
        "setor": setor,
        "telefone_contato": telefone_contato,
        "data_entrega": data_entrega,
        "sem_prazo": sem_prazo_marcado,
    }

    # Campos dinâmicos por categoria (Químico): lidos cedo, do multipart, para
    # preservar o que o usuário digitou em QUALQUER re-render de erro. O prefixo
    # ``campo__`` isola-os dos campos fixos do formulário. `request.form()` é
    # cacheado pelo Starlette, então a releitura posterior (anexos) não recusteia.
    # Agrupado em listas (não um dict simples) porque `checkbox_multi` manda
    # várias entradas com o MESMO nome — um dict simples perderia todas menos
    # a última marcada.
    form_data = await request.form()
    dados_brutos: dict[str, list[str]] = {}
    for chave, valor in form_data.multi_items():
        if chave.startswith("campo__") and isinstance(valor, str):
            dados_brutos.setdefault(chave[len("campo__") :], []).append(valor)
    form["dados_formulario"] = dados_brutos

    async def _erro(msg: str, code: int = status.HTTP_400_BAD_REQUEST):
        return await _render_form(request, ctx, repo, erro=msg, form=form, status_code=code)

    # Departamento, categoria, assunto/descrição e telefone de contato são obrigatórios.
    if not departamento_id:
        return await _erro("Selecione o departamento de destino do chamado.")
    pendente = await repo.avaliacao_pendente(ctx.user.claims, departamento_id=departamento_id)
    if pendente is not None:
        if request.headers.get("HX-Request"):
            return Response(
                "",
                status_code=status.HTTP_200_OK,
                headers={"HX-Redirect": f"/portal/chamados/{pendente['id']}?avaliar_pendente=1"},
            )
        return RedirectResponse(
            f"/portal/chamados/{pendente['id']}?avaliar_pendente=1",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    try:
        telefone_contato = validar_telefone_contato(telefone_contato)
    except ValueError as exc:
        return await _erro(str(exc))
    if not setor:
        return await _erro("Informe o setor para o qual a demanda está sendo pedida.")
    setores_ativos = await repo.departamentos_ativos(ctx.user.claims)
    if setor not in {d["nome"] for d in setores_ativos}:
        return await _erro("Setor selecionado inválido.")
    # Representantes não abrem chamado para o Marketing (2026-08-06) — defesa em
    # profundidade contra POST forjado (o <select> já não lista Marketing pra
    # eles em `_render_form`, mas o id chega solto no form). Checagem pelo
    # setor do PRÓPRIO perfil (ctx.perfil, atribuído pelo admin), não pelo
    # campo "Setor" digitado no formulário — esse é livre e não amarrado à conta.
    marketing_dep_id_form = PortalService.marketing_dep_id(setores_ativos)
    if (
        marketing_dep_id_form
        and departamento_id == marketing_dep_id_form
        and not PortalService.representante_pode_marketing(ctx.perfil.get("departamento"))
    ):
        return await _erro(
            "Representantes não podem abrir chamados para o Marketing. "
            "Peça para seu supervisor ou gerente de vendas abrir a solicitação."
        )

    # Marketing trabalha por DEMANDA: em vez de prioridade, exige uma DATA DE
    # ENTREGA com no mínimo 48h (2 dias). Para os demais setores, mantém a
    # prioridade. Regra centralizada em PortalService — antes duplicada aqui
    # e em `_render_form` (mesma fórmula de "achar o Marketing pelo nome").
    marketing = PortalService.regras_marketing(
        departamento_id=departamento_id,
        setores_ativos=setores_ativos,
        prioridade=prioridade,
        sem_prazo_marcado=sem_prazo_marcado,
        data_entrega=data_entrega,
    )
    if marketing.erro:
        return await _erro(marketing.erro)
    prioridade = marketing.prioridade
    data_entrega_val = marketing.data_entrega
    sem_prazo_val = marketing.sem_prazo
    if not categoria_id:
        return await _erro("Selecione a categoria do chamado.")
    # A categoria precisa pertencer ao departamento escolhido (0019 — defesa em
    # profundidade contra POST forjado).
    if not await repo.categoria_valida(
        ctx.user.claims,
        categoria_id=categoria_id,
        departamento_id=departamento_id,
        filtrar_publico=True,
    ):
        return await _erro("A categoria não pertence ao departamento escolhido.")
    # Subcategoria só é exigida quando a categoria tem subcategorias ativas
    # (categorias como "Identidade Visual" podem não ter).
    subs_da_categoria = await repo.subcategorias_ativas(ctx.user.claims, categoria_id)
    if subs_da_categoria:
        if not subcategoria_id:
            return await _erro("Selecione a subcategoria do chamado.")
        if not await repo.subcategoria_valida(
            ctx.user.claims, categoria_id=categoria_id, subcategoria_id=subcategoria_id
        ):
            return await _erro("A subcategoria não pertence à categoria escolhida.")
    else:
        subcategoria_id = ""  # categoria sem subcategorias → chamado sem subcategoria

    # Layout dinâmico (Químico por categoria; TI "Usuários e Acessos" por
    # subcategoria, só para autores RH/TI/ADMIN — D3): valida os campos da
    # escolha e monta o `dados_formulario` (só chaves conhecidas do schema e
    # visíveis para o payload — defesa em profundidade contra `campo__*`
    # forjados). Sem layout, fica `{}`. Calculado ANTES da checagem de
    # assunto/descrição porque a tela esconde esses dois campos quando há
    # layout — são derivados das respostas do formulário em vez de digitados.
    layout = await _layout_da_escolha(
        ctx,
        repo,
        setores_ativos,
        departamento_id=departamento_id,
        categoria_id=categoria_id,
        subcategoria_id=subcategoria_id,
        subcategorias=subs_da_categoria,
    )
    # `eh_quimico` continua sendo "destino é o Dpto Químico" (não "tem layout"):
    # governa o limite de anexo e o resumo por IA do setor, independentes do
    # layout da categoria.
    quimico_dep_id = PortalService.quimico_dep_id(setores_ativos)
    eh_quimico = bool(quimico_dep_id) and departamento_id == quimico_dep_id
    nome_categoria_val: str | None = None
    if eh_quimico:
        nome_categoria_val = (
            layout.chave if layout else await repo.nome_categoria(ctx.user.claims, categoria_id)
        )
    dados_formulario_val: dict[str, object] = {}
    if layout:
        ok, erro_campo, limpo = layout.validar(dados_brutos)
        if not ok:
            return await _erro(erro_campo or "Preencha os campos do formulário.")
        dados_formulario_val = limpo
        if layout.oculta_assunto:
            titulo, descricao = layout.titulo_e_descricao(limpo)

    if not titulo or not descricao:
        return await _erro("Informe o assunto e a descrição do chamado.")

    # Anexos lidos direto do multipart (form_data já lido acima). Não declaramos
    # ``UploadFile`` como parâmetro aqui porque, neste endpoint com ``@limiter.limit``
    # (slowapi embrulha a função) + ``from __future__ import annotations``, o FastAPI
    # não resolve ``list[UploadFile]`` e quebra na introspecção.
    arquivos = [f for f in form_data.getlist("arquivos") if getattr(f, "filename", "")]

    # Formulário obrigatório do RH (2026-08-10): algumas subcategorias (ver
    # `app/domain/formularios_rh.py`) exigem o FB preenchido já na ABERTURA —
    # não basta avisar e deixar concluir sem ele depois (pedido do gestor,
    # após testar sem anexo e o chamado abrir normalmente). `subs_da_categoria`
    # já foi carregado acima para validar `subcategoria_id`; reaproveita para
    # resolver o nome sem outra consulta.
    nome_subcategoria_val = (
        next(
            (s["nome"] for s in subs_da_categoria if str(s["id"]) == str(subcategoria_id)),
            None,
        )
        if subcategoria_id
        else None
    )
    formulario_obrigatorio = formulario_da_subcategoria(nome_subcategoria_val)
    if formulario_obrigatorio and not arquivos:
        return await _erro(
            f'Esta subcategoria exige o anexo do formulário "{formulario_obrigatorio.label}" '
            "preenchido — baixe o modelo, preencha e anexe-o antes de abrir o chamado."
        )

    volume_str = form_data.get("volume") or "1"
    try:
        volume_val = int(volume_str)
    except ValueError:
        volume_val = 1
    # Origem da demanda (decisão do usuário 2026-07-31, revista no mesmo dia):
    # a classificação segue a ETIQUETA "setor" do próprio chamado (a mesma
    # exibida nos cartões do Kanban — `c.setor`), não o departamento real de
    # quem abriu. `setor == "Marketing"` é demanda proativa do próprio time;
    # qualquer outra etiqueta ("RH", "Compras", "SIG", "Representantes"...) é
    # uma solicitação de outro setor. Fora do Marketing o campo não é exibido
    # em lugar nenhum, mas mantém "Solicitação" por padrão.
    origem_demanda_val = (
        "Marketing"
        if marketing.is_marketing and setor.strip().lower() == "marketing"
        else "Solicitação"
    )

    # Valida anexos ANTES de criar (barra tipos/tamanhos inválidos sem efeito colateral).
    # Dpto Químico: limite maior (100MB — laudos/fotos/vídeos de análise).
    settings_anexo = get_settings()
    max_bytes_anexo = (
        settings_anexo.anexo_max_bytes_quimico if eh_quimico else settings_anexo.anexo_max_bytes
    )
    try:
        validados = await _validar_uploads(arquivos, max_bytes=max_bytes_anexo)
    except UploadInvalido as exc:
        return await _erro(str(exc), status.HTTP_422_UNPROCESSABLE_CONTENT)

    novo = await repo.criar(
        ctx.user.claims,
        empresa_id=str(ctx.perfil["empresa_id"]),
        cliente_id=ctx.user.id,
        categoria_id=categoria_id,
        subcategoria_id=subcategoria_id or None,
        departamento_id=departamento_id,
        titulo=titulo,
        descricao=descricao,
        prioridade=prioridade,
        setor=setor,
        telefone_contato=telefone_contato,
        data_entrega=data_entrega_val,
        volume=volume_val,
        origem_demanda=origem_demanda_val,
        sem_prazo=sem_prazo_val,
        dados_formulario=dados_formulario_val,
    )

    # Commita AGORA (ver docstring de `commit_now`): sem isto, o 303 abaixo pode
    # chegar ao browser e ser seguido pelo GET de `detalhe_chamado` ANTES deste
    # INSERT estar durável — 404 falso num chamado que foi criado com sucesso
    # (bug relatado 2026-08-27, RH, autora da Controladoria). Os passos daqui
    # pra baixo (telefone, IA, notificação, observadores, anexos) já toleram
    # falha pontual sem derrubar a abertura — não precisam da mesma transação.
    await commit_now()

    # O telefone informado na abertura vira o do perfil (2026-07-29, revisto a
    # pedido do gestor): SEMPRE, não só na primeira vez. O número digitado aqui é
    # o contato atual da pessoa — se ela trocou de celular, trocou pra valer, e
    # obrigá-la a repetir a correção em "Meu perfil" só deixaria o cadastro
    # desatualizado. Só escreve quando MUDOU (evita UPDATE inútil a cada
    # abertura). O `chamados.telefone_contato` continua sendo o histórico
    # imutável daquela abertura (migration 0062) — isto aqui não reescreve
    # chamados antigos. Nunca derruba a abertura: o chamado já existe e o
    # telefone dele já está gravado.
    if telefone_contato != (ctx.perfil.get("telefone") or "").strip():
        try:
            await repo.atualizar_telefone(ctx.user.claims, telefone=telefone_contato)
        except Exception as exc:  # noqa: BLE001 — conveniência, não requisito da abertura
            log.warning("Não foi possível salvar o telefone no perfil: %s", exc)

    # Anexos da abertura viram a primeira mensagem (pública) do autor e precisam
    # estar commitados ANTES de `agendar_triagem` (corrida do BD-2026-01406:
    # a triagem roda via `create_task` em paralelo e lê `mensagens` com outra
    # conexão; se rodar antes do upload/commit, enxerga 0 anexos).
    anexos_abertura_nomes: list[str] = []
    if validados:
        try:
            anexos = await _enviar_uploads(
                request,
                validados,
                empresa_id=str(ctx.perfil["empresa_id"]),
                chamado_id=str(novo["id"]),
            )
            if anexos:
                anexos_abertura_nomes = [str(a["nome"]) for a in anexos if a.get("nome")]
                await repo.adicionar_mensagem(
                    ctx.user.claims,
                    str(novo["id"]),
                    remetente_id=ctx.user.id,
                    conteudo="",
                    anexos=anexos,
                )
                await commit_now()
        except UploadInvalido as exc:
            # Chamado já criado; não trava a abertura por falha pontual de Storage.
            log.warning("Anexo da abertura falhou (chamado %s): %s", novo["id"], exc)

    # IA: tarefas rodadas APÓS a resposta (BackgroundTasks anexada ao redirect).
    # Não bloqueiam o redirect e nunca derrubam a abertura se a IA falhar/estiver
    # off. Usa a BackgroundTasks do Starlette (via `background=`) em vez do
    # parâmetro `BackgroundTasks` do FastAPI porque, neste endpoint embrulhado
    # pelo slowapi + ``from __future__ import annotations``, o FastAPI não
    # resolve o parâmetro injetado (mesma limitação do ``UploadFile``).
    tarefa_ia = BackgroundTasks()
    dep_destino_nome = next(
        (d["nome"] for d in setores_ativos if str(d["id"]) == departamento_id), None
    )
    triagem_cobre = triagem.deve_triar(
        dep_destino_nome, get_settings(), subcategoria_nome=nome_subcategoria_val
    )
    # (1) Resumo do Químico (C2) — APOSENTADO pela F4 quando a triagem cobre o
    # departamento: o Passe B gera a pré-análise técnica (que contém o resumo e
    # mais) como nota interna. O resumo simples só roda como transição enquanto
    # a triagem do Químico não estiver habilitada nas envs (IA_TRIAGEM_ATIVA +
    # IA_TRIAGEM_DEPARTAMENTOS) — nunca os dois pipelines no mesmo evento.
    if eh_quimico and not triagem_cobre:
        tarefa_ia.add_task(
            gerar_e_salvar_resumo,
            str(novo["id"]),
            titulo,
            descricao,
            nome_categoria_val,
            dados_formulario_val,
        )
    # (2) Triagem por IA (F1 — plano_md_mestre_IA.md, Seção 2.3): disparo
    # IMEDIATO via create_task (latência p95 < 2 min — não espera o ciclo da
    # resposta como BackgroundTasks); o motor revalida tudo (kill switch,
    # status NOVO, idempotência) ao executar.
    if triagem_cobre:
        triagem.agendar_triagem(str(novo["id"]))

    # (3) Automação de acessos (Criação / Desligamento): enfileiramento automático
    tipo_automacao = dom_automacao.tipo_da_subcategoria(nome_subcategoria_val)
    if tipo_automacao and dados_formulario_val:
        try:
            await automacao_svc.enfileirar_automatico(
                {
                    "id": str(novo["id"]),
                    "codigo": novo["codigo"],
                    "subcategoria": nome_subcategoria_val,
                    "dados_formulario": dados_formulario_val,
                    "cliente_id": ctx.user.id,
                }
            )
        except Exception:
            log.exception("[AUTOMACAO] falha ao enfileirar job automático para %s", novo["codigo"])

    # Aviso por e-mail à equipe do setor de destino: até aqui a fila só
    # avisava quem já estivesse com o sino/Realtime do Workspace aberto —
    # ninguém era notificado por e-mail da entrada de um chamado NOVO na
    # fila (relatado pelo TI). Mesma lista de quem pode ser designado
    # responsável (``FilaRepo.operadores``: role OPERADOR ou ADMIN), exclui
    # o próprio autor. Caixas de grupo (ex.: ti@bondmann.com.br) são
    # filtradas por e-mail dentro de ``notificar_novo_chamado_email`` — role
    # ADMIN sozinha não identifica caixa de grupo (a maioria dos ADMIN de
    # setor é conta pessoal, não caixa compartilhada).
    equipe_destino = await repo.operadores(
        ctx.user.claims, departamento_id=departamento_id, excluir_id=ctx.user.id
    )
    equipe_destino_ids = {str(o["id"]) for o in equipe_destino}
    if equipe_destino:
        from app.notification import agendar_notificacao_novo_chamado

        await agendar_notificacao_novo_chamado(
            tarefa_ia,
            {
                "id": str(novo["id"]),
                "codigo": novo["codigo"],
                "titulo": titulo,
                "departamento_nome": dep_destino_nome,
            },
            [str(o["id"]) for o in equipe_destino],
        )

    # "Em cópia" (Fase 8): observadores escolhidos já na abertura + cópia
    # automática de Direção/Comercial quando o chamado é Registro de Ocorrência.
    observadores_manuais = [v.strip() for v in form_data.getlist("observadores") if v.strip()]
    observadores_auto: list[str] = []
    resumo_ocorrencia: list[tuple[str, str]] = []
    if eh_quimico and nome_categoria_val == CAT_OCORRENCIA:
        observadores_auto = await resolver_observadores_ocorrencia(ctx.user.id, dados_formulario_val)
        resumo_ocorrencia = montar_resumo_ocorrencia(dados_formulario_val)

    observadores_abertura: list[str] = []
    vistos_obs: set[str] = set()
    for obs_id in [*observadores_manuais, *observadores_auto]:
        if not obs_id or obs_id == str(ctx.user.id) or obs_id in vistos_obs:
            continue
        vistos_obs.add(obs_id)
        observadores_abertura.append(obs_id)

    if observadores_abertura:
        from app.notification import agendar_notificacao_observador_adicionado

        chamado_para_email = {"id": str(novo["id"]), "codigo": novo["codigo"], "titulo": titulo}
        for observador_id in observadores_abertura:
            inserido = await repo.adicionar_observador(ctx.user.claims, str(novo["id"]), observador_id)
            if inserido is not False and observador_id not in equipe_destino_ids:
                await agendar_notificacao_observador_adicionado(
                    tarefa_ia,
                    chamado_para_email,
                    observador_id,
                    ctx.perfil.get("nome"),
                    resumo_campos=resumo_ocorrencia or None,
                    nomes_anexos=anexos_abertura_nomes or None,
                )

    return RedirectResponse(
        f"/portal/chamados/{novo['id']}",
        status_code=status.HTTP_303_SEE_OTHER,
        background=tarefa_ia,
    )


@router.get("/chamados/{chamado_id}")
async def detalhe_chamado(
    request: Request,
    chamado_id: str,
    avaliar_pendente: str = "",
    excluir: str = "",
    ctx: PortalCtx = Depends(portal_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
):
    chamado = await repo.obter(ctx.user.claims, chamado_id)
    if chamado is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chamado não encontrado.")
    # Marca como "visto" pelo usuário (apaga a bolinha do sino se este era o
    # motivo dela estar acesa — ver MensagensRepo.notificacoes/marcar_notificacao_vista).
    await repo.marcar_notificacao_vista(ctx.user.claims, chamado_id)
    mensagens = await repo.mensagens(ctx.user.claims, chamado_id)
    await _assinar_anexos(request, mensagens)
    settings = get_settings()
    # "Em cópia" (Fase 8): lista de observadores + seletor pra adicionar mais um
    # (RLS já restringe: só quem enxerga o chamado consegue ver/editar a lista).
    observadores = await repo.observadores(ctx.user.claims, chamado_id)
    ja_observadores = {str(o["perfil_id"]) for o in observadores}
    autor_chamado_id = str(chamado.get("cliente_id") or "")
    usuarios_copia = [
        u
        for u in await repo.usuarios_para_copia(ctx.user.claims, excluir_id=ctx.user.id)
        if str(u["id"]) not in ja_observadores and str(u["id"]) != autor_chamado_id
    ]
    is_admin_global = ctx.perfil.get("role") == "ADMIN" and not ctx.perfil.get("departamento_id")
    eh_staff_destino = (
        ctx.perfil.get("role") in ("OPERADOR", "ADMIN")
        and bool(ctx.perfil.get("departamento_id"))
        and str(ctx.perfil.get("departamento_id")) == str(chamado.get("departamento_id") or "")
    )
    pode_remover_observador = (
        autor_chamado_id == str(ctx.user.id) or eh_staff_destino or is_admin_global
    )
    # Formulário obrigatório do RH (2026-08-10): avisa o autor que falta anexar
    # o FB da subcategoria — None quando não exige nada, ou já foi anexado.
    formulario_pendente = (
        await repo.formulario_pendente(ctx.user.claims, chamado_id)
        if chamado.get("status") != "RESOLVIDO"
        else None
    )
    regiao_autor = await obter_regiao_do_autor(str(chamado.get("cliente_id") or ""))
    return render(
        request,
        "portal/chamado_detalhe.html",
        {
            "perfil": ctx.perfil,
            "chamado": chamado,
            "regiao_autor": regiao_autor,
            "mensagens": mensagens,
            "dados_formulario": rotular_chamado(
                chamado.get("categoria"),
                chamado.get("subcategoria"),
                chamado.get("dados_formulario"),
            ),
            "formulario_pendente": formulario_pendente,
            "pode_avaliar": PortalService.pode_avaliar(chamado, ctx.user.id),
            "pode_reabrir": PortalService.pode_reabrir(chamado, ctx.user.id),
            "pode_excluir": PortalService.pode_excluir(chamado, ctx.user.id),
            "pode_responder": PortalService.pode_responder(
                chamado, ctx.user.id, observadores=observadores
            ),
            "confirmar_exclusao": bool(excluir),
            "avaliar_pendente": bool(avaliar_pendente),
            "observadores": observadores,
            "usuarios_copia": usuarios_copia,
            "pode_remover_observador": pode_remover_observador,
            # Config do Realtime no browser (Seção 6.1): anon key + JWT do usuário.
            "supabase_url": settings.supabase_url or None,
            "anon_key": settings.supabase_anon_key or None,
            "access_token": _access_token(request),
            "base_template": portal_base_template(ctx.perfil),
        },
    )


@router.post("/chamados/{chamado_id}/excluir")
async def excluir_chamado(
    request: Request,
    chamado_id: str,
    ctx: PortalCtx = Depends(portal_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    _: None = Depends(_csrf_guard),
):
    """Exclui um chamado aberto por engano pelo PRÓPRIO autor.

    Decisão do gestor (2026-08-20), revertendo parcialmente a
    `0025_chamados_delete_staff.sql` ("O funcionário NUNCA apaga"). Checagem
    explícita em Python (mesmo padrão de `reabrir_chamado` — 404/403 de
    verdade, não um redirect silencioso que pareceria sucesso mesmo sem
    apagar nada) + RLS reforçando no banco (`chamados_delete_cliente`,
    migration 0088, mesma condição de `PortalService.pode_excluir`): chamado
    já atendido só é excluído por staff/TI (`chamados_delete_staff`,
    inalterada)."""
    chamado = await repo.obter(ctx.user.claims, chamado_id)
    if chamado is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chamado não encontrado.")
    if not PortalService.pode_excluir(chamado, ctx.user.id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Só o autor pode excluir, e apenas enquanto o chamado ainda não foi atendido.",
        )
    await repo.excluir(ctx.user.claims, chamado_id)
    return RedirectResponse("/portal", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/chamados/{chamado_id}/observadores")
async def adicionar_observador(
    request: Request,
    chamado_id: str,
    background_tasks: BackgroundTasks,
    perfil_id: str = Form(""),
    ctx: PortalCtx = Depends(portal_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    _: None = Depends(_csrf_guard),
):
    perfil_id = perfil_id.strip()
    if perfil_id:
        chamado = await repo.obter(ctx.user.claims, chamado_id)
        if chamado and perfil_id != str(chamado.get("cliente_id") or ""):
            inserido = await repo.adicionar_observador(ctx.user.claims, chamado_id, perfil_id)
            if inserido is not False:
                from app.notification import agendar_notificacao_observador_adicionado

                await agendar_notificacao_observador_adicionado(
                    background_tasks, chamado, perfil_id, ctx.perfil.get("nome")
                )
    return RedirectResponse(f"/portal/chamados/{chamado_id}", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/chamados/{chamado_id}/observadores/{perfil_id}/remover")
async def remover_observador(
    request: Request,
    chamado_id: str,
    perfil_id: str,
    ctx: PortalCtx = Depends(portal_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    _: None = Depends(_csrf_guard),
):
    await repo.remover_observador(ctx.user.claims, chamado_id, perfil_id)
    return RedirectResponse(f"/portal/chamados/{chamado_id}", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/chamados/{chamado_id}/mensagens/fragmento")
async def mensagens_fragmento(
    request: Request,
    chamado_id: str,
    ctx: PortalCtx = Depends(portal_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
):
    """Fragmento da conversa (HTMX polling + refresh disparado pelo Realtime).
    Re-renderiza no servidor — RLS aplicada e signed URLs de anexo regeneradas."""
    chamado = await repo.obter(ctx.user.claims, chamado_id)
    if chamado is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chamado não encontrado.")
    # ETag/304 (Seção 2.2): se nada mudou desde o último poll, responde 304 sem
    # buscar as mensagens nem regenerar as signed URLs dos anexos — a causa do
    # chat "piscar" a cada 10s mesmo sem mensagem nova (URL assinada muda a cada
    # render, forçando o navegador a recarregar as imagens já exibidas).
    n, mx = await repo.mensagens_assinatura(ctx.user.claims, chamado_id)
    etag = f'W/"{sha256(f"{chamado_id}:{n}:{mx}".encode()).hexdigest()[:16]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304)
    mensagens = await repo.mensagens(ctx.user.claims, chamado_id)
    await _assinar_anexos(request, mensagens)
    resp = render(request, "portal/_mensagens.html", {"chamado": chamado, "mensagens": mensagens})
    resp.headers["ETag"] = etag
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@router.post("/chamados/{chamado_id}/mensagens")
async def responder_chamado(
    request: Request,
    chamado_id: str,
    background_tasks: BackgroundTasks,
    conteudo: str = Form(""),
    arquivos: list[UploadFile] = File(default=[]),
    ctx: PortalCtx = Depends(portal_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    _: None = Depends(_csrf_guard),
):
    conteudo = conteudo.strip()

    def _erro(msg: str, code: int):
        return render(
            request,
            "portal/_responder_erro.html",
            {"chamado_id": chamado_id, "erro": msg},
            status_code=code,
        )

    chamado = await repo.obter(ctx.user.claims, chamado_id)
    if chamado is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chamado não encontrado.")
    observadores = await repo.observadores(ctx.user.claims, chamado_id)
    if not PortalService.pode_responder(chamado, ctx.user.id, observadores=observadores):
        return _erro(
            "Só o autor ou usuários em cópia podem enviar mensagens.", status.HTTP_403_FORBIDDEN
        )

    try:
        anexos = await _processar_uploads(
            request,
            arquivos,
            empresa_id=str(ctx.perfil["empresa_id"]),
            chamado_id=chamado_id,
            max_bytes=get_settings().anexo_max_bytes,
        )
    except UploadInvalido as exc:
        return _erro(str(exc), status.HTTP_422_UNPROCESSABLE_CONTENT)

    # Exige conteúdo OU ao menos um anexo (não grava mensagem totalmente vazia).
    if not conteudo and not anexos:
        return _erro("Escreva uma mensagem ou anexe um arquivo.", status.HTTP_400_BAD_REQUEST)

    await repo.adicionar_mensagem(
        ctx.user.claims,
        chamado_id,
        remetente_id=ctx.user.id,
        conteudo=conteudo,
        anexos=anexos,
    )
    # Commita a resposta (e eventuais anexos) antes de `agendar_triagem`
    # disparar a `create_task` de re-triagem, evitando que a task leia o banco
    # antes do `CommitBeforeResponseRoute` concluir.
    await commit_now()

    # Buscar informações do chamado para disparar notificação por email
    chamado = await repo.obter(ctx.user.claims, chamado_id)
    if chamado:
        from app.notification import agendar_notificacao_email

        observadores = await repo.observadores(ctx.user.claims, chamado_id)
        await agendar_notificacao_email(
            background_tasks,
            chamado,
            ctx.user.id,
            conteudo or "[Arquivo anexo]",
            observadores=[str(o["perfil_id"]) for o in observadores],
            nomes_anexos=[str(a["nome"]) for a in anexos if a.get("nome")] or None,
        )
        # Re-triagem por IA (F2): resposta do AUTOR num depto habilitado reagenda
        # a triagem (disparo imediato) — o motor decide se há mesmo rodada nova
        # (última ação foi PERGUNTAS, chamado ainda NOVO/sem operador, teto).
        if str(chamado.get("cliente_id")) == str(ctx.user.id) and triagem.deve_triar(
            chamado.get("departamento"),
            get_settings(),
            subcategoria_nome=chamado.get("subcategoria"),
        ):
            triagem.agendar_triagem(chamado_id)

    return RedirectResponse(f"/portal/chamados/{chamado_id}", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/chamados/{chamado_id}/avaliacao")
async def avaliar_chamado(
    request: Request,
    chamado_id: str,
    nota: str = Form(...),
    comentario: str = Form(""),
    ctx: PortalCtx = Depends(portal_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    _: None = Depends(_csrf_guard),
):
    """Registra a avaliação 1–5 do autor.

    Com HTMX (header ``HX-Request``) devolve o fragmento atualizado; sem HTMX,
    aplica o padrão Post/Redirect/Get de volta ao detalhe do chamado.
    """
    is_htmx = request.headers.get("HX-Request") == "true"
    chamado = await repo.obter(ctx.user.claims, chamado_id)
    if chamado is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chamado não encontrado.")

    def fragmento(ctx_extra: dict, code: int = 200):
        return render(
            request,
            "portal/_avaliacao.html",
            {"chamado": chamado, **ctx_extra},
            status_code=code,
        )

    redir = RedirectResponse(
        f"/portal/chamados/{chamado_id}", status_code=status.HTTP_303_SEE_OTHER
    )

    try:
        nota_int = validar_nota(nota)
        comentario_val = validar_comentario_avaliacao(nota_int, comentario)
    except ValueError as exc:
        if is_htmx:
            return fragmento(
                {
                    "pode_avaliar": PortalService.pode_avaliar(chamado, ctx.user.id),
                    "erro": str(exc),
                },
                status.HTTP_422_UNPROCESSABLE_CONTENT,
            )
        return redir

    if not PortalService.pode_avaliar(chamado, ctx.user.id):
        if is_htmx:
            return fragmento(
                {
                    "pode_avaliar": False,
                    "erro": "Só o autor pode avaliar, e apenas após a resolução.",
                },
                status.HTTP_403_FORBIDDEN,
            )
        return redir

    atualizado = await repo.avaliar(
        ctx.user.claims, chamado_id, nota=nota_int, comentario=comentario_val
    )
    chamado = {**chamado, **(atualizado or {})}
    if is_htmx:
        return fragmento({"pode_avaliar": PortalService.pode_avaliar(chamado, ctx.user.id)})
    return redir


@router.post("/chamados/{chamado_id}/reabrir")
async def reabrir_chamado(
    request: Request,
    chamado_id: str,
    ctx: PortalCtx = Depends(portal_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    _: None = Depends(_csrf_guard),
):
    """O autor reabre um chamado RESOLVIDO quando não está satisfeito com a
    solução (0059) — volta para EM_ATENDIMENTO, libera o chat de novo e zera
    uma eventual avaliação anterior."""
    chamado = await repo.obter(ctx.user.claims, chamado_id)
    if chamado is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chamado não encontrado.")
    if not PortalService.pode_reabrir(chamado, ctx.user.id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Só o autor pode reabrir, e apenas quando o chamado está resolvido.",
        )
    await repo.reabrir(ctx.user.claims, chamado_id)
    return RedirectResponse(f"/portal/chamados/{chamado_id}", status_code=status.HTTP_303_SEE_OTHER)


def register_portal_routes(app) -> None:
    app.include_router(router)
