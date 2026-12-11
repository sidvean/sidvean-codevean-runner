FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 1000 --create-home --shell /usr/sbin/nologin runner

WORKDIR /app
RUN pip install --no-cache-dir fastapi uvicorn google-auth requests
COPY --chown=1000:1000 main.py /app/main.py

ENV PORT=7860
EXPOSE 7860
USER 1000:1000

CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-7860}"]


