from pathlib import Path

from pydantic import BaseModel, ConfigDict

from esteira.modelos import PedidoAdmissao, PedidoDesligamento

_CAMINHO_POLITICA = Path(__file__).resolve().parent.parent / "dados" / "politica.json"
_COLECOES = ("times_github", "canais", "papeis_nuvem")


class Acessos(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: bool = False
    times_github: tuple[str, ...] = ()
    canais: tuple[str, ...] = ()
    papeis_nuvem: tuple[str, ...] = ()


class PlanoAdmissao(BaseModel):
    pedido: PedidoAdmissao
    comuns: Acessos
    sensiveis: Acessos


class PlanoDesligamento(BaseModel):
    pedido: PedidoDesligamento
    times_github: tuple[str, ...]
    canais: tuple[str, ...]


class PoliticaAcessos(BaseModel):
    model_config = ConfigDict(extra="forbid")

    todos: Acessos
    por_time: dict[str, Acessos]
    por_nivel: dict[str, Acessos]
    sensiveis: Acessos

    @classmethod
    def carregar(cls, caminho: Path = _CAMINHO_POLITICA) -> "PoliticaAcessos":
        return cls.model_validate_json(caminho.read_text(encoding="utf-8"))

    def planejar(self, pedido: PedidoAdmissao) -> PlanoAdmissao:
        vazio = Acessos()
        camadas = (
            self.todos,
            self.por_time.get(pedido.time, vazio),
            self.por_nivel.get(pedido.nivel, vazio),
        )
        tem_email = any(camada.email for camada in camadas)
        comuns = {}
        sensiveis = {}
        for campo in _COLECOES:
            recursos = dict.fromkeys(
                recurso for camada in camadas for recurso in getattr(camada, campo)
            )
            marcados = set(getattr(self.sensiveis, campo))
            comuns[campo] = tuple(recurso for recurso in recursos if recurso not in marcados)
            sensiveis[campo] = tuple(recurso for recurso in recursos if recurso in marcados)

        return PlanoAdmissao(
            pedido=pedido,
            comuns=Acessos(email=tem_email and not self.sensiveis.email, **comuns),
            sensiveis=Acessos(email=tem_email and self.sensiveis.email, **sensiveis),
        )

    def planejar_desligamento(self, pedido: PedidoDesligamento) -> PlanoDesligamento:
        camadas = (self.todos, *self.por_time.values(), *self.por_nivel.values(), self.sensiveis)
        return PlanoDesligamento(
            pedido=pedido,
            times_github=tuple(
                dict.fromkeys(time for camada in camadas for time in camada.times_github)
            ),
            canais=tuple(dict.fromkeys(canal for camada in camadas for canal in camada.canais)),
        )
