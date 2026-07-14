# qrcast web UI — one small image, no Node, no build step.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    QRCAST_HOST=0.0.0.0 \
    QRCAST_PORT=8770 \
    QRCAST_DATA=/data

WORKDIR /app

# Only the Python deps; the frontend is plain JS served straight off disk.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY qrcast.py server.py sender.py receiver.py ./
COPY web/ ./web/

# Received files land here; mount it to get them out. The uid is 1000 on purpose: it is the
# usual first user on the host, so a bind-mounted ./downloads stays writable. (And if it is
# not, the server keeps the finished file in memory and the browser download still works.)
RUN mkdir -p /data && useradd -u 1000 -m qrcast && chown -R qrcast /data /app
USER qrcast

EXPOSE 8770
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8770/api/profiles',timeout=2).status==200 else 1)"

CMD ["python", "server.py"]
