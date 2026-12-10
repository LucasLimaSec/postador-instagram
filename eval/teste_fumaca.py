#!/usr/bin/env python3
"""Teste de fumaça: roda o fluxo inteiro com Manus e Telegram falsos.

Valida ingestão do curador, dedup por hash, teto diário, calendário
editorial (carrossel, Reels, data de postar), edição de imagem por pedido,
máquina de estados, webhook de verdade (HTTP + assinatura RSA), polling, falha com
retry, normalização da imagem e o bot de revisão — SEM chave e sem
internet. Rode sempre que mexer no código:

    python eval/teste_fumaca.py
"""

import base64
import hashlib
import io
import json
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import padding, rsa  # noqa: E402

from postador import captura, ingestao, orquestrador, publicador, revisao, webhook  # noqa: E402
from postador.fila import Status  # noqa: E402
from postador.fila import cliente as fila  # noqa: E402
from postador.fila.tipos import TRANSICOES  # noqa: E402
from postador.manus import cliente as manus  # noqa: E402
from postador.manus import prompt  # noqa: E402

FALHAS = []


def checar(cond, msg):
    print(("  ✓ " if cond else "  ✗ ") + msg)
    if not cond:
        FALHAS.append(msg)


# ------------------------------------------------------------------ fixtures

def curador_falso(caminho: Path) -> None:
    """Banco no formato do curador-noturno (só as colunas que lemos)."""
    con = sqlite3.connect(caminho)
    con.execute("""CREATE TABLE itens (id INTEGER PRIMARY KEY, url TEXT, titulo TEXT,
                   resumo TEXT, nota INTEGER, status TEXT, coletado_em TEXT)""")
    agora, velho = fila.agora(), fila.ha(24 * 10)
    con.executemany(
        "INSERT INTO itens (url, titulo, resumo, nota, status, coletado_em) VALUES (?,?,?,?,?,?)",
        [
            ("https://ex.test/a", "Falha crítica no nginx", "Resumo A.\nLinha 2.", 9, "entregue", agora),
            ("https://ex.test/b", "Ransomware em hospital", "Resumo B.", 9, "entregue", agora),
            ("https://ex.test/c", "Patch Tuesday", "Resumo C.", 8, "entregue", agora),
            ("https://ex.test/d", "Nota baixa", "Resumo D.", 6, "entregue", agora),
            ("https://ex.test/e", "Ainda não entregue", "Resumo E.", 9, "resumido", agora),
            ("https://ex.test/f", "Velho demais", "Resumo F.", 10, "entregue", velho),
        ],
    )
    con.commit()
    con.close()


def png(largura: int, altura: int) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (largura, altura), (11, 15, 20)).save(buf, "PNG")
    return buf.getvalue()


IMAGENS = {}  # url -> bytes servidos pelo "CDN" falso da Manus


def baixar_falso(url, destino, limite_bytes=0):
    if url not in IMAGENS:
        raise manus.ErroManus("404 no anexo")
    Path(destino).write_bytes(IMAGENS[url])
    return len(IMAGENS[url])


class TelegramFalso:
    def __init__(self):
        self.chamadas, self.proximo = [], 100

    def __call__(self, metodo, *, files=None, timeout_http=30, **params):
        self.chamadas.append((metodo, params))
        if metodo in ("sendMessage", "sendDocument", "sendPhoto"):
            self.proximo += 1
            return {"message_id": self.proximo}
        if metodo == "sendMediaGroup":
            itens = json.loads(params["media"])
            msgs = []
            for _ in itens:
                self.proximo += 1
                msgs.append({"message_id": self.proximo})
            return msgs
        if metodo == "getMe":
            return {"username": "teste_bot"}
        return True

    def ultimas(self, metodo):
        return [p for m, p in self.chamadas if m == metodo]


def porta_livre() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def assinar(chave, url: str, corpo: bytes, ts: int | None = None) -> dict:
    ts = str(ts if ts is not None else int(time.time()))
    conteudo = f"{ts}.{url}.{hashlib.sha256(corpo).hexdigest()}".encode()
    sig = chave.sign(conteudo, padding.PKCS1v15(), hashes.SHA256())
    return {"X-Webhook-Signature": base64.b64encode(sig).decode(),
            "X-Webhook-Timestamp": ts}


