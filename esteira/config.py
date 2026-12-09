"""Configuração lida do ambiente (e do arquivo .env na raiz do projeto)."""

import os
from pathlib import Path

from dotenv import load_dotenv

RAIZ = Path(__file__).resolve().parent.parent
load_dotenv(RAIZ / ".env")

CAMINHO_POLITICA = RAIZ / "dados" / "politica.json"
PASTA_VAR = RAIZ / "var"
CAMINHO_BANCO = PASTA_VAR / "esteira.db"
CAMINHO_SESSOES = PASTA_VAR / "esteira-sessoes.db"

MODELO = os.environ.get("ESTEIRA_MODELO", "gemini-3.5-flash")
URL_SISTEMAS = os.environ.get("NIMBUS_SISTEMAS_URL", "http://localhost:8100").rstrip("/")
URL_DIRETORIO = os.environ.get("NIMBUS_DIRETORIO_URL", "http://localhost:8765/mcp")
HOST_API = os.environ.get("ESTEIRA_HOST", "127.0.0.1")
PORTA_API = int(os.environ.get("ESTEIRA_PORTA", "8000"))

NOME_APP = "esteira_acessos"
USUARIO = "rh"
