"""O workflow da esteira de acessos (Google ADK 2, `google.adk.workflow`).

Grafo:

    START -> receber_pedido -> montar_contexto -> interpretador (LlmAgent) -> conferir_no_diretorio
        conferir_no_diretorio --perguntar_rh--> perguntar_rh -> registrar_resposta -> montar_contexto (laço)
        conferir_no_diretorio --admissao------> aplicar_politica
        conferir_no_diretorio --desligamento--> levantar_acessos

    aplicar_politica -> provisionar_email | provisionar_github | provisionar_chat | provisionar_nuvem
                      | solicitar_aprovacao -> registrar_decisao -> provisionar_sensiveis
    (os cinco ramos) -> juntar_admissao (JoinNode) -> concluir_admissao

    levantar_acessos -> revogar_email | revogar_github | revogar_chat | revogar_nuvem
    (os quatro ramos) -> juntar_desligamento (JoinNode) -> concluir_desligamento

Só o nó `interpretador` usa o modelo. Todo o resto é código determinístico.
"""

import asyncio
import logging
import uuid
from typing import Any

from google.adk.agents.context import Context
from google.adk.events.request_input import RequestInput
from google.adk.workflow import FunctionNode, JoinNode, RetryConfig, Workflow

from esteira import conectores, diretorio, registro
from esteira.agente import PedidoExtraido, interpretador
from esteira.politica import PlanoAcessos, sem_acento, calcular_plano, escopo_revogacao, gerar_email

logger = logging.getLogger("esteira.workflow")

# Política de repetição dos nós que falam com os sistemas da Nimbus. Só falhas
# transitórias (SistemaInstavel) são repetidas; como as operações conferem o
# estado antes de escrever, repetir o nó inteiro nunca duplica um acesso.
REPETIR_SISTEMAS = RetryConfig(
    max_attempts=12,
    initial_delay=0.5,
    backoff_factor=2.0,
    max_delay=8.0,
    jitter=0.1,
    exceptions=["SistemaInstavel"],
)
REPETIR_DIRETORIO = RetryConfig(max_attempts=4, initial_delay=1.0, jitter=0.0, exceptions=["DiretorioIndisponivel"])


def _pedido_id(ctx: Context) -> str:
    return ctx.session.id


def _normalizar(texto: str) -> str:
    return sem_acento(texto.strip().casefold())


# ---------------------------------------------------------------------------
# Leitura do pedido e conversa com o RH
# ---------------------------------------------------------------------------


async def receber_pedido(ctx: Context, node_input: str) -> str:
    """Guarda o texto original do RH no estado da sessão."""
    ctx.state["texto"] = node_input
    ctx.state["conversa"] = []
    return node_input


async def montar_contexto(ctx: Context) -> str:
    """Monta a entrada do agente: pedido, respostas do RH e catálogo de cargos (via MCP)."""
    catalogo = await diretorio.listar_cargos()
    cargos = "\n".join(f"- {c['id']} ({c['nome']})" for c in catalogo["cargos"])
    niveis = ", ".join(catalogo["niveis"])
    partes = [f"Pedido do RH:\n{ctx.state['texto']}"]
    conversa = ctx.state.get("conversa", [])
    if conversa:
        trocas = "\n".join(f"- Pergunta: {t['pergunta']}\n  Resposta do RH: {t['resposta']}" for t in conversa)
        partes.append(f"Perguntas feitas ao RH e respostas, em ordem:\n{trocas}")
    partes.append(f"Cargos existentes (id e nome):\n{cargos}\nNíveis existentes: {niveis}")
    return "\n\n".join(partes)


