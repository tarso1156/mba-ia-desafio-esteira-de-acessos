from google.adk import Event, Workflow
from google.adk.runners import InMemoryRunner
from google.adk.workflow import FunctionNode
from google.genai import types
from pydantic import BaseModel, TypeAdapter

from esteira.interpretacao import InterpretadorPedidos
from esteira.modelos import PedidoAdmissao, PedidoDesligamento, PedidoEmValidacao
from esteira.politica import PlanoAdmissao, PlanoDesligamento, PoliticaAcessos

type ResultadoFluxo = PlanoAdmissao | PlanoDesligamento | PedidoEmValidacao

APP_NOME = "esteira_admissao"
USUARIO_RH = "rh"
_RESULTADO = TypeAdapter(ResultadoFluxo)


class _EntradaPedido(BaseModel):
    texto: str
    pendente: PedidoEmValidacao | None = None


def aplicar_politica(node_input: PedidoAdmissao) -> PlanoAdmissao:
    return PoliticaAcessos.carregar().planejar(node_input)


def planejar_desligamento(node_input: PedidoDesligamento) -> PlanoDesligamento:
    return PoliticaAcessos.carregar().planejar_desligamento(node_input)


def devolver_pendencia(node_input: PedidoEmValidacao) -> PedidoEmValidacao:
    return node_input


class FluxoPedidos:
    def __init__(self, interpretador: InterpretadorPedidos | None = None) -> None:
        self._interpretador = interpretador or InterpretadorPedidos()
        interpretar_e_rotear = FunctionNode(
            func=self._interpretar_e_rotear, name="interpretar_e_rotear"
        )
        self._workflow = Workflow(
            name="fluxo_pedidos",
            edges=[
                ("START", interpretar_e_rotear),
                (
                    interpretar_e_rotear,
                    {
                        "admissao_validada": aplicar_politica,
                        "desligamento_validado": planejar_desligamento,
                        "dado_faltante": devolver_pendencia,
                    },
                ),
            ],
        )

    async def interpretar(self, texto: str) -> ResultadoFluxo:
        return await self._executar(_EntradaPedido(texto=texto))

    async def responder(self, pendente: PedidoEmValidacao, texto: str) -> ResultadoFluxo:
        return await self._executar(_EntradaPedido(texto=texto, pendente=pendente))

    async def _interpretar_e_rotear(self, node_input: _EntradaPedido) -> Event:
        if node_input.pendente is None:
            pedido = await self._interpretador.interpretar(node_input.texto)
        else:
            pedido = await self._interpretador.responder(node_input.pendente, node_input.texto)

        if isinstance(pedido, PedidoEmValidacao):
            rota = "dado_faltante"
        elif pedido.tipo == "admissao":
            rota = "admissao_validada"
        else:
            rota = "desligamento_validado"
        return Event(route=rota, output=pedido.model_dump(mode="json"))

    async def _executar(self, entrada: _EntradaPedido) -> ResultadoFluxo:
        mensagem = types.Content(role="user", parts=[types.Part(text=entrada.model_dump_json())])
        saida = None
        async with InMemoryRunner(node=self._workflow, app_name="esteira") as runner:
            sessao = await runner.session_service.create_session(
                app_name=runner.app_name, user_id=USUARIO_RH
            )
            async for evento in runner.run_async(
                user_id=USUARIO_RH, session_id=sessao.id, new_message=mensagem
            ):
                if evento.error_code:
                    raise RuntimeError(evento.error_message or evento.error_code)
                if evento.author == self._workflow.name and evento.output is not None:
                    saida = evento.output

        if saida is None:
            raise RuntimeError("O workflow não devolveu o resultado do pedido.")
        return _RESULTADO.validate_python(saida)
