from collections.abc import AsyncIterator
from dataclasses import dataclass
from functools import partial
from typing import Literal

from google.adk import Context, Runner, Workflow
from google.adk.apps import App, ResumabilityConfig
from google.adk.events import RequestInput
from google.adk.sessions import BaseSessionService
from google.adk.workflow import FunctionNode, JoinNode
from google.genai import types
from pydantic import BaseModel, ConfigDict, StrictBool

from esteira.fluxo import APP_NOME, USUARIO_RH
from esteira.modelos import Gestor
from esteira.politica import PlanoAdmissao
from esteira.provisionamento import SISTEMAS, Acesso, Provisionador, Sistema, listar_acessos


class DecisaoGestor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    aprovado: StrictBool


class PendenciaAprovacao(BaseModel):
    id: str
    tipo: Literal["aprovacao"]
    mensagem: str
    gestor: Gestor
    acessos_sensiveis: list[Acesso]


class RetomadaAprovacao(BaseModel):
    invocacao_id: str
    funcao: str


class _LoteCriado(BaseModel):
    criados: list[Acesso]


class _LoteParaCriar(BaseModel):
    email: str
    acessos: list[Acesso]


@dataclass
class AdmissaoExecutada:
    criados: list[Acesso]
    pendencia: PendenciaAprovacao | None = None
    retomada: RetomadaAprovacao | None = None


def concluir_admissao(node_input: dict[str, _LoteCriado]) -> _LoteCriado:
    return _LoteCriado(
        criados=node_input["criar_comuns"].criados + node_input["criar_sensiveis"].criados
    )


def reunir_sistemas(node_input: dict[Sistema, _LoteCriado]) -> _LoteCriado:
    return _LoteCriado(
        criados=[acesso for sistema in SISTEMAS for acesso in node_input[sistema].criados]
    )


class FluxoAdmissao:
    def __init__(self, sessoes: BaseSessionService, provisionador: Provisionador) -> None:
        self._provisionador = provisionador
        juntar_sistemas = JoinNode(name="juntar_sistemas")
        ramos = [
            FunctionNode(func=partial(self._criar_no_sistema, sistema=sistema), name=sistema)
            for sistema in SISTEMAS
        ]
        self._provisionar_lote = Workflow(
            name="provisionar_lote",
            edges=[("START", ramo, juntar_sistemas) for ramo in ramos]
            + [(juntar_sistemas, reunir_sistemas)],
        )

        comuns = FunctionNode(
            func=self._criar_comuns, name="criar_comuns", rerun_on_resume=True
        )
        sensiveis = FunctionNode(
            func=self._criar_sensiveis, name="criar_sensiveis", rerun_on_resume=True
        )
        juncao = JoinNode(name="reunir_acessos")
        workflow = Workflow(
            name="admissao",
            edges=[
                ("START", comuns, juncao),
                ("START", sensiveis, juncao),
                (juncao, concluir_admissao),
            ],
        )
        app = App(
            name=APP_NOME,
            root_agent=workflow,
            resumability_config=ResumabilityConfig(is_resumable=True),
        )
        self._runner = Runner(app=app, session_service=sessoes)

    async def fechar(self) -> None:
        await self._runner.close()

    async def _criar_comuns(self, ctx: Context, node_input: PlanoAdmissao) -> _LoteCriado:
        email = node_input.pedido.email
        return await self._executar_lote(ctx, email, listar_acessos(email, node_input.comuns))

    async def _criar_sensiveis(
        self, ctx: Context, node_input: PlanoAdmissao
    ) -> AsyncIterator[RequestInput | _LoteCriado]:
        email = node_input.pedido.email
        sensiveis = listar_acessos(email, node_input.sensiveis)
        if not sensiveis:
            yield _LoteCriado(criados=[])
            return

        resposta = next(iter(ctx.resume_inputs.values()), None)
        if resposta is None:
            gestor = node_input.pedido.gestor
            pergunta = RequestInput(
                message=f"{gestor.nome} aprova os acessos sensíveis de {node_input.pedido.pessoa}?",
                payload={
                    "gestor": gestor.model_dump(mode="json"),
                    "acessos_sensiveis": [acesso.model_dump(mode="json") for acesso in sensiveis],
                },
                response_schema=DecisaoGestor,
            )
            yield pergunta
            return

        decisao = DecisaoGestor.model_validate(resposta)
        if decisao.aprovado:
            yield await self._executar_lote(ctx, email, sensiveis)
        else:
            yield _LoteCriado(criados=[])

    async def _executar_lote(
        self, ctx: Context, email: str, acessos: list[Acesso]
    ) -> _LoteCriado:
        lote = _LoteParaCriar(email=email, acessos=acessos)
        resultado = await ctx.run_node(self._provisionar_lote, lote.model_dump())
        return _LoteCriado.model_validate(resultado)

    async def _criar_no_sistema(
        self, ctx: Context, node_input: _LoteParaCriar, sistema: Sistema
    ) -> _LoteCriado:
        criados = [acesso for acesso in node_input.acessos if acesso.sistema == sistema]
        for acesso in criados:
            await self._provisionador.criar(node_input.email, acesso, pedido_id=ctx.session.id)
        return _LoteCriado(criados=criados)

    async def iniciar(self, pedido_id: str, plano: PlanoAdmissao) -> AdmissaoExecutada:
        mensagem = types.Content(role="user", parts=[types.Part(text=plano.model_dump_json())])
        return await self._executar(pedido_id, mensagem)

    async def retomar(
        self,
        pedido_id: str,
        pendencia: PendenciaAprovacao,
        retomada: RetomadaAprovacao,
        decisao: DecisaoGestor,
    ) -> AdmissaoExecutada:
        resposta = types.FunctionResponse(
            id=pendencia.id, name=retomada.funcao, response=decisao.model_dump(mode="json")
        )
        mensagem = types.Content(role="user", parts=[types.Part(function_response=resposta)])
        return await self._executar(pedido_id, mensagem, retomada.invocacao_id)

    async def _executar(
        self, pedido_id: str, mensagem: types.Content, invocacao_id: str | None = None
    ) -> AdmissaoExecutada:
        pendencia = retomada = comuns = final = None
        async for evento in self._runner.run_async(
            user_id=USUARIO_RH, session_id=pedido_id, new_message=mensagem,
            invocation_id=invocacao_id,
        ):
            if evento.error_code:
                raise RuntimeError(evento.error_message or evento.error_code)
            caminho = evento.node_info.path or ""
            no = caminho.rsplit("/", 1)[-1].split("@", 1)[0]
            if no == "criar_comuns" and evento.output is not None:
                comuns = _LoteCriado.model_validate(evento.output)
            if no == "concluir_admissao" and evento.output is not None:
                final = _LoteCriado.model_validate(evento.output)
            for chamada in evento.get_function_calls():
                if chamada.id and chamada.name and chamada.id in (evento.long_running_tool_ids or ()):
                    argumentos = chamada.args or {}
                    pendencia = PendenciaAprovacao.model_validate({
                        "id": chamada.id,
                        "tipo": "aprovacao",
                        "mensagem": argumentos["message"],
                        **argumentos["payload"],
                    })
                    retomada = RetomadaAprovacao(
                        invocacao_id=evento.invocation_id, funcao=chamada.name
                    )

        if final is not None:
            return AdmissaoExecutada(criados=final.criados)
        if pendencia is not None and comuns is not None:
            return AdmissaoExecutada(criados=comuns.criados, pendencia=pendencia, retomada=retomada)
        raise RuntimeError("O workflow de admissão terminou sem um resultado.")
