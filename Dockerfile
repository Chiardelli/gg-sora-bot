FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080

WORKDIR /app

# Instala dependências antes de copiar o código (melhor cache de camadas)
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Copia apenas o necessário para rodar o bot em produção
COPY src/ ./src/
COPY config/groups.yaml ./config/groups.yaml

# Usuário não-root por segurança (OWASP / Cloud Run best practice)
RUN useradd -m -u 10001 sora && \
    mkdir -p /app/state && \
    chown -R sora:sora /app

USER sora

EXPOSE 8080

CMD ["python", "-u", "src/webhook_server.py"]
