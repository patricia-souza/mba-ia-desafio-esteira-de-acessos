# Esteira de acessos da Nimbus

O RH escreve um pedido de admissão ou de desligamento em português. A esteira transforma esse texto em exatamente os acessos que a política prevê, cria cada um uma única vez e espera o gestor aprovar o que é sensível. Tudo é feito com Google ADK 2 (`google-adk==2.2.0`) e Gemini.

O modelo lê o pedido, a política decide o acesso e o código garante que ele aconteça uma vez só.

O código da solução está em `esteira/`. As pastas `dados/`, `nimbus/` e `testes/` são as do repositório base, sem alteração, e nenhum arquivo de `esteira/` importa `nimbus`.

| Arquivo | Papel |
| --- | --- |
| `esteira/api.py` | API FastAPI do contrato, `Runner` e `App` do ADK, sessões em SQLite, retomada das pausas |
| `esteira/workflow.py` | Grafo do workflow: nós, rotas, ramos paralelos, junções e política de repetição |
| `esteira/agente.py` | O `LlmAgent` `interpretador`, com `output_schema` (`PedidoExtraido`) |
| `esteira/diretorio.py` | Cliente MCP do diretório (`listar_times`, `consultar_time`, `listar_cargos`, `consultar_colaborador`) |
| `esteira/politica.py` | Aplicação de `dados/politica.json` e regra do e-mail |
| `esteira/conectores.py` | Chamadas idempotentes aos quatro sistemas, com cada chamada registrada na trilha |
| `esteira/auditoria.py` | Plugin do ADK que grava a trilha |
| `esteira/registro.py` | Persistência dos pedidos e da trilha em SQLite (`var/esteira.db`) |
| `esteira/config.py` | Variáveis de ambiente e caminhos |

## Arquitetura

### O grafo do workflow

```mermaid
flowchart TD
    START --> receber_pedido --> montar_contexto --> interpretador["interpretador (LlmAgent)"] --> conferir_no_diretorio
    conferir_no_diretorio -- perguntar_rh --> perguntar_rh["perguntar_rh (RequestInput)"] --> registrar_resposta --> montar_contexto
    conferir_no_diretorio -- admissao --> aplicar_politica
    conferir_no_diretorio -- desligamento --> levantar_acessos

    aplicar_politica --> provisionar_email & provisionar_github & provisionar_chat & provisionar_nuvem & solicitar_aprovacao
    solicitar_aprovacao["solicitar_aprovacao (RequestInput)"] --> registrar_decisao --> provisionar_sensiveis
    provisionar_email & provisionar_github & provisionar_chat & provisionar_nuvem & provisionar_sensiveis --> juntar_admissao["juntar_admissao (JoinNode)"] --> concluir_admissao

    levantar_acessos --> revogar_email & revogar_github & revogar_chat & revogar_nuvem
    revogar_email & revogar_github & revogar_chat & revogar_nuvem --> juntar_desligamento["juntar_desligamento (JoinNode)"] --> concluir_desligamento
```

O grafo é montado em `criar_workflow()` (`esteira/workflow.py`). Só o nó `interpretador` chama o modelo. Os outros nós são código determinístico.

### Os nós e por que cada um existe

**Leitura do pedido**

