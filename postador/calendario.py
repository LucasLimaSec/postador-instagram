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

import hashlib
import re
from datetime import date, datetime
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


# ------------------------------------------------- /post no Telegram

USO_POST = (
    "Uso: /post formato | tema | gancho [| data] [| fatos: ...]\n"
    "formato: imagem, carrossel ou reels\n"
    "data (opcional): 15/12, 15/12/2026, hoje ou amanhã — sem data, vai para a Manus agora\n"
    'Ex.: /post carrossel | Golpe do falso suporte | "Ninguém do banco pede para instalar app."'
)


def _data(texto: str, hoje: date) -> str:
    t = texto.strip().lower()
    if t == "hoje":
        return hoje.isoformat()
    if t in ("amanhã", "amanha"):
        return date.fromordinal(hoje.toordinal() + 1).isoformat()
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?", t)
    if m:
        dia, mes, ano = int(m[1]), int(m[2]), m[3]
        if ano:
            d = date(int(ano) + (2000 if len(ano) == 2 else 0), mes, dia)
        else:
            d = date(hoje.year, mes, dia)
            if d < hoje:  # 05/01 digitado em dezembro é o ano que vem
                d = date(hoje.year + 1, mes, dia)
        return d.isoformat()
    return date.fromisoformat(t).isoformat()


def de_comando(texto: str, hoje: date | None = None) -> dict:
    """`/post formato | tema | gancho [| data] [| fatos: ...]` -> item no
    mesmo formato do YAML. Sem data = hoje (vai para a Manus na hora).
    Levanta ErroCalendario com a mensagem de uso se algo estiver errado."""
    hoje = hoje or date.today()
    corpo = re.sub(r"^/post(@\w+)?", "", texto.strip(), count=1).strip()
    partes = [p.strip() for p in corpo.split("|")]
    if len(partes) < 3 or not all(partes[:3]):
        raise ErroCalendario(USO_POST)
    formato, tema, gancho = partes[0].lower(), partes[1], partes[2].strip("\"'“”")
    if formato not in FORMATOS:
        raise ErroCalendario(f"formato {formato!r} não existe.\n\n{USO_POST}")

    data, fatos, resto = hoje.isoformat(), None, partes[3:]
    if resto and not resto[0].lower().startswith("fatos"):
        try:
            data = _data(resto.pop(0), hoje)
        except ValueError:
            raise ErroCalendario(f"data inválida.\n\n{USO_POST}") from None
    if resto:
        fatos = re.sub(r"^fatos\s*:\s*", "", " | ".join(resto), flags=re.I).strip() or None

    carimbo = datetime.now().strftime("%Y%m%d-%H%M%S")
    sufixo = hashlib.sha256(f"{tema}{gancho}".encode()).hexdigest()[:6]
    return {"id": f"tg-{carimbo}-{sufixo}", "data": data, "formato": formato,
            "pilar": None, "tema": tema, "gancho": gancho, "fatos": fatos}
