"""Módulo 4b — edição de imagem por pedido, direto do Telegram.

Na revisão, em vez de aceitar a arte como veio, você manda o que mudar
("troque o fundo por azul-escuro", "aumente o título") para todas as imagens
do post ou só para um slide. O pedido vira uma tarefa da Manus com as
imagens anexadas; quando ela termina, as imagens novas substituem as antigas
no post e o pacote inteiro chega de novo no chat, pronto para postar.

Também serve para imagem avulsa: mande uma foto ao bot com o pedido na
legenda e ela volta editada (responda à imagem editada para ajustar de novo).

Regras:
- o post continua `aguardando_revisao` o tempo todo (edição não é transição
  de status); as imagens antigas ficam no disco;
- uma edição por vez em cada post: a segunda espera a primeira terminar;
- edição que falha não tenta de novo sozinha (cada tentativa gasta crédito):
  o chat recebe o motivo e você manda o pedido outra vez.
"""

import json
from pathlib import Path

from . import captura, revisao
from .fila import Status
from .fila import cliente as fila
from .manus import cliente as manus
from .manus import prompt

# Edição presa na Manus por mais que isso é parada e conta como falha —
# senão ela trava as próximas edições do mesmo post.
HORAS_TRAVADA = 3
MAX_PEDIDO = 1500


class ErroEdicao(ValueError):
    """Pedido que não dá para atender (o texto vai direto para o chat)."""


def imagens_do_post(post) -> list[str]:
    return [str(c) for c in revisao._caminhos_imagens(post)]


def descrever_alvo(slides: list[int], total: int) -> str:
    if total <= 1:
        return "a imagem"
    if len(slides) == total:
        return f"todas as {total} imagens"
    if len(slides) == 1:
        return f"o slide {slides[0]}"
    return "os slides " + ", ".join(str(s) for s in slides)


def pedir(con, marca: dict, post, pedido: str, slides: list[int] | None = None) -> int:
    """Cria a tarefa de edição para um post em revisão. `slides`: posições
    1..N a editar; None = todas. Retorna o id da edição."""
    pedido = _limpar(pedido)
    if post["status"] != Status.AGUARDANDO_REVISAO.value:
        raise ErroEdicao(f"Post {post['id'][:8]} já está {post['status']}: "
                         "só dá para editar imagem de post em revisão.")
    andamento = fila.edicao_em_andamento(con, post["id"])
    if andamento:
        raise ErroEdicao(f"Já tem uma edição rodando no post {post['id'][:8]} "
                         f"(pedida {revisao._local(andamento['criado_em'])}). "
                         "Espere ela chegar e mande o próximo pedido.")
    imagens = imagens_do_post(post)
    total = len(imagens)
    slides = sorted(set(slides)) if slides else list(range(1, total + 1))
    fora = [s for s in slides if not 1 <= s <= total]
    if fora:
        raise ErroEdicao(f"O post {post['id'][:8]} tem {total} imagem(ns): "
                         f"não existe o slide {fora[0]}.")
    origem = [imagens[s - 1] for s in slides]
    _conferir_arquivos(origem)
    _manus_pronta()

    texto = prompt.montar_edicao(marca, pedido=pedido, nomes=[Path(c).name for c in origem],
                                 post=post, slides=slides, total=total)
    tarefa = manus.criar_tarefa(
        texto, schema=prompt.SCHEMA_EDICAO, arquivos=origem,
        titulo=f"[edição] {post['titulo'] or post['fonte_link']}",
        locale=marca.get("locale") or None,
    )
    ed = fila.criar_edicao(con, post_id=post["id"], slides=slides, origem=origem,
                           pedido=pedido, task_id=tarefa["task_id"],
                           task_url=tarefa["task_url"])
    print(f"  -> edição {ed} do post {post['id'][:8]} ({descrever_alvo(slides, total)}) "
          f"task {tarefa['task_id']}")
    return ed