def post_http(url: str, corpo: bytes, headers: dict) -> int:
    req = urllib.request.Request(url, data=corpo, method="POST",
                                 headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def esperar(cond, segundos=10.0) -> bool:
    fim = time.monotonic() + segundos
    while time.monotonic() < fim:
        if cond():
            return True
        time.sleep(0.05)
    return False


# ------------------------------------------------------------------ teste

def main():
    tmp = Path(tempfile.mkdtemp(prefix="postador-"))
    fila.CAMINHO_BANCO = tmp / "postador.db"
    captura.PASTA_IMAGENS = tmp / "imagens"
    con = fila.conectar()
    fila.inicializar(con)
    marca = prompt.carregar_marca()
    checar(marca["noticias"] is False, "notícias do curador desligadas por padrão (sob demanda)")
    marca["noticias"] = True   # os testes de [2] a [9] exercitam o fluxo de notícias
    marca["posts_por_dia"] = 2

    print("\n[1] máquina de estados")
    checar(Status.POSTADA in TRANSICOES[Status.AGUARDANDO_REVISAO], "aguardando_revisao -> postada")
    checar(not TRANSICOES[Status.POSTADA], "postada é final")
    fila.inserir(con, link="https://ex.test/x", resumo="x")
    try:
        fila.mudar_status(con, fila.hash_url("https://ex.test/x"), Status.NOVA, Status.POSTADA)
        checar(False, "nova -> postada recusada")
    except fila.TransicaoInvalida:
        checar(True, "nova -> postada recusada")
    con.execute("DELETE FROM posts")
    con.execute("DELETE FROM eventos")
    con.commit()

    print("\n[2] ingestão do curador")
    curador = tmp / "curador.db"
    curador_falso(curador)
    r = ingestao.ingerir_curador(con, curador, horas=48, nota_minima=8)
    checar(r == {"lidos": 3, "novos": 3}, f"só entregue, recente e nota>=8 entra ({r})")
    r = ingestao.ingerir_curador(con, curador, horas=48, nota_minima=8)
    checar(r["novos"] == 0, "re-ingerir não duplica (hash do link)")
    id_a = fila.hash_url("https://ex.test/a")
    checar(fila.pegar(con, id_a)["status"] == "nova", "entra como `nova`")
    jsonl = tmp / "feed.jsonl"
    jsonl.write_text('{"url": "https://ex.test/a", "resumo": "dup"}\nlixo\n'
                     '{"link": "https://ex.test/g", "resumo": "G"}\n', encoding="utf-8")
    r = ingestao.ingerir_jsonl(con, jsonl)
    checar(r == {"lidos": 2, "novos": 1}, f"JSONL: ignora lixo e dedup ({r})")

    print("\n[3] prompt")
    texto = prompt.montar(marca, fonte_resumo="RES", fonte_link="https://l")
    checar("RES" in texto and "https://l" in texto and "1080x1350" in texto and "4:5" in texto,
           "resumo, link e formato 4:5 no prompt")
    checar(str(marca["max_caracteres"]) in texto and marca["tom"] in texto, "tom e limite vêm do marca.yaml")
    s = prompt.SCHEMA_SAIDA
    checar(s["additionalProperties"] is False and set(s["required"]) == set(s["properties"]),
           "schema no formato exigido pela Manus")

    local = tmp / "marca.local.yaml"
    local.write_text("tom: meu tom\nmax_caracteres: 9999\nn_hashtags: 5\n"
                     "descricao_template: x\nposts_por_dia: 1\n", encoding="utf-8")
    padrao_local, prompt.CAMINHO_MARCA_LOCAL = prompt.CAMINHO_MARCA_LOCAL, local
    m = prompt.carregar_marca()
    checar(m["tom"] == "meu tom" and m["max_caracteres"] == 2200,
           "marca.local.yaml vale no lugar do padrão (e respeita o teto de 2200)")
    prompt.CAMINHO_MARCA_LOCAL = padrao_local

    print("\n[4] orquestrador: disparo com teto diário")
    criadas = []

    def criar_falso(texto, **kw):
        criadas.append(kw)
        return {"task_id": f"task{len(criadas)}", "task_url": f"https://manus.im/app/task{len(criadas)}"}

    manus.criar_tarefa = criar_falso
    r = orquestrador.disparar(con, marca)
    checar(r["disparados"] == 2, f"dispara até posts_por_dia ({r})")
    checar(criadas[0]["schema"] is prompt.SCHEMA_SAIDA, "manda o structured output schema")
    r = orquestrador.disparar(con, marca)
    checar(r["disparados"] == 0, "segundo ciclo no mesmo dia não dispara")
    # Regressão: o ciclo roda todo dia no mesmo horário. Disparo de ontem
    # (mesmo um pouco depois deste horário, ou às 23:59) não come a cota de hoje.
    from datetime import datetime as _dt, timedelta as _td
    ontem_depois = (_dt.fromisoformat(fila.ha(24)) + _td(seconds=5)).isoformat(timespec="seconds")
    antes_da_meia_noite = (_dt.fromisoformat(fila.inicio_do_dia()) - _td(seconds=1)).isoformat(timespec="seconds")
    for quando in (ontem_depois, antes_da_meia_noite):
        con.execute("INSERT INTO eventos (post_id, de, para, detalhe, criado_em) "
                    "VALUES ('x', 'nova', 'gerando', 'teste', ?)", (quando,))
    checar(fila.disparados_desde(con, fila.inicio_do_dia()) == 2,
           "disparos de ontem não contam no teto de hoje")
    con.execute("DELETE FROM eventos WHERE post_id='x'")
    con.commit()
    r = orquestrador.disparar(con, marca, limite=1)
    checar(r["disparados"] == 1, f"--limite dispara mesmo com a cota do dia cheia ({r})")
    extra = fila.listar(con, Status.GERANDO)[-1]
    fila.registrar_falha(con, extra["id"], "teste")   # devolve para `nova`
    con.execute("UPDATE posts SET tentativas=0, erro=NULL WHERE id=?", (extra["id"],))
    con.execute("DELETE FROM eventos WHERE post_id=? AND id > (SELECT MIN(id) FROM eventos WHERE post_id=?)",
                (extra["id"], extra["id"]))
    con.commit()
    gerando = fila.listar(con, Status.GERANDO)
    checar(len(gerando) == 2 and all(p["nota"] == 9 for p in gerando), "nota maior vai primeiro")

    print("\n[5] assinatura do webhook")
    chave = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = chave.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    manus.chave_publica = lambda forcar=False: pem
    url = "https://postador.exemplo.test/manus/webhook/s3gr3d0"
    corpo = b'{"x": 1}'
    h = assinar(chave, url, corpo)
    v = lambda **kw: manus.verificar_assinatura(**{"url": url, "corpo": corpo,  # noqa: E731
        "assinatura_b64": h["X-Webhook-Signature"], "timestamp": h["X-Webhook-Timestamp"], **kw})
    checar(v(), "assinatura válida aceita")
    checar(not v(corpo=b'{"x": 2}'), "corpo adulterado recusado")
    checar(not v(url=url + "?a=1"), "URL diferente recusada")
    velho = assinar(chave, url, corpo, ts=int(time.time()) - 600)
    checar(not manus.verificar_assinatura(url=url, corpo=corpo, assinatura_b64=velho["X-Webhook-Signature"],
                                          timestamp=velho["X-Webhook-Timestamp"]), "timestamp > 5 min recusado")

    print("\n[6] webhook HTTP de ponta a ponta")
    manus.baixar = baixar_falso
    tg = TelegramFalso()
    revisao._api = tg
    revisao.TOKEN, revisao.CHAT_ID = "x", "42"
    porta = porta_livre()
    webhook.HOST, webhook.PORTA = "127.0.0.1", porta
    webhook.URL_PUBLICA = url
    parar = threading.Event()
    threading.Thread(target=webhook.servir, args=(parar,), daemon=True).start()
    local = f"http://127.0.0.1:{porta}/manus/webhook/s3gr3d0"
    checar(esperar(lambda: _vivo(porta)), "servidor no ar")

    alvo = fila.pegar_por_task(con, "task1")
    IMAGENS["https://cdn.test/arte.png"] = png(1200, 900)
    IMAGENS["https://cdn.test/rascunho.png"] = png(50, 50)
    evento = {
        "event_id": "e1", "event_type": "task_stopped",
        "task_detail": {
            "task_id": "task1", "task_title": "t", "task_url": "u",
            "message": "pronto", "stop_reason": "finish",
            "attachments": [
                {"file_name": "rascunho.png", "url": "https://cdn.test/rascunho.png", "size_bytes": 1},
                {"file_name": "arte.png", "url": "https://cdn.test/arte.png", "size_bytes": 1},
                {"file_name": "notas.md", "url": "https://cdn.test/notas.md", "size_bytes": 1},
            ],
            "structured_output": {"success": True, "error": None, "value": {
                "legenda": "Falha no nginx corrigida.\n\n#infosec #nginx",
                "titulo_arte": "nginx: corrija já", "nome_arquivo_imagem": "arte.png"}},
        },
    }
    corpo = json.dumps(evento).encode()
    checar(post_http(local.replace("s3gr3d0", "errado"), corpo, assinar(chave, url, corpo)) == 404,
           "caminho sem o segredo -> 404")
    checar(post_http(local, corpo, {}) == 200, "sem assinatura (teste de ativação) -> 200")
    time.sleep(0.3)
    checar(fila.pegar(con, alvo["id"])["status"] == "gerando", "...e nada muda no estado")
    ruim = assinar(chave, url, b"outro corpo")
    checar(post_http(local, corpo, ruim) == 401, "assinatura inválida -> 401")
    checar(post_http(local, corpo, assinar(chave, url, corpo)) == 200, "evento assinado -> 200")
    checar(esperar(lambda: fila.pegar(con, alvo["id"])["status"] == "aguardando_revisao"),
           "post capturado -> aguardando_revisao")
    p = fila.pegar(con, alvo["id"])
    checar(p["legenda"].startswith("Falha no nginx"), "legenda veio do structured output")
    checar(p["titulo_arte"] == "nginx: corrija já", "titulo_arte gravado")
    from PIL import Image
    with Image.open(p["imagem_path"]) as img:
        checar(img.size == (1080, 1350) and img.format == "JPEG",
               f"imagem certa (arte.png, não o rascunho) normalizada p/ JPEG 1080x1350 ({img.size})")
    checar("recortada" in (p["avisos"] or ""), "aviso de recorte para o revisor")
    checar(esperar(lambda: fila.pegar(con, alvo["id"])["enviado_revisao_em"] is not None),
           "pacote entregue no Telegram logo após a captura")
    checar(tg.ultimas("sendDocument") and tg.ultimas("sendMessage")[-1]["text"] == p["legenda"],
           "imagem como documento + legenda em texto puro")
    n_antes = len(tg.chamadas)
    checar(post_http(local, corpo, assinar(chave, url, corpo)) == 200, "evento repetido -> 200")
    time.sleep(0.3)
    checar(len(tg.chamadas) == n_antes, "evento repetido não reenvia nada (idempotente)")

    print("\n[6b] normalização para 4:5")
    for nome, tamanho, recorta in [("quadrada", (1080, 1080), True),
                                   ("4:5 grande", (2160, 2700), False),
                                   ("alta demais", (1080, 1920), True)]:
        url_img = f"https://cdn.test/{tamanho[0]}x{tamanho[1]}.png"
        IMAGENS[url_img] = png(*tamanho)
        final, avisos_img = captura._salvar_imagem(f"teste{tamanho[1]}", manus.Anexo("x.png", url_img))
        with Image.open(final) as img:
            checar(img.size == (1080, 1350) and ("recortada" in " ".join(avisos_img)) == recorta,
                   f"{nome} {tamanho} -> 1080x1350, recorte={recorta} ({avisos_img})")

    print("\n[7] polling e falhas")
    outro = fila.pegar_por_task(con, "task2")
    manus.resultado = lambda task_id, carencia_s=600: manus.Resultado("rodando")
    r = orquestrador.recolher(con, marca, idade_min_minutos=0)
    checar(r["rodando"] == 1 and fila.pegar(con, outro["id"])["status"] == "gerando", "rodando: espera")
    manus.resultado = lambda task_id, carencia_s=600: manus.Resultado("erro", erro="sandbox caiu")
    orquestrador.recolher(con, marca, idade_min_minutos=0)
    p = fila.pegar(con, outro["id"])
    checar(p["status"] == "nova" and p["tentativas"] == 1 and p["manus_task_id"] is None,
           "falha da Manus -> volta para `nova` com 1 tentativa")
    for i in range(fila.MAX_TENTATIVAS - 1):
        orquestrador.disparar(con, marca, limite=99)
        p = fila.pegar(con, outro["id"])
        orquestrador.recolher(con, marca, idade_min_minutos=0)
    checar(fila.pegar(con, outro["id"])["status"] == "falha", "esgotou tentativas -> `falha`")
    checar(fila.mudar_status(con, outro["id"], Status.FALHA, Status.NOVA, "teste", tentativas=0),
           "falha -> nova (reprocessar)")

    # polling capturando de verdade, com o payload de task.listMessages
    orquestrador.disparar(con, marca, limite=99)
    p = fila.pegar(con, outro["id"])
    IMAGENS["https://cdn.test/b.png"] = png(1080, 1350)
    resultado_real = manus.__dict__["_resultado_original"]
    manus._chamar = _api_manus_falsa(p["manus_task_id"])
    manus.resultado = resultado_real
    r = orquestrador.recolher(con, marca, idade_min_minutos=0)
    p = fila.pegar(con, outro["id"])
    checar(r["capturados"] == 3 and p["status"] == "aguardando_revisao",
           f"polling captura todos os `gerando` ({r})")
    checar(p["legenda"] == "Hospital atacado. #ransomware" and not p["avisos"],
           "polling lê structured_output_result e imagem 1080x1350 sem aviso")

    print("\n[8] revisão no Telegram")
    def clique(dados, chat="42"):
        revisao.processar_update(con, {"callback_query": {
            "id": "cq", "data": dados, "message": {"message_id": 999, "chat": {"id": chat}}}}, marca)

    def resposta(texto, reply_to, chat="42"):
        revisao.processar_update(con, {"message": {
            "message_id": 5000, "chat": {"id": chat}, "text": texto,
            "reply_to_message": {"message_id": reply_to}}}, marca)

    pid = alvo["id"]
    clique(f"ok:{pid}", chat="666")
    checar(fila.pegar(con, pid)["status"] == "aguardando_revisao", "clique de outro chat ignorado")
    msg_legenda = con.execute("SELECT message_id FROM mensagens WHERE post_id=? AND tipo='legenda'",
                              (pid,)).fetchone()["message_id"]
    resposta("Legenda corrigida pelo revisor. #infosec", msg_legenda)
    checar(fila.pegar(con, pid)["legenda"] == "Legenda corrigida pelo revisor. #infosec",
           "responder à legenda edita a legenda")
    checar(tg.ultimas("sendMessage")[-1]["text"] == "Legenda corrigida pelo revisor. #infosec",
           "legenda nova reenviada com botões")
    clique(f"ed:{pid}")
    pedido = tg.proximo
    resposta("Versão final. #infosec", pedido)
    checar(fila.pegar(con, pid)["legenda"] == "Versão final. #infosec", "fluxo ✏️ Editar + resposta")
    resposta("x" * 2300, pedido)
    checar("2200" in (fila.pegar(con, pid)["avisos"] or ""), "legenda longa demais gera aviso")
    resposta("Versão final. #infosec", pedido)
    clique(f"ok:{pid}")
    p = fila.pegar(con, pid)
    checar(p["status"] == "postada" and p["postado_em"] and p["publicador"] == "humano",
           "✅ Postei -> postada, com postado_em")
    resposta("tarde demais", msg_legenda)
    checar(fila.pegar(con, pid)["legenda"] == "Versão final. #infosec", "post postado não aceita edição")

    oid = outro["id"]
    publicador.entregar_pendentes(con)
    clique(f"rm?:{oid}")
    checar(fila.pegar(con, oid)["status"] == "aguardando_revisao", "🗑 pede confirmação antes")
    clique(f"rm!:{oid}")
    checar(fila.pegar(con, oid)["status"] == "descartada", "confirmação -> descartada")
    checar(fila.mudar_status(con, oid, Status.DESCARTADA, Status.AGUARDANDO_REVISAO, "t",
                             enviado_revisao_em=None), "descartada -> aguardando_revisao (reabrir)")
    checar(fila.pegar(con, oid) is not None, "nada é apagado da fila")

    eventos = fila.eventos(con, pid)
    checar([e["para"] for e in eventos][:3] == ["nova", "gerando", "aguardando_revisao"],
           "trilha de eventos completa")

    print("\n[9] bot resiste a queda de conexão do long polling")
    roteiro = [revisao.TimeoutTelegram("Read timed out"),
               revisao.TimeoutTelegram("Read timed out"),
               [{"update_id": 77, "message": {"message_id": 1, "chat": {"id": "42"},
                                             "text": "/fila"}}]]
    para_bot = threading.Event()
    enviados = []

    def api_instavel(metodo, *, files=None, timeout_http=30, **params):
        if metodo == "getUpdates":
            checar(params["timeout"] < timeout_http, "timeout HTTP maior que o long poll")
            if not roteiro:
                para_bot.set()
                return []
            passo = roteiro.pop(0)
            if isinstance(passo, Exception):
                raise passo
            return passo
        enviados.append((metodo, params))
        return {"message_id": 1}

    revisao._api = api_instavel
    espera_original = threading.Event.wait
    threading.Event.wait = lambda self, t=None: self.is_set()  # sem dormir no teste
    try:
        revisao.loop(con, marca, para_bot)
    finally:
        threading.Event.wait = espera_original
    checar(any(p.get("text", "").startswith("Fila:") for _, p in enviados),
           "depois de 2 quedas o bot volta e responde /fila")
    checar(fila.kv_ler(con, "telegram_offset") == "78", "offset salvo no banco")

    print("\n[10] calendário editorial")
    calendario_e_carrossel(con, marca, tmp)

    print("\n[10b] /post e /agenda no Telegram")
    post_pelo_telegram(con, marca)

    print("\n[10d] calendário sob demanda pelo Telegram")
    calendario_pelo_bot(con, marca, tmp)

    print("\n[10c] edição de imagem por pedido")
    edicao_de_imagem(con, marca, tmp)

    print("\n[11] banco antigo ganha as colunas novas")
    antigo = sqlite3.connect(tmp / "antigo.db")
    antigo.execute("CREATE TABLE posts (id TEXT PRIMARY KEY, fonte_link TEXT NOT NULL, "
                   "fonte_resumo TEXT NOT NULL, titulo TEXT, nota INTEGER, status TEXT NOT NULL "
                   "DEFAULT 'nova', legenda TEXT, titulo_arte TEXT, imagem_path TEXT, "
                   "imagem_url TEXT, avisos TEXT, manus_task_id TEXT UNIQUE, manus_task_url TEXT, "
                   "tentativas INTEGER NOT NULL DEFAULT 0, erro TEXT, criado_em TEXT NOT NULL, "
                   "disparado_em TEXT, gerado_em TEXT, enviado_revisao_em TEXT, postado_em TEXT, "
                   "publicador TEXT)")
    antigo.execute("INSERT INTO posts (id, fonte_link, fonte_resumo, criado_em) "
                   "VALUES ('velho', 'https://ex.test/v', 'r', '2026-01-01')")
    antigo.commit()
    antigo.close()
    con_antigo = fila.conectar(tmp / "antigo.db")
    fila.inicializar(con_antigo)
    v = fila.pegar(con_antigo, "velho")
    checar(v["origem"] == "noticia" and v["formato"] == "imagem",
           "migração: post antigo vira notícia de imagem única, nada se perde")

    print("\n[12] container: ciclo agendado e caminhos antigos")
    from datetime import datetime as _dt
    from postador import cli
    hoje = _dt(2026, 12, 9, 6, 0)
    checar(cli.proximo_ciclo(hoje, 7, 15, None) == _dt(2026, 12, 9, 7, 15), "antes do horário: espera")
    checar(cli.proximo_ciclo(_dt(2026, 12, 9, 9, 0), 7, 15, "2026-12-08") is None,
           "subiu depois do horário sem ter rodado hoje: roda já")
    checar(cli.proximo_ciclo(_dt(2026, 12, 9, 9, 0), 7, 15, "2026-12-09") == _dt(2026, 12, 10, 7, 15),
           "já rodou hoje: amanhã")
    raiz, fila.RAIZ = fila.RAIZ, tmp / "app"
    try:
        nova = fila.RAIZ / "dados" / "imagens" / "abc.jpg"
        nova.parent.mkdir(parents=True)
        nova.write_bytes(b"x")
        checar(fila.caminho_local("/home/controlador/postador/dados/imagens/abc.jpg") == nova,
               "caminho gravado pelo systemd é achado na pasta dados do container")
        checar(fila.caminho_local(nova) == nova, "caminho que existe fica como está")
    finally:
        fila.RAIZ = raiz

    parar.set()
    print()
    if FALHAS:
        print(f"FALHOU: {len(FALHAS)} checagem(ns)")
        sys.exit(1)
    print("TUDO OK ✓")


def calendario_e_carrossel(con, marca, tmp):
    from postador import calendario

    revisao._api = tg = TelegramFalso()
    marca = {**marca, "posts_por_dia": 1, "noticias_por_semana": 1,
             "calendario": {"antecedencia_dias": 2}}
    padrao = prompt.carregar_marca(prompt.CAMINHO_MARCA)
    checar("plano" in padrao and "calendario" in padrao, "marca.yaml traz os blocos plano e calendario")

    real = calendario.carregar(calendario.CAMINHO)
    checar(len(real) == 12 and {i["formato"] for i in real} == {"carrossel", "reels"},
           f"config/calendario.yaml válido: 12 posts do plano ({len(real)})")

    yml = tmp / "calendario.yaml"
    def escrever(gancho_1="Esse código vale o seu WhatsApp.", fatos_3="Fato."):
        yml.write_text(f"""posts:
  - id: hoje-carrossel
    data: {fila.hoje_mais(0)}
    formato: carrossel
    pilar: alerta
    tema: Golpe do Pix falso
    gancho: "{gancho_1}"
  - id: depois-reels
    data: {fila.hoje_mais(2)}
    formato: reels
    tema: Tour pelo homelab
    gancho: "Este é o lugar onde eu invado computadores."
  - id: longe
    data: {fila.hoje_mais(10)}
    formato: imagem
    tema: Longe ainda
    gancho: "Ainda não."
  - id: pendente
    data: {fila.hoje_mais(1)}
    formato: carrossel
    tema: CromoCard
    gancho: "Meu TCC."
    fatos: "{fatos_3}"
""", encoding="utf-8")

    escrever(fatos_3="PREENCHA: o que o app faz")
    r = calendario.importar(con, yml)
    checar(r["novo"] == 4, f"importa os 4 posts ({r})")
    checar(calendario.importar(con, yml)["igual"] == 4, "reimportar não duplica")
    escrever(gancho_1="Esse código de 6 dígitos vale o seu WhatsApp inteiro.",
             fatos_3="PREENCHA: o que o app faz")
    checar(calendario.importar(con, yml)["atualizado"] == 1, "mudar o gancho no YAML atualiza o post `nova`")
    ruim = tmp / "ruim.yaml"
    ruim.write_text("posts:\n  - id: x\n    data: 07/12\n    formato: video\n", encoding="utf-8")
    try:
        calendario.carregar(ruim)
        checar(False, "YAML inválido é recusado com o motivo")
    except calendario.ErroCalendario as e:
        checar("AAAA-MM-DD" in str(e) and "formato" in str(e) and "gancho" in str(e),
               "YAML inválido é recusado com o motivo")

    id_car = fila.hash_url("calendario://hoje-carrossel")
    id_reels = fila.hash_url("calendario://depois-reels")
    id_longe = fila.hash_url("calendario://longe")
    id_pend = fila.hash_url("calendario://pendente")
    fila.inserir(con, link="https://ex.test/noticia-1", resumo="N1", nota=10)
    fila.inserir(con, link="https://ex.test/noticia-2", resumo="N2", nota=10)
    # zera a contagem de notícias desta semana deixada pelos testes de cima
    con.execute("UPDATE eventos SET criado_em='2000-01-01' WHERE para='gerando'")
    con.commit()

    criadas = []
    def criar_falso(texto, **kw):
        criadas.append((texto, kw))
        return {"task_id": f"cal{len(criadas)}", "task_url": f"https://manus.im/app/cal{len(criadas)}"}
    manus.criar_tarefa = criar_falso
    r = orquestrador.disparar(con, marca)
    status = {pid: fila.pegar(con, pid)["status"] for pid in (id_car, id_reels, id_longe, id_pend)}
    checar(status[id_car] == "gerando" and status[id_reels] == "gerando",
           "calendário até hoje + antecedência é disparado")
    checar(status[id_longe] == "nova", "post de daqui a 10 dias espera")
    checar(status[id_pend] == "nova", "post com PREENCHA nos fatos não vai para a Manus")
    checar(r["calendario"] == 2 and r["disparados"] == 3,
           f"calendário não come o teto de notícias: 2 do calendário + 1 notícia ({r})")
    r = orquestrador.disparar(con, marca)
    checar(r["disparados"] == 0, "teto semanal de notícias segura a segunda notícia")
    escrever(gancho_1="Outro gancho", fatos_3="PREENCHA")
    checar(calendario.importar(con, yml)["travado"] == 1, "post já disparado não muda pelo YAML")

    texto_car, kw_car = next((t, k) for t, k in criadas if "Golpe do Pix" in t)
    checar(kw_car["schema"] is prompt.SCHEMA_SAIDA_PLANO, "calendário usa o schema com slides e roteiro")
    checar('"Esse código de 6 dígitos vale o seu WhatsApp inteiro."' in texto_car
           and "CARROSSEL" in texto_car and "slide-01" in texto_car,
           "prompt do carrossel traz o gancho exato e pede os slides numerados")
    checar("empresa real" in texto_car and "Nunca" in texto_car, "prompt proíbe citar empresa real")
    texto_reels = next(t for t, _ in criadas if "homelab" in t)
    checar("ROTEIRO" in texto_reels and "capa.png" in texto_reels, "prompt do Reels pede roteiro + capa")
    s = prompt.SCHEMA_SAIDA_PLANO
    checar(s["additionalProperties"] is False and set(s["required"]) == set(s["properties"]),
           "schema do plano no formato exigido pela Manus")

    # captura do carrossel: slides fora de ordem nos anexos, rascunho junto
    for i in (1, 2, 3):
        IMAGENS[f"https://cdn.test/slide-0{i}.png"] = png(1080, 1350)
    IMAGENS["https://cdn.test/rascunho-cal.png"] = png(10, 10)
    car = fila.pegar(con, id_car)
    gancho = car["gancho"]
    res = manus.Resultado(
        "pronto", legenda=f"{gancho}\n\nTexto. #golpe", titulo_arte="Pix falso",
        nome_imagem="slide-01.png",
        nomes_slides=["slide-01.png", "slide-02.png", "slide-03.png"],
        anexos=[manus.Anexo("slide-03.png", "https://cdn.test/slide-03.png"),
                manus.Anexo("rascunho-cal.png", "https://cdn.test/rascunho-cal.png"),
                manus.Anexo("slide-01.png", "https://cdn.test/slide-01.png"),
                manus.Anexo("slide-02.png", "https://cdn.test/slide-02.png")])
    checar(captura.capturar(con, car, res, marca), "carrossel capturado")
    car = fila.pegar(con, id_car)
    imgs = json.loads(car["imagens"])
    checar(len(imgs) == 3 and imgs[0].endswith("-01.jpg") and imgs[2].endswith("-03.jpg"),
           "3 slides salvos na ordem da Manus, sem o rascunho")
    checar(not car["avisos"], f"legenda começando pelo gancho não gera aviso ({car['avisos']})")
    checar(revisao.enviar_pacote(con, car), "pacote do carrossel entregue")
    album = tg.ultimas("sendMediaGroup")
    checar(album and len(json.loads(album[-1]["media"])) == 3, "Telegram recebe o álbum com os 3 slides")
    legenda_album = json.loads(album[-1]["media"])[0]["caption"]
    checar("📅 Postar" in legenda_album and "Carrossel" in legenda_album,
           "contexto mostra o dia de postar e o formato")
    checar([l["tipo"] for l in con.execute(
                "SELECT tipo FROM mensagens WHERE post_id=? AND tipo LIKE 'slide:%' "
                "ORDER BY message_id", (id_car,))] == ["slide:1", "slide:2", "slide:3"],
           "cada slide registrado com a posição (responder edita)")

    # Reels: capa + roteiro, e aviso se a legenda fugiu do gancho
    IMAGENS["https://cdn.test/capa.png"] = png(1080, 1350)
    reels = fila.pegar(con, id_reels)
    res = manus.Resultado("pronto", legenda="Começo diferente. #homelab", titulo_arte="Meu lab",
                          nome_imagem="capa.png", roteiro="Cena 1 (0-5s): ...",
                          anexos=[manus.Anexo("capa.png", "https://cdn.test/capa.png")])
    checar(captura.capturar(con, reels, res, marca), "Reels capturado")
    reels = fila.pegar(con, id_reels)
    checar(reels["roteiro"] == "Cena 1 (0-5s): ..." and len(json.loads(reels["imagens"])) == 1,
           "roteiro e capa gravados")
    checar("gancho" in (reels["avisos"] or ""), "aviso quando a legenda não começa pelo gancho")
    revisao.enviar_pacote(con, reels)
    textos = [m["text"] for m in tg.ultimas("sendMessage")]
    checar(any(t.startswith("🎬 Roteiro") for t in textos), "roteiro chega no Telegram antes da legenda")
    checar(textos[-1] == reels["legenda"], "legenda continua sendo a última mensagem (com botões)")


def post_pelo_telegram(con, marca):
    from datetime import date as _date
    from postador import calendario

    hoje = _date(2026, 12, 20)
    item = calendario.de_comando(
        '/post carrossel | Golpe do falso suporte | "Ninguém do banco pede app." | 05/01 | fatos: a | b',
        hoje=hoje)
    checar(item["formato"] == "carrossel" and item["gancho"] == "Ninguém do banco pede app.",
           "/post lê formato, tema e gancho (sem aspas)")
    checar(item["data"] == "2027-01-05", f"05/01 digitado em dezembro é o ano que vem ({item['data']})")
    checar(item["fatos"] == "a | b", "fatos podem ter | dentro")
    checar(calendario.de_comando("/post reels | t | g | amanhã", hoje=hoje)["data"] == "2026-12-21",
           "data 'amanhã'")
    checar(calendario.de_comando("/post imagem | t | g", hoje=hoje)["data"] == "2026-12-20",
           "sem data = hoje")
    for ruim in ("/post", "/post video | t | g", "/post carrossel | t", "/post imagem | t | g | 31/02"):
        try:
            calendario.de_comando(ruim, hoje=hoje)
            checar(False, f"recusa {ruim!r}")
        except calendario.ErroCalendario as e:
            checar("Uso:" in str(e), f"recusa {ruim!r} com a ajuda")

    tg = TelegramFalso()
    revisao._api = tg
    criadas = []

    def criar_falso(texto, **kw):
        criadas.append(texto)
        return {"task_id": f"tg{len(criadas)}", "task_url": "u"}

    manus.criar_tarefa = criar_falso
    manus_configurado, manus.configurado = manus.configurado, lambda: True

    def msg(texto, chat="42"):
        revisao.processar_update(con, {"message": {"message_id": 7000, "chat": {"id": chat},
                                                   "text": texto}}, marca)
    try:
        msg('/post carrossel | Golpe do falso suporte | "Ninguém do banco pede app."', chat="666")
        checar(not criadas and not tg.chamadas, "/post de outro chat é ignorado")
        msg('/post carrossel | Golpe do falso suporte | "Ninguém do banco pede app."')
        checar(len(criadas) == 1 and '"Ninguém do banco pede app."' in criadas[0],
               "/post sem data vai para a Manus na hora")
        checar("Na Manus agora" in tg.ultimas("sendMessage")[-1]["text"], "bot confirma no chat")
        checar(con.execute("SELECT COUNT(*) c FROM posts WHERE status='gerando' AND fonte_link "
                           "LIKE 'calendario://tg-%'").fetchone()["c"] == 1, "post entra na fila como gerando")
        longe = _date.fromordinal(_date.today().toordinal() + 20).strftime("%d/%m/%Y")
        msg(f"/post reels | Tour | Este é o lugar. | {longe}")
        checar(len(criadas) == 1 and "dias antes" in tg.ultimas("sendMessage")[-1]["text"],
               "/post com data longe espera a antecedência")
        msg("/post video | x | y")
        checar("Uso:" in tg.ultimas("sendMessage")[-1]["text"], "/post errado responde com a ajuda")
        msg("/agenda")
        agenda = tg.ultimas("sendMessage")[-1]["text"]
        checar(agenda.startswith("📅 Agenda") and "Tour" in agenda and "na Manus" in agenda,
               "/agenda lista os próximos posts com a situação")
    finally:
        manus.configurado = manus_configurado


def calendario_pelo_bot(con, marca, tmp):
    from datetime import date as _date, timedelta as _td
    from postador import calendario

    marca = {**marca, "noticias": False, "calendario": {"antecedencia_dias": 2}}
    tg = TelegramFalso()
    revisao._api = tg
    criadas = []

    def criar_falso(texto, **kw):
        criadas.append(texto)
        return {"task_id": f"cb{len(criadas)}", "task_url": "u"}
    manus.criar_tarefa = criar_falso
    manus_configurado, manus.configurado = manus.configurado, lambda: True

    def msg(texto):
        revisao.processar_update(con, {"message": {"message_id": 7100, "chat": {"id": "42"},
                                                   "text": texto}}, marca)

    def ultima():
        return tg.ultimas("sendMessage")[-1]["text"]

    try:
        fila.inserir(con, link="https://ex.test/noticia-desligada", resumo="N", nota=10)
        r = orquestrador.disparar(con, marca)
        checar(fila.pegar(con, fila.hash_url("https://ex.test/noticia-desligada"))["status"] == "nova"
               and not any("noticia-desligada" in t for t in criadas),
               f"com noticias: false, notícia não vai para a Manus ({r})")

        d = lambda n: (_date.today() + _td(days=n)).strftime("%d/%m/%Y")  # noqa: E731
        msg(f"""/calendario
{d(1)} | carrossel | Golpe do boleto | "Boleto com QR code também engana."
{d(20)} | reels | Bastidores do lab | Este é o meu laboratório. | fatos: uso Proxmox
ontem-não | imagem | x | y
{d(25)} | imagem | Senha forte | Senha forte não precisa ser difícil.""")
        saida = ultima()
        checar(saida.startswith("📅 3 post(s)") and "linha 3" in saida,
               "/calendario cria 3 posts e aponta a linha errada")
        checar(len(criadas) == 1 and "Boleto com QR code" in criadas[0] and "Na Manus agora" in saida,
               "post dentro da antecedência vai para a Manus na hora")
        posts = {p["titulo"]: p for p in fila.listar_agenda(con, limite=500)}
        reels, senha, boleto = posts["Bastidores do lab"], posts["Senha forte"], posts["Golpe do boleto"]
        checar(reels["status"] == "nova" and reels["fatos"] == "uso Proxmox",
               "post distante espera, com os fatos")

        msg("/agenda")
        agenda = tg.ultimas("sendMessage")[-1]
        checar(agenda.get("parse_mode") == "HTML" and f"<code>{reels['id'][:8]}</code>" in agenda["text"],
               "/agenda mostra o id de cada post")

        msg(f"/editar {reels['id'][:8]} data {d(10)}")
        checar(fila.pegar(con, reels["id"])["agendado_para"] == (_date.today() + _td(days=10)).isoformat()
               and "data →" in ultima(), "/editar muda a data")
        msg(f"/editar {reels['id'][:8]} gancho \"Esse é o meu lab.\"")
        checar(fila.pegar(con, reels["id"])["gancho"] == "Esse é o meu lab.", "/editar muda o gancho")
        msg(f"/editar {reels['id'][:8]} tema Meu laboratório em casa")
        p = fila.pegar(con, reels["id"])
        checar(p["titulo"] == p["fonte_resumo"] == "Meu laboratório em casa", "/editar muda o tema")
        msg(f"/editar {reels['id'][:8]} formato video")
        checar("não existe" in ultima(), "/editar recusa formato inválido")
        msg(f"/editar {boleto['id'][:8]} gancho outro")
        checar("só a data" in ultima() and fila.pegar(con, boleto["id"])["gancho"] != "outro",
               "post já na Manus: só a data muda")
        msg(f"/editar {boleto['id'][:8]} data {d(3)}")
        checar(fila.pegar(con, boleto["id"])["agendado_para"] == (_date.today() + _td(days=3)).isoformat(),
               "...e a data muda")
        msg(f"/editar {reels['id'][:8]} data {d(1)}")
        checar(fila.pegar(con, reels["id"])["status"] == "gerando" and "Na Manus agora" in ultima(),
               "data trazida para perto: vai para a Manus na hora")

        yml = tmp / "cal-bot.yaml"
        item_id = "editado-no-bot"
        yml.write_text(f"posts:\n  - id: {item_id}\n    data: {fila.hoje_mais(30)}\n"
                       f"    formato: imagem\n    tema: Do YAML\n    gancho: Gancho do YAML.\n",
                       encoding="utf-8")
        calendario.importar(con, yml)
        pid = fila.hash_url(f"calendario://{item_id}")
        msg(f"/editar {pid[:8]} gancho Gancho do bot.")
        r = calendario.importar(con, yml)
        checar(r["travado"] == 1 and fila.pegar(con, pid)["gancho"] == "Gancho do bot.",
               "reimportar o YAML não desfaz o que foi editado pelo bot")

        msg(f"/cancelar {senha['id'][:8]}")
        checar(fila.pegar(con, senha["id"])["status"] == "descartada" and "/reativar" in ultima(),
               "/cancelar tira do calendário (vira descartada)")
        msg("/agenda")
        checar("Senha forte" not in tg.ultimas("sendMessage")[-1]["text"], "cancelado some da /agenda")
        msg(f"/reativar {senha['id'][:8]}")
        checar(fila.pegar(con, senha["id"])["status"] == "nova", "/reativar devolve ao calendário")
        msg(f"/cancelar {reels['id'][:8]}")
        checar("não dá para cancelar" in ultima(), "post na Manus não é cancelado")

        msg(f"/ver {senha['id'][:8]}")
        checar("gancho: Senha forte não precisa ser difícil." in ultima(), "/ver mostra o post inteiro")
        msg("/editar zzzzzzzz data amanhã")
        checar("Não achei" in ultima(), "id desconhecido é avisado")
        msg("/ajuda")
        checar("/calendario" in ultima() and "/editar" in ultima(), "/ajuda lista os comandos")
    finally:
        manus.configurado = manus_configurado


def edicao_de_imagem(con, marca, tmp):
    from postador import edicao

    # o pedido vai para a Manus com as imagens anexadas
    enviado = {}

    def chamar(metodo, rota, *, params=None, json=None):
        enviado["corpo"] = json
        return {"ok": True, "task_id": "tx", "task_url": "u"}
    chamar_original, manus._chamar = manus._chamar, chamar
    try:
        img = tmp / "teste.jpg"
        img.write_bytes(png(10, 10))
        manus._criar_tarefa_original("edite", schema=prompt.SCHEMA_EDICAO, arquivos=[img])
    finally:
        manus._chamar = chamar_original
    partes = enviado["corpo"]["message"]["content"]
    checar(partes[0] == {"type": "text", "text": "edite"} and partes[1]["type"] == "file"
           and partes[1]["file_data"].startswith("data:image/jpeg;base64,")
           and partes[1]["filename"] == "teste.jpg",
           "task.create leva o texto + a imagem como file_data")
    s = prompt.SCHEMA_EDICAO
    checar(s["additionalProperties"] is False and set(s["required"]) == set(s["properties"]),
           "schema da edição no formato exigido pela Manus")

    tg = TelegramFalso()
    revisao._api = tg
    criadas = []

    def criar_falso(texto, **kw):
        criadas.append((texto, kw))
        return {"task_id": f"ed{len(criadas)}", "task_url": "u"}
    manus.criar_tarefa = criar_falso
    manus_configurado, manus.configurado = manus.configurado, lambda: True

    def clique(dados):
        revisao.processar_update(con, {"callback_query": {
            "id": "cq", "data": dados, "message": {"message_id": 999, "chat": {"id": "42"}}}}, marca)

    def msg(texto, reply_to=None, **extra):
        m = {"message_id": 8000, "chat": {"id": "42"}, "text": texto, **extra}
        if reply_to:
            m["reply_to_message"] = {"message_id": reply_to}
        revisao.processar_update(con, {"message": m}, marca)

    def ultima():
        return tg.ultimas("sendMessage")[-1]["text"]

    try:
        id_car = fila.hash_url("calendario://hoje-carrossel")
        car = fila.pegar(con, id_car)
        antes = json.loads(car["imagens"])
        checar(car["status"] == "aguardando_revisao" and len(antes) == 3, "carrossel em revisão")
        checar("im:" in revisao._teclado(id_car), "legenda ganha o botão 🎨 Imagem")

        clique(f"im:{id_car}")
        teclado = json.loads(tg.ultimas("sendMessage")[-1]["reply_markup"])["inline_keyboard"]
        dados = [b["callback_data"] for linha in teclado for b in linha]
        checar(dados == [f"is:{id_car}:todas", f"is:{id_car}:1", f"is:{id_car}:2", f"is:{id_car}:3"],
               "carrossel: 🎨 pergunta se é todas ou qual slide")
        clique(f"is:{id_car}:2")
        pedido_msg = tg.proximo
        checar("slide 2" in ultima(), "escolheu o slide 2: bot pede o que mudar")
        msg("deixe o fundo azul-escuro", reply_to=pedido_msg)
        texto, kw = criadas[-1]
        checar(kw["arquivos"] == [antes[1]] and kw["schema"] is prompt.SCHEMA_EDICAO,
               "só o slide 2 vai anexado para a Manus")
        checar("deixe o fundo azul-escuro" in texto and "slide 2 de um carrossel de 3" in texto
               and "1080x1350" in texto, "prompt traz o pedido, a posição e o formato 4:5")
        checar("Pedido na Manus" in ultima(), "bot confirma o pedido")
        ed = fila.edicao_por_task(con, "ed1")
        checar(ed and ed["status"] == "gerando" and json.loads(ed["slides"]) == [2],
               "edição registrada como gerando")
        checar(fila.pegar(con, id_car)["status"] == "aguardando_revisao",
               "post continua aguardando_revisao durante a edição")

        msg("/imagem 3 outro pedido", reply_to=pedido_msg)
        checar(len(criadas) == 1 and "Já tem uma edição" in ultima(),
               "segunda edição no mesmo post espera a primeira")

        # webhook entrega a edição
        IMAGENS["https://cdn.test/editada-01.png"] = png(1080, 1350)
        n_album = len(tg.ultimas("sendMediaGroup"))
        evento = {"event_type": "task_stopped", "task_detail": {
            "task_id": "ed1", "message": "feito", "stop_reason": "finish",
            "attachments": [{"file_name": "editada-01.png", "url": "https://cdn.test/editada-01.png"}],
            "structured_output": {"success": True, "value": {
                "nomes_arquivos_slides": ["editada-01.png"], "resumo": "fundo trocado"}}}}
        checar(webhook.processar_evento(evento, con) == "capturado", "webhook captura a edição")
        depois = json.loads(fila.pegar(con, id_car)["imagens"])
        checar(depois[0] == antes[0] and depois[2] == antes[2] and depois[1] != antes[1]
               and "-e" in depois[1], "só o slide 2 foi trocado")
        checar(Path(antes[1]).is_file(), "imagem antiga continua no disco")
        checar(fila.edicao_por_task(con, "ed1")["status"] == "pronta", "edição -> pronta")
        textos = [m["text"] for m in tg.ultimas("sendMessage")]
        checar(any("Edição pronta" in t and "fundo trocado" in t for t in textos),
               "chat avisa que ficou pronta, com o resumo da Manus")
        checar(len(tg.ultimas("sendMediaGroup")) == n_album + 1 and textos[-1] == car["legenda"],
               "carrossel inteiro reenviado, legenda com botões por último")
        checar(webhook.processar_evento(evento, con) == "edição já resolvida",
               "evento repetido não aplica de novo")

        # atalho: responder a um slide do álbum com /imagem
        slide3 = con.execute("SELECT message_id FROM mensagens WHERE post_id=? AND tipo='slide:3' "
                             "ORDER BY message_id DESC", (id_car,)).fetchone()["message_id"]
        msg("/imagem aumente o título", reply_to=slide3)
        checar(criadas[-1][1]["arquivos"] == [depois[2]], "/imagem respondendo ao slide 3 edita só ele")
        IMAGENS["https://cdn.test/rasc.png"] = png(10, 10)
        IMAGENS["https://cdn.test/e3.png"] = png(1080, 1350)
        manus.resultado = lambda task_id, carencia_s=600: manus.Resultado(
            "pronto", estruturado_ok=True, anexos=[
                manus.Anexo("aaa-rascunho.png", "https://cdn.test/rasc.png"),
                manus.Anexo("editada-01.png", "https://cdn.test/e3.png")])
        r = edicao.recolher(con, idade_min_minutos=0)
        final = json.loads(fila.pegar(con, id_car)["imagens"])
        checar(r["capturadas"] == 1 and final[2] != depois[2] and final[:2] == depois[:2],
               f"polling captura a edição e ignora o rascunho ({r})")

        # todas as imagens; a Manus devolve menos que o pedido -> falha avisada
        legenda_msg = con.execute("SELECT message_id FROM mensagens WHERE post_id=? AND tipo='legenda' "
                                  "ORDER BY message_id DESC", (id_car,)).fetchone()["message_id"]
        msg("/imagem cores mais vivas", reply_to=legenda_msg)
        checar(len(criadas[-1][1]["arquivos"]) == 3 and "3 slides de um carrossel" in criadas[-1][0],
               "/imagem respondendo à legenda edita todas")
        r = edicao.recolher(con, idade_min_minutos=0)
        ed = fila.edicao_por_task(con, f"ed{len(criadas)}")
        checar(ed["status"] == "falha" and "esperava 3" in ed["erro"]
               and json.loads(fila.pegar(con, id_car)["imagens"]) == final,
               "resultado incompleto: falha sem mexer nas imagens")
        checar("falhou" in ultima() and "de novo" in ultima(), "chat avisa a falha")

        msg(f"/imagem {id_car[:8]} 9 teste")
        checar("não existe o slide 9" in ultima(), "/imagem <id> com slide inexistente é recusado")

        # /editar <id> <alvo>, <pedido>: o pedido vai para a Manus como foi escrito
        pedido_livre = "quero que o texto fique ao centro, dentro da borda da imagem"
        n = len(criadas)
        msg(f"/editar {id_car[:8]} texto no centro")
        checar(len(criadas) == n and "/editar <id> <imagem>, <prompt>" in ultima(),
               "/editar sem a vírgula: mostra o formato e não gasta crédito")
        msg(f"/editar {id_car[:8]} todas, {pedido_livre}")
        texto, kw = criadas[-1]
        checar(len(kw["arquivos"]) == 3 and f"PEDIDO: {pedido_livre}" in texto
               and "Pedido na Manus" in ultima(),
               "/editar <id> todas, prompt -> as 3 imagens e o prompt inteiro (com a vírgula dele)")
        fila.falhar_edicao(con, fila.edicao_em_andamento(con, id_car)["id"], "teste")
        msg(f"/editar {id_car[:8]} 1, fundo azul")
        checar(criadas[-1][1]["arquivos"] == [final[0]] and "PEDIDO: fundo azul" in criadas[-1][0],
               "/editar <id> 1, prompt -> só a imagem 1")
        fila.falhar_edicao(con, fila.edicao_em_andamento(con, id_car)["id"], "teste")
        checar(revisao._alvo_editar("2 e 3") == [2, 3] and revisao._alvo_editar("imagem 2") == [2]
               and revisao._alvo_editar("Todas") is None and revisao._alvo_editar("bla") is False,
               "alvo antes da vírgula: 2 e 3 / imagem 2 / todas / inválido")

        # imagem avulsa: foto com o pedido na legenda
        foto = tmp / "minha.jpg"
        foto.write_bytes(png(800, 800))
        baixar_tg, revisao._baixar_do_telegram = revisao._baixar_do_telegram, lambda fid, nome: foto
        try:
            msg("", photo=[{"file_id": "p", "file_unique_id": "u1"}], caption="tire o fundo")
        finally:
            revisao._baixar_do_telegram = baixar_tg
        texto, kw = criadas[-1]
        checar(kw["arquivos"] == [str(foto)] and "proporção" in texto and "tire o fundo" in texto,
               "foto com legenda vira edição avulsa (mantém a proporção)")
        avulsa = fila.edicao_por_task(con, f"ed{len(criadas)}")
        IMAGENS["https://cdn.test/av.png"] = png(800, 800)
        res = manus.Resultado("pronto", estruturado_ok=True, nomes_slides=["editada-01.png"],
                              anexos=[manus.Anexo("editada-01.png", "https://cdn.test/av.png")])
        checar(edicao.capturar(con, avulsa, res), "edição avulsa capturada")
        resultado = json.loads(fila.pegar_edicao(con, avulsa["id"])["resultado"])
        from PIL import Image
        with Image.open(resultado[0]) as im:
            checar(im.size == (800, 800), "avulsa não é recortada para 4:5")
        checar(tg.ultimas("sendDocument") and "Edição pronta" in tg.ultimas("sendDocument")[-1]["caption"],
               "imagem avulsa editada volta para o chat")
        msg("agora com borda", reply_to=tg.proximo)
        checar(criadas[-1][1]["arquivos"] == resultado, "responder à avulsa edita de novo o resultado")

        msg("", photo=[{"file_id": "p", "file_unique_id": "u2"}])
        checar("pedido na legenda" in ultima(), "foto sem legenda: bot explica")

        fila.mudar_status(con, id_car, Status.AGUARDANDO_REVISAO, Status.POSTADA, "teste")
        n = len(criadas)
        msg("/imagem tarde demais", reply_to=slide3)
        checar(len(criadas) == n and "já está postada" in ultima(), "post postado não aceita edição")
    finally:
        manus.configurado = manus_configurado
        manus.resultado = manus._resultado_original


def _vivo(porta) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{porta}/saude", timeout=1) as r:
            return r.status == 200
    except OSError:
        return False


def _api_manus_falsa(task_id):
    """Simula task.detail + task.listMessages para o caminho do polling."""
    def chamar(metodo, rota, *, params=None, json=None):
        if rota == "task.detail":
            return {"ok": True, "task": {"id": task_id, "status": "stopped",
                                         "updated_at": int(time.time()) - 5}}
        if rota == "task.listMessages":
            return {"ok": True, "has_more": False, "messages": [
                {"type": "user_message", "user_message": {"content": "prompt"}},
                {"type": "assistant_message", "assistant_message": {
                    "content": "Pronto! ![arte](/home/ubuntu/b.png)",
                    "attachments": [{"type": "image", "filename": "b.png",
                                     "url": "https://cdn.test/b.png",
                                     "content_type": "image/png"}]}},
                {"type": "status_update", "status_update": {"agent_status": "stopped"}},
                {"type": "structured_output_result", "structured_output_result": {
                    "success": True, "error": None,
                    "value": {"legenda": "Hospital atacado. #ransomware",
                              "titulo_arte": "Ransomware", "nome_arquivo_imagem": "b.png"}}},
            ]}
        raise AssertionError(f"rota inesperada {rota}")
    return chamar


manus._resultado_original = manus.resultado
manus._criar_tarefa_original = manus.criar_tarefa

if __name__ == "__main__":
    main()
