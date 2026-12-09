"""Persistência própria da esteira: os pedidos e a trilha de auditoria.

Fica em SQLite (`var/esteira.db`), separada das sessões do ADK, para que a API
responda `GET /pedidos/{id}` e `GET /pedidos/{id}/trilha` mesmo depois de um
reinício, sem depender de reconstruir nada a partir dos eventos.
"""

import json
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

from esteira.config import CAMINHO_BANCO

_trava = threading.Lock()
_conexao: sqlite3.Connection | None = None

ESQUEMA = """
CREATE TABLE IF NOT EXISTS pedidos (
    id TEXT PRIMARY KEY,
    criado_em TEXT NOT NULL,
    texto TEXT NOT NULL,
    situacao TEXT NOT NULL,
    pendencia TEXT,
    pedido TEXT,
    criados TEXT NOT NULL DEFAULT '[]',
    revogados TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS trilha (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    pedido_id TEXT NOT NULL,
    horario TEXT NOT NULL,
    etapa TEXT NOT NULL,
    detalhe TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS trilha_pedido ON trilha (pedido_id, seq);
"""


def agora() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _db() -> sqlite3.Connection:
    global _conexao
    if _conexao is None:
        CAMINHO_BANCO.parent.mkdir(parents=True, exist_ok=True)
        _conexao = sqlite3.connect(CAMINHO_BANCO, check_same_thread=False, isolation_level=None)
        _conexao.row_factory = sqlite3.Row
        _conexao.execute("PRAGMA journal_mode=WAL")
        _conexao.executescript(ESQUEMA)
    return _conexao


def _json(valor: Any) -> str:
    return json.dumps(valor, ensure_ascii=False, default=str)


# Trilha


def registrar(pedido_id: str, etapa: str, detalhe: Any) -> None:
    """Acrescenta um item à trilha do pedido. Nunca reescreve itens anteriores."""
    with _trava:
        _db().execute(
            "INSERT INTO trilha (pedido_id, horario, etapa, detalhe) VALUES (?, ?, ?, ?)",
            (pedido_id, agora(), etapa, _json(detalhe)),
        )


def trilha(pedido_id: str) -> list[dict[str, Any]]:
    with _trava:
        linhas = _db().execute(
            "SELECT seq, horario, etapa, detalhe FROM trilha WHERE pedido_id = ? ORDER BY seq", (pedido_id,)
        ).fetchall()
    return [
        {"seq": l["seq"], "horario": l["horario"], "etapa": l["etapa"], "detalhe": json.loads(l["detalhe"])}
        for l in linhas
    ]


# Pedidos


def criar_pedido(pedido_id: str, texto: str) -> None:
    with _trava:
        _db().execute(
            "INSERT INTO pedidos (id, criado_em, texto, situacao) VALUES (?, ?, ?, 'em_andamento')",
            (pedido_id, agora(), texto),
        )


def obter_pedido(pedido_id: str) -> dict[str, Any] | None:
    with _trava:
        linha = _db().execute("SELECT * FROM pedidos WHERE id = ?", (pedido_id,)).fetchone()
    if linha is None:
        return None
    return {
        "id": linha["id"],
        "texto": linha["texto"],
        "situacao": linha["situacao"],
        "pendencia": json.loads(linha["pendencia"]) if linha["pendencia"] else None,
        "pedido": json.loads(linha["pedido"]) if linha["pedido"] else None,
        "criados": json.loads(linha["criados"]),
        "revogados": json.loads(linha["revogados"]),
    }


def atualizar_pedido(pedido_id: str, **campos: Any) -> None:
    """Atualiza situacao, pendencia e/ou pedido (estruturado)."""
    permitidos = {"situacao", "pendencia", "pedido"}
    if not campos or set(campos) - permitidos:
        raise ValueError(f"campos inválidos: {sorted(campos)}")
    atribuicoes = ", ".join(f"{nome} = ?" for nome in campos)
    valores = [c if nome == "situacao" else (_json(c) if c is not None else None) for nome, c in campos.items()]
    with _trava:
        _db().execute(f"UPDATE pedidos SET {atribuicoes} WHERE id = ?", (*valores, pedido_id))


def tomar_pendencia(pedido_id: str, pendencia_id: str) -> dict[str, Any] | None:
    """Consome a pendência atômica: devolve-a e limpa, ou None se não for a atual.

    É o que garante o 409 para a mesma resposta enviada duas vezes.
    """
    with _trava:
        conexao = _db()
        linha = conexao.execute("SELECT pendencia FROM pedidos WHERE id = ?", (pedido_id,)).fetchone()
        if linha is None or not linha["pendencia"]:
            return None
        pendencia = json.loads(linha["pendencia"])
        if pendencia.get("id") != pendencia_id:
            return None
        conexao.execute(
            "UPDATE pedidos SET pendencia = NULL, situacao = 'em_andamento' WHERE id = ?", (pedido_id,)
        )
        return pendencia


def adicionar_acesso(pedido_id: str, lista: str, item: str) -> None:
    """Acrescenta um item a `criados` ou `revogados`, sem repetir."""
    if lista not in ("criados", "revogados"):
        raise ValueError(lista)
    with _trava:
        conexao = _db()
        linha = conexao.execute(f"SELECT {lista} FROM pedidos WHERE id = ?", (pedido_id,)).fetchone()
        if linha is None:
            return
        itens = json.loads(linha[lista])
        if item not in itens:
            itens.append(item)
            conexao.execute(f"UPDATE pedidos SET {lista} = ? WHERE id = ?", (_json(itens), pedido_id))
