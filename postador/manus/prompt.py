"""O prompt de geração, parametrizado por
config/marca.yaml. A saída sai travada por schema (structured output), então
a legenda chega como campo de JSON — sem texto em volta para limpar."""

from pathlib import Path

import yaml

RAIZ = Path(__file__).resolve().parent.parent.parent
CAMINHO_MARCA = RAIZ / "config" / "marca.yaml"
# Cópia sua, fora do git: se existir, vale no lugar do padrão. Assim o
# `git pull` nunca conflita com a voz da sua página.
CAMINHO_MARCA_LOCAL = RAIZ / "config" / "marca.local.yaml"

# Limites do Instagram. Também são os da Graph API — gerar dentro deles
# desde a Fase 1 é o que deixa a migração sem retrabalho.
LIMITE_LEGENDA_IG = 2200
LIMITE_HASHTAGS_IG = 30
# Retrato 4:5, o maior formato do feed (e aceito pela Graph API).
LARGURA_IMAGEM = 1080
ALTURA_IMAGEM = 1350

TEMPLATE = """\
Você é um social media de uma página de cibersegurança.

Com base no RESUMO e no LINK abaixo, produza:

1. LEGENDA para Instagram:
   - Tom: {tom}
   - Limite: {max_caracteres} caracteres, contando as hashtags
   - Parafraseie — NÃO copie o texto original da notícia
   - Inclua {n_hashtags} hashtags relevantes do nicho de segurança, no final
   - Não invente dados (versões de CVE, nomes de empresas, severidade);
     use apenas o que está no resumo
   - Escreva em português do Brasil

2. IMAGEM {largura}x{altura} px (retrato 4:5, vertical; PNG ou JPG):
   - Template da marca: {descricao_template}
   - Arte própria — NÃO reutilize imagens de portais de notícia nem logos
     de terceiros
   - Texto na imagem: título curto (até 8 palavras) e legível em mobile
   - Deixe margem de segurança de ~70 px nas laterais: a grade do perfil
     corta as bordas esquerda e direita
   - Salve a imagem como arquivo e anexe-a na resposta final

RESUMO: {fonte_resumo}
LINK: {fonte_link}

Retorne a legenda e o arquivo da imagem. Não faça perguntas: se faltar
informação, siga com o que está no resumo.
"""

# Formato exigido pela Manus: todo campo em `required` e
# additionalProperties=false.
SCHEMA_SAIDA = {
    "type": "object",
    "properties": {
        "legenda": {
            "type": "string",
            "description": "Legenda final do Instagram, já com as hashtags.",
        },
        "titulo_arte": {
            "type": "string",
            "description": "O título curto que foi escrito na imagem.",
        },
        "nome_arquivo_imagem": {
            "type": "string",
            "description": "Nome do arquivo da imagem anexada (ex.: post.png).",
        },
    },
    "required": ["legenda", "titulo_arte", "nome_arquivo_imagem"],
    "additionalProperties": False,
}


# ------------------------------------------------- posts do calendário

FORMATOS = ("imagem", "carrossel", "reels")
NOMES_FORMATO = {"imagem": "post de imagem única", "carrossel": "carrossel",
                 "reels": "Reels (vídeo curto gravado pelo autor)"}

TEMPLATE_PLANO = """\
Você é o social media do perfil de Instagram de {autor}.
Público do perfil: {publico}.

Escreva o post abaixo, que faz parte do calendário editorial do perfil.

TEMA: {tema}
FORMATO: {formato_nome}
PRIMEIRA FRASE (gancho): "{gancho}"
FATOS que você pode usar: {fatos}

1. LEGENDA para Instagram:
   - Comece EXATAMENTE com a primeira frase acima, sem nada antes dela
   - Tom: {tom}
   - Limite: {max_caracteres} caracteres, contando as hashtags
   - {chamada_final}
   - Inclua {n_hashtags} hashtags no final, misturando segurança digital e
     o público (empresários, pequenas empresas)
   - Sobre o autor, use SÓ os FATOS acima: não invente cursos, cargos,
     clientes, empresas ou números
   - Não cite estatística sem ter certeza; prefira exemplos do dia a dia
   - Nunca cite falha, vazamento ou ataque de uma empresa real
     identificável, nem borrada: use exemplos genéricos e laboratórios
   - Escreva em português do Brasil

2. {bloco_arte}
   - Template da marca: {descricao_template}
   - Arte própria — NÃO use imagens de banco com "hacker de capuz" nem
     logos de terceiros
   - Texto legível em mobile; margem de segurança de ~70 px nas laterais
     (a grade do perfil corta as bordas)
   - Salve cada imagem como arquivo e anexe todas na resposta final

Não faça perguntas: se faltar informação, siga com o que está aqui.
"""

