FROM python:3.12-slim

# Outils de base pour que les agents puissent travailler (git, curl, build…)
RUN apt-get update && apt-get install -y --no-install-recommends \
      git curl ca-certificates jq build-essential \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

RUN useradd -m -u 10001 agent && mkdir -p /workspace && chown agent /workspace
COPY app /app
WORKDIR /app
USER 10001

# Par défaut : un agent. Le dashboard surcharge la commande.
CMD ["python", "-u", "agent.py"]
