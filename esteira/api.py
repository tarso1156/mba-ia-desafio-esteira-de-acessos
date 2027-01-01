import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from google.adk.sessions import DatabaseSessionService
from pydantic import BaseModel, ConfigDict, Field

from esteira.admissao import DecisaoGestor, FluxoAdmissao
from esteira.auditoria import ItemTrilha
from esteira.desligamento import FluxoDesligamento
from esteira.fluxo import FluxoPedidos
from esteira.pedidos import (
    PedidoAPI,
    PedidoInexistente,
    PendenciaInexistente,
    RespostaIncompativel,
    RespostaRH,
    ServicoPedidos,
)
from esteira.provisionamento import Provisionador

_ESTADO_PADRAO = Path(__file__).resolve().parent.parent / "var" / "esteira.sqlite3"


class AbrirPedido(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    texto: str = Field(min_length=1)


class ResponderPendencia(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pendencia_id: str
    resposta: RespostaRH | DecisaoGestor


class ErroAPI(BaseModel):
    detail: str


_PEDIDO_NAO_ENCONTRADO = {"model": ErroAPI, "description": "Pedido não encontrado."}
_PENDENCIA_NAO_ENCONTRADA = {"model": ErroAPI, "description": "Pendência não encontrada no pedido."}


@asynccontextmanager
async def _ciclo_de_vida(app: FastAPI) -> AsyncIterator[None]:
    caminho = Path(os.getenv("NIMBUS_ESTADO_DB", str(_ESTADO_PADRAO))).expanduser().resolve()
    caminho.parent.mkdir(parents=True, exist_ok=True)
    url = os.getenv("NIMBUS_SISTEMAS_URL", "http://127.0.0.1:8100")
    async with AsyncExitStack() as recursos:
        sessoes = DatabaseSessionService(f"sqlite+aiosqlite:///{caminho}")
        recursos.push_async_callback(sessoes.close)
        cliente = await recursos.enter_async_context(httpx.AsyncClient(base_url=url, timeout=10.0))
        provisionador = Provisionador(cliente)
        admissao = FluxoAdmissao(sessoes, provisionador)
        recursos.push_async_callback(admissao.fechar)
        desligamento = FluxoDesligamento(sessoes, provisionador)
        recursos.push_async_callback(desligamento.fechar)
        app.state.pedidos = ServicoPedidos(sessoes, FluxoPedidos(), admissao, desligamento)
        yield


app = FastAPI(title="Esteira de acessos da Nimbus", lifespan=_ciclo_de_vida)


def _servico(request: Request) -> ServicoPedidos:
    return request.app.state.pedidos


Servico = Annotated[ServicoPedidos, Depends(_servico)]


def _resposta_pedido_inexistente() -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": _PEDIDO_NAO_ENCONTRADO["description"]})


@app.exception_handler(PedidoInexistente)
async def pedido_inexistente(request: Request, erro: PedidoInexistente) -> JSONResponse:
    return _resposta_pedido_inexistente()


@app.exception_handler(RequestValidationError)
async def corpo_invalido(request: Request, erro: RequestValidationError) -> JSONResponse:
    pedido_id = request.path_params.get("pedido_id")
    if pedido_id is not None:
        try:
            await _servico(request).consultar(pedido_id)
        except PedidoInexistente:
            return _resposta_pedido_inexistente()
    return await request_validation_exception_handler(request, erro)


@app.post("/pedidos", status_code=201)
async def abrir_pedido(corpo: AbrirPedido, pedidos: Servico) -> PedidoAPI:
    return await pedidos.abrir(corpo.texto)


@app.get("/pedidos/{pedido_id}", responses={404: _PEDIDO_NAO_ENCONTRADO})
async def consultar_pedido(pedido_id: str, pedidos: Servico) -> PedidoAPI:
    return await pedidos.consultar(pedido_id)


@app.get("/pedidos/{pedido_id}/trilha", responses={404: _PEDIDO_NAO_ENCONTRADO})
async def consultar_trilha(pedido_id: str, pedidos: Servico) -> list[ItemTrilha]:
    return await pedidos.consultar_trilha(pedido_id)


@app.post(
    "/pedidos/{pedido_id}/respostas",
    responses={404: _PEDIDO_NAO_ENCONTRADO, 409: _PENDENCIA_NAO_ENCONTRADA},
)
async def responder_pedido(
    pedido_id: str, corpo: ResponderPendencia, pedidos: Servico
) -> PedidoAPI:
    try:
        return await pedidos.responder(pedido_id, corpo.pendencia_id, corpo.resposta)
    except PendenciaInexistente:
        raise HTTPException(
            status_code=409, detail=_PENDENCIA_NAO_ENCONTRADA["description"]
        ) from None
    except RespostaIncompativel as erro:
        raise HTTPException(
            status_code=422,
            detail=[{"type": "value_error", "loc": ["body", "resposta"], "msg": str(erro)}],
        ) from None