def pedir_avulsa(con, marca: dict, caminhos: list[str], pedido: str) -> int:
    """Edição de imagem que não é de post (foto mandada no chat, ou o
    resultado de uma edição avulsa anterior)."""
    pedido = _limpar(pedido)
    _conferir_arquivos(caminhos)
    _manus_pronta()
    texto = prompt.montar_edicao(marca, pedido=pedido, nomes=[Path(c).name for c in caminhos])
    tarefa = manus.criar_tarefa(texto, schema=prompt.SCHEMA_EDICAO, arquivos=caminhos,
                                titulo=f"[edição avulsa] {pedido[:80]}",
                                locale=marca.get("locale") or None)
    ed = fila.criar_edicao(con, post_id=None, slides=list(range(1, len(caminhos) + 1)),
                           origem=[str(c) for c in caminhos], pedido=pedido,
                           task_id=tarefa["task_id"], task_url=tarefa["task_url"])
    print(f"  -> edição avulsa {ed} task {tarefa['task_id']}")
    return ed


def _limpar(pedido: str) -> str:
    pedido = (pedido or "").strip()
    if not pedido:
        raise ErroEdicao("Faltou o pedido: diga o que mudar na imagem.")
    if len(pedido) > MAX_PEDIDO:
        raise ErroEdicao(f"Pedido longo demais ({len(pedido)} caracteres; "
                         f"o máximo é {MAX_PEDIDO}).")
    return pedido


def _conferir_arquivos(caminhos) -> None:
    faltando = [c for c in caminhos if not Path(c).is_file()]
    if faltando:
        raise ErroEdicao(f"Imagem não encontrada no disco: {Path(faltando[0]).name}")


def _manus_pronta() -> None:
    if not manus.configurado():
        raise ErroEdicao("MANUS_API_KEY ausente: não dá para editar imagem.")


# ------------------------------------------------------------------ captura

def capturar(con, ed, res: manus.Resultado) -> bool:
    """Webhook e polling chegam aqui. Retorna True se a edição ficou pronta
    agora (e o resultado já foi para o chat)."""
    if res.estado == "rodando" or ed["status"] != "gerando":
        return False
    if res.estado == "pergunta":
        try:
            manus.parar(ed["manus_task_id"])
        except manus.ErroManus:
            pass
        return _falhar(con, ed, f"a Manus parou para perguntar: {res.erro[:200]}")
    if res.estado == "erro":
        return _falhar(con, ed, f"a tarefa da Manus falhou: {res.erro[:200]}")

    origem = json.loads(ed["origem"])
    esperadas = len(origem)
    anexos = _anexos_editados(res, esperadas)
    if len(anexos) < esperadas:
        return _falhar(con, ed, f"a Manus devolveu {len(anexos)} imagem(ns); "
                                f"esperava {esperadas}")

    post = fila.pegar(con, ed["post_id"]) if ed["post_id"] else None
    if ed["post_id"] and (not post or post["status"] != Status.AGUARDANDO_REVISAO.value):
        return _falhar(con, ed, f"o post já está {post['status'] if post else 'apagado'}",
                       avisar_chat=False)

    base = ed["post_id"] or "avulsa"
    salvas, avisos = [], []
    try:
        for i, anexo in enumerate(anexos, 1):
            final, avisos_img = captura._salvar_imagem(
                f"{base}-e{ed['id']}-{i:02d}", anexo, normalizar=post is not None)
            salvas.append(str(final))
            avisos += avisos_img
    except Exception as e:  # rede, arquivo corrompido, anexo gigante...
        for f in salvas:
            Path(f).unlink(missing_ok=True)
        return _falhar(con, ed, f"falha ao baixar a imagem editada: {e}")

    if post is None:
        if fila.concluir_edicao(con, ed["id"], salvas) != "ok":
            return False
        revisao.enviar_avulsa(con, ed["id"], salvas, _texto_pronto(ed, res, avisos))
        return True

    slides = json.loads(ed["slides"])
    atual = fila.pegar(con, post["id"])
    imagens = imagens_do_post(atual)
    for pos, nova in zip(slides, salvas):
        if pos <= len(imagens):
            imagens[pos - 1] = nova
    r = fila.concluir_edicao(con, ed["id"], salvas, post_id=post["id"],
                             imagens_antes=atual["imagens"], imagens_depois=imagens)
    if r == "edicao":
        return False  # outro caminho (webhook x polling) fechou primeiro
    if r == "post":
        fila.falhar_edicao(con, ed["id"], "o post mudou durante a edição")
        return False

    alvo = descrever_alvo(slides, len(imagens))
    revisao.avisar(_texto_pronto(ed, res, avisos, f"post {post['id'][:8]}, {alvo}")
                   + "\nO pacote atualizado vem a seguir.")
    revisao.enviar_pacote(con, fila.pegar(con, post["id"]))
    return True