async def conferir_no_diretorio(ctx: Context, node_input: dict) -> dict:
    """Confere no diretório (MCP) o que o agente extraiu e decide o caminho.

    Nada é aceito só porque o modelo disse: time, cargo e nível precisam existir
    no diretório, e no desligamento a pessoa precisa estar lá. Faltou ou não
    existe: o fluxo pergunta ao RH, sem criar nada.
    """
    pedido_id = _pedido_id(ctx)
    extraido = PedidoExtraido.model_validate(node_input)
    registro.registrar(pedido_id, "interpretacao_do_agente", extraido.model_dump())

    perguntas: list[str] = []
    faltando: list[str] = []
    pessoa = (extraido.pessoa or "").strip()
    parcial: dict[str, Any] = extraido.model_dump()

    if not extraido.tipo:
        faltando.append("tipo")
        perguntas.append("O pedido é de admissão ou de desligamento?")
    if not pessoa:
        faltando.append("pessoa")
        perguntas.append("Qual é o nome completo da pessoa?")

    if extraido.tipo == "admissao":
        quem = pessoa or "a pessoa"
        if pessoa and len(pessoa.split()) < 2:
            faltando.append("pessoa")
            perguntas.append(f"Qual é o nome completo de {pessoa}, com sobrenome?")

        time = None
        if not extraido.time:
            faltando.append("time")
            perguntas.append(f"Qual é o time de {quem}?")
        else:
            time = await diretorio.consultar_time(extraido.time)
            if time is None:
                times = ", ".join(t["nome"] for t in await diretorio.listar_times())
                faltando.append("time")
                perguntas.append(
                    f'O time "{extraido.time}" não existe no diretório (times: {times}). Qual é o time de {quem}?'
                )

        catalogo = await diretorio.listar_cargos()
        cargo = None
        if not extraido.cargo:
            faltando.append("cargo")
            perguntas.append(f"Qual é o cargo de {quem}?")
        else:
            procurado = _normalizar(extraido.cargo)
            cargo = next(
                (c for c in catalogo["cargos"] if procurado in (_normalizar(c["id"]), _normalizar(c["nome"]))), None
            )
            if cargo is None:
                nomes = ", ".join(c["nome"] for c in catalogo["cargos"])
                faltando.append("cargo")
                perguntas.append(f'O cargo "{extraido.cargo}" não existe no diretório (cargos: {nomes}). Qual é o cargo de {quem}?')

        nivel = None
        if not extraido.nivel:
            faltando.append("nivel")
            perguntas.append(f"Qual é o nível de {quem} ({', '.join(catalogo['niveis'])})?")
        else:
            procurado = _normalizar(extraido.nivel)
            nivel = next((n for n in catalogo["niveis"] if _normalizar(n) == procurado), None)
            if nivel is None:
                faltando.append("nivel")
                perguntas.append(
                    f'O nível "{extraido.nivel}" não existe no diretório (níveis: {", ".join(catalogo["niveis"])}). Qual é o nível de {quem}?'
                )

        if not faltando:
            pedido = {
                "tipo": "admissao",
                "pessoa": pessoa,
                "time": time["id"],
                "cargo": cargo["id"],
                "nivel": nivel,
                "email": gerar_email(pessoa),
            }
            return _aceitar(ctx, pedido_id, pedido, gestor=time["gestor"], rota="admissao")

    elif extraido.tipo == "desligamento" and pessoa:
        colaborador = await diretorio.consultar_colaborador(pessoa)
        if colaborador is None or colaborador.get("situacao") != "ativo":
            faltando.append("pessoa")
            perguntas.append(
                f'Não encontrei "{pessoa}" entre os colaboradores ativos do diretório. Qual é o nome completo ou o e-mail da pessoa?'
            )
        else:
            pedido = {"tipo": "desligamento", "pessoa": colaborador["nome"], "email": colaborador["email"]}
            return _aceitar(ctx, pedido_id, pedido, gestor=None, rota="desligamento")

    mensagem = " ".join(perguntas)
    registro.registrar(pedido_id, "dado_faltante", {"faltando": faltando, "pergunta": mensagem, "parcial": parcial})
    registro.atualizar_pedido(pedido_id, pedido={k: v for k, v in parcial.items()})
    ctx.state["ultima_pergunta"] = mensagem
    ctx.route = "perguntar_rh"
    return {"mensagem": mensagem, "faltando": faltando}


