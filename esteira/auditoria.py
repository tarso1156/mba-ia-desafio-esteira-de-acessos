from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Literal

from google.adk import Event
from google.adk.agents.invocation_context import InvocationContext
from google.adk.plugins import BasePlugin
from pydantic import BaseModel, JsonValue

from esteira.modelos import PedidoExtraido

Etapa = Literal[
    "pedido_extraido",
    "pedido_validado",
    "pergunta_rh",
    "resposta_rh",
    "aprovacao_solicitada",
    "decisao_gestor",
    "chamada_sistema",
]


class ItemTrilha(BaseModel):
    horario: datetime
    etapa: Etapa
    detalhe: dict[str, JsonValue]


_TRILHA: ContextVar[list[ItemTrilha] | None] = ContextVar("trilha_pedido", default=None)


@contextmanager
def auditar(trilha: list[ItemTrilha]) -> Iterator[None]:
    token = _TRILHA.set(trilha)
    try:
        yield
    finally:
        _TRILHA.reset(token)


def registrar(etapa: Etapa, detalhe: dict[str, JsonValue]) -> None:
    trilha = _TRILHA.get()
    if trilha is not None:
        trilha.append(ItemTrilha(horario=datetime.now(UTC), etapa=etapa, detalhe=detalhe))


class AuditarExtracao(BasePlugin):
    def __init__(self, chave_saida: str) -> None:
        super().__init__(name="auditar_extracao")
        self._chave_saida = chave_saida

    async def on_event_callback(
        self, *, invocation_context: InvocationContext, event: Event
    ) -> None:
        dados = event.actions.state_delta.get(self._chave_saida)
        if dados is not None and not event.partial:
            pedido = PedidoExtraido.model_validate(dados)
            registrar("pedido_extraido", pedido.model_dump(mode="json"))
