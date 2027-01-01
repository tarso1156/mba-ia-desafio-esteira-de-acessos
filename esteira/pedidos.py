import asyncio
import logging
from typing import Annotated, Literal
from uuid import uuid4

from google.adk import Event
from google.adk.sessions import BaseSessionService
from pydantic import BaseModel, ConfigDict, Field

from esteira.admissao import (
    AdmissaoExecutada,
    DecisaoGestor,
    FluxoAdmissao,
    PendenciaAprovacao,
    RetomadaAprovacao,
)
from esteira.auditoria import ItemTrilha, auditar, registrar
from esteira.desligamento import FluxoDesligamento
from esteira.fluxo import APP_NOME, USUARIO_RH, FluxoPedidos, ResultadoFluxo
from esteira.modelos import PedidoEmValidacao, PedidoExtraido
from esteira.politica import PlanoAdmissao
from esteira.provisionamento import Acesso

_LOG = logging.getLogger(__name__)
_CHAVE_ESTADO = "estado_pedido"


class RespostaRH(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    texto: str = Field(min_length=1)


class PendenciaDados(BaseModel):
    id: str
    tipo: Literal["dado_faltante"]
    mensagem: str


class AcessosPedido(BaseModel):
    criados: list[Acesso]
    revogados: list[Acesso]


class PedidoAPI(BaseModel):
    pedido_id: str
    situacao: Literal["aguardando_resposta", "concluido", "falhou"]
    pendencia: Annotated[PendenciaDados | PendenciaAprovacao, Field(discriminator="tipo")] | None
    pedido: PedidoExtraido | None
    acessos: AcessosPedido


class _EstadoPedido(BaseModel):
    publico: PedidoAPI
    interpretacao: PedidoEmValidacao | None = None
    retomada: RetomadaAprovacao | None = None
    trilha: list[ItemTrilha] = Field(default_factory=list)


class PedidoInexistente(LookupError):
    pass


class PendenciaInexistente(LookupError):
    pass


class RespostaIncompativel(ValueError):
    pass


class ServicoPedidos:
    def __init__(
        self,
        sessoes: BaseSessionService,
        fluxo: FluxoPedidos,
        admissao: FluxoAdmissao,
        desligamento: FluxoDesligamento,
    ) -> None:
        self._sessoes = sessoes
        self._fluxo = fluxo
        self._admissao = admissao
        self._desligamento = desligamento
        self._escrita = asyncio.Lock()

    async def abrir(self, texto: str) -> PedidoAPI:
        async with self._escrita:
            sessao = await self._sessoes.create_session(app_name=APP_NOME, user_id=USUARIO_RH)
            estado = _EstadoPedido(
                publico=PedidoAPI(
                    pedido_id=sessao.id,
                    situacao="falhou",
                    pendencia=None,
                    pedido=None,
                    acessos=AcessosPedido(criados=[], revogados=[]),
                )
            )
            with auditar(estado.trilha):
                try:
                    await self._avancar(estado, await self._fluxo.interpretar(texto))
                except Exception:
                    self._falhar(estado)
            await self._salvar(estado)
            return estado.publico

    async def consultar(self, pedido_id: str) -> PedidoAPI:
        return (await self._ler(pedido_id)).publico

    async def consultar_trilha(self, pedido_id: str) -> list[ItemTrilha]:
        return (await self._ler(pedido_id)).trilha

    async def responder(
        self, pedido_id: str, pendencia_id: str, resposta: RespostaRH | DecisaoGestor
    ) -> PedidoAPI:
        async with self._escrita:
            estado = await self._ler(pedido_id)
            pendencia = estado.publico.pendencia
            if pendencia is None or pendencia.id != pendencia_id:
                raise PendenciaInexistente(pendencia_id)
            if isinstance(pendencia, PendenciaDados) and not isinstance(resposta, RespostaRH):
                raise RespostaIncompativel("Informe o texto da resposta do RH.")
            if isinstance(pendencia, PendenciaAprovacao) and not isinstance(resposta, DecisaoGestor):
                raise RespostaIncompativel("Informe a decisão do gestor em aprovado.")

            with auditar(estado.trilha):
                try:
                    if isinstance(resposta, RespostaRH) and estado.interpretacao is not None:
                        registrar(
                            "resposta_rh", {"pendencia_id": pendencia_id, "texto": resposta.texto}
                        )
                        resultado = await self._fluxo.responder(estado.interpretacao, resposta.texto)
                        await self._avancar(estado, resultado)
                    elif (
                        isinstance(resposta, DecisaoGestor)
                        and isinstance(pendencia, PendenciaAprovacao)
                        and estado.retomada is not None
                    ):
                        registrar(
                            "decisao_gestor",
                            {
                                "pendencia_id": pendencia_id,
                                "gestor": pendencia.gestor.model_dump(mode="json"),
                                "aprovado": resposta.aprovado,
                            },
                        )
                        resultado_admissao = await self._admissao.retomar(
                            pedido_id, pendencia, estado.retomada, resposta
                        )
                        self._atualizar_admissao(estado, resultado_admissao)
                    else:
                        raise RuntimeError("A pendência registrada não tem os dados de retomada.")
                except Exception:
                    self._falhar(estado)
            await self._salvar(estado)
            return estado.publico

    async def _avancar(self, estado: _EstadoPedido, resultado: ResultadoFluxo) -> None:
        publico = estado.publico
        if isinstance(resultado, PedidoEmValidacao):
            estado.interpretacao = resultado
            publico.pedido = resultado.pedido
            publico.pendencia = PendenciaDados(
                id=uuid4().hex,
                tipo=resultado.pendencia.tipo,
                mensagem=resultado.pendencia.mensagem,
            )
            registrar(
                "pergunta_rh",
                {
                    **publico.pendencia.model_dump(mode="json"),
                    "campo": resultado.pendencia.campo,
                },
            )
            publico.situacao = "aguardando_resposta"
            return

        estado.interpretacao = None
        publico.pendencia = None
        publico.pedido = PedidoExtraido.model_validate(resultado.pedido, from_attributes=True)
        registrar("pedido_validado", resultado.pedido.model_dump(mode="json"))
        if isinstance(resultado, PlanoAdmissao):
            self._atualizar_admissao(
                estado, await self._admissao.iniciar(publico.pedido_id, resultado)
            )
        else:
            publico.acessos.revogados = await self._desligamento.executar(
                publico.pedido_id, resultado
            )
            publico.situacao = "concluido"

    def _atualizar_admissao(self, estado: _EstadoPedido, resultado: AdmissaoExecutada) -> None:
        estado.publico.acessos.criados = resultado.criados
        estado.publico.pendencia = resultado.pendencia
        estado.publico.situacao = "aguardando_resposta" if resultado.pendencia else "concluido"
        estado.retomada = resultado.retomada
        if resultado.pendencia is not None:
            registrar("aprovacao_solicitada", resultado.pendencia.model_dump(mode="json"))

    def _falhar(self, estado: _EstadoPedido) -> None:
        _LOG.exception("Falha no pedido %s", estado.publico.pedido_id)
        estado.publico.situacao = "falhou"
        estado.publico.pendencia = None
        estado.interpretacao = estado.retomada = None

    async def _ler(self, pedido_id: str) -> _EstadoPedido:
        sessao = await self._sessoes.get_session(
            app_name=APP_NOME, user_id=USUARIO_RH, session_id=pedido_id
        )
        if sessao is None or _CHAVE_ESTADO not in sessao.state:
            raise PedidoInexistente(pedido_id)
        return _EstadoPedido.model_validate(sessao.state[_CHAVE_ESTADO])

    async def _salvar(self, estado: _EstadoPedido) -> None:
        sessao = await self._sessoes.get_session(
            app_name=APP_NOME, user_id=USUARIO_RH, session_id=estado.publico.pedido_id
        )
        if sessao is None:
            raise PedidoInexistente(estado.publico.pedido_id)
        await self._sessoes.append_event(
            sessao,
            Event(
                author="api",
                invocation_id=uuid4().hex,
                state={_CHAVE_ESTADO: estado.model_dump(mode="json")},
            ),
        )
