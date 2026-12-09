"""Plugin de auditoria: grava na trilha o que passa pelo Runner do ADK.

O plugin enxerga as mensagens que entram (texto do RH e respostas às
pendências), as pausas (`adk_request_input`), a saída de cada nó de código e
os erros. A saída do agente não chega ao plugin como saída de nó, por isso o
pedido estruturado é gravado pelo próprio nó `conferir_no_diretorio`, assim
como cada chamada aos sistemas é gravada por `conectores.py`.
"""

import logging
from typing import Any

from google.adk.agents.invocation_context import InvocationContext
from google.adk.events.event import Event
from google.adk.plugins.base_plugin import BasePlugin
from google.genai import types

from esteira import registro

logger = logging.getLogger("esteira.auditoria")

PEDIDO_DE_ENTRADA = "adk_request_input"


def _no(event: Event) -> str | None:
    info = getattr(event, "node_info", None)
    return getattr(info, "path", None) if info else None


class AuditoriaPlugin(BasePlugin):
    def __init__(self) -> None:
        super().__init__(name="auditoria")

    async def on_user_message_callback(
        self, *, invocation_context: InvocationContext, user_message: types.Content
    ) -> types.Content | None:
        pedido_id = invocation_context.session.id
        for parte in user_message.parts or []:
            if parte.text:
                registro.registrar(pedido_id, "texto_recebido", {"texto": parte.text})
            if parte.function_response:
                registro.registrar(
                    pedido_id,
                    "resposta_recebida",
                    {"pendencia_id": parte.function_response.id, "resposta": parte.function_response.response},
                )
        return None

    async def on_event_callback(self, *, invocation_context: InvocationContext, event: Event) -> Event | None:
        pedido_id = invocation_context.session.id
        try:
            for parte in (event.content.parts if event.content else None) or []:
                chamada = parte.function_call
                if chamada and chamada.name == PEDIDO_DE_ENTRADA:
                    args: dict[str, Any] = chamada.args or {}
                    registro.registrar(
                        pedido_id,
                        "pendencia_aberta",
                        {"pendencia_id": chamada.id, "mensagem": args.get("message"), "dados": args.get("payload")},
                    )
            if event.output is not None and event.author != "interpretador":
                registro.registrar(pedido_id, "no_concluido", {"no": _no(event), "saida": event.output})
            if event.error_code or event.error_message:
                registro.registrar(
                    pedido_id, "erro", {"no": _no(event), "codigo": event.error_code, "mensagem": event.error_message}
                )
        except Exception:  # a auditoria nunca derruba o pedido
            logger.exception("Falha ao gravar a trilha do pedido %s", pedido_id)
        return None