- `receber_pedido` guarda o texto original no estado da sessão. A conversa com o RH começa vazia.
- `montar_contexto` monta a entrada do agente: o texto original, as perguntas feitas ao RH com as respostas recebidas e o catálogo de cargos e níveis, lido pelo MCP (`listar_cargos`). O laço de perguntas volta para este nó, então o agente sempre recebe o pedido inteiro, e a resposta mais recente prevalece.
- `interpretador` (`esteira/agente.py`) é um `LlmAgent` com `output_schema=PedidoExtraido`: tipo, pessoa, time, cargo e nível, e `null` para o que não está escrito. Ele usa `include_contents="none"` porque tudo de que precisa vem na entrada do nó, e o histórico da sessão (com saídas de nós e pausas) só confundiria o modelo. O agente não recebe a lista de times: ele copia o time como o RH escreveu, e quem decide se o time existe é o diretório. Assim, um "Jurídico" nunca vira o time mais parecido. Uma resposta vazia ou fora do schema faz o nó falhar, e o `retry_config` do nó chama o modelo de novo. Erros 429 e 5xx do Gemini são repetidos pelo próprio cliente (`HttpRetryOptions`).
- `conferir_no_diretorio` confere pelo MCP tudo o que o agente extraiu. O time passa por `consultar_time`, cargo e nível são comparados com `listar_cargos` e, no desligamento, a pessoa passa por `consultar_colaborador`. Se falta um dado ou ele não existe no diretório, o nó monta a pergunta e segue pela rota `perguntar_rh`. Se está tudo certo, monta o pedido estruturado, com o id do time, o gestor e o e-mail, e segue pela rota `admissao` ou `desligamento`. A conferência fica em código, e não com o agente, para que nenhum valor inventado pelo modelo chegue à política.
- `perguntar_rh` emite um `RequestInput` com o tipo `dado_faltante`, e o pedido para ali. A resposta do RH vira a saída do nó. Então `registrar_resposta` acrescenta a pergunta e a resposta à conversa e volta para `montar_contexto`. O ciclo é permitido porque passa por uma aresta com rota.

**Admissão**

- `aplicar_politica` calcula o plano de acessos a partir de `dados/politica.json`, separando os acessos comuns dos sensíveis.
- `provisionar_email`, `provisionar_github`, `provisionar_chat` e `provisionar_nuvem` formam quatro ramos paralelos, um por sistema, cada um com a política de repetição `REPETIR_SISTEMAS`.
- `solicitar_aprovacao` é um quinto ramo, irmão dos quatro. Se o plano tem acessos sensíveis, ele emite um `RequestInput` do tipo `aprovacao` com o gestor do time e os acessos em questão. No ADK, a pausa vale só para este ramo, então os quatro irmãos terminam de criar os acessos comuns antes de a chamada à API devolver a pendência. Sem acesso sensível, o ramo segue sem pausa.
- `registrar_decisao` grava a decisão do gestor na trilha. Ele é um nó separado de `provisionar_sensiveis` para que uma repetição da criação não registre a decisão duas vezes.
- `provisionar_sensiveis` só cria os sensíveis se `aprovado` for `true`, com o GitHub e a nuvem em paralelo (`asyncio.gather`). Se o gestor recusar, o ramo termina vazio e sem erro.
- `juntar_admissao` é um `JoinNode`: espera os cinco ramos e só então `concluir_admissao` marca o pedido como concluído.

**Desligamento**

- `levantar_acessos` lê o que a pessoa tem hoje nos quatro sistemas. São só leituras, em paralelo. O escopo do GitHub e do chat é tudo o que aparece em qualquer bloco da política, sensíveis incluídos, e na nuvem são todas as atribuições da pessoa. Esse inventário serve para saber o que foi revogado mesmo quando uma remoção grava e responde erro.
- `revogar_email`, `revogar_github`, `revogar_chat` e `revogar_nuvem` formam quatro ramos paralelos com `REPETIR_SISTEMAS`. Eles se juntam em `juntar_desligamento` (`JoinNode`) e seguem para `concluir_desligamento`.

### API, sessões e retomada