def _anexos_editados(res: manus.Resultado, esperadas: int) -> list[manus.Anexo]:
    """As imagens que a Manus devolveu, na ordem. Se vierem mais do que o
    pedido (um rascunho junto), ficam as de nome `editada-NN` ou, sem elas,
    as primeiras."""
    anexos = res.slides()
    if len(anexos) > esperadas:
        nomeadas = [a for a in anexos if Path(a.nome).name.lower().startswith("editada")]
        anexos = nomeadas if len(nomeadas) >= esperadas else anexos
    return anexos[:esperadas]


def _texto_pronto(ed, res, avisos: list[str], onde: str = "imagem avulsa") -> str:
    linhas = [f"🎨 Edição pronta ({onde})", f"Pedido: {ed['pedido'][:300]}"]
    if res.resumo:
        linhas.append(f"Manus: {res.resumo[:300]}")
    linhas += [f"⚠️ {a}" for a in avisos]
    if ed["post_id"] is None:
        linhas.append("Responda à imagem com outro pedido para ajustar de novo.")
    return "\n".join(linhas)


def _falhar(con, ed, erro: str, avisar_chat: bool = True) -> bool:
    if fila.falhar_edicao(con, ed["id"], erro):
        print(f"! edição {ed['id']}: {erro}")
        if avisar_chat:
            onde = f"do post {ed['post_id'][:8]}" if ed["post_id"] else "avulsa"
            revisao.avisar(f"⚠️ A edição de imagem {onde} falhou: {erro}.\n"
                           f"Pedido: {ed['pedido'][:300]}\nMande o pedido de novo para tentar outra vez.")
    return False


def processar_evento(con, tipo: str, detalhe: dict, ed) -> str:
    """Evento do webhook para uma tarefa de edição."""
    if ed["status"] != "gerando":
        return "edição já resolvida"
    if tipo == "task_deleted":
        _falhar(con, ed, "a tarefa foi apagada na Manus")
        return "falha registrada"
    res = manus.resultado_do_webhook(detalhe)
    if res.estado == "pronto" and (not res.estruturado_ok or not res.slides()):
        try:
            completo = manus.resultado(ed["manus_task_id"], carencia_s=0)
            if completo.estado == "pronto":
                res = completo
        except manus.ErroManus as e:
            print(f"! webhook: complemento da edição via API falhou: {e}")
    return "capturado" if capturar(con, ed, res) else res.estado


def recolher(con, *, idade_min_minutos: float = 1) -> dict:
    """Polling das edições em andamento (o webhook é o caminho rápido)."""
    capturadas = rodando = falhas = 0
    corte = fila.ha(idade_min_minutos / 60)
    travada = fila.ha(HORAS_TRAVADA)
    for ed in fila.listar_edicoes_gerando(con):
        if ed["criado_em"] > corte:
            continue
        try:
            res = manus.resultado(ed["manus_task_id"])
        except manus.ErroManus as e:
            print(f"! edição {ed['id']}: consulta falhou: {e}")
            falhas += 1
            continue
        if res.estado == "rodando":
            if ed["criado_em"] < travada:
                try:
                    manus.parar(ed["manus_task_id"])
                except manus.ErroManus:
                    pass
                _falhar(con, ed, f"a Manus passou de {HORAS_TRAVADA}h sem terminar")
                falhas += 1
            else:
                rodando += 1
            continue
        if capturar(con, ed, res):
            capturadas += 1
        elif fila.pegar_edicao(con, ed["id"])["status"] == "falha":
            falhas += 1
    return {"capturadas": capturadas, "rodando": rodando, "falhas": falhas}
