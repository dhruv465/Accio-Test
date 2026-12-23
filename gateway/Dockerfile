FROM python:3.12-slim
RUN pip install --no-cache-dir uv
WORKDIR /srv/gateway
COPY gateway/get_model.py ./
RUN uv run --no-cache --no-project --with onnx==1.24.0 --with onnxruntime==1.32.0 \
    python get_model.py /srv/model
COPY gateway/pyproject.toml gateway/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY gateway/app ./app
COPY config /srv/config
COPY db/migrations /srv/migrations
ENV PATH="/srv/gateway/.venv/bin:$PATH" MODELS_CONFIG=/srv/config/models.json MIGRATIONS_DIR=/srv/migrations
USER nobody
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
