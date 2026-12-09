# Postador em container: um processo só (`servir`), que faz webhook, bot do
# Telegram, polling e — com CICLO_HORARIO — o ciclo diário das 7h15.
FROM python:3.12-slim

# tzdata: o ciclo e os tetos diários contam no fuso local (TZ no compose).
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

ENV PYTHONUNBUFFERED=1 \
    TZ=America/Sao_Paulo \
    WEBHOOK_HOST=0.0.0.0 \
    CICLO_HORARIO=07:15

EXPOSE 8787
HEALTHCHECK --interval=1m --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8787/saude', timeout=4).status == 200 else 1)" || exit 1

CMD ["python", "-m", "postador.cli", "servir"]
