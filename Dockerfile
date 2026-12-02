ARG PYTHON_VERSION=3.12.11

FROM python:${PYTHON_VERSION}-slim

LABEL maintainer="GREI-UFC"
LABEL description="Agentes PADE do mercado transativo do OpenTES (TTESO)."

ENV DEBIAN_FRONTEND=noninteractive
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y \
    build-essential \
    gcc \
    && rm -rf /var/lib/apt/lists/*

# O PADE e o pacote publicado (grei-ufc/pade no PyPI como pade-agents). O modelo
# de mercado (tteso-market-opentes) e o caso IEEE 13 (tsre-der-opentes) entram por
# volume na co-simulacao; os agentes tambem, para valer sem reconstruir a imagem.
WORKDIR /app
RUN pip install --no-cache-dir \
    pade-agents==3.0 \
    mosaik-api-v3==3.0.14 \
    pyzmq==27.1.0 \
    ipython==8.26.0 \
    numpy>=2.0 \
    pandas>=2.0 \
    pyomo>=6.9 \
    py-dss-interface>=2.3.0

COPY agentes/ /app/agents/

# O CPLEX NAO entra na imagem: a licenca academica e pessoal. Ele e montado do
# host em tempo de execucao (CPLEX_HOME no docker-compose.yaml da co-simulacao).
ENV MARKET_SOLVER=cplex
ENV MARKET_SOLVER_PATH=/opt/cplex/bin/x86-64_linux/cplex

EXPOSE 5678/tcp

CMD ["python3", "agents/market_agents.py"]
