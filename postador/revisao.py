"""Módulo 4 — revisão humana no Telegram.

Cada post chega em duas mensagens (três no Reels):

  1. a imagem (como documento, para não perder qualidade) com o contexto:
     título original, link, nota do curador e avisos — ou, no post do
     calendário, o dia de postar e o formato. Carrossel chega como álbum;
  1b. Reels: o roteiro para gravar;
  2. a legenda, em texto puro — segurar e copiar cola exatamente o que vai
     para o Instagram — com os botões:  ✅ Postei · ✏️ Legenda · 🎨 Imagem · 🗑 Descartar

Editar: toque em ✏️ e responda com a legenda nova, ou simplesmente
*responda* a qualquer mensagem do post com o texto novo. A legenda é
reenviada já corrigida, sem voltar à Manus.

Imagem: toque em 🎨, escolha todas ou um slide e responda com o pedido
("fundo azul-escuro", "título maior"). Atalho: responda a um slide do álbum
com `/imagem pedido`. A Manus edita e o pacote volta inteiro para o chat
(veja edicao.py). Foto mandada ao bot com o pedido na legenda volta editada.

O bot só obedece ao chat configurado em TELEGRAM_CHAT_ID.
"""

import json
import re
import os
import threading
from datetime import date, datetime
from html import escape
from pathlib import Path

import requests

from .captura import checar_legenda
from .fila import Status
from .fila import cliente as fila

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
IMAGEM_COMO = os.environ.get("TELEGRAM_IMAGEM_COMO", "documento").strip()
LIMITE_LEGENDA_TG = 1024  # legenda de foto/documento no Telegram
LIMITE_TEXTO_TG = 4096
MAX_BOTOES_SLIDE = 10


class ErroTelegram(RuntimeError):
    pass


class TimeoutTelegram(ErroTelegram):
    """A conexão caiu ou não respondeu a tempo. No long polling é rotina."""


# Long polling curto de propósito: roteador doméstico e CGNAT derrubam
# conexão TCP parada em ~30-60 s, e aí o getUpdates de 50 s morria em
# "Read timed out". 25 s fica abaixo disso; o custo é uma requisição vazia
# a cada 25 s.
LONG_POLL_S = int(os.environ.get("TELEGRAM_LONG_POLL", "25"))


def configurado() -> bool:
    return bool(TOKEN and CHAT_ID)


def _api(metodo: str, *, files=None, timeout_http: int = 30, **params) -> dict:
    if not TOKEN:
        raise ErroTelegram("TELEGRAM_BOT_TOKEN não definido (veja o .env)")
    url = f"https://api.telegram.org/bot{TOKEN}/{metodo}"
    try:
        if files:
            r = requests.post(url, data=params, files=files, timeout=timeout_http)
        else:
            r = requests.post(url, json=params, timeout=timeout_http)
    except (requests.Timeout, requests.ConnectionError) as e:
        raise TimeoutTelegram(f"{metodo}: {e}") from None
    except requests.RequestException as e:
        raise ErroTelegram(f"{metodo}: {e}") from None
    dados = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if not dados.get("ok"):
        raise ErroTelegram(f"{metodo}: HTTP {r.status_code} {dados.get('description', r.text[:200])}")
    return dados["result"]


def _teclado(post_id: str, confirmar_descarte: bool = False) -> str:
    if confirmar_descarte:
        botoes = [[
            {"text": "🗑 Sim, descartar", "callback_data": f"rm!:{post_id}"},
            {"text": "↩️ Voltar", "callback_data": f"vt:{post_id}"},
        ]]
    else:
        botoes = [
            [{"text": "✅ Postei", "callback_data": f"ok:{post_id}"},
             {"text": "✏️ Legenda", "callback_data": f"ed:{post_id}"},
             {"text": "🎨 Imagem", "callback_data": f"im:{post_id}"}],
            [{"text": "🗑 Descartar", "callback_data": f"rm?:{post_id}"},
             {"text": "🔁 Reenviar", "callback_data": f"re:{post_id}"}],
        ]
    return json.dumps({"inline_keyboard": botoes})


def _local(iso: str | None) -> str:
    if not iso:
        return "?"
    return datetime.fromisoformat(iso).astimezone().strftime("%d/%m %H:%M")


# ------------------------------------------------------------------ envio

