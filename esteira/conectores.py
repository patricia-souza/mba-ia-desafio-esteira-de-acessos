"""Garantia 3: cada acesso acontece uma vez só, mesmo com os sistemas falhando.

Cada operação aqui é idempotente por construção, no padrão "confere e só então
escreve": antes de toda escrita, inclusive numa retentativa, o estado atual do
sistema é lido e a escrita só sai se o acesso ainda não existir (ou, na
revogação, se ainda existir). Assim, uma chamada que gravou e respondeu erro
(`grava_e_falha`) não é repetida às cegas: a retentativa enxerga o efeito e
segue adiante. Além disso:

- e-mail: `409` na criação e `404` na remoção contam como sucesso;
- GitHub: `PUT`/`DELETE` já são idempotentes;
- chat: toda inclusão leva `Idempotency-Key` estável (pedido, canal, e-mail);
- nuvem: sem chave de idempotência, a leitura prévia é a única proteção, e por
  isso ela é feita a cada tentativa.

Falhas transitórias (5xx, timeout, conexão) levantam `SistemaInstavel`, que a
política de repetição dos nós do workflow trata (ver `workflow.py`). Respostas
inesperadas levantam `SistemaRecusou`, que não é repetida.

Toda chamada, de leitura ou de escrita, vai para a trilha de auditoria.
"""

import logging
from typing import Any
from urllib.parse import quote

import httpx

from esteira import registro
from esteira.config import URL_SISTEMAS

logger = logging.getLogger("esteira.conectores")

TIMEOUT = httpx.Timeout(60.0, connect=5.0)


class SistemaInstavel(RuntimeError):
    """Falha transitória: o sistema não respondeu ou respondeu 5xx. Pode repetir."""


class SistemaRecusou(RuntimeError):
    """Resposta inesperada que não melhora com repetição."""


def _p(valor: str) -> str:
    return quote(valor, safe="@")


