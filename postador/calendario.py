"""Calendário editorial — a fonte principal da fila (as notícias do
curador ficam desligadas por padrão: `noticias: false` no marca.yaml).

O calendário mora na fila (SQLite) e é montado e editado pelo Telegram:
/calendario (vários posts de uma vez), /post (um), /editar, /cancelar,
/agenda e /ver. O orquestrador só dispara quando a data de postar chega
perto (`calendario.antecedencia_dias` no marca.yaml).

`config/calendario.yaml` (ou `calendario.local.yaml`) continua servindo
para carregar um plano inteiro de uma vez (`importar-calendario`). O
ciclo não importa mais sozinho. Reimportar é seguro: o id é o hash de
`calendario://<id>`; enquanto o post é `nova`, o YAML atualiza data, gancho
e fatos — menos de post que você já editou pelo Telegram, que vale mais.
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


# ------------------------------------------------- montar e editar pelo bot

USO_CALENDARIO = (
    "Uso: /calendario e, nas linhas de baixo, um post por linha:\n"
    "data | formato | tema | gancho [| fatos: ...]\n\n"
    "Ex.:\n/calendario\n"
    '05/01 | carrossel | Golpe do falso suporte | "Ninguém do banco pede para instalar app."\n'
    "07/01 | reels | Meu setup | Esse é o lugar onde eu estudo. | fatos: uso Kali no notebook"
)

USO_EDITAR = (
    "Uso: /editar <id> <campo> <valor>\n"
    "campos: data, tema, gancho, fatos, formato, pilar\n"
    "Ex.: /editar 1a2b3c4d data 12/01\n"
    "     /editar 1a2b3c4d gancho Senha forte não precisa ser difícil.\n\n"
    "Arte (post em revisão): /editar <id> <imagem>, <prompt>\n"
    "imagem: 1, 2... (ou 2 e 4) ou todas; a vírgula separa do prompt\n"
    "Ex.: /editar 1a2b3c4d todas, texto no centro e dentro da borda\n"
    "     /editar 1a2b3c4d 2, troque o fundo por azul-escuro\n"
    "O id são os 8 caracteres que aparecem na /agenda."
)

# Depois que o post foi para a Manus, só a data muda (é o lembrete de quando
# postar); o resto já virou texto e arte — ajuste pelo ✏️ e pelo 🎨.
STATUS_SO_DATA = {"gerando", "aguardando_revisao"}


def de_linha(linha: str, hoje: date | None = None) -> dict:
    """Uma linha do /calendario: `data | formato | tema | gancho [| fatos: ...]`.
    A data é obrigatória (é um calendário)."""
    hoje = hoje or date.today()
    partes = [p.strip() for p in linha.split("|")]
    if len(partes) < 4 or not all(partes[:4]):
        raise ErroCalendario("faltam campos (data | formato | tema | gancho)")
    try:
        data = _data(partes[0], hoje)
    except ValueError:
        raise ErroCalendario(f"data inválida: {partes[0]!r}") from None
    # Mesmo formato do /post, com a data no lugar dela.
    return de_comando("/post " + " | ".join(partes[1:4] + [data] + partes[4:]), hoje)


def de_lote(texto: str, hoje: date | None = None) -> tuple[list[dict], list[str]]:
    """/calendario com várias linhas -> (itens válidos, erros por linha)."""
    linhas = [l.strip() for l in texto.strip().splitlines()[1:] if l.strip()]
    primeira = re.sub(r"^/calendario(@\w+)?", "", texto.strip().splitlines()[0]).strip()
    if primeira:
        linhas.insert(0, primeira)
    itens, erros = [], []
    for n, linha in enumerate(linhas, 1):
        try:
            item = de_linha(linha, hoje)
            item["id"] += f"-{n}"   # várias linhas no mesmo segundo
            itens.append(item)
        except ErroCalendario as e:
            erros.append(f"linha {n}: {str(e).splitlines()[0]}")
    return itens, erros


def valor_editado(campo: str, valor: str, hoje: date | None = None):
    """Valida e normaliza o valor de um /editar."""
    valor = valor.strip()
    if campo not in fila.COLUNAS_EDITAVEIS:
        raise ErroCalendario(f"campo {campo!r} não existe.\n\n{USO_EDITAR}")
    if campo in ("fatos", "pilar"):
        return valor or None   # vazio apaga
    if not valor:
        raise ErroCalendario(f"faltou o valor de {campo}.\n\n{USO_EDITAR}")
    if campo == "data":
        try:
            return _data(valor, hoje or date.today())
        except ValueError:
            raise ErroCalendario(f"data inválida: {valor!r} (use 15/01, 15/01/2027, hoje ou amanhã)") from None
    if campo == "formato":
        if valor.lower() not in FORMATOS:
            raise ErroCalendario(f"formato {valor!r} não existe (use {', '.join(FORMATOS)})")
        return valor.lower()
    if campo == "gancho":
        return valor.strip("\"'“”")
    return valor


def editar(con, post, campo: str, valor: str, hoje: date | None = None):
    """Aplica um /editar. Retorna o valor gravado; ErroCalendario com o motivo."""
    if post["origem"] != "calendario":
        raise ErroCalendario("Só posts do calendário são editados assim.")
    novo = valor_editado(campo, valor, hoje)
    status = post["status"]
    if status != "nova" and not (campo == "data" and status in STATUS_SO_DATA):
        if status in STATUS_SO_DATA:
            raise ErroCalendario(
                f"O post {post['id'][:8]} já foi para a Manus: agora só a data muda. "
                "Ajuste a legenda com ✏️ e a arte com 🎨 quando ele chegar.")
        raise ErroCalendario(f"O post {post['id'][:8]} já está {status}.")
    if not fila.editar_calendario(con, post["id"], status, campo, novo):
        raise ErroCalendario("O post mudou de situação agora há pouco; confira na /agenda.")
    return novo