def enviar_pacote(con, post) -> bool:
    """Manda imagem + legenda. Só marca `enviado_revisao_em` se o Telegram
    confirmou: senão o próximo ciclo tenta de novo."""
    if not configurado():
        print("TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID ausentes — pacote não enviado:")
        print(f"  {post['id'][:8]} {post['imagem_path']}\n{post['legenda']}\n")
        return False

    legenda_tg = _contexto(post)[:LIMITE_LEGENDA_TG]
    caminhos = _caminhos_imagens(post)

    try:
        if len(caminhos) > 1:
            _enviar_album(con, post["id"], caminhos, legenda_tg)
        else:
            caminho = caminhos[0]
            with caminho.open("rb") as f:
                if IMAGEM_COMO == "foto":
                    msg_img = _api("sendPhoto", chat_id=CHAT_ID, caption=legenda_tg,
                                   parse_mode="HTML", files={"photo": (caminho.name, f)})
                else:
                    msg_img = _api("sendDocument", chat_id=CHAT_ID, caption=legenda_tg,
                                   parse_mode="HTML", files={"document": (caminho.name, f)},
                                   timeout_http=120)
            fila.registrar_mensagem(con, CHAT_ID, msg_img["message_id"], post["id"], "imagem")
        if _campo(post, "roteiro"):
            msg = _api("sendMessage", chat_id=CHAT_ID,
                       text=("🎬 Roteiro do Reels (grave e poste com a legenda abaixo)\n\n"
                             + post["roteiro"])[:LIMITE_TEXTO_TG],
                       disable_web_page_preview=True)
            fila.registrar_mensagem(con, CHAT_ID, msg["message_id"], post["id"], "roteiro")
        _enviar_legenda(con, post["id"], post["legenda"])
    except (ErroTelegram, OSError) as e:
        print(f"! post {post['id'][:8]}: envio para revisão falhou: {e}")
        return False

    fila.atualizar(con, post["id"], enviado_revisao_em=fila.agora())
    return True


DIAS = ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"]
FORMATO_TG = {"imagem": "🖼 Imagem", "carrossel": "🗂 Carrossel", "reels": "🎬 Reels"}


def _campo(post, nome: str):
    """Lê uma coluna que pode não existir numa linha antiga/simulada."""
    return post[nome] if nome in post.keys() else None


def _contexto(post) -> str:
    """Texto que vai junto da imagem: de onde o post veio e o que conferir."""
    avisos = []
    if post["avisos"]:
        avisos.append("⚠️ " + escape(post["avisos"]).replace("\n", "\n⚠️ "))

    if _campo(post, "origem") == "calendario":
        data = _campo(post, "agendado_para") or ""
        quando = data
        try:
            d = date.fromisoformat(data)
            quando = f"{DIAS[d.weekday()]} {d.strftime('%d/%m')}"
            if d < date.today():
                quando += " (atrasado!)"
        except ValueError:
            pass
        linhas = [f"<b>📅 Postar {quando}</b> · {FORMATO_TG.get(post['formato'], post['formato'])}"
                  f" · <code>{post['id'][:8]}</code>",
                  f"<b>{escape((post['titulo'] or '')[:150])}</b>"]
        if _campo(post, "pilar"):
            linhas.append(f"pilar: {escape(post['pilar'])}")
        linhas += avisos
        linhas.append("Confira se os fatos sobre você estão certos.")
        return "\n".join(linhas)

    linhas = [f"<b>📝 Post para revisão</b> · <code>{post['id'][:8]}</code>"]
    titulo = escape((post["titulo"] or post["fonte_link"])[:150])
    linhas.append(f'<a href="{escape(post["fonte_link"], quote=True)}">{titulo}</a>')
    if post["nota"] is not None:
        linhas.append(f"nota do curador: {post['nota']}")
    linhas += avisos
    linhas.append("Confira fatos (CVE, empresa, severidade) contra a fonte.")
    return "\n".join(linhas)


def _caminhos_imagens(post) -> list[Path]:
    bruto = _campo(post, "imagens")
    if bruto:
        try:
            caminhos = [fila.caminho_local(c) for c in json.loads(bruto)]
            if caminhos:
                return caminhos
        except (json.JSONDecodeError, TypeError):
            pass
    return [fila.caminho_local(post["imagem_path"])]


def _enviar_album(con, post_id: str, caminhos: list[Path], legenda_tg: str) -> None:
    """Carrossel: todos os slides num álbum, na ordem. O contexto vai como
    legenda do primeiro item (o Telegram mostra embaixo do álbum)."""
    tipo = "photo" if IMAGEM_COMO == "foto" else "document"
    media, arquivos = [], {}
    abertos = []
    try:
        for i, caminho in enumerate(caminhos[:10]):
            chave = f"slide{i}"
            f = caminho.open("rb")
            abertos.append(f)
            arquivos[chave] = (caminho.name, f)
            item = {"type": tipo, "media": f"attach://{chave}"}
            if i == 0:
                item.update(caption=legenda_tg, parse_mode="HTML")
            media.append(item)
        msgs = _api("sendMediaGroup", chat_id=CHAT_ID, media=json.dumps(media),
                    files=arquivos, timeout_http=180)
    finally:
        for f in abertos:
            f.close()
    # Cada slide guarda a posição: responder a um deles com /imagem edita só ele.
    for i, m in enumerate(msgs if isinstance(msgs, list) else [], 1):
        fila.registrar_mensagem(con, CHAT_ID, m["message_id"], post_id, f"slide:{i}")