- Cada pedido é uma sessão do ADK (`session_id = pedido_id`), guardada em `var/esteira-sessoes.db` por `SqliteSessionService`. O `Runner` roda o `App` com o workflow como raiz e o plugin de auditoria (`esteira/api.py`).
- Para responder uma pendência, a API envia ao `Runner` uma mensagem com `FunctionResponse(id=<pendencia_id>, name="adk_request_input")`. O Runner encontra a invocação pausada nos eventos da sessão e retoma o workflow. Os nós que já tinham terminado, como os quatro ramos dos acessos comuns, não rodam de novo: o `JoinNode` recebe as saídas deles a partir dos eventos.
- A situação, a pendência atual, o pedido estruturado e as listas `criados`/`revogados` ficam em `var/esteira.db` (`esteira/registro.py`), por isso `GET /pedidos/{id}` responde igual depois de um reinício. A pendência aberta é lida dos eventos da sessão (`_pendencia_aberta`): é o `adk_request_input` que ainda não tem resposta.
- Uma chamada a `POST /pedidos` ou a `POST /pedidos/{id}/respostas` só devolve quando o workflow conclui, falha ou para numa pausa.

### Contrato da API

| Rota | Resposta |
| --- | --- |
| `POST /pedidos` `{"texto": "..."}` | `201` com o objeto do pedido |
| `POST /pedidos/{id}/respostas` `{"pendencia_id": "...", "resposta": {...}}` | `200` com o objeto; `409` se a pendência não é a atual; `422` se a resposta não tem o formato da pendência |
| `GET /pedidos/{id}` | `200` com o objeto |
| `GET /pedidos/{id}/trilha` | `200` com a lista em ordem de `{seq, horario, etapa, detalhe}` |

As rotas com `{id}` respondem `404` para um pedido inexistente.

O objeto do pedido é `{pedido_id, situacao, pendencia, pedido, acessos: {criados, revogados}}`. Uma pendência de aprovação traz, além de `id`, `tipo` e `mensagem`, os campos `gestor` (`id`, `nome`, `email`) e `acessos_sensiveis`. Os itens de `criados` e `revogados` têm a forma `sistema:recurso`, por exemplo `github:infraestrutura` ou `email:carla.mendes@nimbus.dev`. Para dado faltante, a resposta é `{"texto": "..."}`; para aprovação, `{"aprovado": true}` ou `{"aprovado": false}`.

### Escolha do modelo

O modelo do agente é configurado em `ESTEIRA_MODELO` (padrão `gemini-3.5-flash`). Cada leitura de pedido faz uma chamada ao modelo, sem chamadas de ferramenta, porque o diretório é consultado pelo código. Isso mantém o fluxo completo do avaliador em cerca de dez chamadas e evita a resposta vazia depois de uma chamada de ferramenta, que os modelos menores às vezes devolvem. Se a cota do dia acabar, troque o modelo no `.env`.

## Garantias

### Garantia 1: quem decide acesso é a política

- **Onde:** `calcular_plano()` em `esteira/politica.py` soma `todos`, `por_time[time]` e `por_nivel[nivel]` de `dados/politica.json` e separa o que está em `sensiveis`. O nó `aplicar_politica` em `esteira/workflow.py` é o único lugar que monta o plano. Os nós `provisionar_*` só executam o plano que recebem como entrada.
- **Por que não depende do modelo:** a saída do agente tem só tipo, pessoa, time, cargo e nível (`PedidoExtraido`), sem nenhum campo de acesso. Antes da política, `conferir_no_diretorio` troca o time e o nível pelos ids do diretório, ou pergunta ao RH. O modelo não tem como acrescentar, tirar ou escolher acesso. O e-mail também é gerado por código (`gerar_email()`, regra 3).

### Garantia 2: nada sensível sem o gestor

