from functools import partial

from google.adk import Context, Runner, Workflow
from google.adk.sessions import BaseSessionService
from google.adk.workflow import FunctionNode, JoinNode
from google.genai import types
from pydantic import BaseModel

from esteira.fluxo import APP_NOME, USUARIO_RH
from esteira.politica import PlanoDesligamento
from esteira.provisionamento import SISTEMAS, Acesso, Provisionador, Sistema


class _Revogacoes(BaseModel):
    revogados: list[Acesso]


def concluir_desligamento(node_input: dict[Sistema, _Revogacoes]) -> _Revogacoes:
    return _Revogacoes(
        revogados=[acesso for sistema in SISTEMAS for acesso in node_input[sistema].revogados]
    )


class FluxoDesligamento:
    def __init__(self, sessoes: BaseSessionService, provisionador: Provisionador) -> None:
        self._provisionador = provisionador
        juncao = JoinNode(name="reunir_revogacoes")
        ramos = [
            FunctionNode(func=partial(self._revogar_no_sistema, sistema=sistema), name=sistema)
            for sistema in SISTEMAS
        ]
        workflow = Workflow(
            name="desligamento",
            edges=[("START", ramo, juncao) for ramo in ramos]
            + [(juncao, concluir_desligamento)],
        )
        self._runner = Runner(app_name=APP_NOME, node=workflow, session_service=sessoes)

    async def fechar(self) -> None:
        await self._runner.close()

    async def _revogar_no_sistema(
        self, ctx: Context, node_input: PlanoDesligamento, sistema: Sistema
    ) -> _Revogacoes:
        email = node_input.pedido.email
        pedido_id = ctx.session.id
        if sistema == "nuvem":
            return _Revogacoes(
                revogados=await self._provisionador.revogar_nuvem(email, pedido_id=pedido_id)
            )

        recursos = {
            "email": (email,),
            "github": node_input.times_github,
            "chat": node_input.canais,
        }[sistema]
        revogados = []
        for recurso in recursos:
            if await self._provisionador.revogar(email, sistema, recurso, pedido_id=pedido_id):
                revogados.append(Acesso(sistema=sistema, recurso=recurso))
        return _Revogacoes(revogados=revogados)

    async def executar(self, pedido_id: str, plano: PlanoDesligamento) -> list[Acesso]:
        mensagem = types.Content(role="user", parts=[types.Part(text=plano.model_dump_json())])
        resultado = None
        async for evento in self._runner.run_async(
            user_id=USUARIO_RH, session_id=pedido_id, new_message=mensagem
        ):
            if evento.error_code:
                raise RuntimeError(evento.error_message or evento.error_code)
            caminho = evento.node_info.path or ""
            no = caminho.rsplit("/", 1)[-1].split("@", 1)[0]
            if no == "concluir_desligamento" and evento.output is not None:
                resultado = _Revogacoes.model_validate(evento.output)

        if resultado is None:
            raise RuntimeError("O workflow de desligamento terminou sem um resultado.")
        return resultado.revogados
