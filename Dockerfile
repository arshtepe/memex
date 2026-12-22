FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 MEM0_TELEMETRY=false
# arm64: tell OpenSSL the CPU features instead of letting it probe them. The probe in cryptography's bundled OpenSSL
# (>= 47) dies with SIGILL inside Docker Desktop 20.10's VM; 0x7d = NEON, AES, SHA1, SHA256, PMULL, SHA512, the
# features every arm64 Mac has (checked 2026-12-12: any value avoids the crash). x86 ignores it.
ENV OPENSSL_armcap=0x7d
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py selector.py events.py diag.py embedfmt.py redaction.py migrations.py presence.py pathkey.py auth.py memory_sync.py ./
# the shipped scopes example; a machine's own config/scopes.json comes in with the ./config mount (docker-compose.yml)
COPY config/scopes.example.json ./config/
COPY sync ./sync
RUN mkdir -p /data
EXPOSE 8765
CMD ["python", "server.py"]
