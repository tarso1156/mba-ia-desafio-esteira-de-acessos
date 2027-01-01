import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from itertools import count
from typing import Any, Literal
from urllib.parse import quote
from uuid import NAMESPACE_URL, uuid5

import httpx
from pydantic import BaseModel, JsonValue

from esteira.auditoria import registrar
from esteira.politica import Acessos

Sistema = Literal["email", "github", "chat", "nuvem"]
SISTEMAS: tuple[Sistema, ...] = ("email", "github", "chat", "nuvem")
_LOG = logging.getLogger(__name__)
_ERROS_DE_REDE = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)


class Acesso(BaseModel):
    sistema: Sistema
    recurso: str


def listar_acessos(email: str, acessos: Acessos) -> list[Acesso]:
    recursos = [Acesso(sistema="email", recurso=email)] if acessos.email else []
    recursos.extend(Acesso(sistema="github", recurso=time) for time in acessos.times_github)
    recursos.extend(Acesso(sistema="chat", recurso=canal) for canal in acessos.canais)
    recursos.extend(Acesso(sistema="nuvem", recurso=papel) for papel in acessos.papeis_nuvem)
    return recursos


class Provisionador:
    def __init__(self, cliente: httpx.AsyncClient) -> None:
        self._cliente = cliente
        self._escrita_nuvem = asyncio.Lock()

    async def criar(
        self, email: str, acesso: Acesso, *, pedido_id: str | None = None
    ) -> None:
        endereco = quote(email, safe="")
        recurso = quote(acesso.recurso, safe="")
        contexto = f"pedido={pedido_id or '-'} sistema={acesso.sistema} recurso={acesso.recurso}"
        match acesso.sistema:
            case "email":
                await self._garantir(
                    contexto, "POST", "/email/contas", {201, 409}, corpo={"email": email}
                )
            case "github":
                await self._garantir(
                    contexto, "PUT", f"/github/times/{recurso}/membros/{endereco}", {200}
                )
            case "chat":
                chave = str(uuid5(NAMESPACE_URL, f"nimbus:chat:{email}:{acesso.recurso}"))
                await self._garantir(
                    contexto,
                    "POST",
                    f"/chat/canais/{recurso}/membros",
                    {200, 201},
                    corpo={"email": email},
                    cabecalhos={"Idempotency-Key": chave},
                    estado_confirmado=lambda dados: any(
                        registro["email"] == email for registro in dados["registros"]
                    ),
                )
            case "nuvem":
                await self._criar_papel(contexto, email, acesso.recurso)

    async def _criar_papel(self, contexto: str, email: str, papel: str) -> None:
        # Serializa o par consulta e escrita, pois o POST da nuvem pode duplicar o papel.
        async with self._escrita_nuvem:
            await self._garantir(
                contexto,
                "POST",
                "/nuvem/papeis",
                {201},
                corpo={"email": email, "papel": papel},
                filtro_consulta={"email": email},
                estado_confirmado=lambda dados: any(
                    item["email"] == email and item["papel"] == papel
                    for item in dados["atribuicoes"]
                ),
            )

    async def revogar(
        self,
        email: str,
        sistema: Literal["email", "github", "chat"],
        recurso: str,
        *,
        pedido_id: str,
    ) -> bool:
        endereco = quote(email, safe="")
        identificador = quote(recurso, safe="")
        contexto = f"pedido={pedido_id} sistema={sistema} recurso={recurso}"
        match sistema:
            case "email":
                return await self._garantir(
                    contexto, "DELETE", f"/email/contas/{endereco}", {204, 404},
                    caminho_consulta="/email/contas",
                    estado_confirmado=lambda dados: email not in dados["contas"],
                )
            case "github":
                membros = f"/github/times/{identificador}/membros"
                return await self._garantir(
                    contexto, "DELETE", f"{membros}/{endereco}", {204},
                    caminho_consulta=membros,
                    estado_confirmado=lambda dados: email not in dados["membros"],
                )
            case "chat":
                membros = f"/chat/canais/{identificador}/membros"
                return await self._garantir(
                    contexto, "DELETE", f"{membros}/{endereco}", {204},
                    caminho_consulta=membros,
                    estado_confirmado=lambda dados: all(
                        registro["email"] != email for registro in dados["registros"]
                    ),
                )

    async def revogar_nuvem(self, email: str, *, pedido_id: str) -> list[Acesso]:
        contexto = f"pedido={pedido_id} sistema=nuvem email={email}"
        filtro = {"email": email}

        async def listar(tentativa: int) -> list[dict[str, str]]:
            resposta = await self._requisitar(
                contexto, tentativa, "GET", "/nuvem/papeis", params=filtro
            )
            resposta.raise_for_status()
            return [item for item in resposta.json()["atribuicoes"] if item["email"] == email]

        papeis_revogados = {}
        for atribuicao in await self._repetir(contexto, listar):
            id_atribuicao = atribuicao["id"]
            papel = atribuicao["papel"]
            revogado = await self._garantir(
                f"{contexto} recurso={papel}",
                "DELETE",
                f"/nuvem/papeis/{quote(id_atribuicao, safe='')}",
                {204, 404},
                caminho_consulta="/nuvem/papeis",
                filtro_consulta=filtro,
                estado_confirmado=lambda dados, id_atribuicao=id_atribuicao: all(
                    item["id"] != id_atribuicao or item["email"] != email
                    for item in dados["atribuicoes"]
                ),
            )
            if revogado:
                papeis_revogados[papel] = Acesso(sistema="nuvem", recurso=papel)
        return list(papeis_revogados.values())

    async def _garantir(
        self,
        contexto: str,
        metodo: str,
        caminho: str,
        aceitos: set[int],
        *,
        corpo: dict[str, str] | None = None,
        cabecalhos: dict[str, str] | None = None,
        estado_confirmado: Callable[[dict[str, Any]], bool] | None = None,
        caminho_consulta: str | None = None,
        filtro_consulta: dict[str, str] | None = None,
    ) -> bool:
        """Garante o estado esperado e indica se uma escrita foi tentada."""
        escrita_tentada = False

        async def tentar(tentativa: int) -> bool:
            nonlocal escrita_tentada
            if estado_confirmado is not None:
                consulta = await self._requisitar(
                    contexto, tentativa, "GET", caminho_consulta or caminho, params=filtro_consulta
                )
                consulta.raise_for_status()
                if estado_confirmado(consulta.json()):
                    _LOG.info(
                        "%s tentativa=%d resultado=confirmado_por_consulta", contexto, tentativa
                    )
                    return escrita_tentada

            escrita_tentada = True
            resposta = await self._requisitar(
                contexto, tentativa, metodo, caminho, json=corpo, headers=cabecalhos
            )
            if resposta.status_code in aceitos:
                return True
            resposta.raise_for_status()
            raise RuntimeError(f"Resposta inesperada de {metodo} {caminho}.")

        return await self._repetir(contexto, tentar)

    async def _repetir[T](self, contexto: str, tentar: Callable[[int], Awaitable[T]]) -> T:
        espera = 0.2
        for tentativa in count(1):
            try:
                return await tentar(tentativa)
            except httpx.HTTPStatusError as erro:
                motivo = erro.response.status_code
                if motivo < 500:
                    raise
            except _ERROS_DE_REDE as erro:
                motivo = type(erro).__name__

            _LOG.warning(
                "%s tentativa=%d resultado=retentativa causa=%s espera=%.1fs",
                contexto, tentativa, motivo, espera,
            )
            await asyncio.sleep(espera)
            espera = min(espera * 2, 2.0)

    async def _requisitar(
        self, contexto: str, tentativa: int, metodo: str, caminho: str, **opcoes: Any
    ) -> httpx.Response:
        detalhe: dict[str, JsonValue] = {
            "inicio": datetime.now(UTC).isoformat(),
            "sistema": caminho.split("/", 2)[1],
            "metodo": metodo,
            "rota": caminho,
            "tentativa": tentativa,
        }
        if opcoes.get("json") is not None:
            detalhe["corpo"] = opcoes["json"]
        if opcoes.get("params") is not None:
            detalhe["parametros"] = opcoes["params"]
        try:
            resposta = await self._cliente.request(metodo, caminho, **opcoes)
        except httpx.RequestError as erro:
            registrar("chamada_sistema", {**detalhe, "erro": type(erro).__name__})
            _LOG.info(
                "%s tentativa=%d metodo=%s rota=%s erro=%s",
                contexto, tentativa, metodo, caminho, type(erro).__name__,
            )
            raise
        registrar("chamada_sistema", {**detalhe, "status": resposta.status_code})
        _LOG.info(
            "%s tentativa=%d metodo=%s rota=%s status=%d",
            contexto, tentativa, metodo, caminho, resposta.status_code,
        )
        return resposta