def enviar_avulsa(con, edicao_id: int, caminhos: list[str], texto: str) -> bool:
    """Resultado de uma edição avulsa. As mensagens ficam ligadas à edição
    (`avulsa:<id>`): responder a elas com outro pedido edita de novo."""
    if not configurado():
        print(f"{texto}\n  {caminhos}")
        return False
    ref = f"avulsa:{edicao_id}"
    try:
        if len(caminhos) > 1:
            _enviar_album(con, ref, [Path(c) for c in caminhos], escape(texto)[:LIMITE_LEGENDA_TG])
        else:
            caminho = Path(caminhos[0])
            with caminho.open("rb") as f:
                msg = _api("sendDocument", chat_id=CHAT_ID, caption=texto[:LIMITE_LEGENDA_TG],
                           files={"document": (caminho.name, f)}, timeout_http=120)
            fila.registrar_mensagem(con, CHAT_ID, msg["message_id"], ref, "imagem")
    except (ErroTelegram, OSError) as e:
        print(f"! edição avulsa {edicao_id}: envio falhou: {e}")
        return False
    return True


def _baixar_do_telegram(file_id: str, nome: str) -> Path:
    """Baixa um arquivo que você mandou no chat (getFile, até 20 MB)."""
    from .captura import PASTA_IMAGENS
    info = _api("getFile", file_id=file_id)
    ext = Path(info.get("file_path", "")).suffix.lower() or ".jpg"
    pasta = PASTA_IMAGENS / "avulsas"
    pasta.mkdir(parents=True, exist_ok=True)
    destino = pasta / f"{nome}{ext}"
    try:
        r = requests.get(f"https://api.telegram.org/file/bot{TOKEN}/{info['file_path']}",
                         timeout=120)
        r.raise_for_status()
    except requests.RequestException as e:
        raise ErroTelegram(f"download do arquivo falhou: {type(e).__name__}") from None
    destino.write_bytes(r.content)
    return destino


def _enviar_legenda(con, post_id: str, legenda: str) -> int:
    msg = _api("sendMessage", chat_id=CHAT_ID, text=legenda[:LIMITE_TEXTO_TG],
               disable_web_page_preview=True, reply_markup=_teclado(post_id))
    fila.registrar_mensagem(con, CHAT_ID, msg["message_id"], post_id, "legenda")
    return msg["message_id"]


def _fechar_mensagem(message_id: int, texto: str) -> None:
    """Troca o texto da mensagem da legenda e tira os botões."""
    try:
        _api("editMessageText", chat_id=CHAT_ID, message_id=message_id,
             text=texto[:LIMITE_TEXTO_TG], disable_web_page_preview=True)
    except ErroTelegram as e:
        print(f"! não consegui editar a mensagem {message_id}: {e}")


def _api_html(texto: str) -> None:
    """Como `avisar`, mas em HTML (o id em <code> copia com um toque)."""
    if not configurado():
        print(texto)
        return
    try:
        _api("sendMessage", chat_id=CHAT_ID, text=texto[:LIMITE_TEXTO_TG],
             parse_mode="HTML", disable_web_page_preview=True)
    except ErroTelegram as e:
        print(f"! aviso não enviado: {e}")


def avisar(texto: str) -> None:
    """Aviso solto (falhas, resumo do ciclo). Nunca derruba quem chamou."""
    if not configurado():
        print(texto)
        return
    try:
        _api("sendMessage", chat_id=CHAT_ID, text=texto[:LIMITE_TEXTO_TG],
             disable_web_page_preview=True)
    except ErroTelegram as e:
        print(f"! aviso não enviado: {e}")


# ------------------------------------------------------------------ updates

def processar_update(con, upd: dict, marca: dict) -> None:
    if "callback_query" in upd:
        _callback(con, upd["callback_query"], marca)
    elif "message" in upd:
        _mensagem(con, upd["message"], marca)


def _do_chat_certo(chat: dict | None) -> bool:
    return bool(chat) and str(chat.get("id")) == str(CHAT_ID)


