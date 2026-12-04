"""Calendário editorial — a segunda fonte da fila, ao lado das notícias.

Os posts do plano de marketing (tema, formato, gancho e data) ficam em
`config/calendario.yaml` (ou `config/calendario.local.yaml`, fora do git,
que vale no lugar dele). `importar` grava cada item na fila como `nova`,
com `origem='calendario'`; o orquestrador só dispara quando a data de
postar chega perto (`calendario.antecedencia_dias` no marca.yaml).

Reimportar é seguro: o id é o hash de `calendario://<id>`. Enquanto o
post não foi para a Manus, mudar data, gancho ou fatos no YAML atualiza a
fila; depois disso, o YAML não mexe mais nele.
"""

from datetime import date
from pathlib import Path

import yaml

from .fila import cliente as fila
from .manus.prompt import FORMATOS

CAMINHO = fila.RAIZ / "config" / "calendario.yaml"
CAMINHO_LOCAL = fila.RAIZ / "config" / "calendario.local.yaml"

# Marcador de fato que só você sabe. Post com ele não vai para a Manus:
# o prompt proíbe inventar fatos, e um buraco viraria texto genérico.
PENDENTE = "PREENCHA"


class ErroCalendario(ValueError):
    pass


def caminho_padrao() -> Path:
    return CAMINHO_LOCAL if CAMINHO_LOCAL.is_file() else CAMINHO


def carregar(caminho: str | Path | None = None) -> list[dict]:
    caminho = Path(caminho or caminho_padrao())
    dados = yaml.safe_load(caminho.read_text(encoding="utf-8")) or {}
    itens = dados.get("posts") if isinstance(dados, dict) else dados
    if not isinstance(itens, list):
        raise ErroCalendario(f"{caminho}: esperava uma lista em `posts:`")

    erros, vistos = [], set()
    for n, item in enumerate(itens, 1):
        onde = f"post {n} ({item.get('id', 'sem id')})" if isinstance(item, dict) else f"post {n}"
        if not isinstance(item, dict):
            erros.append(f"{onde}: não é um mapa")
            continue
        for campo in ("id", "data", "formato", "tema", "gancho"):
            if not str(item.get(campo) or "").strip():
                erros.append(f"{onde}: falta `{campo}`")
        # YAML lê 2026-12-07 como date; aceita os dois.
        if isinstance(item.get("data"), date):
            item["data"] = item["data"].isoformat()
        try:
            date.fromisoformat(str(item.get("data")))
        except ValueError:
            erros.append(f"{onde}: data {item.get('data')!r} não é AAAA-MM-DD")
        if item.get("formato") not in FORMATOS:
            erros.append(f"{onde}: formato {item.get('formato')!r} (use {', '.join(FORMATOS)})")
        if item.get("id") in vistos:
            erros.append(f"{onde}: id repetido")
        vistos.add(item.get("id"))
    if erros:
        raise ErroCalendario("\n".join(erros))
    return itens


def pendente(post) -> bool:
    return PENDENTE in (post["fatos"] or "")


def importar(con, caminho: str | Path | None = None) -> dict:
    contagem = {"novo": 0, "atualizado": 0, "igual": 0, "travado": 0}
    for item in carregar(caminho):
        contagem[fila.inserir_calendario(con, item)] += 1
    return contagem
