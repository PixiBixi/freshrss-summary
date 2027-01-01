# uv is only needed to install the dependencies: it is mounted for that one RUN and never ships.
FROM ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv

FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a

WORKDIR /app

RUN groupadd --gid 1000 app && useradd --uid 1000 --gid 1000 --no-create-home app

COPY requirements.txt .
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv \
    uv pip install --system --no-cache -r requirements.txt

COPY . .

RUN mkdir -p data && chown app:app data

VOLUME /app/data

USER app

EXPOSE 8123

CMD ["python", "app.py"]