def _callback(con, cq: dict, marca: dict) -> None:
    msg = cq.get("message") or {}
    resposta = ""
    try:
        if not _do_chat_certo(msg.get("chat")):
            resposta = "chat não autorizado"
            return
        acao, _, resto = (cq.get("data") or "").partition(":")
        post_id, _, extra = resto.partition(":")
        post = fila.pegar(con, post_id)
        if not post:
            resposta = "post não encontrado"
            return
        mid = msg["message_id"]

        if acao in ("im", "is"):
            resposta = _callback_imagem(con, post, acao, extra)
            return

        if post["status"] != Status.AGUARDANDO_REVISAO.value and acao != "re":
            resposta = f"já está {post['status']}"
            _fechar_mensagem(mid, f"{post['legenda']}\n\n— {post['status']}")
            return

        if acao == "ok":
            if fila.mudar_status(con, post_id, Status.AGUARDANDO_REVISAO, Status.POSTADA,
                                 "aprovado no Telegram", postado_em=fila.agora(),
                                 publicador="humano"):
                resposta = "marcado como postado ✅"
                _fechar_mensagem(mid, f"{post['legenda']}\n\n✅ postada em {_local(fila.agora())}")
        elif acao == "ed":
            pedido = _api(
                "sendMessage", chat_id=CHAT_ID,
                text=f"✏️ Responda ESTA mensagem com a legenda nova completa "
                     f"(post {post_id[:8]}).",
                reply_markup='{"force_reply": true, "input_field_placeholder": "legenda nova"}',
            )
            fila.registrar_mensagem(con, CHAT_ID, pedido["message_id"], post_id, "pedido_edicao")
            resposta = "mande a legenda nova"
        elif acao == "rm?":
            _api("editMessageReplyMarkup", chat_id=CHAT_ID, message_id=mid,
                 reply_markup=_teclado(post_id, confirmar_descarte=True))
            resposta = "confirme o descarte"
        elif acao == "vt":
            _api("editMessageReplyMarkup", chat_id=CHAT_ID, message_id=mid,
                 reply_markup=_teclado(post_id))
        elif acao == "rm!":
            if fila.mudar_status(con, post_id, Status.AGUARDANDO_REVISAO, Status.DESCARTADA,
                                 "descartado no Telegram", publicador="humano"):
                resposta = "descartado 🗑"
                _fechar_mensagem(mid, f"{post['legenda']}\n\n🗑 descartada")
        elif acao == "re":
            if post["status"] == Status.AGUARDANDO_REVISAO.value:
                enviar_pacote(con, post)
                resposta = "reenviado"
            else:
                resposta = f"já está {post['status']}"
    except ErroTelegram as e:
        print(f"! callback falhou: {e}")
        resposta = "erro — veja o log"
    finally:
        try:
            _api("answerCallbackQuery", callback_query_id=cq["id"], text=resposta[:190])
        except ErroTelegram:
            pass


def _callback_imagem(con, post, acao: str, extra: str) -> str:
    """🎨 Imagem: com uma imagem só, já pede o que mudar; no carrossel,
    pergunta antes se é para todas ou para um slide."""
    from . import edicao
    pid = post["id"]
    if post["status"] != Status.AGUARDANDO_REVISAO.value:
        return f"já está {post['status']}"
    andamento = fila.edicao_em_andamento(con, pid)
    if andamento:
        return "já tem uma edição rodando neste post"
    total = len(_caminhos_imagens(post))

    if acao == "im" and total > 1:
        numeros = [{"text": str(i), "callback_data": f"is:{pid}:{i}"}
                   for i in range(1, min(total, MAX_BOTOES_SLIDE) + 1)]
        linhas = [[{"text": f"Todas as {total}", "callback_data": f"is:{pid}:todas"}]]
        linhas += [numeros[i:i + 5] for i in range(0, len(numeros), 5)]
        _api("sendMessage", chat_id=CHAT_ID,
             text=f"🎨 Qual imagem mudar? (post {pid[:8]})\n"
                  "Atalho: responda a um slide do álbum com /imagem e o pedido.",
             reply_markup=json.dumps({"inline_keyboard": linhas}))
        return "escolha a imagem"

    alvo = "todas" if acao == "im" or extra == "todas" else extra
    if alvo != "todas" and not (alvo.isdigit() and 1 <= int(alvo) <= total):
        return "slide inválido"
    slides = list(range(1, total + 1)) if alvo == "todas" else [int(alvo)]
    pedido = _api(
        "sendMessage", chat_id=CHAT_ID,
        text=f"🎨 Responda ESTA mensagem dizendo o que mudar em "
             f"{edicao.descrever_alvo(slides, total)} (post {pid[:8]}).",
        reply_markup='{"force_reply": true, "input_field_placeholder": "o que mudar na imagem"}',
    )
    fila.registrar_mensagem(con, CHAT_ID, pedido["message_id"], pid, f"pedido_imagem:{alvo}")
    return "mande o pedido"


def _editar_imagem(con, marca: dict, post, pedido: str, slides: list[int] | None) -> None:
    from . import edicao
    from .manus import cliente as manus
    if post is None:
        avisar("⚠️ Post não encontrado.")
        return
    try:
        edicao.pedir(con, marca, post, pedido, slides)
    except edicao.ErroEdicao as e:
        avisar(f"⚠️ {e}")
        return
    except manus.ErroManus as e:
        avisar(f"⚠️ A Manus recusou a edição ({e}). Tente de novo daqui a pouco.")
        return
    total = len(_caminhos_imagens(post))
    alvo = edicao.descrever_alvo(slides or list(range(1, total + 1)), total)
    avisar(f"🎨 Pedido na Manus: {alvo} do post {post['id'][:8]}. "
           "O post volta aqui com a imagem nova quando ficar pronto (alguns minutos).")


def _editar_avulsa(con, marca: dict, caminhos: list[str], pedido: str) -> None:
    from . import edicao
    from .manus import cliente as manus
    try:
        edicao.pedir_avulsa(con, marca, caminhos, pedido)
    except edicao.ErroEdicao as e:
        avisar(f"⚠️ {e}")
        return
    except manus.ErroManus as e:
        avisar(f"⚠️ A Manus recusou a edição ({e}). Tente de novo daqui a pouco.")
        return
    avisar("🎨 Pedido na Manus. A imagem editada chega aqui quando ficar pronta.")


