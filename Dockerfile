# The webhook service. Holds the GitHub token and the model key, so it runs as an
# unprivileged user, contains no configuration, and is started with secrets from
# the environment at run time (see SECURITY.md).
#
#   docker build -t ci-triage-agent .
#   docker run --rm --env-file .env -p 127.0.0.1:8787:8787 ci-triage-agent
#
# The sandbox images are separate: this container does not need a Docker daemon
# to serve webhooks, but SANDBOX_MODE=docker then requires the socket, which
# effectively gives the process root on the host. See SECURITY.md before mounting it.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py ./
COPY src ./src

RUN useradd --uid 1000 --create-home --shell /bin/bash runner \
    && chown -R 1000:1000 /app

USER 1000:1000

EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/healthz', timeout=2)"

# 0.0.0.0 inside the container only; publish it to loopback on the host.
CMD ["python", "main.py", "--serve", "--host", "0.0.0.0", "--port", "8787"]
