"""O agente que lê o pedido do RH.

O agente só interpreta texto: devolve um `PedidoExtraido` (output schema) com o
que está escrito no pedido e nas respostas do RH. Ele não escolhe acessos, não
gera e-mail e não decide se o time existe: isso tudo é código (`workflow.py`,
`politica.py`) e o diretório é conferido pelo MCP logo depois dele.
"""

from typing import Literal

from google.adk.agents import LlmAgent
from google.adk.workflow import RetryConfig
from google.genai import types
from pydantic import BaseModel, Field

from esteira.config import MODELO


class PedidoExtraido(BaseModel):
    """O que o RH pediu, sem nada inventado. Campo ausente no texto fica null."""

    tipo: Literal["admissao", "desligamento"] | None = Field(
        None, description="admissao para entrada/contratação, desligamento para saída/demissão; null se não estiver claro"
    )
    pessoa: str | None = Field(None, description="nome completo da pessoa como escrito no texto; null se não houver")
    time: str | None = Field(
        None, description="nome do time exatamente como citado pelo RH (ex.: 'Risco', 'Jurídico'); null se não citado"
    )
    cargo: str | None = Field(
        None,
        description="id do cargo da lista de cargos quando o texto citar um deles; se citar cargo fora da lista, o texto citado; null se não citado",
    )
    nivel: str | None = Field(
        None, description="junior, pleno ou senior quando citado (plena=pleno, sênior=senior, júnior=junior); null se não citado"
    )


INSTRUCAO = """Você lê pedidos do RH da Nimbus, escritos em português, sobre admissão ou desligamento de uma pessoa,
e devolve somente os dados que estão escritos, no formato pedido.

Regras:
- Nunca invente nem deduza um valor que não esteja no texto ou nas respostas do RH. Faltou, devolva null.
- O time é copiado como o RH escreveu (ex.: "time de Dados" -> "Dados"), mesmo que você não o conheça.
  Quem confere se o time existe é o sistema, não você.
- O cargo deve ser o id de um dos cargos da lista recebida quando o texto citar um deles, em qualquer gênero
  ("engenheira de software" -> "engenheiro-de-software"). Se o texto citar um cargo que não está na lista, copie o texto.
- O nível deve ser um dos níveis da lista (junior, pleno, senior), sem acento, no masculino.
- Datas de início ou de último dia não fazem parte do pedido estruturado: ignore-as.
- No desligamento, preencha só tipo e pessoa.
- As respostas do RH completam ou corrigem o pedido original; a resposta mais recente prevalece.
"""

interpretador = LlmAgent(
    name="interpretador",
    model=MODELO,
    description="Transforma o texto livre do RH em um pedido estruturado.",
    instruction=INSTRUCAO,
    output_schema=PedidoExtraido,
    # O agente recebe tudo o que precisa na entrada do nó (pedido, respostas e
    # catálogo de cargos); o histórico da sessão não é enviado ao modelo.
    include_contents="none",
    generate_content_config=types.GenerateContentConfig(
        temperature=0,
        http_options=types.HttpOptions(
            retry_options=types.HttpRetryOptions(attempts=5, initial_delay=2, max_delay=30, http_status_codes=[429, 500, 502, 503, 504])
        ),
    ),
    # Resposta vazia ou fora do schema (acontece em modelos menores) faz o nó
    # falhar; a política de repetição chama o modelo de novo.
    retry_config=RetryConfig(max_attempts=3, initial_delay=1.0, jitter=0.0),
)
