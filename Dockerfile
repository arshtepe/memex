FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 MEM0_TELEMETRY=false
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py selector.py events.py locks.py presence.py pathkey.py resources.py auth.py sync.py policy.json resources.json ./
RUN mkdir -p /data
EXPOSE 8765
CMD ["python", "server.py"]
