"""Interface única. Cada subcomando é uma etapa isolada e re-executável —
dá para rodar qualquer uma na mão para depurar sem refazer as outras.

Dois processos em produção:
  ciclo   — timer diário (7h15, depois do digest do curador): importa o
            calendário, ingere, dispara a Manus, recolhe e entrega.
  servir  — serviço contínuo: webhook da Manus + bot do Telegram + polling
            de segurança a cada N minutos.

No container, um processo só: `servir` com CICLO_HORARIO=07:15 roda o
ciclo por conta própria (sem timer do systemd).
"""

import argparse
import os
import sys
import threading
from datetime import datetime, timedelta

from . import calendario, edicao, ingestao, orquestrador, publicador, revisao, webhook
from .fila import Status
from .fila import cliente as fila
from .manus import cliente as manus
from .manus import prompt

CURADOR_DB = os.environ.get("CURADOR_DB", "").strip()
MANUTENCAO_MIN = float(os.environ.get("MANUTENCAO_MIN", "15"))
# Edição de imagem é interativa: sem webhook, o polling dela é mais curto.
EDICAO_POLL_MIN = float(os.environ.get("EDICAO_POLL_MIN", "2"))
# HH:MM para o `servir` rodar o ciclo diário sozinho (container). Vazio =
# o ciclo fica com o timer do systemd, como antes.
CICLO_HORARIO = os.environ.get("CICLO_HORARIO", "").strip()


def _horario(texto: str) -> tuple[int, int]:
    try:
        h, m = (int(x) for x in texto.split(":"))
        if 0 <= h < 24 and 0 <= m < 60:
            return h, m
    except ValueError:
        pass
    raise SystemExit(f"✗ CICLO_HORARIO inválido: {texto!r} (use HH:MM, ex.: 07:15)")


def proximo_ciclo(agora: datetime, h: int, m: int, ultimo: str | None) -> datetime | None:
    """None = rodar já: passou do horário de hoje e o ciclo de hoje ainda
    não rodou (serviço reiniciado ou parado na hora, como o Persistent=true
    do timer). Senão, quando rodar."""
    alvo = agora.replace(hour=h, minute=m, second=0, microsecond=0)
    if agora >= alvo:
        if ultimo != agora.date().isoformat():
            return None
        alvo += timedelta(days=1)
    return alvo


def _con(args):
    con = fila.conectar(args.banco)
    fila.inicializar(con)
    return con


def _post(con, prefixo: str):
    post = fila.resolver_id(con, prefixo)
    if not post:
        print(f"✗ nenhum post (ou mais de um) começa com {prefixo!r}")
        sys.exit(1)
    return post


# ------------------------------------------------------------------ etapas

def cmd_init(args):
    _con(args)
    print(f"banco pronto em {args.banco or fila.CAMINHO_BANCO}")


def cmd_adicionar(args):
    con = _con(args)
    novo = fila.inserir(con, link=args.link, resumo=args.resumo, titulo=args.titulo)
    print("adicionado" if novo else "já estava na fila (mesmo link)")


def cmd_ingerir(args):
    con = _con(args)
    marca = prompt.carregar_marca()
    if args.jsonl:
        print(ingestao.ingerir_jsonl(con, args.jsonl))
    caminho = args.curador_db or CURADOR_DB
    if caminho:
        nota = marca.get("nota_minima", 0) if args.nota_minima is None else args.nota_minima
        print(ingestao.ingerir_curador(con, caminho, horas=args.horas, nota_minima=nota))
    elif not args.jsonl:
        print("✗ informe --curador-db, --jsonl ou CURADOR_DB no .env")
        sys.exit(1)


def cmd_importar_calendario(args):
    con = _con(args)
    caminho = args.arquivo or calendario.caminho_padrao()
    try:
        print(f"{caminho}: {calendario.importar(con, caminho)}")
    except (calendario.ErroCalendario, OSError) as e:
        print(f"✗ calendário inválido:\n{e}")
        sys.exit(1)


