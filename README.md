# Esteira de acessos da Nimbus

O [enunciado](docs/ENUNCIADO.md) define o contrato da entrega. A API interpreta e valida pedidos do RH, aplica a política nas admissões, pede aprovação do gestor para os acessos sensíveis e revoga os acessos nos desligamentos. Cada pedido tem uma trilha de auditoria consultável pela API.

## Arquitetura

Em [esteira/extrator.py](esteira/extrator.py), um agente Google ADK 2.2.0 usa Gemini e o esquema Pydantic `PedidoExtraido` para extrair ação, pessoa, time, cargo e nível do texto em português. Em [esteira/interpretacao.py](esteira/interpretacao.py), o interpretador decide quais campos precisam de confirmação e consulta o [diretório via MCP](esteira/diretorio.py) para obter os valores oficiais.

Uma admissão válida devolve os IDs de time, cargo e nível, o e-mail calculado e o gestor do time. Um desligamento válido devolve o nome e o e-mail cadastrados. Se houver um campo ausente ou inválido, `PedidoEmValidacao` leva o pedido parcial e a pergunta ao RH. O método `responder` recebe esse estado e aplica a resposta ao campo solicitado e aos campos ainda ausentes.

Em [esteira/fluxo.py](esteira/fluxo.py), o nó `interpretar_e_rotear` chama o interpretador. Admissões validadas seguem para `aplicar_politica`, que devolve um `PlanoAdmissao` com os acessos comuns e sensíveis. Desligamentos validados seguem para `planejar_desligamento`. O nó `devolver_pendencia` encaminha a pergunta ao RH quando falta uma confirmação. As duas arestas que referenciam o roteador reutilizam a mesma instância de `FunctionNode`, conforme exigido pelo ADK 2.2.0.

Em [esteira/admissao.py](esteira/admissao.py), o plano alimenta dois ramos. `criar_comuns` provisiona os acessos comuns. `criar_sensiveis` usa `RequestInput` para aguardar o gestor e só provisiona após a aprovação. Ambos usam o subgrafo `provisionar_lote` para executar as escritas. `reunir_acessos` junta os resultados dos dois ramos para concluir o pedido. No ADK 2.2.0, os eventos do grafo podem carregar o nome do workflow em `author`, por isso a API identifica a saída dos nós pelo caminho em `node_info.path`.

Em [esteira/desligamento.py](esteira/desligamento.py), os quatro nós de revogação partem do plano e convergem em `reunir_revogacoes`. O nó `concluir_desligamento` reúne os recursos removidos. Em [esteira/api.py](esteira/api.py), o FastAPI mantém os executores ADK e o serviço de sessões SQLite durante a vida do servidor. Cada pedido tem sua própria sessão. Ao responder ao gestor, a API retoma a invocação que gerou o `RequestInput` com o ID da pendência e a decisão.

## Garantias

**A política decide os acessos.** Em [esteira/politica.py](esteira/politica.py), `PoliticaAcessos.planejar` combina `todos` com os blocos do time e do nível validados no diretório. A união elimina repetições por sistema. O bloco `sensiveis` classifica somente os recursos presentes nessa união. O Gemini entrega os campos do pedido e o nó de código calcula o plano a partir de [dados/politica.json](dados/politica.json).

**O gestor decide os acessos sensíveis.** Em [esteira/admissao.py](esteira/admissao.py), a pendência informa o gestor do time e os recursos que ele precisa aprovar. Uma recusa conclui a admissão com os acessos comuns. A API guarda a sessão ADK, a invocação e a pendência em SQLite. Em [esteira/pedidos.py](esteira/pedidos.py), a retomada exige o ID da pendência atual e a mesma resposta reenviada recebe `409`.

**Cada acesso é criado uma vez.** Em [esteira/provisionamento.py](esteira/provisionamento.py), o e-mail reconhece a conta existente pelo `409`, o GitHub usa `PUT` e o chat envia a mesma `Idempotency-Key` para a pessoa e o canal. Chat e nuvem consultam o estado antes de cada `POST`. Se a nuvem gravar e devolver `504`, a consulta confirma a atribuição e encerra a operação. A consulta e a escrita na nuvem são serializadas dentro do provisionador. As retentativas de erros `5xx` e de rede usam espera crescente, limitada a dois segundos entre tentativas. As mensagens de retentativa registram o pedido, o sistema, o recurso e a causa.

**Os quatro sistemas são atendidos em paralelo.** O subgrafo `provisionar_lote` de [esteira/admissao.py](esteira/admissao.py) sai de `START` por quatro nós, um para cada sistema. Cada nó espera suas próprias escritas e retentativas. A junção `juntar_sistemas` espera a saída dos quatro, inclusive dos ramos cujo lote está vazio.

**O desligamento remove os acessos da pessoa.** Em [esteira/politica.py](esteira/politica.py), `planejar_desligamento` reúne os times do GitHub e os canais do chat de toda a política, inclusive os sensíveis. O grafo em [esteira/desligamento.py](esteira/desligamento.py) espera a revogação nos quatro sistemas. O [provisionador](esteira/provisionamento.py) usa o e-mail confirmado pelo diretório para consultar e remover os vínculos. Na nuvem, a consulta filtrada pelo e-mail fornece os IDs de todas as atribuições da pessoa. Cada retentativa consulta a presença do acesso antes de remover, inclusive após um `504` devolvido depois da remoção.