BLOCO_ARTE = {
    "imagem": """\
IMAGEM {largura}x{altura} px (retrato 4:5, vertical; PNG ou JPG):
   - Título curto (até 8 palavras) na imagem""",
    "carrossel": """\
CARROSSEL de {slides_min} a {slides_max} imagens {largura}x{altura} px (retrato 4:5),
   com os arquivos numerados na ordem: slide-01.png, slide-02.png...
   - Slide 1 (capa): o gancho em letras grandes, para parar a rolagem
   - Slides do meio: uma ideia por slide, no máximo 25 palavras cada
   - Último slide: a chamada para ação e a assinatura do perfil
   - Mesmo template visual em todos os slides, com o número do slide
     discreto (ex.: 2/6)""",
    "reels": """\
REELS: você NÃO grava o vídeo — quem grava é o autor, sozinho, com o
   celular. Entregue:
   - ROTEIRO de ~{reels_segundos} segundos, em cenas numeradas, cada uma com:
     tempo (ex.: 0-5s), o que aparece na tela, a fala do autor e o texto
     que vai escrito na tela. A primeira fala é o gancho, palavra por palavra
   - Só cenas que o autor consiga gravar sozinho (tela do computador,
     rosto falando, mão mostrando algo); nada de efeito especial
   - CAPA {largura}x{altura} px (retrato 4:5) com título curto (até 6
     palavras), salva como capa.png""",
}

SCHEMA_SAIDA_PLANO = {
    "type": "object",
    "properties": {
        "legenda": {
            "type": "string",
            "description": "Legenda final do Instagram, começando pelo gancho e já com as hashtags.",
        },
        "titulo_arte": {
            "type": "string",
            "description": "O título curto escrito na imagem (ou na capa/primeiro slide).",
        },
        "nome_arquivo_imagem": {
            "type": "string",
            "description": "Arquivo da imagem única, da capa do Reels ou do primeiro slide.",
        },
        "nomes_arquivos_slides": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Carrossel: todos os arquivos dos slides, em ordem. Outros formatos: lista vazia.",
        },
        "roteiro": {
            "type": "string",
            "description": "Reels: o roteiro em cenas. Outros formatos: texto vazio.",
        },
    },
    "required": ["legenda", "titulo_arte", "nome_arquivo_imagem",
                 "nomes_arquivos_slides", "roteiro"],
    "additionalProperties": False,
}

PLANO_PADRAO = {
    "autor": "um desenvolvedor de software com foco em segurança",
    "publico": "donos de pequenas empresas e pessoas leigas em tecnologia",
    "tom": "simples, próximo e prático, sem jargão",
    "chamada_final": "Termine com uma pergunta para o leitor ou com um convite "
                     "para salvar e mandar o post para alguém",
    "slides_min": 5,
    "slides_max": 7,
    "reels_segundos": 45,
}


def plano(marca: dict) -> dict:
    """Parâmetros dos posts do calendário: o bloco `plano` do marca.yaml,
    caindo no nível de cima (e depois no padrão) para o que faltar."""
    p = {**PLANO_PADRAO, **{k: marca[k] for k in ("tom", "max_caracteres", "n_hashtags",
                                                  "descricao_template") if k in marca}}
    p.update(marca.get("plano") or {})
    p["max_caracteres"] = min(int(p["max_caracteres"]), LIMITE_LEGENDA_IG)
    p["n_hashtags"] = min(int(p["n_hashtags"]), LIMITE_HASHTAGS_IG)
    return p


def montar_calendario(marca: dict, post) -> str:
    p = plano(marca)
    formato = post["formato"] if post["formato"] in FORMATOS else "imagem"
    medidas = dict(largura=LARGURA_IMAGEM, altura=ALTURA_IMAGEM,
                   slides_min=p["slides_min"], slides_max=p["slides_max"],
                   reels_segundos=p["reels_segundos"])
    return TEMPLATE_PLANO.format(
        autor=p["autor"],
        publico=p["publico"],
        tema=post["fonte_resumo"].strip(),
        formato_nome=NOMES_FORMATO[formato],
        gancho=(post["gancho"] or "").strip(),
        fatos=" ".join((post["fatos"] or "nenhum além do tema").split()),
        tom=p["tom"],
        max_caracteres=p["max_caracteres"],
        chamada_final=p["chamada_final"],
        n_hashtags=p["n_hashtags"],
        bloco_arte=BLOCO_ARTE[formato].format(**medidas),
        descricao_template=" ".join(str(p["descricao_template"]).split()),
    )


def montar_post(marca: dict, post) -> tuple[str, dict]:
    """Prompt e schema certos para o post: notícia ou calendário."""
    if post["origem"] == "calendario":
        return montar_calendario(marca, post), SCHEMA_SAIDA_PLANO
    return (montar(marca, fonte_resumo=post["fonte_resumo"], fonte_link=post["fonte_link"]),
            SCHEMA_SAIDA)


# ------------------------------------------------- edição de imagem

