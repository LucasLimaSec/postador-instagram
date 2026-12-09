"""Camada de estado. Webhook, bot e cron rodam em paralelo e todos passam
por aqui: a troca de status é um compare-and-swap no SQLite, então dois
caminhos chegando no mesmo post (webhook e polling, por exemplo) nunca
processam a mesma coisa duas vezes."""

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .tipos import Status, transicao_valida

RAIZ = Path(__file__).resolve().parent.parent.parent
CAMINHO_BANCO = RAIZ / "dados" / "postador.db"

MAX_TENTATIVAS = 3

# Colunas que podem ser gravadas junto com uma transição ou fora dela.
CAMPOS_EDITAVEIS = {
    "legenda", "titulo_arte", "imagem_path", "imagem_url", "avisos",
    "manus_task_id", "manus_task_url", "tentativas", "erro",
    "disparado_em", "gerado_em", "enviado_revisao_em", "postado_em",
    "publicador", "imagens", "roteiro",
}

# Colunas que chegaram depois da primeira versão do schema. `inicializar`
# acrescenta as que faltarem num banco antigo (ALTER TABLE), sem perder nada.
COLUNAS_NOVAS = {
    "origem": "TEXT NOT NULL DEFAULT 'noticia'",
    "formato": "TEXT NOT NULL DEFAULT 'imagem'",
    "agendado_para": "TEXT",
    "gancho": "TEXT",
    "pilar": "TEXT",
    "fatos": "TEXT",
    "imagens": "TEXT",
    "roteiro": "TEXT",
}

# Campos que vêm do calendário editorial e podem ser corrigidos no YAML
# enquanto o post ainda não foi para a Manus.
CAMPOS_CALENDARIO = ("fonte_resumo", "titulo", "formato", "agendado_para",
                     "gancho", "pilar", "fatos")


class TransicaoInvalida(ValueError):
    pass


def agora() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ha(horas: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=horas)).isoformat(
        timespec="seconds"
    )


def inicio_do_dia() -> str:
    """Meia-noite de hoje no fuso da máquina, em UTC (o formato das colunas).

    O teto diário conta a partir daqui, e não em 24h corridas: com o ciclo
    rodando sempre às 7h15, os disparos de ontem às 07:15:3x ainda caíam
    dentro da janela de hoje e travavam o dia inteiro."""
    meia_noite = datetime.now().astimezone().replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return meia_noite.astimezone(timezone.utc).isoformat(timespec="seconds")


def inicio_da_semana() -> str:
    """Segunda-feira 00:00 desta semana no fuso da máquina, em UTC."""
    hoje = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    segunda = hoje - timedelta(days=hoje.weekday())
    return segunda.astimezone(timezone.utc).isoformat(timespec="seconds")


def hoje_mais(dias: int) -> str:
    """Data local (AAAA-MM-DD) daqui a `dias` dias."""
    return (datetime.now().astimezone().date() + timedelta(days=dias)).isoformat()


def conectar(caminho: Path | str | None = None) -> sqlite3.Connection:
    caminho = Path(caminho or CAMINHO_BANCO)
    caminho.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(caminho, timeout=30)
    con.row_factory = sqlite3.Row
    # WAL: o bot lê enquanto o webhook escreve, sem travar.
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=30000")
    return con


def inicializar(con: sqlite3.Connection) -> None:
    con.executescript((RAIZ / "schema.sql").read_text(encoding="utf-8"))
    existentes = {l["name"] for l in con.execute("PRAGMA table_info(posts)")}
    for coluna, tipo in COLUNAS_NOVAS.items():
        if coluna not in existentes:
            con.execute(f"ALTER TABLE posts ADD COLUMN {coluna} {tipo}")
    con.execute("CREATE INDEX IF NOT EXISTS idx_posts_agenda "
                "ON posts(origem, status, agendado_para)")
    con.commit()