def _foto_da_mensagem(msg: dict) -> tuple[str, str] | None:
    """(file_id, file_unique_id) da foto ou do documento de imagem."""
    if msg.get("photo"):
        maior = msg["photo"][-1]
        return maior["file_id"], maior.get("file_unique_id", maior["file_id"][:16])
    doc = msg.get("document") or {}
    if (doc.get("mime_type") or "").startswith("image/"):
        return doc["file_id"], doc.get("file_unique_id", doc["file_id"][:16])
    return None


_SEP = r"\s*[,:;\-–—]?\s*"
_ALVO_TODAS = re.compile(
    r"^(?:em\s+|n?as\s+)?(?:todas|todos|tudo)(?:\s+(?:as|os)?\s*(?:imagens|fotos|artes|slides|capas))?"
    + _SEP, re.I)
_ALVO_NUMEROS = re.compile(
    r"^(?:s[oó]\s+)?(?:(?:n?a|n?o|n?as|n?os)\s+)?(?:image[mn]s?|fotos?|artes?|slides?)\s+"
    r"(\d+(?:\s*(?:,|e)\s*\d+)*)" + _SEP, re.I)
_ALVO_SO_NUMEROS = re.compile(r"^(\d+(?:\s*,\s*\d+)*)\s+")
_ALVO_UMA = re.compile(r"^(?:n?a\s+)?(?:imagem|foto|arte|capa)" + r"\s*[,:;\-–—]\s*", re.I)


def _alvo_editar(alvo: str) -> list[int] | None | bool:
    """O que vem antes da vírgula no /editar: `todas` -> None (todas),
    `1` / `2 e 4` / `imagem 3` -> as posições, outra coisa -> False."""
    alvo = re.sub(r"^(?:a|as|o|os)\s+", "", alvo.strip().lower())
    alvo = re.sub(r"^(?:image[mn]s?|fotos?|artes?|slides?)\s*", "", alvo)
    if alvo in ("todas", "todos", "tudo", "todas as imagens", "todos os slides"):
        return None
    numeros = re.findall(r"\d+", alvo)
    if numeros and not re.sub(r"[\d\se+;/]", "", alvo):
        return [int(n) for n in numeros]
    return False


def _slides_do_comando(texto: str) -> tuple[list[int] | None, str]:
    """Separa o alvo do pedido, em linguagem natural. Aceita `todas as
    imagens, pedido`, `imagem 2, pedido`, `slides 2 e 4: pedido`, `2,4
    pedido`, `todas pedido` ou só `pedido` (= todas). None = todas."""
    texto = texto.strip()
    m = _ALVO_TODAS.match(texto)
    if m and texto[m.end():].strip():
        return None, texto[m.end():].strip()
    for rx in (_ALVO_NUMEROS, _ALVO_SO_NUMEROS):
        m = rx.match(texto)
        if m and texto[m.end():].strip():
            return [int(n) for n in re.findall(r"\d+", m.group(1))], texto[m.end():].strip()
    m = _ALVO_UMA.match(texto)
    if m and texto[m.end():].strip():
        return None, texto[m.end():].strip()
    return None, texto


def _comando_imagem(con, msg: dict, texto: str, marca: dict) -> None:
    """/imagem pedido — respondendo a uma mensagem do post (um slide do
    álbum edita só ele; outra mensagem edita todas) ou a uma imagem avulsa
    editada. Sem resposta: /imagem <id> [slide] pedido."""
    corpo = texto.split(None, 1)[1].strip() if len(texto.split(None, 1)) > 1 else ""
    alvo = msg.get("reply_to_message")
    ref = fila.post_da_mensagem(con, CHAT_ID, alvo["message_id"]) if alvo else None
    if ref:
        if ref["post_id"].startswith("avulsa:"):
            _editar_de_avulsa(con, marca, ref["post_id"], corpo)
            return
        post = fila.pegar(con, ref["post_id"])
        slides, pedido = _slides_do_comando(corpo)
        if slides is None and ref["tipo"].startswith("slide:"):
            slides = [int(ref["tipo"].split(":", 1)[1])]
        _editar_imagem(con, marca, post, pedido, slides)
        return

    pid, _, resto = corpo.partition(" ")
    post = fila.resolver_id(con, pid) if pid else None
    if not post:
        avisar("🎨 Como editar imagem:\n"
               "• toque em 🎨 Imagem embaixo da legenda do post;\n"
               "• ou responda a um slide do álbum com /imagem e o pedido;\n"
               "• ou /imagem <id do post> [slide] pedido;\n"
               "• ou mande uma foto com o pedido na legenda.")
        return
    slides, pedido = _slides_do_comando(resto.strip())
    _editar_imagem(con, marca, post, pedido, slides)


def _editar_de_avulsa(con, marca: dict, ref: str, pedido: str) -> None:
    ed = fila.pegar_edicao(con, int(ref.split(":", 1)[1]))
    if not ed or not ed["resultado"]:
        avisar("⚠️ Não achei essa imagem editada.")
        return
    _editar_avulsa(con, marca, [str(fila.caminho_local(c)) for c in json.loads(ed["resultado"])],
                   pedido)