def _aceitar(ctx: Context, pedido_id: str, pedido: dict, *, gestor: dict | None, rota: str) -> dict:
    ctx.state["pedido"] = pedido
    ctx.state["gestor"] = gestor
    registro.atualizar_pedido(pedido_id, pedido=pedido)
    registro.registrar(pedido_id, "pedido_estruturado", {"pedido": pedido, "gestor_do_time": gestor})
    ctx.route = rota
    return pedido


async def perguntar_rh(node_input: dict):
    """Pausa o pedido com uma pergunta ao RH (RequestInput)."""
    mensagem = node_input["mensagem"]
    yield RequestInput(
        interrupt_id=f"dado-{uuid.uuid4().hex[:12]}",
        message=mensagem,
        payload={"tipo": "dado_faltante", "mensagem": mensagem, "faltando": node_input.get("faltando", [])},
    )


async def registrar_resposta(ctx: Context, node_input: dict) -> str:
    """Acrescenta a resposta do RH à conversa, que volta para o agente."""
    resposta = str(node_input.get("texto", "")).strip()
    conversa = list(ctx.state.get("conversa", []))
    conversa.append({"pergunta": ctx.state.get("ultima_pergunta", ""), "resposta": resposta})
    ctx.state["conversa"] = conversa
    registro.registrar(_pedido_id(ctx), "resposta_rh", conversa[-1])
    return resposta


# ---------------------------------------------------------------------------
# Admissão
# ---------------------------------------------------------------------------


async def aplicar_politica(ctx: Context, node_input: dict) -> dict:
    """Garantia 1: os acessos saem de dados/politica.json, calculados em código."""
    plano = calcular_plano(node_input["time"], node_input["nivel"])
    ctx.state["plano"] = plano.para_dict()
    registro.registrar(_pedido_id(ctx), "politica_aplicada", {"time": node_input["time"], "nivel": node_input["nivel"], **plano.para_dict()})
    return {"email": node_input["email"], "plano": plano.para_dict()}


async def provisionar_email(ctx: Context, node_input: dict) -> list[str]:
    if not node_input["plano"]["email"]:
        return []
    return await conectores.garantir_email(_pedido_id(ctx), node_input["email"])


async def provisionar_github(ctx: Context, node_input: dict) -> list[str]:
    return await conectores.garantir_github(_pedido_id(ctx), node_input["email"], node_input["plano"]["comuns"]["times_github"])


async def provisionar_chat(ctx: Context, node_input: dict) -> list[str]:
    return await conectores.garantir_chat(_pedido_id(ctx), node_input["email"], node_input["plano"]["comuns"]["canais"])


async def provisionar_nuvem(ctx: Context, node_input: dict) -> list[str]:
    return await conectores.garantir_nuvem(_pedido_id(ctx), node_input["email"], node_input["plano"]["comuns"]["papeis_nuvem"])


async def solicitar_aprovacao(ctx: Context, node_input: dict):
    """Garantia 2: acessos sensíveis esperam o gestor do time (RequestInput).

    Este ramo pausa sozinho; os quatro ramos irmãos seguem criando os acessos
    comuns. Sem acesso sensível no plano, o ramo segue sem pausa.
    """
    plano = PlanoAcessos.de_dict(node_input["plano"])
    if not plano.tem_sensiveis:
        yield {"aprovado": None}
        return
    gestor = ctx.state["gestor"]
    pedido = ctx.state["pedido"]
    sensiveis = [f"{sistema}:{item}" for sistema, bloco in (("github", "times_github"), ("chat", "canais"), ("nuvem", "papeis_nuvem")) for item in plano.sensiveis[bloco]]
    yield RequestInput(
        interrupt_id=f"aprovacao-{uuid.uuid4().hex[:12]}",
        message=f"{gestor['nome']}, você aprova os acessos sensíveis {', '.join(sensiveis)} para {pedido['pessoa']} ({pedido['email']})?",
        payload={"tipo": "aprovacao", "gestor": gestor, "pessoa": pedido["pessoa"], "acessos_sensiveis": sensiveis},
    )


