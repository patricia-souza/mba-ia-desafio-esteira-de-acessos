"""Garantia 1: a lista de acessos sai de dados/politica.json, aplicada em código.

Nada aqui depende do modelo: a entrada é o time e o nível já conferidos no
diretório, e a saída é o plano de acessos, separado entre o que pode ser criado
de imediato e o que é sensível e depende do gestor.
"""

import json
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from typing import Any

from esteira.config import CAMINHO_POLITICA

BLOCOS = ("times_github", "canais", "papeis_nuvem")


def carregar_politica() -> dict[str, Any]:
    with CAMINHO_POLITICA.open(encoding="utf-8") as arquivo:
        return json.load(arquivo)


def _sem_repetir(itens: list[str]) -> list[str]:
    return list(dict.fromkeys(itens))


@dataclass
class PlanoAcessos:
    """Acessos de uma pessoa por sistema, separados entre comuns e sensíveis."""

    email: bool = False
    comuns: dict[str, list[str]] = field(default_factory=lambda: {b: [] for b in BLOCOS})
    sensiveis: dict[str, list[str]] = field(default_factory=lambda: {b: [] for b in BLOCOS})

    @property
    def tem_sensiveis(self) -> bool:
        return any(self.sensiveis.values())

    def para_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def de_dict(cls, dados: dict[str, Any]) -> "PlanoAcessos":
        return cls(email=dados["email"], comuns=dados["comuns"], sensiveis=dados["sensiveis"])


def calcular_plano(time: str, nivel: str, politica: dict[str, Any] | None = None) -> PlanoAcessos:
    """Soma `todos`, o bloco do time e o bloco do nível, e separa os sensíveis."""
    politica = politica or carregar_politica()
    camadas = (
        politica.get("todos", {}),
        politica.get("por_time", {}).get(time, {}),
        politica.get("por_nivel", {}).get(nivel, {}),
    )
    marcados = politica.get("sensiveis", {})
    comuns: dict[str, list[str]] = {}
    sensiveis: dict[str, list[str]] = {}
    for bloco in BLOCOS:
        total = _sem_repetir([item for camada in camadas for item in camada.get(bloco, [])])
        sensiveis[bloco] = [item for item in total if item in marcados.get(bloco, [])]
        comuns[bloco] = [item for item in total if item not in sensiveis[bloco]]
    return PlanoAcessos(
        email=any(camada.get("email", False) for camada in camadas),
        comuns=comuns,
        sensiveis=sensiveis,
    )


def escopo_revogacao(politica: dict[str, Any] | None = None) -> dict[str, list[str]]:
    """Todos os times do GitHub e canais que aparecem em qualquer bloco da política."""
    politica = politica or carregar_politica()
    blocos = [politica.get("todos", {}), politica.get("sensiveis", {})]
    blocos += list(politica.get("por_time", {}).values())
    blocos += list(politica.get("por_nivel", {}).values())
    return {
        "times_github": sorted({t for b in blocos for t in b.get("times_github", [])}),
        "canais": sorted({c for b in blocos for c in b.get("canais", [])}),
    }


def sem_acento(texto: str) -> str:
    decomposto = unicodedata.normalize("NFKD", texto)
    return "".join(c for c in decomposto if not unicodedata.combining(c))


def gerar_email(nome_completo: str) -> str:
    """Regra 3: primeiro nome e último sobrenome, minúsculas, sem acentos, com ponto."""
    partes = [re.sub(r"[^a-z]", "", sem_acento(p).lower()) for p in nome_completo.split()]
    partes = [p for p in partes if p]
    if len(partes) < 2:
        raise ValueError(f"nome incompleto para gerar e-mail: {nome_completo!r}")
    return f"{partes[0]}.{partes[-1]}@nimbus.dev"
