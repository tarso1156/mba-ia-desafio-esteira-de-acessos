import os

from google.adk.models import BaseLlm

from esteira.diretorio import Diretorio
from esteira.extrator import ExtratorPedidos, chave_textual, sem_acentos
from esteira.modelos import (
    CampoPedido,
    PedidoAdmissao,
    PedidoDesligamento,
    PedidoEmValidacao,
    PedidoExtraido,
    PendenciaRH,
    ResultadoInterpretacao,
)

_PERGUNTAS: dict[CampoPedido, str] = {
    "tipo": "O pedido é de admissão ou de desligamento?",
    "pessoa": "Qual é o nome completo da pessoa?",
    "time": "Qual é o time da pessoa?",
    "cargo": "Qual é o cargo da pessoa?",
    "nivel": "Qual é o nível de senioridade da pessoa?",
}


def _pedir_dado(
    pedido: PedidoExtraido, campo: CampoPedido, *, invalido: bool = False
) -> PedidoEmValidacao:
    mensagem = _PERGUNTAS[campo]
    if invalido:
        mensagem = f"O diretório não reconheceu «{getattr(pedido, campo)}». {mensagem}"
    return PedidoEmValidacao(
        pedido=pedido,
        pendencia=PendenciaRH(campo=campo, mensagem=mensagem),
    )


def _corresponde(informado: str, oficial: str) -> bool:
    informado = chave_textual(informado)
    oficial = chave_textual(oficial)
    if informado == oficial:
        return True
    primeiro, separador, restante = oficial.partition(" ")
    return primeiro.endswith("o") and informado == f"{primeiro[:-1]}a{separador}{restante}"


class InterpretadorPedidos:
    def __init__(
        self, *, modelo: str | BaseLlm | None = None, diretorio_url: str | None = None
    ) -> None:
        self._extrator = ExtratorPedidos(
            modelo or os.getenv("NIMBUS_MODELO_EXTRATOR", "gemini-flash-latest")
        )
        self._diretorio_url = diretorio_url or os.getenv(
            "NIMBUS_DIRETORIO_URL", "http://localhost:8765/mcp"
        )

    async def interpretar(self, texto: str) -> ResultadoInterpretacao:
        return await self._validar(await self._extrator.extrair(texto))

    async def responder(
        self, pendente: PedidoEmValidacao, texto: str
    ) -> ResultadoInterpretacao:
        campo_solicitado = pendente.pendencia.campo
        resposta = await self._extrator.extrair(texto, campo_solicitado)
        alteracoes = {
            campo: valor
            for campo, valor in resposta.model_dump(exclude_none=True).items()
            if campo == campo_solicitado or getattr(pendente.pedido, campo) is None
        }
        return await self._validar(pendente.pedido.model_copy(update=alteracoes))

    async def _validar(self, pedido: PedidoExtraido) -> ResultadoInterpretacao:
        if pedido.tipo is None:
            return _pedir_dado(pedido, "tipo")
        if pedido.pessoa is None:
            return _pedir_dado(pedido, "pessoa")

        if pedido.tipo == "desligamento":
            return await self._validar_desligamento(pedido, pedido.pessoa)
        return await self._validar_admissao(pedido, pedido.pessoa)

    async def _validar_desligamento(
        self, pedido: PedidoExtraido, pessoa: str
    ) -> PedidoDesligamento | PedidoEmValidacao:
        async with Diretorio.conectar(self._diretorio_url) as diretorio:
            colaborador = await diretorio.consultar_colaborador(" ".join(pessoa.split()))
        if colaborador is None:
            return _pedir_dado(pedido, "pessoa", invalido=True)
        return PedidoDesligamento(pessoa=colaborador.nome, email=colaborador.email)

    async def _validar_admissao(
        self, pedido: PedidoExtraido, pessoa: str
    ) -> PedidoAdmissao | PedidoEmValidacao:
        nomes = pessoa.split()
        if len(nomes) < 2 or "@" in pessoa:
            return _pedir_dado(pedido, "pessoa")
        if pedido.time is None:
            return _pedir_dado(pedido, "time")

        async with Diretorio.conectar(self._diretorio_url) as diretorio:
            time = await diretorio.consultar_time(" ".join(pedido.time.split()))
            if time is None:
                return _pedir_dado(pedido, "time", invalido=True)
            if pedido.cargo is None:
                return _pedir_dado(pedido, "cargo")
            catalogo = await diretorio.listar_cargos()

        cargo = next(
            (
                cargo.id
                for cargo in catalogo.cargos
                if _corresponde(pedido.cargo, cargo.nome) or _corresponde(pedido.cargo, cargo.id)
            ),
            None,
        )
        if cargo is None:
            return _pedir_dado(pedido, "cargo", invalido=True)
        if pedido.nivel is None:
            return _pedir_dado(pedido, "nivel")
        nivel = next(
            (nivel for nivel in catalogo.niveis if _corresponde(pedido.nivel, nivel)),
            None,
        )
        if nivel is None:
            return _pedir_dado(pedido, "nivel", invalido=True)

        email = sem_acentos(f"{nomes[0]}.{nomes[-1]}".lower()) + "@nimbus.dev"
        return PedidoAdmissao(
            pessoa=" ".join(nomes),
            time=time.id,
            cargo=cargo,
            nivel=nivel,
            email=email,
            gestor=time.gestor,
        )
