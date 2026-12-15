FROM python:3.12-slim

RUN useradd --create-home --shell /bin/sh appuser
WORKDIR /app

COPY pyproject.toml /app/pyproject.toml
COPY stack_service /app/stack_service
COPY pcm /app/pcm
COPY scripts /app/scripts
COPY adopters.json /app/adopters.json
COPY acs/modules/coordination/multi-agent-hotload/v0.1.0/scripts /app/acs/modules/coordination/multi-agent-hotload/v0.1.0/scripts

RUN python -m pip install --no-cache-dir /app/pcm /app \
    && chown -R appuser:appuser /app

USER appuser
ENV AGENT_STACK_ROOT=/app \
    PYTHONUNBUFFERED=1

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=3)"

CMD ["agent-stack", "mcp", "--transport", "http", "--host", "0.0.0.0", "--port", "8765"]