def _mensagem(con, msg: dict, marca: dict) -> None:
    if not _do_chat_certo(msg.get("chat")):
        return
    texto = (msg.get("text") or "").strip()

    foto = _foto_da_mensagem(msg)
    if foto:
        pedido = (msg.get("caption") or "").strip()
        if pedido.startswith("/imagem"):
            pedido = pedido[len("/imagem"):].strip()
        if not pedido:
            avisar("🎨 Mande a foto de novo com o pedido na legenda "
                   "(ex.: \"troque o fundo por azul-escuro\").")
            return
        try:
            caminho = _baixar_do_telegram(foto[0], f"tg-{foto[1]}")
        except ErroTelegram as e:
            avisar(f"⚠️ Não consegui baixar a foto: {e}")
            return
        _editar_avulsa(con, marca, [str(caminho)], pedido)
        return

    if texto.startswith("/fila"):
        stats = fila.estatisticas(con)
        avisar("Fila: " + (", ".join(f"{k}={v}" for k, v in sorted(stats.items())) or "vazia"))
        return
    if texto.startswith("/post"):
        _comando_post(con, texto, marca)
        return
    if texto.startswith("/agenda"):
        _comando_agenda(con)
        return
    if texto.startswith("/calendario"):
        _comando_calendario(con, texto, marca)
        return
    if texto.startswith("/editar"):
        _comando_editar(con, texto, marca)
        return
    if texto.startswith("/cancelar"):
        _comando_cancelar(con, texto)
        return
    if texto.startswith("/reativar"):
        _comando_reativar(con, texto, marca)
        return
    if texto.startswith("/ver"):
        _comando_ver(con, texto)
        return
    if texto.startswith(("/ajuda", "/start", "/help")):
        avisar(AJUDA)
        return
    if texto.startswith("/pendentes"):
        pendentes = fila.listar(con, Status.AGUARDANDO_REVISAO, limite=20)
        if not pendentes:
            avisar("Nada esperando revisão.")
        for p in pendentes:
            enviar_pacote(con, p)
        return

    if texto.startswith("/imagem"):
        _comando_imagem(con, msg, texto, marca)
        return

    alvo = msg.get("reply_to_message")
    if not alvo or not texto:
        return
    ref = fila.post_da_mensagem(con, CHAT_ID, alvo["message_id"])
    if not ref:
        return
    post_id = ref["post_id"]
    if post_id.startswith("avulsa:"):
        _editar_de_avulsa(con, marca, post_id, texto)
        return
    if ref["tipo"].startswith("pedido_imagem:"):
        alvo_img = ref["tipo"].split(":", 1)[1]
        _editar_imagem(con, marca, fila.pegar(con, post_id), texto,
                       None if alvo_img == "todas" else [int(alvo_img)])
        return
    avisos = "\n".join(checar_legenda(texto, marca)) or None
    if not fila.editar_legenda(con, post_id, texto, avisos):
        post = fila.pegar(con, post_id)
        avisar(f"Post {post_id[:8]} já está {post['status'] if post else '?'}: legenda não alterada.")
        return
    try:
        if avisos:
            avisar(f"⚠️ {avisos}")
        _enviar_legenda(con, post_id, texto)
    except ErroTelegram as e:
        print(f"! legenda editada, mas reenvio falhou: {e}")


def _comando_post(con, texto: str, marca: dict) -> None:
    """/post formato | tema | gancho [| data] [| fatos: ...] — cria um post
    do calendário na hora. Se a data já está dentro da antecedência (ou não
    foi dada), vai para a Manus agora; senão, espera como os do YAML."""
    from . import calendario, orquestrador  # evita import circular
    from .manus import cliente as manus

    try:
        item = calendario.de_comando(texto)
    except calendario.ErroCalendario as e:
        avisar(str(e))
        return
    fila.inserir_calendario(con, item)
    post = fila.pegar(con, fila.hash_url(f"calendario://{item['id']}"))
    resumo = f"📅 {item['formato']} criado · {post['id'][:8]} · postar {_dia(item['data'])}\n{item['tema']}"
    avisar(f"{resumo}\n{_talvez_disparar(con, marca, post)}")


def _dia(data_iso: str) -> str:
    d = date.fromisoformat(data_iso)
    return f"{DIAS[d.weekday()]} {d.strftime('%d/%m')}"


def _talvez_disparar(con, marca: dict, post) -> str:
    """Se a data já está dentro da antecedência, manda para a Manus agora
    (sob demanda, sem esperar o ciclo do dia seguinte). Retorna o que
    aconteceu, numa linha, para o bot contar."""
    from . import calendario, orquestrador  # evita import circular
    from .manus import cliente as manus

    antecedencia = int((marca.get("calendario") or {}).get("antecedencia_dias", 2))
    if post["status"] != Status.NOVA.value:
        return ""
    if post["agendado_para"] > fila.hoje_mais(antecedencia):
        return f"Vai para a Manus {antecedencia} dias antes da data."
    if calendario.pendente(post):
        return (f"⚠️ Os fatos têm {calendario.PENDENTE}: não foi para a Manus. "
                f"Complete com /editar {post['id'][:8]} fatos ...")
    if not manus.configurado():
        return "⚠️ MANUS_API_KEY ausente: sai no próximo ciclo."
    try:
        orquestrador.disparar_um(con, marca, post)
    except manus.ErroManus as e:
        return f"⚠️ A Manus recusou ({e}). Tento de novo no próximo ciclo."
    return "Na Manus agora. Chega aqui para revisão quando ficar pronto."