def caminho_local(caminho: str | Path) -> Path:
    """Caminho de imagem gravado no banco, visto desta instalação.

    O banco guarda caminhos absolutos. Quando o projeto muda de lugar (do
    systemd em /home/controlador/postador para o container em /app), o
    `dados/...` continua o mesmo: troca o começo pela pasta dados atual."""
    caminho = Path(caminho)
    if caminho.exists():
        return caminho
    partes = caminho.parts
    if "dados" in partes:
        i = len(partes) - 1 - partes[::-1].index("dados")
        alternativo = RAIZ.joinpath("dados", *partes[i + 1:])
        if alternativo.exists():
            return alternativo
    return caminho


def hash_url(url: str) -> str:
    """Mesma função do curador-noturno: o id do post é o url_hash de lá."""
    return hashlib.sha256(url.strip().lower().encode()).hexdigest()[:32]


# ------------------------------------------------------------------ escrita

def inserir(con, *, link: str, resumo: str, titulo: str | None = None,
            nota: int | None = None) -> bool:
    """INSERT OR IGNORE pelo hash do link: ingerir o mesmo feed 10x não
    duplica nada, e um post já postado nunca volta para a fila."""
    pid = hash_url(link)
    cur = con.execute(
        """INSERT OR IGNORE INTO posts
           (id, fonte_link, fonte_resumo, titulo, nota, status, criado_em)
           VALUES (?,?,?,?,?,?,?)""",
        (pid, link.strip(), resumo.strip(), titulo, nota, Status.NOVA.value,
         agora()),
    )
    if cur.rowcount:
        _evento(con, pid, None, Status.NOVA.value, "ingestão")
    con.commit()
    return cur.rowcount > 0


def inserir_calendario(con, item: dict) -> str:
    """Post do calendário editorial. O id é o hash de `calendario://<id>`,
    então reimportar o YAML não duplica. Se o post ainda está `nova`, os
    campos são atualizados com o que estiver no YAML (corrigir a data ou o
    gancho funciona até a hora do disparo). Retorna novo / atualizado /
    igual / travado (já foi para a Manus: o YAML não mexe mais)."""
    link = f"calendario://{item['id']}"
    pid = hash_url(link)
    valores = {
        "fonte_resumo": item["tema"].strip(),
        "titulo": item["tema"].strip(),
        "formato": item["formato"],
        "agendado_para": item["data"],
        "gancho": item["gancho"].strip(),
        "pilar": item.get("pilar"),
        "fatos": (item.get("fatos") or "").strip() or None,
    }
    atual = pegar(con, pid)
    if atual is not None and atual["status"] == Status.NOVA.value and editado_no_bot(con, pid):
        return "travado"  # o que você mudou pelo Telegram vale mais que o YAML
    if atual is None:
        con.execute(
            f"""INSERT INTO posts (id, fonte_link, status, criado_em, origem,
                    {", ".join(valores)})
                VALUES (?,?,?,?, 'calendario', {", ".join("?" * len(valores))})""",
            (pid, link, Status.NOVA.value, agora(), *valores.values()),
        )
        _evento(con, pid, None, Status.NOVA.value, f"calendário ({item['data']})")
        con.commit()
        return "novo"
    if all(atual[c] == v for c, v in valores.items()):
        return "igual"
    if atual["status"] != Status.NOVA.value:
        return "travado"
    sets = ", ".join(f"{c}=?" for c in valores)
    cur = con.execute(f"UPDATE posts SET {sets} WHERE id=? AND status=?",
                      (*valores.values(), pid, Status.NOVA.value))
    if cur.rowcount != 1:
        con.rollback()
        return "travado"
    _evento(con, pid, Status.NOVA.value, Status.NOVA.value, "calendário atualizado")
    con.commit()
    return "atualizado"


# Campos do calendário que o Telegram (/editar) pode trocar, e a coluna de
# cada um. O tema também é o título que aparece na agenda.
COLUNAS_EDITAVEIS = {
    "data": ("agendado_para",),
    "tema": ("fonte_resumo", "titulo"),
    "gancho": ("gancho",),
    "fatos": ("fatos",),
    "formato": ("formato",),
    "pilar": ("pilar",),
}


