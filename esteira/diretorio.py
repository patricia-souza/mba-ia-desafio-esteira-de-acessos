"""Cliente do diretório da Nimbus, sempre pelo servidor MCP (nunca lendo o JSON).

Cada função abre uma sessão MCP curta em `NIMBUS_DIRETORIO_URL`, chama uma das
ferramentas do servidor e devolve o resultado estruturado. As consultas ficam
registradas pelo próprio servidor em `var/diretorio-consultas.log`.
"""

import asyncio
import json
import logging
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from esteira.config import URL_DIRETORIO

logger = logging.getLogger("esteira.diretorio")


class DiretorioIndisponivel(RuntimeError):
    """O servidor MCP do diretório não respondeu."""


async def _chamar(ferramenta: str, argumentos: dict[str, Any]) -> dict[str, Any]:
    ultimo_erro: Exception | None = None
    for tentativa in range(1, 4):
        try:
            async with streamablehttp_client(URL_DIRETORIO) as (leitura, escrita, _):
                async with ClientSession(leitura, escrita) as sessao:
                    await sessao.initialize()
                    resultado = await sessao.call_tool(ferramenta, argumentos)
            if resultado.isError:
                raise DiretorioIndisponivel(f"{ferramenta} respondeu erro: {resultado.content}")
            if resultado.structuredContent is not None:
                return dict(resultado.structuredContent)
            return json.loads(resultado.content[0].text)
        except Exception as erro:  # noqa: BLE001 - qualquer falha de transporte é repetida
            ultimo_erro = erro
            logger.warning("Falha ao consultar o diretório (%s, tentativa %d): %s", ferramenta, tentativa, erro)
            await asyncio.sleep(0.5 * tentativa)
    raise DiretorioIndisponivel(f"diretório indisponível em {URL_DIRETORIO}: {ultimo_erro}")


async def listar_times() -> list[dict[str, Any]]:
    return (await _chamar("listar_times", {}))["times"]


async def consultar_time(nome_ou_id: str) -> dict[str, Any] | None:
    resposta = await _chamar("consultar_time", {"nome_ou_id": nome_ou_id})
    return resposta if resposta.get("encontrado") else None


async def listar_cargos() -> dict[str, Any]:
    """Devolve {"cargos": [{id, nome}], "niveis": [...]}."""
    return await _chamar("listar_cargos", {})


async def consultar_colaborador(nome_ou_email: str) -> dict[str, Any] | None:
    resposta = await _chamar("consultar_colaborador", {"nome_ou_email": nome_ou_email})
    return resposta if resposta.get("encontrado") else None