async def registrar_decisao(ctx: Context, node_input: dict) -> dict:
    """Registra a decisão do gestor (ou a ausência de sensíveis) na trilha."""
    aprovado = node_input.get("aprovado")
    if aprovado is not None:
        registro.registrar(_pedido_id(ctx), "decisao_gestor", {"gestor": ctx.state.get("gestor"), "aprovado": bool(aprovado)})
    return {"aprovado": aprovado}


async def provisionar_sensiveis(ctx: Context, node_input: dict) -> list[str]:
    """Cria os sensíveis só com aprovação; recusa termina o ramo sem erro."""
    if node_input.get("aprovado") is not True:
        return []
    pedido_id = _pedido_id(ctx)
    email = ctx.state["pedido"]["email"]
    sensiveis = PlanoAcessos.de_dict(ctx.state["plano"]).sensiveis
    tarefas = []
    if sensiveis["times_github"]:
        tarefas.append(conectores.garantir_github(pedido_id, email, sensiveis["times_github"]))
    if sensiveis["canais"]:
        tarefas.append(conectores.garantir_chat(pedido_id, email, sensiveis["canais"]))
    if sensiveis["papeis_nuvem"]:
        tarefas.append(conectores.garantir_nuvem(pedido_id, email, sensiveis["papeis_nuvem"]))
    resultados = await asyncio.gather(*tarefas)
    return [item for itens in resultados for item in itens]


async def concluir_admissao(ctx: Context, node_input: dict) -> dict:
    criados = [item for itens in node_input.values() for item in (itens or [])]
    pedido_id = _pedido_id(ctx)
    registro.atualizar_pedido(pedido_id, situacao="concluido")
    registro.registrar(pedido_id, "pedido_concluido", {"tipo": "admissao", "criados": criados})
    return {"situacao": "concluido", "criados": criados}


# ---------------------------------------------------------------------------
# Desligamento
# ---------------------------------------------------------------------------


async def levantar_acessos(ctx: Context, node_input: dict) -> dict:
    """Lê o que a pessoa tem hoje nos quatro sistemas (só leituras, em paralelo).

    O escopo do GitHub e do chat é tudo o que aparece na política, inclusive
    os sensíveis; na nuvem, todas as atribuições da pessoa.
    """
    pedido_id = _pedido_id(ctx)
    email = node_input["email"]
    escopo = escopo_revogacao()
    conta, times, canais, atribuicoes = await asyncio.gather(
        conectores.ler_conta_email(pedido_id, email),
        conectores.ler_times_github(pedido_id, email, escopo["times_github"]),
        conectores.ler_canais_chat(pedido_id, email, escopo["canais"]),
        conectores.ler_atribuicoes_nuvem(pedido_id, email),
    )
    tinha = {"email": conta, "times_github": times, "canais": canais, "atribuicoes_nuvem": atribuicoes}
    registro.registrar(pedido_id, "acessos_encontrados", {"email": email, **tinha})
    return {"email": email, "escopo": escopo, "tinha": tinha}


async def revogar_email(ctx: Context, node_input: dict) -> list[str]:
    return await conectores.revogar_email(_pedido_id(ctx), node_input["email"], node_input["tinha"]["email"])


async def revogar_github(ctx: Context, node_input: dict) -> list[str]:
    return await conectores.revogar_github(
        _pedido_id(ctx), node_input["email"], node_input["escopo"]["times_github"], node_input["tinha"]["times_github"]
    )


async def revogar_chat(ctx: Context, node_input: dict) -> list[str]:
    return await conectores.revogar_chat(
        _pedido_id(ctx), node_input["email"], node_input["escopo"]["canais"], node_input["tinha"]["canais"]
    )