- **Onde:** `solicitar_aprovacao` em `esteira/workflow.py` emite o `RequestInput` com `gestor` (vindo de `consultar_time` no MCP) e `acessos_sensiveis`. `provisionar_sensiveis` só cria os sensíveis quando a resposta traz `aprovado is True`. Na API, `responder()` e `_validar_resposta()` em `esteira/api.py` só aceitam um booleano, e `tomar_pendencia()` em `esteira/registro.py` consome a pendência de forma atômica. Por isso uma segunda resposta à mesma pendência recebe `409` e não chega ao workflow.
- **Não bloqueia os comuns:** a aprovação é um ramo irmão dos quatro ramos de provisionamento, saindo de `aplicar_politica`, e a pausa de um ramo não para os outros.
- **Sobrevive ao reinício:** a pausa é um evento persistido na sessão SQLite. Depois do reinício, o `Runner` novo retoma pelo `FunctionResponse`.
- **Por que não depende do modelo:** quem decide o que é sensível é o bloco `sensiveis` da política, e quem decide se ele é criado é a resposta do gestor, conferida em código.

### Garantia 3: cada acesso acontece uma vez só

- **Onde:** `esteira/conectores.py`. Toda função `garantir_*` e `revogar_*` confere o estado atual antes de escrever, e faz isso em toda tentativa:
  - e-mail: lê `GET /email/contas` antes do `POST`, e `409` conta como sucesso;
  - GitHub: lê os membros antes do `PUT`, que já é idempotente;
  - chat: lê os registros do canal e envia `Idempotency-Key` estável (`{pedido}:{canal}:{email}`), então um `grava_e_falha` repetido devolve o registro anterior;
  - nuvem, que não tem chave de idempotência: relê `GET /nuvem/papeis?email=` antes de cada `POST`. Se uma tentativa gravou e respondeu `504`, a próxima vê a atribuição e não cria outra.
- **Repetição:** os erros 5xx, de timeout e de conexão viram `SistemaInstavel`. A política `REPETIR_SISTEMAS` (`RetryConfig` em `esteira/workflow.py`: até 12 tentativas, espera exponencial de 0,5 s a 8 s) repete o nó inteiro só para essa exceção. Como cada operação confere antes de escrever, repetir o nó nunca duplica nada: nenhuma chamada no registro tem efeito `duplicado`. Respostas inesperadas viram `SistemaRecusou`, que não é repetida.
- **Por que não depende do modelo:** o modelo não participa do provisionamento.

### Garantia 4: os quatro sistemas em paralelo

- **Onde:** em `criar_workflow()`, a aresta `(n_politica, (n_email, n_github, n_chat, n_nuvem, n_aprovacao))` abre os ramos, e `((n_email, n_github, n_chat, n_nuvem, n_sensiveis), n_juntar_admissao, n_concluir_admissao)` os fecha num `JoinNode`. No desligamento são `(n_levantar, (n_rev_email, ...))` e `juntar_desligamento`.
- **Efeito:** o ADK agenda os ramos como tarefas concorrentes. No `GET /admin/registro`, as escritas de e-mail, GitHub, chat e nuvem aparecem com intervalos sobrepostos. O pedido só conclui quando o `JoinNode` recebe todos os ramos.
- **Por que não depende do modelo:** o paralelismo está na estrutura do grafo.

### Garantia 5: desligamento não deixa sobra

- **Onde:** `escopo_revogacao()` em `esteira/politica.py` reúne todos os times do GitHub e canais citados na política, sensíveis incluídos. `levantar_acessos` faz o inventário, e `revogar_email`, `revogar_github`, `revogar_chat` e `revogar_nuvem` (em `esteira/workflow.py` e `esteira/conectores.py`) removem só o que ainda existe, sempre pelo e-mail da pessoa que veio do diretório (`consultar_colaborador`). Na nuvem, cada atribuição é removida pelo id que pertence àquela pessoa.
- **Insistência:** os mesmos `REPETIR_SISTEMAS` e "confere antes de escrever". Um e-mail indisponível por algumas chamadas é repetido até a remoção sair, e um `404` depois de um `grava_e_falha` conta como removido.
- **Ninguém mais é afetado:** toda remoção tem como alvo o e-mail da pessoa desligada ou um id de atribuição listado para esse e-mail.

### Trilha de auditoria

`GET /pedidos/{id}/trilha` devolve, em ordem, os itens gravados em `var/esteira.db`:

