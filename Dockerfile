FROM python:3.11-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8000

COPY requirements-server.txt .
RUN pip install --no-cache-dir -r requirements-server.txt

RUN useradd -m -u 1000 appuser && chown -R appuser:appuser /app

COPY --chown=appuser:appuser server.py .
# server.py imports these at runtime (admin login / password change use the authenticator,
# stored secrets use AES-256-GCM). The desktop GUI modules are not needed in the image.
COPY --chown=appuser:appuser commitmaster/__init__.py commitmaster/totp.py commitmaster/secret_box.py commitmaster/sync_protocol.py commitmaster/migrations.py ./commitmaster/

# Keep the SQLite database (and its key files) on a mounted volume, not the container layer.
ENV SERVER_DB_PATH=/data/server_commitmaster.db
RUN mkdir -p /data && chown appuser:appuser /data
VOLUME ["/data"]

USER appuser

EXPOSE 8000

CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "2", "server:app"]