async def revogar_nuvem(ctx: Context, node_input: dict) -> list[str]:
    return await conectores.revogar_nuvem(_pedido_id(ctx), node_input["email"], node_input["tinha"]["atribuicoes_nuvem"])


async def concluir_desligamento(ctx: Context, node_input: dict) -> dict:
    revogados = [item for itens in node_input.values() for item in (itens or [])]
    pedido_id = _pedido_id(ctx)
    registro.atualizar_pedido(pedido_id, situacao="concluido")
    registro.registrar(pedido_id, "pedido_concluido", {"tipo": "desligamento", "revogados": revogados})
    return {"situacao": "concluido", "revogados": revogados}


# ---------------------------------------------------------------------------
# Grafo
# ---------------------------------------------------------------------------


def _no(func, *, repetir: RetryConfig | None = None) -> FunctionNode:
    return FunctionNode(func=func, retry_config=repetir)


def criar_workflow() -> Workflow:
    n_conferir = _no(conferir_no_diretorio, repetir=REPETIR_DIRETORIO)
    n_montar = _no(montar_contexto, repetir=REPETIR_DIRETORIO)
    n_perguntar = _no(perguntar_rh)
    n_resposta = _no(registrar_resposta)

    n_politica = _no(aplicar_politica)
    n_email = _no(provisionar_email, repetir=REPETIR_SISTEMAS)
    n_github = _no(provisionar_github, repetir=REPETIR_SISTEMAS)
    n_chat = _no(provisionar_chat, repetir=REPETIR_SISTEMAS)
    n_nuvem = _no(provisionar_nuvem, repetir=REPETIR_SISTEMAS)
    n_aprovacao = _no(solicitar_aprovacao)
    n_decisao = _no(registrar_decisao)
    n_sensiveis = _no(provisionar_sensiveis, repetir=REPETIR_SISTEMAS)
    n_juntar_admissao = JoinNode(name="juntar_admissao")
    n_concluir_admissao = _no(concluir_admissao)

    n_levantar = _no(levantar_acessos, repetir=REPETIR_SISTEMAS)
    n_rev_email = _no(revogar_email, repetir=REPETIR_SISTEMAS)
    n_rev_github = _no(revogar_github, repetir=REPETIR_SISTEMAS)
    n_rev_chat = _no(revogar_chat, repetir=REPETIR_SISTEMAS)
    n_rev_nuvem = _no(revogar_nuvem, repetir=REPETIR_SISTEMAS)
    n_juntar_desligamento = JoinNode(name="juntar_desligamento")
    n_concluir_desligamento = _no(concluir_desligamento)

    return Workflow(
        name="esteira_acessos",
        description="Pedido do RH em texto livre -> acessos da política, uma única vez, com aprovação do gestor.",
        edges=[
            # Leitura do pedido, com laço de perguntas ao RH.
            (
                "START",
                _no(receber_pedido),
                n_montar,
                interpretador,
                n_conferir,
                {"perguntar_rh": n_perguntar, "admissao": n_politica, "desligamento": n_levantar},
            ),
            (n_perguntar, n_resposta, n_montar),
            # Admissão: quatro sistemas em paralelo + ramo de aprovação.
            (n_politica, (n_email, n_github, n_chat, n_nuvem, n_aprovacao)),
            (n_aprovacao, n_decisao, n_sensiveis),
            ((n_email, n_github, n_chat, n_nuvem, n_sensiveis), n_juntar_admissao, n_concluir_admissao),
            # Desligamento: inventário e revogação nos quatro sistemas em paralelo.
            (n_levantar, (n_rev_email, n_rev_github, n_rev_chat, n_rev_nuvem)),
            ((n_rev_email, n_rev_github, n_rev_chat, n_rev_nuvem), n_juntar_desligamento, n_concluir_desligamento),
        ],
    )
