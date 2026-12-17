"""Workspace do Operador (Fase 4) — fila por departamento, atendimento e ações.

Área do **staff** (role OPERADOR/ADMIN). O que cada um vê é imposto pela RLS
(Seção 3.3 / migration 0010): TI vê todos os chamados; RH/Marketing veem os do
seu setor. Ações (status/prioridade/atribuição) geram `historico_chamados`; a
resposta pode ser **nota interna** (decidido no servidor). Chat em tempo real
reutiliza o mesmo fragmento/Realtime do portal (Seção 6.1).
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import JSONResponse, RedirectResponse, Response

from app.anexos import assinar_anexos, processar_uploads
from app.auth.dependencies import CurrentUser, require_role
from app.config import get_settings
from app.db import rls_request_scope
from app.domain import automacao as automacao_dom
from app.domain.formularios_dinamicos import rotular_chamado
from app.domain.marketing import (
    CAUSAS_ATRASO_MARKETING,
    chamado_marketing_com_retorno_usuario,
    demanda_marketing_atrasada,
    validar_conclusao_marketing,
)
from app.domain.periodo import periodo_invertido
from app.domain.projetos import ordenar_chamados_sla_prioridade
from app.domain.sla_visual import estado_sla
from app.repositories.automacao import AutomacaoRepo, get_automacao_repo
from app.repositories.chamados import (
    PRAZO_PROJETO_MAX_DIAS,
    PRAZO_PROJETO_MIN_DIAS,
    PRIORIDADES,
    STATUS_CHAMADO,
    ChamadosRepo,
    get_chamados_repo,
    validar_prazo_projeto,
)
from app.routes.transacao import CommitBeforeResponseRoute
from app.security.csrf import get_csrf
from app.security.uploads import UploadInvalido
from app.services import automacao as automacao_svc
from app.services.atendimento import AtendimentoService
from app.services.sap_regiao import obter_regiao_do_autor
from app.templating import render

router = APIRouter(
    prefix="/workspace", tags=["workspace"], route_class=CommitBeforeResponseRoute
)

# Whitelist server-side da troca de status = o enum inteiro do banco. Definido
# uma vez em `app/repositories/atendimento.py` (junto de quem escreve status) e
# reexportado pela fachada — as duas cópias saíam de sincronia a cada status
# novo de setor (PROJETOS/RESPOSTA_CLIENTE).
STATUS_VALIDOS = STATUS_CHAMADO

# Status oferecidos na UI (dropdown de atendimento e colunas do Kanban) variam por
# setor: "A fazer" (A_FAZER) e "Aguardando terceiros" (AGUARDANDO_TERCEIROS) são
# exclusivos do Marketing (quadro Trello com autoatendimento/validação); "Projetos"
# (PROJETOS, migration 0057) está disponível para TI e Manutenção — demandas de projeto
# ou reformas de grande porte, sem vínculo de atendimento reativo a um solicitante.
# "Última Interação do Usuário" (RESPOSTA_CLIENTE, migration 0060/0061) é exclusiva
# de TI/RH — o chamado cai ali sozinho (trigger em `mensagens`) quando a última
# mensagem pública foi de quem abriu o chamado; volta pra EM_ATENDIMENTO quando o
# setor responde. Os demais setores usam o fluxo clássico ali. STATUS_VALIDOS continua
# sendo a whitelist completa da validação server-side (o enum do banco), já
# que cada setor tem status extras próprios.
_STATUS_UI_MARKETING = ("NOVO", "A_FAZER", "EM_ATENDIMENTO", "AGUARDANDO_TERCEIROS", "AGUARDANDO", "RESOLVIDO")
_STATUS_UI_TI = ("NOVO", "PROJETOS", "EM_ATENDIMENTO", "RESPOSTA_CLIENTE", "AGUARDANDO", "RESOLVIDO")
_STATUS_UI_RH = ("NOVO", "EM_ATENDIMENTO", "RESPOSTA_CLIENTE", "AGUARDANDO", "RESOLVIDO")
_STATUS_UI_MANUTENCAO = ("NOVO", "PROJETOS", "EM_ATENDIMENTO", "AGUARDANDO", "RESOLVIDO")
_STATUS_UI_PADRAO = ("NOVO", "EM_ATENDIMENTO", "AGUARDANDO", "RESOLVIDO")


def _status_ui(departamento: str | None) -> tuple[str, ...]:
    """Status oferecidos na UI para o setor do chamado/staff (Marketing/TI/RH/Manutenção vs. clássico)."""
    if departamento == "Marketing":
        return _STATUS_UI_MARKETING
    if departamento == "TI":
        return _STATUS_UI_TI
    if departamento == "RH":
        return _STATUS_UI_RH
    if departamento in ("Manutenção", "Manutencao"):
        return _STATUS_UI_MANUTENCAO
    return _STATUS_UI_PADRAO



@dataclass(frozen=True)
class StaffCtx:
    user: CurrentUser
    perfil: dict


async def staff_context(
    user: CurrentUser = Depends(require_role("OPERADOR", "ADMIN")),
    repo: ChamadosRepo = Depends(get_chamados_repo),
):
    # Dependência yield: uma conexão RLS por request, reusada por todas as queries.
    async with rls_request_scope(user.claims):
        perfil = await repo.perfil(user.claims)
        if not perfil:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Perfil não encontrado."
            )
        yield StaffCtx(user=user, perfil=perfil)


async def _csrf_guard(request: Request) -> None:
    await get_csrf().validate(request)


def _access_token(request: Request) -> str | None:
    from app.auth.session import current_access_token

    return current_access_token(request)


# Filtros de SLA da fila → estado calculado por app.domain.sla_visual.estado_sla.
_SLA_FILTROS = {"atrasado": "danger", "risco": "warn", "no_prazo": "ok"}


def _parse_filtros(
    status: str, categoria: str, prioridade: str, operador: str, sla: str, busca: str = ""
) -> dict:
    """Normaliza os filtros da fila (status/categoria/prioridade/operador/SLA/busca)."""
    prio = (prioridade or "").strip().upper()
    sla_v = (sla or "").strip()
    return {
        "status": status if status in STATUS_VALIDOS else None,
        "categoria_id": (categoria or "").strip() or None,
        "prioridade": prio if prio in PRIORIDADES else None,
        "operador_id": (operador or "").strip() or None,
        "sla": sla_v if sla_v in _SLA_FILTROS else "",
        "busca": (busca or "").strip() or None,
    }


def _filtros_qs(f: dict) -> str:
    """Querystring que preserva os filtros ativos (para o polling do fragmento)."""
    from urllib.parse import urlencode

    pares = {}
    if f["status"]:
        pares["status"] = f["status"]
    if f["categoria_id"]:
        pares["categoria"] = f["categoria_id"]
    if f["prioridade"]:
        pares["prioridade"] = f["prioridade"]
    if f["operador_id"]:
        pares["operador"] = f["operador_id"]
    if f["sla"]:
        pares["sla"] = f["sla"]
    if f.get("busca"):
        pares["busca"] = f["busca"]
    return urlencode(pares)


def _aplicar_sla(chamados: list[dict], sla: str) -> list[dict]:
    """Filtra a lista pelo estado de SLA (calculado no domínio, não no SQL)."""
    alvo = _SLA_FILTROS.get(sla)
    if alvo is None:
        return chamados
    return [
        c for c in chamados
        if estado_sla(
            c.get("created_at"), c.get("limite_resolucao"), c.get("resolvido_em"),
            status=c.get("status"),
        ).estado == alvo
    ]


def _parse_filtros_kanban(
    categoria: str, prioridade: str, operador: str, sla: str, setor: str, data_de: str, data_ate: str,
    busca: str = "",
) -> dict:
    """Normaliza os filtros do Kanban (categoria/prioridade/operador/SLA/setor/período).

    Sem filtro de ``status``: no Kanban o status é escolhido implicitamente pela
    coluna, não por um seletor.

    Data inválida (ex.: ``2026-13-40``, digitada direto na URL) é **ignorada**,
    mas sinalizada em ``periodo_ignorado`` — antes o valor sumia em silêncio e a
    tela ficava com um campo preenchido que não correspondia ao que estava sendo
    mostrado. ``periodo_invertido`` marca início > fim, que devolve um quadro
    legitimamente vazio e por isso precisa de aviso próprio.
    """
    from datetime import date

    prio = (prioridade or "").strip().upper()
    sla_v = (sla or "").strip()
    ignorado = False

    def _data(v: str):
        nonlocal ignorado
        v = (v or "").strip()
        if not v:
            return None
        try:
            return date.fromisoformat(v)
        except ValueError:
            ignorado = True
            return None

    de, ate = _data(data_de), _data(data_ate)
    return {
        "categoria_id": (categoria or "").strip() or None,
        "prioridade": prio if prio in PRIORIDADES else None,
        "operador_id": (operador or "").strip() or None,
        "sla": sla_v if sla_v in _SLA_FILTROS else "",
        "setor": (setor or "").strip() or None,
        "data_de": de,
        "data_ate": ate,
        "data_de_raw": (data_de or "").strip(),
        "data_ate_raw": (data_ate or "").strip(),
        "periodo_ignorado": ignorado,
        "periodo_invertido": periodo_invertido(de, ate),
        "busca": (busca or "").strip() or None,
    }


async def _opcoes_filtro(ctx: StaffCtx, repo: ChamadosRepo) -> tuple[list[dict], list[dict]]:
    """Categorias e operadores do setor do staff (para os selects de filtro)."""
    dep_id = str(ctx.perfil.get("departamento_id") or "") or None
    categorias = await repo.categorias_ativas(ctx.user.claims, dep_id)
    operadores = await repo.operadores(ctx.user.claims, departamento_id=dep_id)
    return categorias, operadores


def _dep_id(ctx: StaffCtx) -> str | None:
    return str(ctx.perfil.get("departamento_id") or "") or None


async def _buscar_fila(repo: ChamadosRepo, claims: dict, dep_id: str | None, f: dict) -> list[dict]:
    chamados = await repo.fila(
        claims,
        departamento_id=dep_id,
        status=f["status"],
        categoria_id=f["categoria_id"],
        prioridade=f["prioridade"],
        operador_id=f["operador_id"],
        busca=f.get("busca"),
    )
    chamados = _aplicar_sla(chamados, f["sla"])
    for c in chamados:
        c["retorno_usuario"] = chamado_marketing_com_retorno_usuario(c)
    return chamados


# --------------------------------------------------------------------------
# Fila — Lista e Kanban
# --------------------------------------------------------------------------
@router.get("")
async def fila_lista(
    request: Request,
    status: str = "",
    categoria: str = "",
    prioridade: str = "",
    operador: str = "",
    sla: str = "",
    busca: str = "",
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
):
    # Sem fila no próprio setor (ADMIN líder de setor, ex.: Controladoria) — não
    # atende, só abre/acompanha chamados. Reforça no servidor o que a nav já
    # esconde (2026-07-21): sem isso, a URL direta ainda abriria uma fila vazia.
    # 303 literal (não `status.HTTP_303_SEE_OTHER`): o parâmetro `status` desta
    # rota (filtro de status da fila) sombreia o módulo `fastapi.status` aqui dentro.
    if not ctx.perfil.get("recebe_chamados"):
        return RedirectResponse("/portal", status_code=303)
    f = _parse_filtros(status, categoria, prioridade, operador, sla, busca)
    dep_id = _dep_id(ctx)
    chamados = await _buscar_fila(repo, ctx.user.claims, dep_id, f)
    stats = await repo.fila_stats(ctx.user.claims, departamento_id=dep_id)
    categorias, operadores = await _opcoes_filtro(ctx, repo)

    is_marketing = ctx.perfil.get("departamento") == "Marketing"
    if is_marketing:
        status_cards = [
            ("", "Total"),
            ("NOVO", "Novos"),
            ("A_FAZER", "A fazer"),
            ("EM_ATENDIMENTO", "Em andamento"),
            ("AGUARDANDO_TERCEIROS", "Aguardando terceiros"),
            ("AGUARDANDO", "Aguardando Validação"),
            ("RESOLVIDO", "Concluídos"),
        ]
    else:
        status_cards = [
            ("", "Total"),
            ("NOVO", "Novos"),
            ("EM_ATENDIMENTO", "Em atendimento"),
            ("AGUARDANDO", "Aguardando"),
            ("RESOLVIDO", "Resolvidos"),
        ]

    return render(
        request,
        "workspace/fila.html",
        {
            "perfil": ctx.perfil,
            "chamados": chamados,
            "stats": stats,
            "filtro": f["status"],
            "categorias": categorias,
            "operadores": operadores,
            "prioridades": PRIORIDADES,
            "sla_filtros": list(_SLA_FILTROS.keys()),
            "categoria_sel": f["categoria_id"] or "",
            "prioridade_sel": f["prioridade"] or "",
            "operador_sel": f["operador_id"] or "",
            "sla_sel": f["sla"],
            "busca_sel": f.get("busca") or "",
            "filtros_qs": _filtros_qs(f),
            "status_cards": status_cards,
            # `tem_filtro` nunca era passado aqui: no Jinja o nome indefinido é
            # falso silenciosamente, então o atalho "limpar filtros" da Lista
            # não aparecia nunca (no Kanban, que passa a variável, aparecia).
            # O status fica de fora de propósito — ele é escolhido pelos
            # cartões de contagem, que têm seu próprio "Total" para limpar.
            "tem_filtro": bool(
                f["categoria_id"] or f["prioridade"] or f["operador_id"]
                or f["sla"] or f.get("busca")
            ),
        },
    )


@router.get("/fila/fragmento")
async def fila_fragmento(
    request: Request,
    status: str = "",
    categoria: str = "",
    prioridade: str = "",
    operador: str = "",
    sla: str = "",
    busca: str = "",
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
):
    f = _parse_filtros(status, categoria, prioridade, operador, sla, busca)
    dep_id = _dep_id(ctx)
    # ETag/304 (Seção 2.2): consulta leve de assinatura; se nada mudou desde o
    # último poll, responde 304 sem buscar todas as linhas nem re-renderizar. Os
    # filtros entram na chave do ETag (via querystring) para não colidir entre si.
    n, mx = await repo.fila_assinatura(ctx.user.claims, departamento_id=dep_id, status=f["status"])
    etag = f'W/"{sha256(f"{_filtros_qs(f)}:{n}:{mx}".encode()).hexdigest()[:16]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304)  # 304 Not Modified
    chamados = await _buscar_fila(repo, ctx.user.claims, dep_id, f)
    resp = render(request, "workspace/_fila_linhas.html", {"chamados": chamados})
    resp.headers["ETag"] = etag
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@router.get("/kanban")
async def kanban(
    request: Request,
    categoria: str = "",
    prioridade: str = "",
    operador: str = "",
    sla: str = "",
    setor: str = "",
    data_de: str = "",
    data_ate: str = "",
    busca: str = "",
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
):
    if not ctx.perfil.get("recebe_chamados"):
        return RedirectResponse("/portal", status_code=status.HTTP_303_SEE_OTHER)
    # A_FAZER e AGUARDANDO_TERCEIROS voltam a ser exclusivos do Marketing (decisão
    # de produto 2026-07-21): os demais setores usam o fluxo clássico, sem essas
    # colunas. Os chamados legados "[Legado #...]" que estavam em A_FAZER foram
    # migrados para NOVO (migration 0048), então não somem do quadro.
    status_list = _status_ui(ctx.perfil.get("departamento"))

    f = _parse_filtros_kanban(categoria, prioridade, operador, sla, setor, data_de, data_ate, busca)
    dep_id = _dep_id(ctx)
    chamados = await repo.fila(
        ctx.user.claims,
        departamento_id=dep_id,
        categoria_id=f["categoria_id"],
        prioridade=f["prioridade"],
        operador_id=f["operador_id"],
        setor=f["setor"],
        data_de=f["data_de"],
        data_ate=f["data_ate"],
        busca=f["busca"],
        limite=500,
    )
    chamados = _aplicar_sla(chamados, f["sla"])
    # dept_bate calculado uma única vez aqui (AtendimentoService) e consumido
    # pelo Kanban via c.dept_bate — antes o template recomputava a mesma
    # fórmula por conta própria (ver histórico do item 2.2, M2).
    for c in chamados:
        c["dept_bate"] = AtendimentoService.dept_bate(c, ctx.perfil)
        c["retorno_usuario"] = chamado_marketing_com_retorno_usuario(c)
    colunas = {}
    for s in status_list:
        cards_coluna = [c for c in chamados if c["status"] == s]
        if s == "RESOLVIDO":
            # Coluna "Concluídos" foge da ordenação padrão da fila: aqui o que
            # importa é destacar quem terminou por último, não o prazo (já cumprido).
            # Mais recente concluído primeiro.
            cards_coluna.sort(key=lambda c: c.get("resolvido_em") or c.get("created_at"), reverse=True)
        else:
            cards_coluna = ordenar_chamados_sla_prioridade(cards_coluna)
        colunas[s] = cards_coluna
    # Contador do cabeçalho = nº de cartões REALMENTE na coluna, não um total
    # solto do setor (bug reportado pelo usuário 2026-08-03: "filtro de data no
    # kanban não está funcionando"). Os cartões filtravam, mas o badge vinha de
    # `fila_stats`, que não recebe filtro nenhum — o quadro mudava e os números
    # ficavam parados, então parecia que o filtro não tinha efeito. Contar a
    # partir de `colunas` acerta para TODOS os filtros de uma vez, inclusive o
    # de SLA, que é aplicado em Python (`_aplicar_sla`) e nunca poderia entrar
    # numa contagem feita no banco.
    stats = {s: len(colunas[s]) for s in status_list}
    stats["total"] = sum(stats.values())
    categorias, operadores = await _opcoes_filtro(ctx, repo)
    setores = await repo.setores_ativos(ctx.user.claims, dep_id)
    tem_filtro = any([
        f["categoria_id"], f["prioridade"], f["operador_id"], f["sla"],
        f["setor"], f["data_de_raw"], f["data_ate_raw"], f["busca"],
    ])
    return render(
        request,
        "workspace/kanban.html",
        {
            "perfil": ctx.perfil,
            "colunas": colunas,
            "stats": stats,
            "status_validos": status_list,
            "categorias": categorias,
            "operadores": operadores,
            "setores": setores,
            "prioridades": PRIORIDADES,
            "sla_filtros": list(_SLA_FILTROS.keys()),
            "categoria_sel": f["categoria_id"] or "",
            "prioridade_sel": f["prioridade"] or "",
            "operador_sel": f["operador_id"] or "",
            "sla_sel": f["sla"],
            "setor_sel": f["setor"] or "",
            "data_de_sel": f["data_de_raw"],
            "data_ate_sel": f["data_ate_raw"],
            "busca_sel": f["busca"] or "",
            "tem_filtro": tem_filtro,
            "periodo_invertido": f["periodo_invertido"],
            "periodo_ignorado": f["periodo_ignorado"],
        },
    )


# --------------------------------------------------------------------------
# Atendimento (tela individual)
# --------------------------------------------------------------------------
async def _carregar_atendimento(request, chamado_id, ctx, repo, *, origem: str = "", **extra):
    chamado = await repo.obter(ctx.user.claims, chamado_id)
    if chamado is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chamado não encontrado.")
    # Marca como "visto" pelo usuário (apaga a bolinha do sino se este era o
    # motivo dela estar acesa — ver MensagensRepo.notificacoes/marcar_notificacao_vista).
    await repo.marcar_notificacao_vista(ctx.user.claims, chamado_id)
    mensagens = await repo.mensagens(ctx.user.claims, chamado_id)
    await assinar_anexos(request, mensagens)
    # "Em cópia" (Fase 8 / 0100) — gerenciamento direto no Workspace para quem
    # já participa do chamado (staff do setor, autor, admin global ou observador).
    observadores = await repo.observadores(ctx.user.claims, chamado_id)
    perm = AtendimentoService.permissoes(chamado, ctx.perfil, ctx.user.id)
    eh_autor = perm.eh_autor
    is_admin_global = ctx.perfil.get("role") == "ADMIN" and not ctx.perfil.get("departamento_id")
    eh_observador = any(str(o.get("perfil_id")) == str(ctx.user.id) for o in observadores)
    pode_adicionar_observador = perm.dept_bate or perm.eh_autor or is_admin_global or eh_observador
    pode_remover_observador = perm.dept_bate or perm.eh_autor or is_admin_global
    ja_observadores = {str(o["perfil_id"]) for o in observadores}
    autor_chamado_id = str(chamado.get("cliente_id") or "")
    usuarios_copia = (
        [
            u
            for u in await repo.usuarios_para_copia(ctx.user.claims, excluir_id=ctx.user.id)
            if str(u["id"]) not in ja_observadores and str(u["id"]) != autor_chamado_id
        ]
        if pode_adicionar_observador
        else []
    )
    # Responsáveis atribuíveis = staff do departamento do chamado (mesmo setor),
    # exceto o próprio autor (autor nunca é o responsável pelo próprio chamado) —
    # exceto nos departamentos com autoatendimento, onde o autor entra na lista
    # normalmente.
    operadores = await repo.operadores(
        ctx.user.claims,
        departamento_id=str(chamado.get("departamento_id") or "") or None,
        excluir_id=None if perm.eh_autoatendimento else (str(chamado.get("cliente_id") or "") or None),
    )
    # Líder de setor (0028) enxerga chamados abertos pela própria equipe mesmo
    # fora da fila do seu departamento — mas só ACOMPANHA: quem atende (muda
    # status, responde) é sempre o staff do MESMO departamento do chamado, TI
    # incluído (0020 tirou o "acesso total" de atendimento do TI; o TI só ganha
    # um chamado de outro setor via repasse, que o move pra fila da TI antes).
    #
    # Regra de segregação de função (validada 2026-07-09): o chamado fica só
    # leitura para TODO mundo — inclusive para o próprio setor de destino — até
    # alguém que NÃO seja o autor "Iniciar atendimento". A partir daí, qualquer
    # pessoa do setor (exceto o autor) pode responder/alterar. O autor NUNCA
    # responde/assume como staff o próprio chamado, mesmo sendo do mesmo setor —
    # ele acompanha e responde como solicitante em "Meus chamados" (Fase 1).
    pode_reivindicar = perm.pode_reivindicar
    pode_atender = perm.pode_atender
    pode_atribuir = perm.pode_atribuir
    pode_iniciar = perm.pode_iniciar
    # Repasse de departamento é exclusivo do TI (RLS reforça); só então buscamos a lista.
    # Só entram setores que RECEBEM chamado (têm fila) — repassar para um setor sem
    # staff de atendimento não faz sentido (0027).
    departamentos = (
        await repo.departamentos_destino_ativos(ctx.user.claims) if ctx.perfil.get("is_ti") else []
    )
    # Categoria/subcategoria editáveis nas Ações (2026-07-21): mesmo catálogo
    # cacheado usado na abertura do chamado (CatalogoRepo), escopado ao
    # departamento do chamado — trocar de setor via repasse já muda o catálogo
    # disponível aqui na próxima carga da página.
    categorias_edit = await repo.categorias_ativas(
        ctx.user.claims, str(chamado.get("departamento_id") or "") or None
    )
    subcategorias_edit = (
        await repo.subcategorias_ativas(ctx.user.claims, str(chamado["categoria_id"]))
        if chamado.get("categoria_id") else []
    )
    # Triagem por IA (frente plano_md_mestre_IA.md): a última nota interna da
    # IA ganha um bloco de avaliação 1–5 ★ (KPI "notas úteis ≥ 70%", Seção
    # 10.2). Sob RLS: quem não é staff do departamento recebe None.
    ia_triagem = await repo.ia_triagem_nota(ctx.user.claims, chamado_id)
    # Combinação de chamados (0065): os duplicados que ESTE chamado absorveu, e
    # — só para quem pode atender um chamado que ainda não é duplicado — os
    # candidatos a combinar, já ordenados por semelhança com este.
    combinados = await repo.combinados(ctx.user.claims, chamado_id)
    eh_duplicado = bool(chamado.get("chamado_principal_id"))
    candidatos_combinacao = (
        await repo.candidatos_combinacao(ctx.user.claims, chamado_id)
        if pode_atender and not eh_duplicado
        else []
    )
    # Formulário obrigatório do RH (2026-08-10): algumas subcategorias só
    # deixam concluir o chamado depois de um anexo (o FB preenchido). None
    # quando a subcategoria não exige nada, ou já foi anexado.
    formulario_pendente = (
        await repo.formulario_pendente(ctx.user.claims, chamado_id)
        if chamado.get("status") != "RESOLVIDO"
        else None
    )
    settings = get_settings()
    # Automação de acessos (F2 — plano_md_mestre_automacao_acessos.md): card
    # com o estado do job e as ações do TI. Só consulta a fila quando a
    # subcategoria é automatizável (evita uma query em todo chamado). Agir
    # exige `pode_atender` (atendimento iniciado por alguém que não é o autor
    # — mesma segregação das demais ações).
    automacao_card = None
    if automacao_dom.tipo_da_subcategoria(chamado.get("subcategoria")) and chamado.get("dados_formulario"):
        jobs = await _automacao_repo(request).jobs_do_chamado(ctx.user.claims, chamado_id)
        automacao_card = automacao_svc.montar_card(
            chamado, jobs, settings, pode_agir=perm.pode_atender
        )
    regiao_autor = await obter_regiao_do_autor(str(chamado.get("cliente_id") or ""))
    ctx_render = {
        "perfil": ctx.perfil,
        "chamado": chamado,
        "regiao_autor": regiao_autor,
        "mensagens": mensagens,
        "automacao": automacao_card,
        "automacao_status_label": automacao_dom.STATUS_LABEL,
        "dados_formulario": rotular_chamado(
            chamado.get("categoria"), chamado.get("subcategoria"), chamado.get("dados_formulario")
        ),
        "operadores": operadores,
        "departamentos": departamentos,
        "categorias_edit": categorias_edit,
        "subcategorias_edit": subcategorias_edit,
        "observadores": observadores,
        "usuarios_copia": usuarios_copia,
        "pode_adicionar_observador": pode_adicionar_observador,
        "pode_remover_observador": pode_remover_observador,
        "combinados": combinados,
        "candidatos_combinacao": candidatos_combinacao,
        "eh_autor": eh_autor,
        "pode_reivindicar": pode_reivindicar,
        "pode_atender": pode_atender,
        "pode_atribuir": pode_atribuir,
        "pode_iniciar": pode_iniciar,
        # Desfazer combinação é do setor de destino, não de quem "pode atender":
        # o duplicado fica RESOLVIDO e às vezes sem operador, então nem
        # pode_atender nem pode_reivindicar descrevem quem tem direito aqui.
        "dept_bate": perm.dept_bate,
        "prioridades": PRIORIDADES,
        "status_validos": _status_ui(chamado.get("departamento")),
        # Prazo configurável da coluna "Projetos" (0066) — a faixa aceita vem do
        # backend para o `min`/`max` do input não divergir da validação.
        "prazo_projeto_min": PRAZO_PROJETO_MIN_DIAS,
        "prazo_projeto_max": PRAZO_PROJETO_MAX_DIAS,
        "supabase_url": settings.supabase_url or None,
        "anon_key": settings.supabase_anon_key or None,
        "access_token": _access_token(request),
        "origem": origem,
        "ia_triagem": ia_triagem,
        "formulario_pendente": formulario_pendente,
        "demanda_atrasada": demanda_marketing_atrasada(chamado),
        "causas_atraso_marketing": CAUSAS_ATRASO_MARKETING,
        "marketing_bloqueio_erro": extra.get("marketing_bloqueio_erro"),
    }
    ctx_render.update(extra)
    return render(request, "workspace/atendimento.html", ctx_render)


@router.get("/chamados/{chamado_id}")
async def atendimento(
    request: Request,
    chamado_id: str,
    origem: str = "",
    excluir: str = "",
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
):
    return await _carregar_atendimento(
        request, chamado_id, ctx, repo, origem=origem, confirmar_exclusao=bool(excluir)
    )


@router.get("/chamados/{chamado_id}/mensagens/fragmento")
async def mensagens_fragmento(
    request: Request,
    chamado_id: str,
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
):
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
    await assinar_anexos(request, mensagens)
    resp = render(request, "portal/_mensagens.html", {"chamado": chamado, "mensagens": mensagens})
    resp.headers["ETag"] = etag
    resp.headers["Cache-Control"] = "no-cache"
    return resp


def _automacao_repo(request: Request) -> AutomacaoRepo:
    """Repositório da fila de automação honrando `dependency_overrides` (os
    testes trocam por um fake) sem exigir `Depends` em todos os callers de
    `_carregar_atendimento` (re-renders de erro chamam direto)."""
    fabrica = request.app.dependency_overrides.get(get_automacao_repo, get_automacao_repo)
    return fabrica()


@router.post("/chamados/{chamado_id}/automacao/executar")
async def automacao_executar(
    request: Request,
    chamado_id: str,
    modo: str = Form("real"),  # real | simulacao | reexecutar
    origem: str = "",
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    automacao_repo: AutomacaoRepo = Depends(get_automacao_repo),
    _: None = Depends(_csrf_guard),
):
    """Gate humano (D2): o TI aprova a execução da automação de acessos para
    este chamado — o job nasce NA_FILA e o worker o pega quando `executar_apos`
    vencer. `simulacao` = dry-run (roda já, nada é alterado nos sistemas);
    `reexecutar` = novo job só com as etapas pendentes do anterior."""
    chamado = await repo.obter(ctx.user.claims, chamado_id)
    if chamado is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chamado não encontrado.")
    perm = AtendimentoService.permissoes(chamado, ctx.perfil, ctx.user.id)
    if not perm.pode_atender:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sem permissão para executar a automação.")
    modo = (modo or "real").strip().lower()
    try:
        await automacao_svc.aprovar(
            automacao_repo, ctx.user.claims, chamado,
            aprovado_por=ctx.user.id,
            dry_run=(modo == "simulacao"),
            reexecutar=(modo == "reexecutar"),
        )
    except automacao_svc.AprovacaoInvalida as exc:
        return await _carregar_atendimento(
            request, chamado_id, ctx, repo, origem=origem, automacao_erro=str(exc)
        )
    return _voltar(chamado_id, origem)


@router.post("/chamados/{chamado_id}/automacao/{job_id}/cancelar")
async def automacao_cancelar(
    request: Request,
    chamado_id: str,
    job_id: str,
    origem: str = "",
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    automacao_repo: AutomacaoRepo = Depends(get_automacao_repo),
    _: None = Depends(_csrf_guard),
):
    """Cancela um job ainda NA_FILA (RLS só permite essa transição ao staff do
    departamento do chamado)."""
    chamado = await repo.obter(ctx.user.claims, chamado_id)
    if chamado is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chamado não encontrado.")
    perm = AtendimentoService.permissoes(chamado, ctx.perfil, ctx.user.id)
    if not perm.pode_atender:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sem permissão para cancelar a automação.")
    ok = await automacao_repo.cancelar_job(ctx.user.claims, chamado_id, job_id, ctx.user.id)
    if not ok:
        return await _carregar_atendimento(
            request, chamado_id, ctx, repo, origem=origem,
            automacao_erro="A execução não está mais na fila (já começou ou terminou).",
        )
    return _voltar(chamado_id, origem)


def _voltar(chamado_id: str, origem: str = "") -> RedirectResponse:
    qs = f"?origem={origem}" if origem else ""
    return RedirectResponse(
        f"/workspace/chamados/{chamado_id}{qs}", status_code=status.HTTP_303_SEE_OTHER
    )


# --------------------------------------------------------------------------
# Ações rápidas (cada uma registra em historico_chamados)
# --------------------------------------------------------------------------
@router.post("/chamados/{chamado_id}/status")
async def mudar_status(
    request: Request,
    chamado_id: str,
    novo_status: str = Form(...),
    causa_atraso: str = Form(""),
    especificacao_atraso: str = Form(""),
    origem: str = "",
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    _: None = Depends(_csrf_guard),
):
    """Troca de status (form da tela de detalhe e drag do Kanban).

    Saindo de ``NOVO``/``A_FAZER`` pra QUALQUER outro status, isso é o "iniciar
    atendimento" — atribui o operador (com a mesma segregação de
    função/exceção do Marketing) em vez de só mudar o rótulo da coluna; sem essa
    atribuição o chamado "andava" no Kanban mas ninguém ficava responsável por
    ele (bug real: arrastar direto de "A Fazer" pra "Aguardando", pulando "Em
    andamento", deixava passar — BOND-2026-00035/00038). Se o chamado já tinha
    operador (só mudando de coluna, ex.: devolvido de "Aguardando"),
    ``iniciar_atendimento`` é um no-op e cai no fallback de troca simples.
    """
    resultado: dict | None = None
    bloqueio = None
    marketing_bloqueio = None
    if novo_status in STATUS_VALIDOS:
        # Concluir (RESOLVIDO) exige o formulário do RH anexado, quando a
        # subcategoria do chamado exigir um (2026-08-10, app/domain/formularios_rh.py).
        if novo_status == "RESOLVIDO":
            bloqueio = await repo.formulario_pendente(ctx.user.claims, chamado_id)
            if bloqueio is None:
                chamado = await repo.obter(ctx.user.claims, chamado_id)
                if chamado:
                    marketing_bloqueio = validar_conclusao_marketing(
                        chamado, causa_atraso=causa_atraso.strip() or None
                    )
                    if not marketing_bloqueio and causa_atraso.strip() and chamado.get("departamento") == "Marketing":
                        await repo.salvar_marketing_meta(
                            ctx.user.claims,
                            chamado_id,
                            volume=chamado.get("volume") or 1,
                            origem_demanda=chamado.get("origem_demanda") or "Solicitação",
                            causa_atraso=causa_atraso.strip() or None,
                            especificacao_atraso=especificacao_atraso.strip() or None,
                        )
        if bloqueio is None and marketing_bloqueio is None:
            if novo_status not in ("NOVO", "A_FAZER"):
                resultado = await repo.iniciar_atendimento(
                    ctx.user.claims, chamado_id, operador_id=ctx.user.id, novo_status=novo_status
                )
            if resultado is None:
                resultado = await repo.alterar_status(ctx.user.claims, chamado_id, novo_status)

    # O drag do Kanban chama via fetch (header X-Kanban-Drag) e precisa saber se
    # a mudança realmente aconteceu para poder desfazer o arraste na tela; o
    # form clássico da tela de detalhe continua recebendo o redirect de sempre.
    if request.headers.get("X-Kanban-Drag"):
        if bloqueio is not None:
            return JSONResponse({
                "ok": False,
                "erro": f'Anexe o formulário "{bloqueio.label}" preenchido antes de concluir este chamado.',
            })
        if marketing_bloqueio is not None:
            return JSONResponse({
                "ok": False,
                "erro": "Demanda em atraso: para concluí-la, é obrigatório preencher a causa do atraso na tela de atendimento.",
            })
        return JSONResponse({"ok": resultado is not None})
    if bloqueio is not None or marketing_bloqueio is not None:
        return await _carregar_atendimento(
            request, chamado_id, ctx, repo, origem=origem, marketing_bloqueio_erro=marketing_bloqueio
        )
    return _voltar(chamado_id, origem)


@router.post("/chamados/{chamado_id}/marketing-meta")
async def salvar_marketing_meta(
    request: Request,
    chamado_id: str,
    volume: int = Form(...),
    origem_demanda: str = Form(...),
    causa_atraso: str = Form(""),
    especificacao_atraso: str = Form(""),
    origem: str = "",
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    _: None = Depends(_csrf_guard),
):
    await repo.salvar_marketing_meta(
        ctx.user.claims,
        chamado_id,
        volume=volume,
        origem_demanda=origem_demanda,
        causa_atraso=causa_atraso.strip() or None,
        especificacao_atraso=especificacao_atraso.strip() or None,
    )
    return _voltar(chamado_id, origem)


@router.post("/chamados/{chamado_id}/ia/avaliacao")
async def avaliar_triagem_ia(
    request: Request,
    chamado_id: str,
    nota: int = Form(...),
    triagem_id: int = Form(...),
    origem: str = "",
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    _: None = Depends(_csrf_guard),
):
    """Avaliação 1–5 ★ da pré-análise da IA pelo staff (plano IA, Seção 10.2).

    O escopo é provado no repositório: a triagem precisa estar visível sob a
    RLS do avaliador (staff do departamento do chamado). Reavaliar sobrescreve.
    """
    if not 1 <= nota <= 5:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Nota deve ser de 1 a 5."
        )
    ok = await repo.avaliar_ia_triagem(
        ctx.user.claims, chamado_id, triagem_id=triagem_id, nota=nota, avaliador_id=ctx.user.id
    )
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Triagem não encontrada."
        )
    return _voltar(chamado_id, origem)


@router.post("/chamados/{chamado_id}/prioridade")
async def mudar_prioridade(
    request: Request,
    chamado_id: str,
    nova_prioridade: str = Form(...),
    origem: str = "",
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    _: None = Depends(_csrf_guard),
):
    if nova_prioridade in PRIORIDADES:
        await repo.alterar_prioridade(ctx.user.claims, chamado_id, nova_prioridade)
    return _voltar(chamado_id, origem)


@router.post("/chamados/{chamado_id}/prazo-projeto")
async def definir_prazo_projeto(
    request: Request,
    chamado_id: str,
    dias: str = Form(""),
    origem: str = "",
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    _: None = Depends(_csrf_guard),
):
    """Prazo da coluna "Projetos" definido pelo operador (migration 0066).

    Cada projeto tem um escopo diferente — dois meses, 70 dias, quatro meses —,
    então o mês fixo da `0064` virou um número por chamado. Campo vazio devolve
    o chamado ao padrão do setor (`planos_sla.projeto_dias`, editável em
    `/admin/gestao`). Quem recalcula o `limite_resolucao` é o trigger, a partir
    da data de ENTRADA na coluna: mudar os dias ajusta a data final sem
    recomeçar a contagem de hoje.

    Erro de faixa volta na própria tela (mesmo padrão do composer), não como
    422 cru — o valor é digitado à mão."""
    try:
        prazo = validar_prazo_projeto(dias)
    except ValueError as exc:
        return await _carregar_atendimento(
            request, chamado_id, ctx, repo, origem=origem, erro_prazo_projeto=str(exc)
        )
    await repo.definir_prazo_projeto(ctx.user.claims, chamado_id, prazo)
    return _voltar(chamado_id, origem)


@router.get("/chamados/{chamado_id}/subcategorias")
async def subcategorias_edit_fragmento(
    request: Request,
    chamado_id: str,
    categoria_id: str = "",
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
):
    """Cascade da edição de Categoria/Subcategoria nas Ações (recarrega ao
    trocar a categoria). ``chamado_id`` não entra na consulta — mantido na URL
    só por consistência com o resto das rotas de ação do chamado."""
    categoria_id = categoria_id.strip()
    subs = await repo.subcategorias_ativas(ctx.user.claims, categoria_id) if categoria_id else []
    return render(
        request, "workspace/_subcategoria_edit_options.html",
        {"subcategorias": subs, "subcategoria_sel": ""},
    )


@router.post("/chamados/{chamado_id}/categoria")
async def alterar_categoria(
    request: Request,
    chamado_id: str,
    categoria_id: str = Form(""),
    subcategoria_id: str = Form(""),
    origem: str = "",
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    _: None = Depends(_csrf_guard),
):
    """Corrige a categorização de um chamado já aberto (staff no escopo) —
    defesa em profundidade: revalida o par categoria/departamento e categoria/
    subcategoria no servidor, mesma regra da abertura (não confia só no que o
    select mandou)."""
    categoria_id = categoria_id.strip()
    subcategoria_id = subcategoria_id.strip()
    chamado = await repo.obter(ctx.user.claims, chamado_id)
    if chamado is not None:
        dep_id = str(chamado.get("departamento_id") or "")
        categoria_ok = bool(categoria_id) and await repo.categoria_valida(
            ctx.user.claims, categoria_id=categoria_id, departamento_id=dep_id
        )
        if not categoria_ok:
            # Categoria inválida/ausente: a subcategoria fica órfã sem ela —
            # limpa as duas (não dá pra revalidar subcategoria contra nada).
            categoria_id = ""
            subcategoria_id = ""
        elif subcategoria_id and not await repo.subcategoria_valida(
            ctx.user.claims, categoria_id=categoria_id, subcategoria_id=subcategoria_id
        ):
            subcategoria_id = ""
        await repo.alterar_categoria(
            ctx.user.claims, chamado_id,
            categoria_id=categoria_id or None, subcategoria_id=subcategoria_id or None,
        )
    return _voltar(chamado_id, origem)


@router.post("/chamados/{chamado_id}/atribuir")
async def atribuir(
    request: Request,
    chamado_id: str,
    operador_id: str = Form(""),
    origem: str = "",
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    _: None = Depends(_csrf_guard),
):
    await repo.atribuir(ctx.user.claims, chamado_id, operador_id.strip() or None)
    return _voltar(chamado_id, origem)


@router.post("/chamados/{chamado_id}/iniciar")
async def iniciar_atendimento(
    request: Request,
    chamado_id: str,
    origem: str = "",
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    _: None = Depends(_csrf_guard),
):
    """Botão "Iniciar atendimento": NOVO→EM_ATENDIMENTO e assume o chamado."""
    await repo.iniciar_atendimento(ctx.user.claims, chamado_id, operador_id=ctx.user.id)
    return _voltar(chamado_id, origem)


@router.post("/chamados/{chamado_id}/transferir")
async def transferir(
    request: Request,
    chamado_id: str,
    departamento_id: str = Form(""),
    origem: str = "",
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    _: None = Depends(_csrf_guard),
):
    """Repassa o chamado para outro departamento. Só o TI consegue (a RLS bloqueia
    os demais); o gate de UI evita mostrar a opção para quem não é TI."""
    departamento_id = departamento_id.strip()
    if departamento_id and ctx.perfil.get("is_ti"):
        await repo.transferir(ctx.user.claims, chamado_id, departamento_id=departamento_id)
    return _voltar(chamado_id, origem)


# --------------------------------------------------------------------------
# Combinação de chamados duplicados (migration 0065)
# --------------------------------------------------------------------------
@router.get("/chamados/{chamado_id}/combinar/candidatos")
async def combinar_candidatos(
    request: Request,
    chamado_id: str,
    busca: str = "",
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
):
    """Lista de candidatos a combinar (fragmento HTMX do campo de busca).

    Sem filtro digitado a lista já vem ordenada por semelhança com este chamado
    (FTS) — é o caminho normal de uso: o operador abre o chamado do incidente e
    os repetidos estão ali, sem procurar.
    """
    candidatos = await repo.candidatos_combinacao(
        ctx.user.claims, chamado_id, busca=busca.strip() or None
    )
    return render(
        request, "workspace/_combinar_candidatos.html", {"candidatos_combinacao": candidatos}
    )


@router.post("/chamados/{chamado_id}/combinar")
async def combinar(
    request: Request,
    chamado_id: str,
    duplicados: list[str] = Form(default=[]),
    origem: str = "",
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    _: None = Depends(_csrf_guard),
):
    """Combina os chamados marcados NESTE (que passa a ser o principal).

    Um a um, cada um no seu SAVEPOINT (ver ``AtendimentoRepo.combinar``): se o
    3º de 5 for recusado (outro setor, já combinado, sem permissão), os outros 4
    continuam valendo e o operador vê exatamente qual falhou — em vez de perder
    a seleção inteira.
    """
    alvos = {d.strip() for d in duplicados if d.strip()}
    combinados_ok: list[str] = []
    erros: list[str] = []
    for duplicado_id in alvos:
        resultado = await repo.combinar(
            ctx.user.claims, principal_id=chamado_id, duplicado_id=duplicado_id
        )
        if resultado.get("ok"):
            combinados_ok.append(resultado.get("codigo") or "")
        else:
            erros.append(resultado.get("erro") or "Não foi possível combinar o chamado.")

    if erros:
        # Sem redirect: a mensagem de erro precisa chegar à tela, e a única via
        # de "flash" deste projeto é o próprio re-render (mesmo padrão de
        # `erro_composer` em `responder`).
        return await _carregar_atendimento(
            request, chamado_id, ctx, repo, origem=origem,
            erro_combinacao=" ".join(erros),
            aviso_combinacao=(
                f"{len(combinados_ok)} chamado(s) combinado(s): {', '.join(combinados_ok)}."
                if combinados_ok else ""
            ),
        )
    return _voltar(chamado_id, origem)


@router.post("/chamados/{chamado_id}/descombinar")
async def descombinar(
    request: Request,
    chamado_id: str,
    origem: str = "",
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    _: None = Depends(_csrf_guard),
):
    """Desfaz a combinação: o chamado volta a ser independente, no status que
    tinha antes. Escopo pela RLS (staff do setor de destino)."""
    await repo.desfazer_combinacao(ctx.user.claims, chamado_id)
    return _voltar(chamado_id, origem)


@router.post("/chamados/{chamado_id}/mensagens")
async def responder(
    request: Request,
    chamado_id: str,
    background_tasks: BackgroundTasks,
    conteudo: str = Form(""),
    is_interna: str = Form(""),
    arquivos: list[UploadFile] = File(default=[]),
    origem: str = "",
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    _: None = Depends(_csrf_guard),
):
    conteudo = conteudo.strip()
    interna = is_interna in ("1", "true", "on", "True")

    # Anexos validados server-side (10MB, allow-list, magic bytes) e enviados ao
    # Storage privado antes de gravar a mensagem (Seção 3.9). Falha → re-render.
    try:
        anexos = await processar_uploads(
            request,
            arquivos,
            empresa_id=str(ctx.perfil["empresa_id"]),
            chamado_id=chamado_id,
            max_bytes=get_settings().anexo_max_bytes,
        )
    except UploadInvalido as exc:
        return await _carregar_atendimento(
            request, chamado_id, ctx, repo, erro_composer=str(exc), origem=origem
        )

    if conteudo or anexos:
        await repo.responder_staff(
            ctx.user.claims, chamado_id, conteudo=conteudo, is_interna=interna, anexos=anexos
        )
        if not interna:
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
    return _voltar(chamado_id, origem)


@router.post("/chamados/{chamado_id}/observadores")
async def adicionar_observador(
    request: Request,
    chamado_id: str,
    background_tasks: BackgroundTasks,
    perfil_id: str = Form(""),
    origem: str = "",
    ctx: StaffCtx = Depends(staff_context),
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
    return _voltar(chamado_id, origem)


@router.post("/chamados/{chamado_id}/observadores/{perfil_id}/remover")
async def remover_observador(
    request: Request,
    chamado_id: str,
    perfil_id: str,
    origem: str = "",
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    _: None = Depends(_csrf_guard),
):
    await repo.remover_observador(ctx.user.claims, chamado_id, perfil_id)
    return _voltar(chamado_id, origem)


@router.post("/chamados/{chamado_id}/encerrar")
async def encerrar(
    request: Request,
    chamado_id: str,
    background_tasks: BackgroundTasks,
    resolucao: str = Form(""),
    causa_atraso: str = Form(""),
    especificacao_atraso: str = Form(""),
    origem: str = "",
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    _: None = Depends(_csrf_guard),
):
    """Encerra o chamado (→ RESOLVIDO). A **nota de solução** (opcional) vira uma
    mensagem **pública** — visível ao solicitante, que então pode avaliar. Ação
    de staff no escopo (RLS); as duas escritas rodam na mesma transação do request.

    Bloqueada se a subcategoria exigir um formulário do RH ainda não anexado
    (2026-08-10, app/domain/formularios_rh.py) — reexibe a tela com o aviso.
    Também bloqueada se for demanda de Marketing em atraso sem causa preenchida."""
    if await repo.formulario_pendente(ctx.user.claims, chamado_id) is not None:
        return await _carregar_atendimento(request, chamado_id, ctx, repo, origem=origem)

    chamado = await repo.obter(ctx.user.claims, chamado_id)
    if chamado is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chamado não encontrado.")

    marketing_bloqueio = validar_conclusao_marketing(
        chamado, causa_atraso=causa_atraso.strip() or None
    )
    if marketing_bloqueio is not None:
        return await _carregar_atendimento(
            request, chamado_id, ctx, repo, origem=origem, marketing_bloqueio_erro=marketing_bloqueio
        )

    if chamado.get("departamento") == "Marketing" and causa_atraso.strip():
        await repo.salvar_marketing_meta(
            ctx.user.claims,
            chamado_id,
            volume=chamado.get("volume") or 1,
            origem_demanda=chamado.get("origem_demanda") or "Solicitação",
            causa_atraso=causa_atraso.strip() or None,
            especificacao_atraso=especificacao_atraso.strip() or None,
        )

    resolucao = resolucao.strip()
    if resolucao:
        await repo.responder_staff(
            ctx.user.claims, chamado_id, conteudo=resolucao, is_interna=False
        )
        from app.notification import agendar_notificacao_email
        observadores = await repo.observadores(ctx.user.claims, chamado_id)
        await agendar_notificacao_email(
            background_tasks, chamado, ctx.user.id, resolucao,
            observadores=[str(o["perfil_id"]) for o in observadores],
        )
    await repo.alterar_status(ctx.user.claims, chamado_id, "RESOLVIDO")
    return _voltar(chamado_id, origem)


@router.post("/chamados/{chamado_id}/excluir")
async def excluir(
    request: Request,
    chamado_id: str,
    origem: str = "",
    ctx: StaffCtx = Depends(staff_context),
    repo: ChamadosRepo = Depends(get_chamados_repo),
    _: None = Depends(_csrf_guard),
):
    """Exclui um chamado aberto por engano. Escopo restrito pela RLS
    (`chamados_delete_staff`): TI apaga qualquer um; RH/Marketing só do
    próprio setor. Sem confirmação adicional aqui — a UI já exige duas
    etapas antes de chamar esta rota."""
    await repo.excluir(ctx.user.claims, chamado_id)
    destino = "/workspace/kanban" if origem == "kanban" else "/workspace"
    return RedirectResponse(destino, status_code=status.HTTP_303_SEE_OTHER)


def register_workspace_routes(app) -> None:
    app.include_router(router)
