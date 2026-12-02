FROM python:3.12-slim-trixie
RUN apt-get update && apt-get install -y --no-install-recommends postgresql-client-17 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml ./
COPY ezremember ./ezremember
COPY licenses ./licenses
RUN pip install --no-cache-dir .
CMD ["uvicorn", "ezremember.server:create_app", "--factory", "--host", "0.0.0.0", "--port", "8400"]