def editar_calendario(con, post_id: str, status: str, campo: str, valor) -> bool:
    """Troca um campo de um post do calendário, com compare-and-swap no
    status (se ele foi para a Manus no meio, a edição não vale)."""
    colunas = COLUNAS_EDITAVEIS[campo]
    sets = ", ".join(f"{c}=?" for c in colunas)
    cur = con.execute(
        f"UPDATE posts SET {sets} WHERE id=? AND status=? AND origem='calendario'",
        (*[valor] * len(colunas), post_id, status),
    )
    if cur.rowcount != 1:
        con.rollback()
        return False
    _evento(con, post_id, status, status, f"editado: {campo} = {str(valor)[:120]}")
    con.commit()
    return True


def editado_no_bot(con, post_id: str) -> bool:
    return con.execute("SELECT 1 FROM eventos WHERE post_id=? AND detalhe LIKE 'editado:%' LIMIT 1",
                       (post_id,)).fetchone() is not None


def mudar_status(con, post_id: str, de: Status, para: Status,
                 detalhe: str | None = None, **campos) -> bool:
    """Troca de status atômica. Retorna False se o post não estava mais em
    `de` — outro caminho chegou primeiro, e quem perdeu só desiste."""
    de, para = Status(de), Status(para)
    if not transicao_valida(de, para):
        raise TransicaoInvalida(f"{de.value} -> {para.value} não é permitida")
    desconhecidos = set(campos) - CAMPOS_EDITAVEIS
    if desconhecidos:
        raise ValueError(f"campos desconhecidos: {desconhecidos}")

    sets = ["status=?"] + [f"{c}=?" for c in campos]
    valores = [para.value, *campos.values(), post_id, de.value]
    cur = con.execute(
        f"UPDATE posts SET {', '.join(sets)} WHERE id=? AND status=?", valores
    )
    if cur.rowcount != 1:
        con.rollback()
        return False
    _evento(con, post_id, de.value, para.value, detalhe)
    con.commit()
    return True


def atualizar(con, post_id: str, **campos) -> None:
    """Grava campos sem mexer no status (legenda editada, msg enviada...)."""
    desconhecidos = set(campos) - CAMPOS_EDITAVEIS
    if desconhecidos:
        raise ValueError(f"campos desconhecidos: {desconhecidos}")
    if not campos:
        return
    sets = ", ".join(f"{c}=?" for c in campos)
    con.execute(f"UPDATE posts SET {sets} WHERE id=?", [*campos.values(), post_id])
    con.commit()


def registrar_falha(con, post_id: str, erro: str) -> Status | None:
    """Falha da Manus: volta para `nova` (o próximo ciclo tenta de novo) ou,
    depois de MAX_TENTATIVAS, para `falha`. Um post quebrado nunca trava a
    fila nem fica girando para sempre gastando crédito.

    O manus_task_id antigo é zerado: se a tarefa ainda mandar um webhook
    atrasado, ele não acha mais o post. A URL fica, para você investigar."""
    linha = pegar(con, post_id)
    n = (linha["tentativas"] if linha else 0) + 1
    destino = Status.FALHA if n >= MAX_TENTATIVAS else Status.NOVA
    ok = mudar_status(
        con, post_id, Status.GERANDO, destino, erro[:300],
        tentativas=n, erro=erro[:500], manus_task_id=None,
    )
    return destino if ok else None


def editar_legenda(con, post_id: str, legenda: str, avisos: str | None) -> bool:
    """Edição na revisão. Só vale enquanto o post espera revisão: legenda
    de post já postado é histórico, não rascunho."""
    cur = con.execute(
        "UPDATE posts SET legenda=?, avisos=? WHERE id=? AND status=?",
        (legenda, avisos, post_id, Status.AGUARDANDO_REVISAO.value),
    )
    if cur.rowcount != 1:
        con.rollback()
        return False
    _evento(con, post_id, Status.AGUARDANDO_REVISAO.value,
            Status.AGUARDANDO_REVISAO.value, f"legenda editada ({len(legenda)} chars)")
    con.commit()
    return True


# ------------------------------------------------------- edição de imagem
# O post fica em `aguardando_revisao` o tempo todo: a edição não é uma
# transição de status, só troca as imagens. Quem manda é a tabela edicoes,
# com o próprio compare-and-swap (gerando -> pronta / falha).