TEMPLATE_EDICAO = """\
Você é o designer de um perfil de Instagram. Edite {qual} conforme o
PEDIDO abaixo.

PEDIDO: {pedido}

{contexto}
Regras:
   - Anexei {anexos}, nesta ordem: {nomes}. Devolva {editadas}, na
     mesma ordem, uma para cada anexo
   - Mude só o que o pedido manda; o resto (textos, cores, fontes, layout,
     assinatura) continua igual ao original
   - {tamanho}
   - Texto novo em português do Brasil, legível em mobile e com a
     ortografia conferida
{extras}   - Salve cada imagem editada como arquivo, com os nomes {saida},
     e anexe todas na resposta final

Não faça perguntas: se o pedido for ambíguo, siga a interpretação mais
provável.
"""

SCHEMA_EDICAO = {
    "type": "object",
    "properties": {
        "nomes_arquivos_slides": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Os arquivos das imagens editadas, na mesma ordem dos anexos.",
        },
        "resumo": {
            "type": "string",
            "description": "O que foi mudado, em uma frase curta.",
        },
    },
    "required": ["nomes_arquivos_slides", "resumo"],
    "additionalProperties": False,
}


def nomes_saida_edicao(n: int) -> list[str]:
    return [f"editada-{i:02d}.png" for i in range(1, n + 1)]


def montar_edicao(marca: dict, *, pedido: str, nomes: list[str], post=None,
                  slides: list[int] | None = None, total: int = 1) -> str:
    """Prompt da edição. Com `post`, a imagem é de um post (mantém o 4:5 e
    o template da marca); sem, é uma imagem avulsa (mantém a proporção)."""
    n = len(nomes)
    contexto, extras = "", ""
    if post is not None:
        formato = post["formato"] if "formato" in post.keys() else "imagem"
        if formato == "carrossel" and total > 1:
            if n == total:
                contexto = (f"As imagens são os {total} slides de um carrossel, em ordem: "
                            "mantenha o mesmo visual em todos.\n")
            else:
                pos = ", ".join(str(i) for i in slides or [])
                contexto = (f"A imagem anexada é o slide {pos} de um carrossel de {total}: "
                            "mantenha o visual dos outros slides (mesmo template e número "
                            "do slide).\n")
        elif formato == "reels":
            contexto = "A imagem é a capa de um Reels.\n"
        if post["titulo"]:
            contexto += f"Tema do post: {post['titulo'].strip()[:200]}\n"
        tamanho = (f"Tamanho: {LARGURA_IMAGEM}x{ALTURA_IMAGEM} px (retrato 4:5), igual ao "
                   "original")
        p = plano(marca) if post["origem"] == "calendario" else marca
        extras = ("   - Margem de segurança de ~70 px nas laterais (a grade do perfil "
                  "corta as bordas)\n"
                  f"   - Template da marca, para consulta: "
                  f"{' '.join(str(p['descricao_template']).split())}\n")
    else:
        tamanho = "Mantenha a proporção e o tamanho da imagem original"
    return TEMPLATE_EDICAO.format(
        qual=f"as {n} imagens anexadas" if n > 1 else "a imagem anexada",
        anexos=f"{n} imagens" if n > 1 else "1 imagem",
        editadas=f"{n} imagens editadas" if n > 1 else "1 imagem editada",
        pedido=" ".join(pedido.split()),
        contexto=contexto,
        nomes=", ".join(nomes),
        tamanho=tamanho,
        extras=extras,
        saida=", ".join(nomes_saida_edicao(n)),
    )


def carregar_marca(caminho: Path | None = None) -> dict:
    """O marca.local.yaml vale por cima do padrão, chave a chave: o que você
    não definiu lá (blocos novos, como `plano` e `calendario`) vem do
    marca.yaml versionado, então atualizar o código não exige recopiar."""
    marca = yaml.safe_load(CAMINHO_MARCA.read_text(encoding="utf-8")) or {}
    if caminho is None and CAMINHO_MARCA_LOCAL.is_file():
        caminho = CAMINHO_MARCA_LOCAL
    if caminho is not None and Path(caminho) != CAMINHO_MARCA:
        marca.update(yaml.safe_load(Path(caminho).read_text(encoding="utf-8")) or {})
    marca["max_caracteres"] = min(int(marca["max_caracteres"]), LIMITE_LEGENDA_IG)
    marca["n_hashtags"] = min(int(marca["n_hashtags"]), LIMITE_HASHTAGS_IG)
    return marca


def montar(marca: dict, *, fonte_resumo: str, fonte_link: str) -> str:
    return TEMPLATE.format(
        tom=marca["tom"],
        max_caracteres=marca["max_caracteres"],
        n_hashtags=marca["n_hashtags"],
        descricao_template=" ".join(str(marca["descricao_template"]).split()),
        largura=LARGURA_IMAGEM,
        altura=ALTURA_IMAGEM,
        fonte_resumo=fonte_resumo.strip(),
        fonte_link=fonte_link.strip(),
    )