def cmd_agenda(args):
    """Os posts do calendário em ordem de data, com o status de cada um."""
    con = _con(args)
    posts = fila.listar_agenda(con)
    if not posts:
        print("calendário vazio — rode `importar-calendario`")
    for p in posts:
        alerta = f"  ← {calendario.PENDENTE} nos fatos" if calendario.pendente(p) else ""
        print(f"{p['agendado_para']}  {p['id'][:8]}  {p['formato']:9s}  {p['status']:18s}  "
              f"{(p['titulo'] or '')[:60]}{alerta}")


def cmd_disparar(args):
    con = _con(args)
    print(orquestrador.disparar(con, prompt.carregar_marca(), limite=args.limite))


def cmd_recolher(args):
    """Polling na mão: captura o que ficou pronto e já entrega no Telegram."""
    con = _con(args)
    print(orquestrador.recolher(con, prompt.carregar_marca(), idade_min_minutos=0))
    print("edições de imagem:", edicao.recolher(con, idade_min_minutos=0))
    print(publicador.entregar_pendentes(con))


def cmd_entregar(args):
    con = _con(args)
    print(publicador.entregar_pendentes(con))


def cmd_ciclo(args):
    """O que o timer das 7h15 chama: (notícias, se ligadas) + recolher +
    disparar o calendário que chegou na antecedência + entregar. Cada etapa
    é independente: se a Manus estiver fora, ainda entrega o que já estava pronto."""
    con = _con(args)
    marca = prompt.carregar_marca()

    # O calendário mora na fila e é editado pelo Telegram; o YAML só entra
    # com `importar-calendario`, senão desfaria as edições do bot.
    if CURADOR_DB and orquestrador.noticias_ativas(marca):
        print("== ingestão ==")
        try:
            print(ingestao.ingerir_curador(con, CURADOR_DB, horas=48,
                                           nota_minima=marca.get("nota_minima", 0)))
        except Exception as e:  # ingestão não pode derrubar o resto do ciclo
            print(f"! ingestão falhou: {e}")

    print("== recolher (polling de segurança) ==")
    print(orquestrador.recolher(con, marca))
    print("edições de imagem:", edicao.recolher(con))

    print("== disparar ==")
    if not manus.configurado():
        print("! MANUS_API_KEY ausente: nada disparado")
    else:
        print(orquestrador.disparar(con, marca))

    print("== entregar para revisão ==")
    print(publicador.entregar_pendentes(con))

    print("== status ==")
    cmd_status(args)


def cmd_servir(args):
    """Webhook + bot + manutenção no mesmo processo. Cada thread tem a
    própria conexão SQLite (conexões não atravessam threads)."""
    con = _con(args)
    marca = prompt.carregar_marca()
    parar = threading.Event()

    def manutencao():
        # Roda já na partida (o que ficou pronto com o serviço parado chega
        # na hora) e depois a cada MANUTENCAO_MIN.
        con_m = fila.conectar(args.banco)
        while True:
            try:
                r = orquestrador.recolher(con_m, prompt.carregar_marca())
                e = publicador.entregar_pendentes(con_m)
                if r["capturados"] or e["entregues"] or r["falhas"]:
                    print(f"manutenção: {r} {e}")
            except Exception as ex:
                print(f"! manutenção: {ex!r}")
            if parar.wait(MANUTENCAO_MIN * 60):
                return

    def edicoes():
        # Só consulta a Manus quando há edição em andamento.
        con_e = fila.conectar(args.banco)
        while not parar.wait(EDICAO_POLL_MIN * 60):
            try:
                if fila.listar_edicoes_gerando(con_e):
                    r = edicao.recolher(con_e)
                    if r["capturadas"] or r["falhas"]:
                        print(f"edições: {r}")
            except Exception as ex:
                print(f"! edições: {ex!r}")

    def agendador(h, m):
        con_c = fila.conectar(args.banco)
        print(f"ciclo diário às {h:02d}:{m:02d} (CICLO_HORARIO)")
        while True:
            agora = datetime.now()
            quando = proximo_ciclo(agora, h, m, fila.kv_ler(con_c, "ciclo_ultimo"))
            if quando is None:
                fila.kv_gravar(con_c, "ciclo_ultimo", agora.date().isoformat())
                try:
                    cmd_ciclo(args)
                except Exception as ex:  # o serviço não cai por causa do ciclo
                    print(f"! ciclo: {ex!r}")
                continue
            # Acorda pelo menos a cada 5 min: relógio ajustado não atrasa o ciclo.
            if parar.wait(min((quando - agora).total_seconds(), 300)):
                return

    threading.Thread(target=manutencao, daemon=True, name="manutencao").start()
    if CICLO_HORARIO:
        threading.Thread(target=agendador, args=_horario(CICLO_HORARIO), daemon=True,
                         name="ciclo").start()
    threading.Thread(target=edicoes, daemon=True, name="edicoes").start()
    if not args.sem_webhook:
        threading.Thread(target=webhook.servir, args=(parar,), daemon=True,
                         name="webhook").start()
    try:
        if revisao.configurado():
            revisao.loop(con, marca, parar)
        else:
            print("! Telegram não configurado: só webhook e manutenção rodando")
            parar.wait()
    except KeyboardInterrupt:
        pass
    finally:
        parar.set()