**Cada pedido tem uma trilha de auditoria.** O hook `on_event_callback` em [esteira/auditoria.py](esteira/auditoria.py) lê o objeto que o agente grava via `output_key` no delta de estado do ADK, antes da validação no diretório. [esteira/pedidos.py](esteira/pedidos.py) registra as interações com o RH e com o gestor. O método `_requisitar` em [esteira/provisionamento.py](esteira/provisionamento.py) registra cada consulta e escrita, inclusive as retentativas, com o status HTTP ou o erro de rede. A trilha fica na mesma sessão SQLite que o estado do pedido, gravada quando a API conclui o processamento ou devolve uma pendência.

## Como rodar

Use Python 3.12 ou superior, uv e uma chave do Google AI Studio.

```sh
uv sync
cp .env.example .env
```

Preencha `GOOGLE_API_KEY` no `.env`. Use `NIMBUS_MODELO_EXTRATOR` para selecionar um modelo habilitado no seu projeto do AI Studio. O padrão é `gemini-flash-latest`.

`NIMBUS_DIRETORIO_URL` e `NIMBUS_SISTEMAS_URL` apontam para os simuladores locais. `NIMBUS_ESTADO_DB` define o arquivo SQLite, por padrão `var/esteira.sqlite3`. A dependência `sqlalchemy[asyncio]` instala o `greenlet` que a SQLAlchemy 2.1 exige para o serviço de sessões assíncrono do ADK.

Suba os serviços e a API a partir da raiz do projeto, em três terminais.

```sh
uv run nimbus-sistemas
uv run nimbus-diretorio
uv run --env-file .env uvicorn esteira.api:app --host 127.0.0.1 --port 8000
```

As rotas de pedido retornam os cinco campos `pedido_id`, `situacao`, `pendencia`, `pedido` e `acessos`. Abertura e resposta aguardam o workflow concluir, falhar ou pedir uma intervenção humana. O esquema OpenAPI está em `http://localhost:8000/docs`.

| Método e rota | Resposta |
|---|---|
| `POST /pedidos` | `201` com o estado do novo pedido |
| `GET /pedidos/{pedido_id}` | `200` com o estado salvo ou `404` se o pedido não existe |
| `POST /pedidos/{pedido_id}/respostas` | `200` com o novo estado, `404` se o pedido não existe ou `409` se o ID da pendência deixou de valer |
| `GET /pedidos/{pedido_id}/trilha` | `200` com a lista de eventos ou `404` se o pedido não existe |

Para conferir o paralelismo, abra a admissão da Carla em um simulador recém-iniciado. No registro, compare os campos `inicio` e `fim` das escritas de e-mail, GitHub, chat e nuvem.

```sh
curl --json '{"texto":"Admissão da Carla Mendes, engenheira de software plena no time de Risco."}' \
  http://localhost:8000/pedidos
curl http://localhost:8100/admin/registro
```

Abra uma admissão que exige aprovação.

```sh
curl --json '{"texto":"Admissão da Beatriz Nunes, engenheira de software sênior no time de Plataforma."}' \
  http://localhost:8000/pedidos
```

A resposta traz `pedido_id`, a pendência de Sofia Arantes e os acessos comuns criados. Para verificar a persistência, reinicie apenas a API com o mesmo comando e consulte o pedido. Substitua `PEDIDO_ID` e `PENDENCIA_ID` pelos valores retornados.

```sh
curl http://localhost:8000/pedidos/PEDIDO_ID
curl --json '{"pendencia_id":"PENDENCIA_ID","resposta":{"aprovado":true}}' \
  http://localhost:8000/pedidos/PEDIDO_ID/respostas
```

Use `false` para registrar uma recusa.

Consulte as etapas do pedido em ordem, com o horário em UTC e os detalhes de cada resultado.

```sh
curl http://localhost:8000/pedidos/PEDIDO_ID/trilha
```

Para exercitar a recuperação, configure três indisponibilidades no chat e uma gravação seguida de erro na nuvem antes de admitir Renata Duarte.

```sh
curl --json '{"chat":{"modo":"indisponivel","vezes":3},"nuvem":{"modo":"grava_e_falha","vezes":1}}' \
  http://localhost:8100/admin/falhas
curl --json '{"texto":"Admissão da Renata Duarte, analista de produto júnior no time de Pagamentos."}' \
  http://localhost:8000/pedidos
uv run nimbus-verificar --pessoa renata.duarte@nimbus.dev --time pagamentos --cargo analista-de-produto --nivel junior
curl http://localhost:8100/admin/registro
```

Para conferir o desligamento com indisponibilidade, configure duas falhas de e-mail antes de desligar Priscila Alencar. A resposta lista os recursos revogados em `acessos.revogados`.

```sh
curl --json '{"email":{"modo":"indisponivel","vezes":2}}' http://localhost:8100/admin/falhas
curl --json '{"texto":"Desligamento da Priscila Alencar."}' http://localhost:8000/pedidos
uv run nimbus-verificar --pessoa priscila.alencar@nimbus.dev --desligado
```
