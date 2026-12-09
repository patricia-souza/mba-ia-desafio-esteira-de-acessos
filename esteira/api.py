"""API da esteira de acessos (contrato do enunciado), em http://localhost:8000.

Cada pedido é uma sessão do ADK (session_id = pedido_id) guardada em SQLite,
então um pedido parado numa pendência sobrevive a um reinício da API: a
resposta chega como `FunctionResponse` para o `adk_request_input` pendente e o
Runner retoma o workflow de onde ele parou.
"""

import asyncio
import logging
import uuid
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from google.adk.apps.app import App
from google.adk.runners import Runner
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.genai import types
from pydantic import BaseModel, Field

from esteira import registro
from esteira.auditoria import PEDIDO_DE_ENTRADA, AuditoriaPlugin
from esteira.config import CAMINHO_SESSOES, HOST_API, NOME_APP, PORTA_API, USUARIO
from esteira.workflow import criar_workflow

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("esteira.api")

CAMINHO_SESSOES.parent.mkdir(parents=True, exist_ok=True)
aplicacao_adk = App(name=NOME_APP, root_agent=criar_workflow(), plugins=[AuditoriaPlugin()])
sessoes = SqliteSessionService(db_path=str(CAMINHO_SESSOES))
runner = Runner(app=aplicacao_adk, session_service=sessoes)

# O avaliador abre um pedido por vez; a trava garante isso também aqui.
_execucao = asyncio.Lock()

app = FastAPI(title="Esteira de acessos da Nimbus")


class NovoPedido(BaseModel):
    texto: str = Field(min_length=1)


class Resposta(BaseModel):
    pendencia_id: str
    resposta: dict[str, Any]


# ---------------------------------------------------------------------------
# Execução do workflow
# ---------------------------------------------------------------------------


async def _pendencia_aberta(pedido_id: str) -> dict[str, Any] | None:
    """A pausa ainda sem resposta na sessão do ADK, no formato do contrato."""
    sessao = await sessoes.get_session(app_name=NOME_APP, user_id=USUARIO, session_id=pedido_id)
    if sessao is None:
        return None
    pedidos: dict[str, dict[str, Any]] = {}
    respondidos: set[str] = set()
    for evento in sessao.events:
        for parte in (evento.content.parts if evento.content else None) or []:
            if parte.function_call and parte.function_call.name == PEDIDO_DE_ENTRADA:
                pedidos[parte.function_call.id] = parte.function_call.args or {}
            if parte.function_response and parte.function_response.name == PEDIDO_DE_ENTRADA:
                respondidos.add(parte.function_response.id)
    abertos = [(i, a) for i, a in pedidos.items() if i not in respondidos]
    if not abertos:
        return None
    interrupt_id, args = abertos[-1]
    dados = args.get("payload") or {}
    pendencia = {"id": interrupt_id, "tipo": dados.get("tipo", "dado_faltante"), "mensagem": args.get("message")}
    if pendencia["tipo"] == "aprovacao":
        pendencia["gestor"] = dados.get("gestor")
        pendencia["acessos_sensiveis"] = dados.get("acessos_sensiveis", [])
    return pendencia


async def _executar(pedido_id: str, mensagem: types.Content) -> None:
    """Roda o workflow até concluir ou até parar numa pendência."""
    async with _execucao:
        erro: Exception | None = None
        try:
            async for _ in runner.run_async(user_id=USUARIO, session_id=pedido_id, new_message=mensagem):
                pass
        except Exception as e:  # noqa: BLE001 - qualquer falha vira situação "falhou"
            erro = e
            logger.exception("Pedido %s falhou", pedido_id)

        pendencia = await _pendencia_aberta(pedido_id)
        atual = registro.obter_pedido(pedido_id)
        if pendencia is not None and erro is None:
            registro.atualizar_pedido(pedido_id, situacao="aguardando_resposta", pendencia=pendencia)
        elif atual["situacao"] == "concluido" and erro is None:
            registro.atualizar_pedido(pedido_id, pendencia=None)
        else:
            registro.atualizar_pedido(pedido_id, situacao="falhou", pendencia=None)
            registro.registrar(pedido_id, "pedido_falhou", {"erro": repr(erro) if erro else "workflow terminou sem concluir"})