def cmd_webhook(args):
    _con(args)
    webhook.servir()


def cmd_bot(args):
    con = _con(args)
    revisao.loop(con, prompt.carregar_marca())


# ------------------------------------------------------------------ Manus

def cmd_checar_api(args):
    """Rode ANTES de automatizar: chave errada só apareceria às 7h15."""
    falhou = False
    if not manus.configurado():
        print("✗ MANUS_API_KEY não definida (veja o .env)")
        falhou = True
    else:
        try:
            eu = manus.eu()
            print(f"✓ Manus: autenticado como {eu.get('email') or eu.get('user_id')}")
            cred = manus.creditos()
            print(f"  créditos disponíveis: {cred if cred is not None else '?'}")
            manus.chave_publica()
            print("✓ Manus: chave pública do webhook obtida")
            hooks = manus.webhook_listar()
            ativos = [h for h in hooks if h.get("status") == "active"]
            alvo = webhook.URL_PUBLICA
            if alvo and any(h.get("url") == alvo for h in ativos):
                print(f"✓ Manus: webhook ativo em {webhook._mascarar(alvo)}")
            else:
                print("  webhook não registrado — o polling cobre, mas rode "
                      "`registrar-webhook` quando o túnel estiver de pé")
        except manus.ErroManus as e:
            print(f"✗ Manus: {e}")
            falhou = True

    if not revisao.configurado():
        print("✗ TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID não definidos")
        falhou = True
    else:
        try:
            bot = revisao._api("getMe")
            print(f"✓ Telegram: bot @{bot.get('username')}")
        except revisao.ErroTelegram as e:
            print(f"✗ Telegram: {e}")
            falhou = True

    if CURADOR_DB:
        ok = os.path.isfile(CURADOR_DB)
        print(f"{'✓' if ok else '✗'} curador: {CURADOR_DB}")
        falhou |= not ok
    else:
        print("  CURADOR_DB vazio: ingestão só por --jsonl ou `adicionar`")
    sys.exit(1 if falhou else 0)


def cmd_registrar_webhook(args):
    url = args.url or webhook.URL_PUBLICA
    if not url:
        print("✗ defina MANUS_WEBHOOK_URL no .env ou passe --url")
        sys.exit(1)
    if not url.startswith("https://"):
        print("✗ a Manus exige HTTPS público")
        sys.exit(1)
    if webhook.URL_PUBLICA and url != webhook.URL_PUBLICA:
        print("! atenção: --url difere de MANUS_WEBHOOK_URL; a assinatura usa a do .env")
    print("A Manus vai mandar um teste agora: o `servir` precisa estar rodando.")
    h = manus.webhook_criar(url)
    print(f"✓ webhook {h.get('id')} {h.get('status')}")