async def _chamar(
    pedido_id: str,
    sistema: str,
    operacao: str,
    metodo: str,
    caminho: str,
    *,
    esperados: dict[int, str],
    json: Any = None,
    params: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    """Faz uma chamada, registra na trilha e traduz o status em resultado.

    `esperados` mapeia os status aceitos para o nome do resultado na trilha.
    """
    detalhe: dict[str, Any] = {"sistema": sistema, "operacao": operacao, "metodo": metodo, "caminho": caminho}
    if json is not None:
        detalhe["corpo"] = json
    if params:
        detalhe["params"] = params
    if headers:
        detalhe["headers"] = headers
    try:
        async with httpx.AsyncClient(base_url=URL_SISTEMAS, timeout=TIMEOUT) as cliente:
            resposta = await cliente.request(metodo, caminho, json=json, params=params, headers=headers)
    except httpx.HTTPError as erro:
        registro.registrar(pedido_id, "chamada_sistema", {**detalhe, "status": None, "resultado": "erro_transporte", "erro": str(erro)})
        raise SistemaInstavel(f"{sistema} {metodo} {caminho}: {erro}") from erro

    status = resposta.status_code
    if status in esperados:
        resultado = esperados[status]
    elif status >= 500:
        resultado = "falha_transitoria"
    else:
        resultado = "recusado"
    registro.registrar(pedido_id, "chamada_sistema", {**detalhe, "status": status, "resultado": resultado})
    logger.info("%s %s %s -> %s (%s)", sistema, metodo, caminho, status, resultado)
    if resultado == "falha_transitoria":
        raise SistemaInstavel(f"{sistema} {metodo} {caminho} respondeu {status}")
    if resultado == "recusado":
        raise SistemaRecusou(f"{sistema} {metodo} {caminho} respondeu {status}: {resposta.text}")
    return resposta


# Leituras


async def ler_conta_email(pedido_id: str, email: str) -> bool:
    r = await _chamar(pedido_id, "email", "listar_contas", "GET", "/email/contas", esperados={200: "consulta"})
    return email in r.json()["contas"]


async def ler_times_github(pedido_id: str, email: str, times: list[str]) -> list[str]:
    encontrados = []
    for time in times:
        r = await _chamar(
            pedido_id, "github", "listar_membros", "GET", f"/github/times/{_p(time)}/membros", esperados={200: "consulta"}
        )
        if email in r.json()["membros"]:
            encontrados.append(time)
    return encontrados


async def ler_canais_chat(pedido_id: str, email: str, canais: list[str]) -> list[str]:
    encontrados = []
    for canal in canais:
        r = await _chamar(
            pedido_id, "chat", "listar_membros", "GET", f"/chat/canais/{_p(canal)}/membros", esperados={200: "consulta"}
        )
        if any(reg["email"] == email for reg in r.json()["registros"]):
            encontrados.append(canal)
    return encontrados


async def ler_atribuicoes_nuvem(pedido_id: str, email: str) -> list[dict[str, Any]]:
    r = await _chamar(
        pedido_id, "nuvem", "listar_atribuicoes", "GET", "/nuvem/papeis", params={"email": email}, esperados={200: "consulta"}
    )
    return [a for a in r.json()["atribuicoes"] if a["email"] == email]


# Admissão: garantir que o acesso existe (cria só o que falta)


async def garantir_email(pedido_id: str, email: str) -> list[str]:
    if not await ler_conta_email(pedido_id, email):
        await _chamar(
            pedido_id, "email", "criar_conta", "POST", "/email/contas",
            json={"email": email}, esperados={201: "criado", 409: "ja_existia"},
        )
    item = f"email:{email}"
    registro.adicionar_acesso(pedido_id, "criados", item)
    return [item]


async def garantir_github(pedido_id: str, email: str, times: list[str]) -> list[str]:
    itens = []
    ja_membro = set(await ler_times_github(pedido_id, email, times))
    for time in times:
        if time not in ja_membro:
            await _chamar(
                pedido_id, "github", "adicionar_membro", "PUT", f"/github/times/{_p(time)}/membros/{_p(email)}",
                esperados={200: "criado"},
            )
        item = f"github:{time}"
        registro.adicionar_acesso(pedido_id, "criados", item)
        itens.append(item)
    return itens


async def garantir_chat(pedido_id: str, email: str, canais: list[str]) -> list[str]:
    itens = []
    ja_membro = set(await ler_canais_chat(pedido_id, email, canais))
    for canal in canais:
        if canal not in ja_membro:
            await _chamar(
                pedido_id, "chat", "adicionar_membro", "POST", f"/chat/canais/{_p(canal)}/membros",
                json={"email": email},
                headers={"Idempotency-Key": f"{pedido_id}:{canal}:{email}"},
                esperados={201: "criado", 200: "ja_existia"},
            )
        item = f"chat:{canal}"
        registro.adicionar_acesso(pedido_id, "criados", item)
        itens.append(item)
    return itens


async def garantir_nuvem(pedido_id: str, email: str, papeis: list[str]) -> list[str]:
    itens = []
    for papel in papeis:
        # Releitura antes de cada papel: se uma tentativa anterior gravou e
        # respondeu erro, a atribuição já aparece aqui e não é criada de novo.
        atuais = {a["papel"] for a in await ler_atribuicoes_nuvem(pedido_id, email)}
        if papel not in atuais:
            await _chamar(
                pedido_id, "nuvem", "atribuir_papel", "POST", "/nuvem/papeis",
                json={"email": email, "papel": papel}, esperados={201: "criado"},
            )
        item = f"nuvem:{papel}"
        registro.adicionar_acesso(pedido_id, "criados", item)
        itens.append(item)
    return itens


# Desligamento: garantir que o acesso não existe (remove só o que sobrou)


async def revogar_email(pedido_id: str, email: str, tinha: bool) -> list[str]:
    if await ler_conta_email(pedido_id, email):
        await _chamar(
            pedido_id, "email", "remover_conta", "DELETE", f"/email/contas/{_p(email)}",
            esperados={204: "removido", 404: "nao_encontrado"},
        )
    if not tinha:
        return []
    item = f"email:{email}"
    registro.adicionar_acesso(pedido_id, "revogados", item)
    return [item]


async def revogar_github(pedido_id: str, email: str, times: list[str], tinha: list[str]) -> list[str]:
    itens = []
    ainda_membro = set(await ler_times_github(pedido_id, email, times))
    for time in times:
        if time in ainda_membro:
            await _chamar(
                pedido_id, "github", "remover_membro", "DELETE", f"/github/times/{_p(time)}/membros/{_p(email)}",
                esperados={204: "removido"},
            )
        if time in tinha:
            item = f"github:{time}"
            registro.adicionar_acesso(pedido_id, "revogados", item)
            itens.append(item)
    return itens


async def revogar_chat(pedido_id: str, email: str, canais: list[str], tinha: list[str]) -> list[str]:
    itens = []
    ainda_membro = set(await ler_canais_chat(pedido_id, email, canais))
    for canal in canais:
        if canal in ainda_membro:
            await _chamar(
                pedido_id, "chat", "remover_membro", "DELETE", f"/chat/canais/{_p(canal)}/membros/{_p(email)}",
                esperados={204: "removido"},
            )
        if canal in tinha:
            item = f"chat:{canal}"
            registro.adicionar_acesso(pedido_id, "revogados", item)
            itens.append(item)
    return itens


async def revogar_nuvem(pedido_id: str, email: str, tinha: list[dict[str, Any]]) -> list[str]:
    for atribuicao in await ler_atribuicoes_nuvem(pedido_id, email):
        await _chamar(
            pedido_id, "nuvem", "remover_atribuicao", "DELETE", f"/nuvem/papeis/{_p(atribuicao['id'])}",
            esperados={204: "removido", 404: "nao_encontrado"},
        )
    itens = []
    for atribuicao in tinha:
        item = f"nuvem:{atribuicao['papel']}"
        registro.adicionar_acesso(pedido_id, "revogados", item)
        itens.append(item)
    return itens