def criar_edicao(con, *, post_id: str | None, slides: list[int], origem: list[str],
                 pedido: str, task_id: str, task_url: str | None) -> int:
    cur = con.execute(
        """INSERT INTO edicoes (post_id, slides, origem, pedido, status,
               manus_task_id, manus_task_url, criado_em)
           VALUES (?,?,?,?, 'gerando', ?,?,?)""",
        (post_id, json.dumps(slides), json.dumps(origem), pedido, task_id, task_url,
         agora()),
    )
    if post_id:
        alvo = "todas" if len(slides) != 1 else f"slide {slides[0]}"
        _evento(con, post_id, Status.AGUARDANDO_REVISAO.value,
                Status.AGUARDANDO_REVISAO.value,
                f"edição de imagem pedida ({alvo}, task {task_id}): {pedido[:150]}")
    con.commit()
    return cur.lastrowid


def pegar_edicao(con, edicao_id: int) -> sqlite3.Row | None:
    return con.execute("SELECT * FROM edicoes WHERE id=?", (edicao_id,)).fetchone()


def edicao_por_task(con, task_id: str) -> sqlite3.Row | None:
    return con.execute("SELECT * FROM edicoes WHERE manus_task_id=?", (task_id,)).fetchone()


def edicao_em_andamento(con, post_id: str) -> sqlite3.Row | None:
    return con.execute(
        "SELECT * FROM edicoes WHERE post_id=? AND status='gerando' ORDER BY id DESC LIMIT 1",
        (post_id,),
    ).fetchone()


def listar_edicoes_gerando(con) -> list[sqlite3.Row]:
    return con.execute(
        "SELECT * FROM edicoes WHERE status='gerando' ORDER BY id").fetchall()


def falhar_edicao(con, edicao_id: int, erro: str) -> bool:
    cur = con.execute(
        "UPDATE edicoes SET status='falha', erro=?, concluido_em=? WHERE id=? AND status='gerando'",
        (erro[:500], agora(), edicao_id),
    )
    con.commit()
    return cur.rowcount == 1


def concluir_edicao(con, edicao_id: int, resultado: list[str], *,
                    post_id: str | None = None, imagens_antes: str | None = None,
                    imagens_depois: list[str] | None = None) -> str:
    """Fecha a edição e, se for de um post, troca as imagens dele — tudo na
    mesma transação. As duas trocas são compare-and-swap: a edição precisa
    estar `gerando` e o post precisa estar `aguardando_revisao` com as mesmas
    imagens de quando a edição foi lida.

    Retorna "ok", "edicao" (outro caminho já fechou esta edição) ou
    "post" (o post foi postado/descartado ou mudou de imagens no meio)."""
    cur = con.execute(
        "UPDATE edicoes SET status='pronta', resultado=?, concluido_em=?, erro=NULL "
        "WHERE id=? AND status='gerando'",
        (json.dumps(resultado), agora(), edicao_id),
    )
    if cur.rowcount != 1:
        con.rollback()
        return "edicao"
    if post_id:
        cur = con.execute(
            "UPDATE posts SET imagens=?, imagem_path=? "
            "WHERE id=? AND status=? AND imagens IS ?",
            (json.dumps(imagens_depois), imagens_depois[0], post_id,
             Status.AGUARDANDO_REVISAO.value, imagens_antes),
        )
        if cur.rowcount != 1:
            con.rollback()
            return "post"
        _evento(con, post_id, Status.AGUARDANDO_REVISAO.value, Status.AGUARDANDO_REVISAO.value,
                f"imagens editadas (edição {edicao_id})")
    con.commit()
    return "ok"


def _evento(con, post_id, de, para, detalhe) -> None:
    con.execute(
        "INSERT INTO eventos (post_id, de, para, detalhe, criado_em) VALUES (?,?,?,?,?)",
        (post_id, de, para, detalhe, agora()),
    )


# ------------------------------------------------------------------ leitura

def pegar(con, post_id: str) -> sqlite3.Row | None:
    return con.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()


