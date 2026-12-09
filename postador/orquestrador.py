"""Módulo 2 — orquestrador. Lê `nova`, dispara a Manus, grava o task_id e
passa para `gerando`. Também faz o polling de segurança (`recolher`): o
webhook é o caminho rápido, mas se ele não chegar — túnel caído, I5
reiniciado — o polling captura antes de o sandbox da Manus sumir (48h).
"""

from . import calendario
from .captura import capturar
from .fila import Status
from .fila import cliente as fila
from .manus import cliente as manus
from .manus import prompt

# Tarefa que ainda está rodando depois disso é considerada travada: para,
# conta como falha e volta para a fila — muito antes do limite de 48h.
HORAS_TRAVADA = 12


def disparar(con, marca: dict, *, limite: int | None = None) -> dict:
    """Duas filas, nesta ordem:

    1. **Calendário** (`config/calendario.yaml`): todo post cuja data de
       postar cai até hoje + `calendario.antecedencia_dias` sai, sem teto —
       o calendário já é o plano de quantos posts por semana.
    2. **Notícias** do curador: preenchem o que sobra, limitadas por
       `posts_por_dia` (desde a meia-noite) e, se definido,
       `noticias_por_semana` (desde segunda 00:00). Só disparos de notícia
       contam nesses tetos. Assim as notícias não tomam o lugar do plano.

    `limite` é o disparo manual (`disparar --limite N`): dispara até N
    (calendário vencido primeiro) mesmo com os tetos cheios — e mesmo com
    as notícias desligadas (`noticias: false`, o padrão)."""
    antecedencia = int((marca.get("calendario") or {}).get("antecedencia_dias", 2))
    do_calendario = []
    for post in fila.listar_calendario_vencido(con, fila.hoje_mais(antecedencia)):
        if calendario.pendente(post):
            print(f"! post {post['id'][:8]} ({post['agendado_para']}): os fatos têm "
                  f"{calendario.PENDENTE} — complete com /editar {post['id'][:8]} fatos ...")
            continue
        do_calendario.append(post)

    if limite is not None:
        candidatos = do_calendario[:limite]
        candidatos += fila.listar_noticias(con, Status.NOVA, limite=max(0, limite - len(candidatos)))
    else:
        candidatos = do_calendario
        if noticias_ativas(marca):
            candidatos += fila.listar_noticias(con, Status.NOVA, limite=vagas_noticias(con, marca))
    if not candidatos:
        return {"disparados": 0, "motivo": "nada vencido no calendário"
                + (" e teto de notícias atingido" if noticias_ativas(marca) else "")}

    disparados = n_calendario = falhas = 0
    for post in candidatos:
        try:
            ok = disparar_um(con, marca, post)
        except manus.ErroManus as e:
            # Nada foi criado na Manus: o post continua `nova`, sem gastar
            # tentativa, e o próximo ciclo tenta de novo.
            print(f"! post {post['id'][:8]}: task.create falhou: {e}")
            falhas += 1
            if "HTTP 4" in str(e):
                break  # chave, plano ou crédito: os próximos vão falhar igual
            continue
        if ok:
            disparados += 1
            n_calendario += post["origem"] == "calendario"
    return {"disparados": disparados, "calendario": n_calendario, "falhas": falhas}


def disparar_um(con, marca: dict, post) -> bool:
    """Cria a tarefa na Manus para um post `nova` e passa para `gerando`.
    Usado pelo ciclo e pelo /post do Telegram. ErroManus sobe para quem
    chamou (o post continua `nova`)."""
    texto, schema = prompt.montar_post(marca, post)
    rotulo = "[calendário]" if post["origem"] == "calendario" else "[post]"
    tarefa = manus.criar_tarefa(
        texto, schema=schema,
        titulo=f"{rotulo} {post['titulo'] or post['fonte_link']}",
        locale=marca.get("locale") or None,
    )
    ok = fila.mudar_status(
        con, post["id"], Status.NOVA, Status.GERANDO,
        f"task {tarefa['task_id']}",
        manus_task_id=tarefa["task_id"],
        manus_task_url=tarefa["task_url"],
        disparado_em=fila.agora(),
    )
    if ok:
        print(f"  -> {post['id'][:8]} task {tarefa['task_id']}")
    return ok


def noticias_ativas(marca: dict) -> bool:
    """Notícias do curador viram post sozinhas? Desligado por padrão: o
    postador trabalha sob demanda, pelo calendário."""
    return bool(marca.get("noticias", False))


def vagas_noticias(con, marca: dict) -> int:
    vagas = marca.get("posts_por_dia", 3) - fila.disparados_desde(
        con, fila.inicio_do_dia(), origem="noticia")
    por_semana = marca.get("noticias_por_semana")
    if por_semana is not None:
        vagas = min(vagas, int(por_semana) - fila.disparados_desde(
            con, fila.inicio_da_semana(), origem="noticia"))
    return max(0, vagas)


def recolher(con, marca: dict, *, idade_min_minutos: int = 15) -> dict:
    """Polling de segurança sobre tudo que está `gerando` há algum tempo."""
    capturados = rodando = falhas = 0
    corte = fila.ha(idade_min_minutos / 60)
    travada = fila.ha(HORAS_TRAVADA)
    for post in fila.listar(con, Status.GERANDO, limite=200):
        if not post["manus_task_id"] or (post["disparado_em"] or "") > corte:
            continue
        try:
            res = manus.resultado(post["manus_task_id"])
        except manus.ErroManus as e:
            print(f"! post {post['id'][:8]}: consulta falhou: {e}")
            falhas += 1
            continue
        if res.estado == "rodando":
            if (post["disparado_em"] or "") < travada:
                try:
                    manus.parar(post["manus_task_id"])
                except manus.ErroManus:
                    pass
                fila.registrar_falha(con, post["id"], f"tarefa rodando há mais de {HORAS_TRAVADA}h")
                falhas += 1
            else:
                rodando += 1
            continue
        if capturar(con, post, res, marca):
            capturados += 1
    return {"capturados": capturados, "rodando": rodando, "falhas": falhas}