def _comando_calendario(con, texto: str, marca: dict) -> None:
    """/calendario + um post por linha: monta várias datas de uma vez."""
    from . import calendario
    itens, erros = calendario.de_lote(texto)
    if not itens and not erros:
        avisar(calendario.USO_CALENDARIO)
        return
    linhas = []
    for item in sorted(itens, key=lambda i: i["data"]):
        fila.inserir_calendario(con, item)
        post = fila.pegar(con, fila.hash_url(f"calendario://{item['id']}"))
        extra = _talvez_disparar(con, marca, post)
        linhas.append(f"• {_dia(item['data'])} · {item['formato']} · {post['id'][:8]} · "
                      f"{item['tema'][:50]}" + (f"\n  {extra}" if extra.startswith(("Na Manus", "⚠️")) else ""))
    texto_saida = f"📅 {len(itens)} post(s) no calendário\n" + "\n".join(linhas)
    if erros:
        texto_saida += "\n\n⚠️ Não entraram:\n" + "\n".join(erros) + "\n\n" + calendario.USO_CALENDARIO
    avisar(texto_saida)


def _post_do_comando(con, ident: str):
    post = fila.resolver_id(con, ident) if ident else None
    if not post:
        avisar(f"⚠️ Não achei o post {ident!r}. Use os 8 caracteres que aparecem na /agenda.")
    return post


def _comando_editar(con, texto: str, marca: dict) -> None:
    """/editar <id> <campo> <valor> — campo do calendário; ou
    /editar <id> <alvo>, <pedido> — pedido livre de edição da arte, que vai
    para a Manus como você escreveu (ex.: `todas as imagens, texto no centro`)."""
    from . import calendario
    partes = texto.split(None, 3)
    if len(partes) < 3:
        avisar(calendario.USO_EDITAR)
        return
    post = _post_do_comando(con, partes[1])
    if not post:
        return
    campo = partes[2].lower()
    if campo not in fila.COLUNAS_EDITAVEIS:
        # Não é campo do calendário: é edição da imagem, no formato fixo
        # `<alvo>, <prompt>` — a primeira vírgula separa os dois.
        alvo, virgula, pedido = texto.split(None, 2)[2].partition(",")
        slides = _alvo_editar(alvo)
        if not virgula or not pedido.strip() or slides is False:
            avisar("Uso para a imagem: /editar <id> <imagem>, <prompt>\n"
                   "imagem: 1, 2... (ou 2 e 4) ou todas\n"
                   "Ex.: /editar 47a346a5 1, deixe o texto no centro\n"
                   "     /editar 47a346a5 todas, deixe o texto dentro da borda")
            return
        _editar_imagem(con, marca, post, pedido.strip(), slides)
        return
    try:
        novo = calendario.editar(con, post, campo, partes[3] if len(partes) > 3 else "")
    except calendario.ErroCalendario as e:
        avisar(f"⚠️ {e}")
        return
    post = fila.pegar(con, post["id"])
    mostrado = _dia(novo) if campo == "data" else (novo or "(vazio)")
    extra = _talvez_disparar(con, marca, post) if campo == "data" else ""
    avisar(f"✏️ {post['id'][:8]}: {campo} → {mostrado}" + (f"\n{extra}" if extra else ""))


def _comando_cancelar(con, texto: str) -> None:
    """/cancelar <id> — tira do calendário um post que ainda não foi para a
    Manus (nada é apagado: vira `descartada`, e /reativar desfaz)."""
    partes = texto.split()
    if len(partes) < 2:
        avisar("Uso: /cancelar <id>  (o id está na /agenda)")
        return
    post = _post_do_comando(con, partes[1])
    if not post:
        return
    if post["status"] == Status.NOVA.value:
        if fila.mudar_status(con, post["id"], Status.NOVA, Status.DESCARTADA,
                             "cancelado no Telegram"):
            avisar(f"🗑 {post['id'][:8]} cancelado ({(post['titulo'] or '')[:60]}). "
                   f"Desfazer: /reativar {post['id'][:8]}")
            return
    elif post["status"] == Status.AGUARDANDO_REVISAO.value:
        avisar("Esse já está para revisão: use o 🗑 Descartar embaixo da legenda.")
        return
    avisar(f"⚠️ {post['id'][:8]} está {post['status']}: não dá para cancelar agora.")