def resolver_id(con, prefixo: str) -> sqlite3.Row | None:
    """Aceita o id inteiro ou os 8 primeiros caracteres que o bot mostra."""
    linhas = con.execute(
        "SELECT * FROM posts WHERE id LIKE ? LIMIT 2", (prefixo.strip() + "%",)
    ).fetchall()
    return linhas[0] if len(linhas) == 1 else None


def eventos(con, post_id: str) -> list[sqlite3.Row]:
    return con.execute(
        "SELECT * FROM eventos WHERE post_id=? ORDER BY id", (post_id,)
    ).fetchall()


def pegar_por_task(con, task_id: str) -> sqlite3.Row | None:
    return con.execute(
        "SELECT * FROM posts WHERE manus_task_id=?", (task_id,)
    ).fetchone()


def listar(con, status: Status, limite: int = 50) -> list[sqlite3.Row]:
    """Nota maior primeiro; entre notas iguais, o mais velho passa na frente
    (mesma regra do digest do curador, para a fila andar)."""
    return con.execute(
        """SELECT * FROM posts WHERE status=?
           ORDER BY COALESCE(nota, 0) DESC, criado_em ASC LIMIT ?""",
        (Status(status).value, limite),
    ).fetchall()


def listar_calendario_vencido(con, ate_data: str, limite: int = 50) -> list[sqlite3.Row]:
    """Posts do calendário em `nova` com data de postar até `ate_data`
    (AAAA-MM-DD). Data mais próxima primeiro."""
    return con.execute(
        """SELECT * FROM posts WHERE origem='calendario' AND status=?
             AND agendado_para <= ?
           ORDER BY agendado_para ASC, criado_em ASC LIMIT ?""",
        (Status.NOVA.value, ate_data, limite),
    ).fetchall()


def listar_noticias(con, status: Status, limite: int = 50) -> list[sqlite3.Row]:
    """Como `listar`, mas só notícias: post do calendário espera a data dele."""
    return con.execute(
        """SELECT * FROM posts WHERE status=? AND origem='noticia'
           ORDER BY COALESCE(nota, 0) DESC, criado_em ASC LIMIT ?""",
        (Status(status).value, limite),
    ).fetchall()


def listar_agenda(con, limite: int = 100) -> list[sqlite3.Row]:
    return con.execute(
        """SELECT * FROM posts WHERE origem='calendario'
           ORDER BY agendado_para ASC LIMIT ?""", (limite,)
    ).fetchall()


def disparados_desde(con, desde_iso: str, origem: str | None = None) -> int:
    """Quantos disparos (-> gerando) desde `desde_iso`. Com `origem`, conta
    só os posts daquela origem (o teto de notícias não conta o calendário)."""
    sql = "SELECT COUNT(*) c FROM eventos e WHERE e.para='gerando' AND e.criado_em >= ?"
    params = [desde_iso]
    if origem:
        sql += " AND EXISTS (SELECT 1 FROM posts p WHERE p.id=e.post_id AND p.origem=?)"
        params.append(origem)
    return con.execute(sql, params).fetchone()["c"]


def estatisticas(con) -> dict:
    return {
        l["status"]: l["c"]
        for l in con.execute("SELECT status, COUNT(*) c FROM posts GROUP BY status")
    }


# ------------------------------------------------------- mensagens / kv

def registrar_mensagem(con, chat_id, message_id: int, post_id: str, tipo: str) -> None:
    con.execute(
        "INSERT OR REPLACE INTO mensagens (chat_id, message_id, post_id, tipo) VALUES (?,?,?,?)",
        (str(chat_id), message_id, post_id, tipo),
    )
    con.commit()


def post_da_mensagem(con, chat_id, message_id: int) -> sqlite3.Row | None:
    return con.execute(
        "SELECT post_id, tipo FROM mensagens WHERE chat_id=? AND message_id=?",
        (str(chat_id), message_id),
    ).fetchone()


def kv_ler(con, chave: str, padrao: str | None = None) -> str | None:
    linha = con.execute("SELECT valor FROM kv WHERE chave=?", (chave,)).fetchone()
    return linha["valor"] if linha else padrao


def kv_gravar(con, chave: str, valor: str) -> None:
    con.execute("INSERT OR REPLACE INTO kv (chave, valor) VALUES (?,?)", (chave, valor))
    con.commit()