def _objeto(pedido_id: str) -> dict[str, Any]:
    atual = registro.obter_pedido(pedido_id)
    if atual is None:
        raise HTTPException(status_code=404, detail="pedido não encontrado")
    situacao = atual["situacao"]
    if situacao not in ("aguardando_resposta", "concluido", "falhou"):
        # "em_andamento" só existe enquanto uma chamada está rodando o workflow.
        situacao = "aguardando_resposta"
    return {
        "pedido_id": pedido_id,
        "situacao": situacao,
        "pendencia": atual["pendencia"],
        "pedido": atual["pedido"],
        "acessos": {"criados": atual["criados"], "revogados": atual["revogados"]},
    }


def _validar_resposta(pendencia: dict[str, Any], resposta: dict[str, Any]) -> dict[str, Any]:
    if pendencia["tipo"] == "aprovacao":
        if not isinstance(resposta.get("aprovado"), bool):
            raise HTTPException(status_code=422, detail='resposta de aprovação deve ser {"aprovado": true|false}')
        return {"aprovado": resposta["aprovado"]}
    texto = resposta.get("texto")
    if not isinstance(texto, str) or not texto.strip():
        raise HTTPException(status_code=422, detail='resposta de dado faltante deve ser {"texto": "..."}')
    return {"texto": texto.strip()}


# ---------------------------------------------------------------------------
# Rotas
# ---------------------------------------------------------------------------


@app.post("/pedidos", status_code=201)
async def abrir_pedido(corpo: NovoPedido) -> JSONResponse:
    pedido_id = uuid.uuid4().hex
    registro.criar_pedido(pedido_id, corpo.texto)
    await sessoes.create_session(app_name=NOME_APP, user_id=USUARIO, session_id=pedido_id)
    await _executar(pedido_id, types.Content(role="user", parts=[types.Part(text=corpo.texto)]))
    return JSONResponse(status_code=201, content=_objeto(pedido_id))


@app.post("/pedidos/{pedido_id}/respostas")
async def responder(pedido_id: str, corpo: Resposta) -> dict[str, Any]:
    atual = registro.obter_pedido(pedido_id)
    if atual is None:
        raise HTTPException(status_code=404, detail="pedido não encontrado")
    pendencia = atual["pendencia"]
    if pendencia is None or pendencia.get("id") != corpo.pendencia_id:
        raise HTTPException(status_code=409, detail="não existe pendência com esse id nesse pedido")
    resposta = _validar_resposta(pendencia, corpo.resposta)
    # Consome a pendência de forma atômica: a mesma resposta enviada de novo
    # (ou em paralelo) recebe 409 e não chega ao workflow.
    if registro.tomar_pendencia(pedido_id, corpo.pendencia_id) is None:
        raise HTTPException(status_code=409, detail="não existe pendência com esse id nesse pedido")
    mensagem = types.Content(
        role="user",
        parts=[
            types.Part(
                function_response=types.FunctionResponse(id=corpo.pendencia_id, name=PEDIDO_DE_ENTRADA, response=resposta)
            )
        ],
    )
    await _executar(pedido_id, mensagem)
    return _objeto(pedido_id)


@app.get("/pedidos/{pedido_id}")
async def consultar(pedido_id: str) -> dict[str, Any]:
    return _objeto(pedido_id)


@app.get("/pedidos/{pedido_id}/trilha")
async def consultar_trilha(pedido_id: str) -> list[dict[str, Any]]:
    if registro.obter_pedido(pedido_id) is None:
        raise HTTPException(status_code=404, detail="pedido não encontrado")
    return registro.trilha(pedido_id)


def main() -> None:
    uvicorn.run(app, host=HOST_API, port=PORTA_API)


if __name__ == "__main__":
    main()
