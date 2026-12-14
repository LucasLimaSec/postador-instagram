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