def cmd_webhooks(args):
    for h in manus.webhook_listar():
        print(f"{h.get('id')}  {h.get('status'):8s}  {webhook._mascarar(h.get('url', ''))}")


def cmd_apagar_webhook(args):
    manus.webhook_apagar(args.id)
    print("apagado")


# ------------------------------------------------------------------ fila

def cmd_status(args):
    con = _con(args)
    print("posts por status:", fila.estatisticas(con))
    nao_enviados = [p for p in fila.listar(con, Status.AGUARDANDO_REVISAO, limite=100)
                    if not p["enviado_revisao_em"]]
    if nao_enviados:
        print(f"  {len(nao_enviados)} capturado(s) ainda não entregue(s) no Telegram "
              "— rode `entregar`")
    for p in fila.listar(con, Status.FALHA, limite=5):
        print(f"  falha {p['id'][:8]}: {p['erro']}")


def cmd_listar(args):
    con = _con(args)
    for p in fila.listar(con, Status(args.status), limite=args.limite):
        quando = (f"postar={p['agendado_para']} {p['formato']}" if p["origem"] == "calendario"
                  else f"nota={p['nota']}")
        print(f"{p['id'][:8]}  {quando}  {p['criado_em'][:16]}  "
              f"{(p['titulo'] or p['fonte_link'])[:80]}")


def cmd_mostrar(args):
    con = _con(args)
    p = _post(con, args.id)
    for chave in p.keys():
        if p[chave] is not None:
            print(f"{chave:20s} {p[chave]}")
    print("\neventos:")
    for e in fila.eventos(con, p["id"]):
        print(f"  {e['criado_em']}  {e['de'] or '-'} -> {e['para']}  {e['detalhe'] or ''}")


def cmd_ver_prompt(args):
    con = _con(args)
    p = _post(con, args.id)
    print(prompt.montar_post(prompt.carregar_marca(), p)[0])


def cmd_editar_imagem(args):
    """O mesmo que o 🎨 do Telegram, pela CLI (o resultado chega no chat)."""
    con = _con(args)
    p = _post(con, args.id)
    slides = [int(x) for x in args.slides.split(",")] if args.slides else None
    try:
        ed = edicao.pedir(con, prompt.carregar_marca(), p, args.pedido, slides)
    except (edicao.ErroEdicao, manus.ErroManus) as e:
        print(f"✗ {e}")
        sys.exit(1)
    print(f"edição {ed} na Manus; chega no Telegram quando ficar pronta")


def cmd_edicoes(args):
    con = _con(args)
    for e in con.execute("SELECT * FROM edicoes ORDER BY id DESC LIMIT ?", (args.limite,)):
        onde = e["post_id"][:8] if e["post_id"] else "avulsa"
        print(f"{e['id']:4d}  {e['criado_em'][:16]}  {e['status']:8s}  {onde}  "
              f"slides={e['slides']}  {e['pedido'][:60]}"
              + (f"\n      erro: {e['erro']}" if e["erro"] else ""))


def cmd_reprocessar(args):
    """falha -> nova, com tentativas zeradas. Para depois de corrigir a causa."""
    con = _con(args)
    p = _post(con, args.id)
    if fila.mudar_status(con, p["id"], Status.FALHA, Status.NOVA, "reprocessar (CLI)",
                         tentativas=0, erro=None):
        print("de volta para `nova`")
    else:
        print(f"✗ só posts em `falha` voltam (este está {p['status']})")


def cmd_reabrir(args):
    """descartada -> aguardando_revisao, e reenvia no próximo ciclo."""
    con = _con(args)
    p = _post(con, args.id)
    destino = Status.AGUARDANDO_REVISAO if p["imagem_path"] else Status.NOVA
    if fila.mudar_status(con, p["id"], Status.DESCARTADA, destino,
                         "reaberto (CLI)", enviado_revisao_em=None, publicador=None):
        print("reaberto; rode `entregar` para mandar de novo" if p["imagem_path"]
              else "de volta ao calendário (`nova`)")
    else:
        print(f"✗ só posts `descartada` reabrem (este está {p['status']})")


