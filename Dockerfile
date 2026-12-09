# CPU-only, like kyc. Models are mounted read-only at /models, never baked in.
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends git libgl1 libglib2.0-0 \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
# The kyc repository is private: the token comes in as a build secret and is
# not kept in any layer.
#   docker build --secret id=github_token,env=GITHUB_TOKEN -t myid-engine-service .
RUN --mount=type=secret,id=github_token \
    git config --global url."https://$(cat /run/secrets/github_token)@github.com/".insteadOf "https://github.com/" \
 && pip install -r requirements.txt \
 && rm -f /root/.gitconfig

COPY pyproject.toml .
COPY engine_service/ engine_service/
RUN pip install --no-deps .

RUN useradd --create-home --uid 10001 engine
USER engine

ENV KYC_MODELS_DIR=/models
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=3s --start-period=30s \
  CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/ready').read()"

CMD ["uvicorn", "engine_service.app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2"]
