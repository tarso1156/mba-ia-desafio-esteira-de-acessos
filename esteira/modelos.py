from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

TipoPedido = Literal["admissao", "desligamento"]
CampoPedido = Literal["tipo", "pessoa", "time", "cargo", "nivel"]


class PedidoExtraido(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    tipo: TipoPedido | None = None
    pessoa: str | None = None
    time: str | None = None
    cargo: str | None = None
    nivel: str | None = None

    @field_validator("pessoa", "time", "cargo", "nivel")
    @classmethod
    def vazio_como_ausente(cls, valor: str | None) -> str | None:
        return valor or None


class Gestor(BaseModel):
    nome: str
    email: str


class PedidoAdmissao(BaseModel):
    tipo: Literal["admissao"] = "admissao"
    pessoa: str
    time: str
    cargo: str
    nivel: str
    email: str
    gestor: Gestor


class PedidoDesligamento(BaseModel):
    tipo: Literal["desligamento"] = "desligamento"
    pessoa: str
    email: str


class PendenciaRH(BaseModel):
    tipo: Literal["dado_faltante"] = "dado_faltante"
    campo: CampoPedido
    mensagem: str


class PedidoEmValidacao(BaseModel):
    pedido: PedidoExtraido
    pendencia: PendenciaRH


type ResultadoInterpretacao = PedidoAdmissao | PedidoDesligamento | PedidoEmValidacao
