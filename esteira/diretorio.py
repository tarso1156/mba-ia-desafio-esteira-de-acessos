from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from pydantic import BaseModel

from esteira.modelos import Gestor


class Time(BaseModel):
    id: str
    gestor: Gestor


class Cargo(BaseModel):
    id: str
    nome: str


class CatalogoCargos(BaseModel):
    cargos: list[Cargo]
    niveis: list[str]


class Colaborador(BaseModel):
    nome: str
    email: str


class Diretorio:
    def __init__(self, sessao: ClientSession) -> None:
        self._sessao = sessao

    @classmethod
    @asynccontextmanager
    async def conectar(cls, url: str) -> AsyncIterator["Diretorio"]:
        async with streamable_http_client(url) as (leitura, escrita, _):
            async with ClientSession(leitura, escrita) as sessao:
                await sessao.initialize()
                yield cls(sessao)

    async def _consultar(self, ferramenta: str, **argumentos: str) -> dict[str, Any]:
        resultado = await self._sessao.call_tool(ferramenta, argumentos)
        if resultado.isError or resultado.structuredContent is None:
            raise RuntimeError(f"Falha na consulta ao diretório: {ferramenta}.")
        return resultado.structuredContent

    async def consultar_time(self, nome_ou_id: str) -> Time | None:
        dados = await self._consultar("consultar_time", nome_ou_id=nome_ou_id)
        return Time.model_validate(dados) if dados["encontrado"] else None

    async def listar_cargos(self) -> CatalogoCargos:
        return CatalogoCargos.model_validate(await self._consultar("listar_cargos"))

    async def consultar_colaborador(self, nome_ou_email: str) -> Colaborador | None:
        dados = await self._consultar("consultar_colaborador", nome_ou_email=nome_ou_email)
        return Colaborador.model_validate(dados) if dados["encontrado"] else None