- pelo plugin `AuditoriaPlugin` (`esteira/auditoria.py`): `texto_recebido`, `pendencia_aberta` (pergunta ao RH ou pedido de aprovação), `resposta_recebida`, `no_concluido` (a saída de cada nó de código) e `erro`;
- pelos nós, porque a saída do agente não chega ao plugin como saída de nó: `interpretacao_do_agente`, `pedido_estruturado`, `dado_faltante`, `resposta_rh`, `politica_aplicada`, `decisao_gestor`, `acessos_encontrados` e `pedido_concluido`;
- por `esteira/conectores.py`: uma `chamada_sistema` para cada chamada HTTP, de leitura ou de escrita, com sistema, método, caminho, status e resultado (`criado`, `ja_existia`, `removido`, `falha_transitoria`...);
- pela API, se o pedido falhar: `pedido_falhou`.

### Limitações do ADK encontradas e como foram contornadas

- **A saída do `LlmAgent` não chega ao plugin como saída de nó.** O nó seguinte (`conferir_no_diretorio`) grava `interpretacao_do_agente` e `pedido_estruturado` na trilha.
- **Uma função geradora que emite `RequestInput` não leva junto as mudanças de estado.** Por isso a última pergunta é gravada no estado por `conferir_no_diretorio`, antes de `perguntar_rh`.
- **A contagem de tentativas do `RetryConfig` não persiste entre retomadas** (o ADK avisa no log). Isso não pesa aqui porque a retomada só acontece numa pausa humana, e cada nó de sistema é idempotente.
- **Não há rota pronta para responder uma pausa fora do `adk web`.** A API monta o `FunctionResponse` para `adk_request_input` com o id da pendência, que é o mesmo mecanismo que o `Runner` usa para descobrir a invocação a retomar.

## Como rodar

### Pré-requisitos

- Python 3.12 ou mais novo e [uv](https://docs.astral.sh/uv/).
- Uma chave do Google AI Studio com acesso a um modelo Gemini.

### Variáveis do `.env`

```
cp .env.example .env
```

| Variável | Para quê | Padrão |
| --- | --- | --- |
| `GOOGLE_API_KEY` | Chave do Google AI Studio (obrigatória) | (vazia) |
| `GOOGLE_GENAI_USE_VERTEXAI` | `FALSE` para usar o AI Studio | `FALSE` |
| `ESTEIRA_MODELO` | Modelo Gemini do agente interpretador | `gemini-3.5-flash` |
| `NIMBUS_SISTEMAS_URL` | Sistemas simulados | `http://localhost:8100` |
| `NIMBUS_DIRETORIO_URL` | Servidor MCP do diretório | `http://localhost:8765/mcp` |
| `ESTEIRA_HOST` / `ESTEIRA_PORTA` | Onde a API escuta | `127.0.0.1` / `8000` |

O `.env` está no `.gitignore` e nunca é versionado.

### Subir tudo

Na raiz do projeto, cada comando num terminal:

```
uv sync
uv run nimbus-sistemas     # sistemas simulados em http://localhost:8100
uv run nimbus-diretorio    # diretório (MCP) em http://localhost:8765/mcp
uv run esteira-api         # API da esteira em http://localhost:8000
```

Para parar a API, use Ctrl+C. Para subir de novo, use o mesmo `uv run esteira-api`: os pedidos que esperam resposta continuam de onde pararam. Para começar do zero, apague `var/esteira.db` e `var/esteira-sessoes.db` com a API parada.

### Exemplo

```
curl -s -X POST localhost:8000/pedidos -H 'content-type: application/json' \
  -d '{"texto": "Admissão da Carla Mendes, engenheira de software plena no time de Risco, início em 10/03."}'

uv run nimbus-verificar --pessoa carla.mendes@nimbus.dev --time risco --cargo engenheiro-de-software --nivel pleno
```