def _comando_reativar(con, texto: str, marca: dict) -> None:
    partes = texto.split()
    post = _post_do_comando(con, partes[1]) if len(partes) > 1 else None
    if not post:
        if len(partes) < 2:
            avisar("Uso: /reativar <id>")
        return
    if post["status"] != Status.DESCARTADA.value:
        avisar(f"{post['id'][:8]} está {post['status']}, não cancelado.")
        return
    destino = Status.AGUARDANDO_REVISAO if post["imagem_path"] else Status.NOVA
    fila.mudar_status(con, post["id"], Status.DESCARTADA, destino, "reativado no Telegram",
                      enviado_revisao_em=None)
    post = fila.pegar(con, post["id"])
    if destino == Status.AGUARDANDO_REVISAO:
        enviar_pacote(con, post)
        avisar(f"↩️ {post['id'][:8]} de volta para revisão.")
        return
    avisar(f"↩️ {post['id'][:8]} de volta ao calendário ({_dia(post['agendado_para'])}).\n"
           f"{_talvez_disparar(con, marca, post)}")


def _comando_ver(con, texto: str) -> None:
    partes = texto.split()
    if len(partes) < 2:
        avisar("Uso: /ver <id>  (o id está na /agenda)")
        return
    post = _post_do_comando(con, partes[1])
    if not post:
        return
    linhas = [f"📄 {post['id'][:8]} · {post['status']}"]
    if post["origem"] == "calendario":
        linhas += [f"postar: {_dia(post['agendado_para'])}", f"formato: {post['formato']}",
                   f"tema: {post['titulo']}", f"gancho: {post['gancho']}",
                   f"fatos: {post['fatos'] or '-'}", f"pilar: {post['pilar'] or '-'}"]
    else:
        linhas += [f"notícia: {post['titulo'] or post['fonte_link']}"]
    if post["legenda"]:
        linhas += ["", "legenda:", post["legenda"]]
    avisar("\n".join(linhas))


AJUDA = """\
📅 Calendário
/agenda — próximos posts, com o id de cada um
/calendario — vários posts de uma vez, um por linha:
  data | formato | tema | gancho [| fatos: ...]
/post formato | tema | gancho [| data] [| fatos: ...] — um post
/ver <id> — tudo de um post
/editar <id> <campo> <valor> — campos: data, tema, gancho, fatos, formato, pilar
/editar <id> <1, 2... ou todas>, <prompt> — muda a arte pela Manus
/cancelar <id> · /reativar <id>

🖼 Revisão
✅ Postei · ✏️ Legenda · 🎨 Imagem · 🗑 Descartar · 🔁 Reenviar
/imagem pedido (respondendo a um slide) — edita a arte
/pendentes — reenvia o que espera revisão
/fila — contagem por status"""


def _comando_agenda(con) -> None:
    abertos = {Status.NOVA.value, Status.GERANDO.value, Status.AGUARDANDO_REVISAO.value}
    hoje = date.today().isoformat()
    linhas = []
    for p in fila.listar_agenda(con, limite=300):
        if p["status"] == Status.DESCARTADA.value:
            continue  # cancelado
        if p["status"] not in abertos and (p["agendado_para"] or "") < hoje:
            continue
        rotulo = {"nova": "na fila", "gerando": "na Manus",
                  "aguardando_revisao": "para revisar"}.get(p["status"], p["status"])
        linhas.append(f"{_dia(p['agendado_para'])} · {p['formato']} · {rotulo} · "
                      f"<code>{p['id'][:8]}</code>\n   {escape((p['titulo'] or '')[:60])}")
        if len(linhas) == 25:
            break
    if not linhas:
        avisar("Agenda vazia. Monte com /calendario (veja /ajuda).")
        return
    _api_html("📅 Agenda\n" + "\n".join(linhas)
              + "\n\n/ver id · /editar id campo valor · /cancelar id")


def loop(con, marca: dict, parar: threading.Event | None = None) -> None:
    """Long polling do getUpdates. O offset fica no banco: reiniciar o
    serviço não reprocessa clique antigo."""
    parar = parar or threading.Event()
    offset = int(fila.kv_ler(con, "telegram_offset", "0"))
    print(f"bot: escutando o chat {CHAT_ID}")
    quedas = 0
    while not parar.is_set():
        try:
            updates = _api("getUpdates", timeout_http=LONG_POLL_S + 15, offset=offset,
                           timeout=LONG_POLL_S,
                           allowed_updates=["message", "callback_query"])
            quedas = 0
        except TimeoutTelegram as e:
            # Rede piscou: tenta de novo na hora. Só reclama se persistir.
            quedas += 1
            if quedas % 5 == 0:
                print(f"! getUpdates: {quedas} quedas seguidas de conexão ({e})")
            parar.wait(min(2 * quedas, 30))
            continue
        except ErroTelegram as e:
            print(f"! getUpdates: {e}")
            parar.wait(10)
            continue
        for upd in updates:
            offset = upd["update_id"] + 1
            try:
                processar_update(con, upd, marca)
            except Exception as e:  # um update ruim não derruba o bot
                print(f"! update {upd.get('update_id')} falhou: {e!r}")
            fila.kv_gravar(con, "telegram_offset", str(offset))
