# Postador — editorial calendar → Instagram posts

> 🇧🇷 Full documentation in Portuguese: [README.pt-BR.md](README.pt-BR.md)

A homelab automation that turns a **post calendar** (topic, format, opening
line and date) into **Instagram posts ready for review**:
[Manus](https://manus.im) writes the caption and creates the 1080×1350
(4:5 portrait) artwork, and the package lands in **Telegram** with buttons to
approve, edit the caption or the image, or discard it. You post from the app;
the machine does the rest.

It runs **on demand**: you build and edit the calendar from Telegram itself
(`/calendario`, `/editar`, `/cancelar`), and each post is sent to Manus
shortly before its publishing date.

```
/calendario    you plan the month in Telegram (one post per line)
07:15          postador sends Manus whatever is due in the next 2 days
 ~min          Manus generates caption + image (or carousel, or Reels script)
               postador captures it right away (webhook or polling), normalizes the image
               Telegram: image + caption + [✅ Posted] [✏️ Caption] [🎨 Image] [🗑 Discard]
```

It can also turn news from
[curador-noturno](https://github.com/LucasLimaSec/curador-noturno) into
posts, but that is **off** by default (`noticias: false` in `marca.yaml`).

> **Current phase:** human review. No post reaches Instagram without you.
> **Next phase:** automatic publishing through Meta's Graph API, plugged into
> the same point of the flow without rewriting the rest.

## How it works

Four modules around a **queue with status** (SQLite):

| Module | What it does | File |
|---|---|---|
| 1. Ingestion | writes each item to the queue as `nova` (new); the id is a hash of the link, so nothing is duplicated | `postador/ingestao.py`, `postador/calendario.py` |
| 2. Orchestrator | picks the highest-scored `nova` items, creates a Manus task for each (respecting the daily cap) and moves them to `gerando` (generating) | `postador/orquestrador.py` |
| 3. Capture | when Manus finishes, downloads the image **immediately**, normalizes it and moves the post to `aguardando_revisao` (awaiting review) | `postador/webhook.py`, `postador/captura.py` |
| 4. Review | delivers the package on Telegram; your tap closes the post | `postador/revisao.py`, `postador/edicao.py` |

```
nova -> gerando -> aguardando_revisao -> postada
          |                          \-> descartada   (reabrir -> aguardando_revisao)
          |-> nova    (falha da Manus, ainda com tentativa)
          \-> falha   (3 tentativas; reprocessar -> nova)
```

Nada é apagado da fila: item não revisado só espera, e o histórico impede
perder ou repostar uma notícia. Cada transição fica registrada com data e
motivo (`postador.cli mostrar <id>`).

---

## Requisitos

- **Linux com Docker** (recomendado) **ou Python 3.10+ e systemd** (feito num
  mini-PC de homelab; qualquer máquina sempre ligada serve).
- **Conta na Manus com acesso à API** — <https://manus.im> → Settings → API.
  Cada post consome créditos (1 tarefa = texto + imagem). Conta gratuita é
  forçada para o perfil `lite`.
- **Bot do Telegram** — `@BotFather` → `/newbot`, e o id do seu chat.
- *Opcional:* uma fonte de notícias (o banco do curador-noturno ou um JSONL),
  se for religar as notícias.
- *Opcional:* um túnel HTTPS (Cloudflare Tunnel ou Tailscale Funnel) para o
  webhook. Sem ele, tudo funciona por polling.

---

## Instalação

```bash
git clone https://github.com/LucasLimaSec/postador-instagram.git ~/postador
cd ~/postador
```

**Dependências** — pacotes do sistema (recomendado: sem venv para quebrar em
upgrade do Python):

```bash
sudo apt install python3-yaml python3-requests python3-cryptography python3-pil
```

ou ambiente virtual:

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
# nesta rota, troque `python3` por `.venv/bin/python` em todos os comandos
```

O Pillow (`python3-pil`) é opcional, mas sem ele a imagem não é conferida nem
convertida para JPEG 1080×1350.

**Configuração:**

```bash
cp .env.example .env && chmod 600 .env
nano .env                  # MANUS_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, CURADOR_DB
cp config/marca.yaml config/marca.local.yaml
nano config/marca.local.yaml   # tom, limite, hashtags, template visual, posts por dia
python3 -m postador.cli init
```

**Pegar o id do chat do Telegram:** mande qualquer mensagem para o seu bot e rode

```bash
curl -s "https://api.telegram.org/bot<SEU_TOKEN>/getUpdates" | grep -o '"id":[-0-9]*' | head -1
```

Pode usar o **mesmo bot do curador-noturno**: ele só envia mensagens e nunca
lê updates, então não há conflito.

**Verificar tudo:**

```bash
python3 eval/teste_fumaca.py           # sem chave e sem internet -> "TUDO OK ✓"
python3 -m postador.cli checar-api     # chave/créditos da Manus, bot, banco do curador
```

O teste de fumaça roda o fluxo inteiro com Manus e Telegram falsos: ingestão,
deduplicação, teto diário, webhook HTTP real com assinatura RSA, polling,
retry, normalização da imagem e os botões do bot. Se ele falhar, é problema
de instalação.

---

## Primeiro post

Terminal 1 — o serviço (deixe rodando):

```bash
python3 -m postador.cli servir --sem-webhook    # bot + polling
```

Terminal 2:

```bash
python3 -m postador.cli ingerir                 # fonte -> fila
python3 -m postador.cli listar nova
python3 -m postador.cli ver-prompt <id>         # o que vai para a Manus
python3 -m postador.cli disparar --limite 1
```

Quando a tarefa terminar (o link dela aparece em
`python3 -m postador.cli mostrar <id>`, campo `manus_task_url`):

```bash
python3 -m postador.cli recolher                # captura E entrega no Telegram
```

Sem rodar nada, o `servir` faz o mesmo sozinho a cada 15 minutos (e logo que
sobe). Os ids aceitam só os 8 primeiros caracteres, como o bot mostra.

Se a arte não ficar boa, o ajuste é no `descricao_template` de
`config/marca.local.yaml` — não no código.

---

## Revisão no Telegram

Cada post chega em duas mensagens:

1. **A imagem**, como documento (qualidade original, pronta para salvar e
   postar), com o contexto: título e link da notícia, nota do curador e
   **avisos** (legenda longa demais, imagem recortada etc.).
2. **A legenda**, em texto puro — segure e copie, cola exatamente o que vai
   para o Instagram — com os botões:

| Botão | Efeito |
|---|---|
| ✅ Postei | você já postou pelo app: o post vira `postada` com data e hora |
| ✏️ Legenda | o bot pede a legenda nova; responda com o texto completo |
| 🎨 Imagem | pede à Manus para mudar a arte (veja abaixo) |
| 🗑 Descartar | pede confirmação e vira `descartada` (dá para reabrir pela CLI) |
| 🔁 Reenviar | manda o pacote de novo |

**Atalho de edição:** responda a *qualquer* mensagem do post com o texto novo.
A legenda é trocada e reenviada já corrigida, sem voltar à Manus — a IA acerta
a maior parte, e os ajustes não custam crédito.

### Editar a imagem por pedido

Quando a arte quase serviu, descreva o que mudar em vez de descartar:

1. Toque em **🎨 Imagem**. No carrossel, o bot pergunta se é para **todas**
   ou para **um slide** (1, 2, 3...); com imagem única, vai direto.
2. Responda à mensagem do bot com o pedido: *"troque o fundo por
   azul-escuro"*, *"aumente o título"*, *"tire o cadeado do canto"*.
3. A Manus recebe só as imagens escolhidas, com o pedido e as regras do
   post (4:5, margem lateral, template da marca). Quando ela termina,
   as novas entram no lugar das antigas e **o pacote inteiro chega de novo**
   (álbum + legenda com os botões), pronto para postar.

Atalhos:

| Como | Edita |
|---|---|
| responder a **um slide do álbum** com `/imagem pedido` | só aquele slide |
| responder à legenda (ou outra mensagem do post) com `/imagem pedido` | todas |
| `/editar <id> todas, prompt` | todas (tudo depois da 1ª vírgula vai para a Manus como você escreveu) |
| `/editar <id> 2, prompt` (ou `2 e 4, prompt`) | só as imagens indicadas |
| `/imagem <id> [2 ou 2,4 ou todas] pedido` | o que você indicar |
| mandar uma **foto** ao bot com o pedido na legenda | a foto (imagem avulsa) |
| responder à imagem avulsa editada com outro pedido | ajusta de novo |

- Cada edição é uma tarefa na Manus e **gasta crédito**. Uma por vez em
  cada post; a segunda espera a primeira.
- Edição que falha (a Manus devolveu menos imagens, erro, mais de 3 h
  rodando) não tenta sozinha: o chat recebe o motivo e você manda de novo.
- O post continua `aguardando_revisao` durante a edição; as imagens antigas
  ficam em `dados/imagens/` (nada é apagado). `edicoes` na CLI lista o
  histórico.
- Imagem avulsa mantém a proporção que você mandou (não é recortada para 4:5).
- Sem webhook, o resultado é buscado a cada `EDICAO_POLL_MIN` minutos (2).

Comandos no chat (o bot só obedece ao chat de `TELEGRAM_CHAT_ID`):

| Comando | O que faz |
|---|---|
| `/ajuda` | lista os comandos |
| `/fila` | contagem por status |
| `/pendentes` | reenvia tudo que espera revisão |
| `/imagem ...` | edita a imagem de um post ou de uma foto (veja acima) |
| `/agenda`, `/calendario`, `/post`, `/ver`, `/editar`, `/cancelar`, `/reativar` | o calendário (veja [Calendário editorial](#calendário-editorial)) |

---

## Calendário editorial

Posts autorais (do plano de marketing). Cada post tem **data** (dia de
postar), **formato** (`imagem`, `carrossel` ou `reels`), **tema**,
**gancho** (a primeira frase exata da legenda) e, opcionalmente, **fatos**
(o que a Manus pode afirmar sobre você — ela é proibida de inventar) e
**pilar**. O calendário mora na fila e é montado e editado pelo Telegram.

**Montar o mês** — `/calendario` e um post por linha
(`data | formato | tema | gancho [| fatos: ...]`):

```
/calendario
05/01 | carrossel | Golpe do falso suporte | "Ninguém do banco pede para instalar app."
07/01 | reels | Meu setup de estudo | Esse é o lugar onde eu estudo. | fatos: uso Kali no notebook
09/01 | imagem | Dica de senha | Senha forte não precisa ser difícil.
```

O bot responde com o id de cada post (8 caracteres). Linha com erro é
apontada e as outras entram. Data: `15/01`, `15/01/2027`, `hoje` ou
`amanhã` (`05/01` digitado em dezembro é o ano que vem).

**Um post só:** `/post formato | tema | gancho [| data] [| fatos: ...]`.
Sem data, vai para a Manus na hora (sob demanda).

| Comando | O que faz |
|---|---|
| `/agenda` | próximos posts: data, formato, situação e id |
| `/ver <id>` | tudo de um post (tema, gancho, fatos, legenda) |
| `/editar <id> <campo> <valor>` | troca `data`, `tema`, `gancho`, `fatos`, `formato` ou `pilar` |
| `/editar <id> <imagem>, <prompt>` | post em revisão: pede à Manus a mudança na arte (veja [Editar a imagem](#editar-a-imagem-por-pedido)) |
| `/cancelar <id>` | tira do calendário (vira `descartada`; nada é apagado) |
| `/reativar <id>` | desfaz o cancelamento |

```
/editar 1a2b3c4d data 12/01
/editar 1a2b3c4d gancho Senha forte não precisa ser difícil.
/editar 1a2b3c4d fatos sou formado em Engenharia de Software
```

- **Quando sai:** o post vai para a Manus `calendario.antecedencia_dias`
  (padrão 2) antes da data — no ciclo diário das 7h15, ou na hora, se você
  criar ou mudar a data de um post para dentro dessa janela. Chega no
  Telegram com "📅 Postar seg 07/12"; data já passada aparece como
  "atrasado!".
- **Depois de ir para a Manus**, só a data muda pelo `/editar` (é o
  lembrete de quando postar). Legenda e arte você ajusta com ✏️ e 🎨.
- **Carrossel:** a Manus gera de `plano.slides_min` a `plano.slides_max`
  slides 1080×1350 (`slide-01.png`...); todos chegam num álbum do Telegram.
- **Reels:** a Manus não grava vídeo. Ela entrega o roteiro em cenas (com
  fala e texto na tela), a legenda e a capa; o roteiro chega numa mensagem
  própria antes da legenda.
- **Voz:** o bloco `plano` do `marca.yaml` (autor, público, tom, chamada
  final, template visual).
- **Fato que só você sabe:** escreva `PREENCHA` nos `fatos`; o post não é
  disparado até você completar com `/editar <id> fatos ...`.
- Um aviso no Telegram aponta quando a legenda não começa pelo gancho.

**Plano inteiro num arquivo** (opcional): `config/calendario.yaml` (ou
`calendario.local.yaml`, fora do git) carrega vários posts de uma vez:

```bash
python3 -m postador.cli importar-calendario   # YAML -> fila
python3 -m postador.cli agenda                # cada post, data e status
```

O ciclo **não** importa o YAML sozinho: o calendário vale o que está na
fila. Reimportar é seguro (não duplica) e atualiza posts ainda não
disparados — menos os que você editou pelo Telegram, que valem mais.

---

## Fontes de notícias (opcional)

Desligadas por padrão: o postador trabalha pelo calendário. Para religar,
ponha `noticias: true` no `config/marca.local.yaml`; aí o ciclo diário
ingere as notícias e elas preenchem o que sobra, dentro de `posts_por_dia`
e `noticias_por_semana`. Com elas desligadas, `ingerir`/`adicionar` ainda
põem notícias na fila, mas só saem com `disparar --limite N`.

**curador-noturno**: aponte `CURADOR_DB` para o `dados/curador.db`
dele. O banco é aberto **só para leitura**. Entram os itens que foram para o
digest (`status = 'entregue'`), coletados nas últimas 48 h e com nota ≥
`nota_minima` do `marca.yaml`. Como o id do post é o mesmo hash de link do
curador, ingerir de novo nunca duplica. No container, descomente o volume
do curador no `docker-compose.yml` e use `CURADOR_DB=/curador/curador.db`.

**Arquivo JSONL** — uma notícia por linha; `titulo` e `nota` são opcionais:

```json
{"link": "https://exemplo.com/noticia", "resumo": "O que aconteceu, em 3 linhas.", "titulo": "Título", "nota": 9}
```

```bash
python3 -m postador.cli ingerir --jsonl noticias.jsonl
```

**Na mão:**

```bash
python3 -m postador.cli adicionar https://exemplo.com/noticia "Resumo da notícia." --titulo "Título"
```

---

## Webhook da Manus (opcional, recomendado)

Sem webhook, o post é capturado em até `MANUTENCAO_MIN` minutos (polling). Com
ele, segundos depois de a Manus terminar. A Manus só aceita **HTTPS público**;
se a máquina está atrás do roteador, um **túnel** leva a internet até o
`127.0.0.1:8787` dela, sem abrir porta nenhuma:

```
Manus ──HTTPS──> postador.seudominio.com ──túnel de saída──> 127.0.0.1:8787 (servir)
```

Segurança em camadas: o caminho da URL tem um segredo aleatório (corta
varredura cega), e cada evento é **assinado pela Manus com RSA-SHA256** e
verificado contra a chave pública dela, com janela de 5 minutos. Requisição
sem assinatura recebe 200 e é ignorada (é o teste de ativação da Manus);
assinatura inválida recebe 401.

Escolha **uma** rota: **A** se você tem um domínio na Cloudflare; **B** se não
tem (Tailscale Funnel, gratuito). Depois, as duas seguem pelo passo **C**.

### Pré-requisitos

```bash
timedatectl | grep synchronized        # precisa dizer "yes"
          |                          \-> descartada   (reopen -> aguardando_revisao)
          |-> nova    (Manus failure, attempts left)
          \-> falha   (3 attempts; reprocess -> nova)
```

Nothing is ever deleted from the queue. Every transition is logged with a
timestamp and a reason (`python3 -m postador.cli mostrar <id>`).

## Design decisions

**The queue is the core.** Every status change is a compare-and-swap in
SQLite (`UPDATE ... WHERE id=? AND status=?`). Webhook and polling can reach
the same post at the same time: one wins, the other backs off, and nothing is
processed twice.

**Webhook is the fast path; polling is the guarantee.** The Manus sandbox
disappears after 48 h and attachment URLs are temporary. If the tunnel drops
or the machine reboots, polling catches up. A task running for more than 12 h
is stopped and counted as a failure, well before the 48 h mark.

**Webhook signatures are verified.** Manus signs webhooks with **RSA** (its
public key), not a shared HMAC secret, so the server verifies the signature
and keeps a secret path segment. It listens only on `127.0.0.1` and is
exposed through a Cloudflare Tunnel or Tailscale Funnel, with no port open on
the router.

**Schema-constrained output.** The caption comes back as a JSON field
(Manus structured output), with no surrounding text to clean up. Manus also
reports the artwork's file name, so a draft attached alongside never becomes
the post by mistake.

**Phase 2 format from day one.** Images are normalized to 1080×1350 JPEG
(the largest feed format accepted by the Graph API), and captions are checked
against the 2,200 character and 30 hashtag limits. The reviewer gets a
warning when something was adjusted.

**Failures don't loop forever.** A Manus error sends the post back to `nova`;
on the third failure it moves to `falha` and stops spending credits until you
reprocess it.

**Human-in-the-loop image editing.** Instead of discarding an almost-good
image, you reply with a request ("make the background dark blue") and only
the selected slides go back to Manus. Old images are kept, never deleted.

## Quick start

Requirements: Linux with Docker (recommended) or Python 3.10+, a Manus
account with API access, and a Telegram bot (`@BotFather`).

```bash
git clone https://github.com/LucasLimaSec/postador-instagram.git ~/postador
cd ~/postador
cp .env.example .env && chmod 600 .env       # MANUS_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
cp config/marca.yaml config/marca.local.yaml # tone, hashtags, visual template, posts per day
docker compose up -d --build                 # webhook + bot + polling, daily cycle at CICLO_HORARIO
```

Without Docker:

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m postador.cli init
.venv/bin/python eval/teste_fumaca.py        # full offline flow with fake Manus/Telegram -> "TUDO OK ✓"
.venv/bin/python -m postador.cli servir --sem-webhook
```

Webhook setup, systemd units, the full CLI reference, configuration and
troubleshooting are in [README.pt-BR.md](README.pt-BR.md). CLI commands and
code identifiers are in Portuguese.

## Project layout

```
.
├── postador/
│   ├── cli.py              # all commands
│   ├── ingestao.py         # Module 1: news ingestion
│   ├── calendario.py       # Module 1b: editorial calendar (YAML -> queue)
│   ├── orquestrador.py     # Module 2 + safety polling
│   ├── webhook.py          # Module 3: HTTP server + signature verification
│   ├── captura.py          # Module 3: downloads and normalizes the image, checks the caption
│   ├── revisao.py          # Module 4: Telegram bot
│   ├── edicao.py           # Module 4b: on-request image editing (Manus)
│   ├── fila/               # queue: statuses, allowed transitions, atomic status changes
│   ├── manus/              # Manus API v2 wrapper, generation prompt + output schema
│   └── publicador/         # publisher contract: human review (phase 1), Graph API stub (phase 2)
├── config/                 # brand parameters and editorial calendar
├── eval/teste_fumaca.py    # offline end-to-end smoke test
├── systemd/                # daily timer + long-running service
└── schema.sql              # queue tables
```

## Phase 2: Graph API

Checklist in [`postador/publicador/graph_api.py`](postador/publicador/graph_api.py).
The groundwork is in place: the `postada_via_api` status, 1080×1350 JPEG
images, captions checked against the limits and the `imagem_url` field in the
queue. What's left is a bucket with a public URL, a Meta app (with App
Review) and the publisher code. The rest of the flow stays the same.

## License

[MIT](LICENSE).