def main(argv=None):
    p = argparse.ArgumentParser(prog="postador",
                                description="Notícias e calendário -> posts de Instagram (Manus + revisão)")
    p.add_argument("--banco", default=None, help="caminho do SQLite")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(nome, fn, ajuda):
        s = sub.add_parser(nome, help=ajuda)
        s.set_defaults(func=fn)
        return s

    add("init", cmd_init, "cria o banco")

    a = add("adicionar", cmd_adicionar, "põe uma notícia na fila na mão")
    a.add_argument("link")
    a.add_argument("resumo")
    a.add_argument("--titulo")

    i = add("ingerir", cmd_ingerir, "Módulo 1: curador/JSONL -> fila (nova)")
    i.add_argument("--curador-db", help="caminho do curador.db (padrão: CURADOR_DB)")
    i.add_argument("--jsonl", help="arquivo com {link, resumo, titulo?, nota?} por linha")
    i.add_argument("--horas", type=int, default=48, help="janela de coleta no curador")
    i.add_argument("--nota-minima", type=int, default=None)

    c = add("importar-calendario", cmd_importar_calendario,
            "calendário editorial (config/calendario.yaml) -> fila")
    c.add_argument("--arquivo", help="outro YAML de calendário")
    add("agenda", cmd_agenda, "posts do calendário por data, com status")

    d = add("disparar", cmd_disparar, "Módulo 2: nova -> gerando (cria tarefas Manus)")
    d.add_argument("--limite", type=int, default=None,
                   help="ignora os tetos de notícia (calendário vencido vai primeiro)")
    add("recolher", cmd_recolher, "Módulo 3 por polling: captura o que ficou pronto")
    add("entregar", cmd_entregar, "Módulo 4: manda pendentes para revisão")
    add("ciclo", cmd_ciclo, "calendário + ingerir + recolher + disparar + entregar (timer diário)")

    s = add("servir", cmd_servir, "webhook + bot + manutenção (serviço contínuo)")
    s.add_argument("--sem-webhook", action="store_true", help="só bot e polling")
    add("webhook", cmd_webhook, "só o servidor do webhook")
    add("bot", cmd_bot, "só o bot do Telegram")

    add("checar-api", cmd_checar_api, "testa Manus, Telegram e o banco do curador")
    r = add("registrar-webhook", cmd_registrar_webhook, "registra a URL pública na Manus")
    r.add_argument("--url")
    add("webhooks", cmd_webhooks, "lista webhooks registrados na Manus")
    w = add("apagar-webhook", cmd_apagar_webhook, "remove um webhook da Manus")
    w.add_argument("id")

    add("status", cmd_status, "contagem por status e últimas falhas")
    l = add("listar", cmd_listar, "lista posts de um status")
    l.add_argument("status", choices=[s.value for s in Status])
    l.add_argument("--limite", type=int, default=30)
    e = add("editar-imagem", cmd_editar_imagem, "pede à Manus para editar as imagens de um post")
    e.add_argument("id", help="id ou os 8 primeiros caracteres")
    e.add_argument("pedido", help='o que mudar, ex.: "fundo azul-escuro"')
    e.add_argument("--slides", help="posições a editar, ex.: 2 ou 2,4 (padrão: todas)")
    e = add("edicoes", cmd_edicoes, "últimas edições de imagem e o status de cada uma")
    e.add_argument("--limite", type=int, default=20)
    for nome, fn, ajuda in [
        ("mostrar", cmd_mostrar, "detalhe e histórico de um post"),
        ("ver-prompt", cmd_ver_prompt, "imprime o prompt que vai para a Manus"),
        ("reprocessar", cmd_reprocessar, "falha -> nova"),
        ("reabrir", cmd_reabrir, "descartada -> aguardando_revisao"),
    ]:
        add(nome, fn, ajuda).add_argument("id", help="id ou os 8 primeiros caracteres")

    args = p.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
