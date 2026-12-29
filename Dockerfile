# Remi's public demo. Build and run:
#   docker build -t remi-demo . && docker run -p 8000:8000 -e ANTHROPIC_API_KEY=... remi-demo
# The key is passed in at run time (or as a secret on the host). It is never baked into the image.
FROM python:3.12-slim
RUN pip install --no-cache-dir uv==0.9.*
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY . .
RUN useradd --create-home remi && chown -R remi /app
USER remi
ENV PORT=8000 REMI_DEMO_DIR=/tmp/remi-demo
EXPOSE 8000
CMD ["uv", "run", "--frozen", "--no-dev", "python", "-m", "finance.ar_collections.demo"]
