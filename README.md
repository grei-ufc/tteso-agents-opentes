# tteso-agents-opentes: os agentes do mercado transativo

Branch `integration-tteso`, a versão deste repositório que entra na co-simulação
[co-simulation-opentes](https://github.com/grei-ufc/co-simulation-opentes) como
submódulo em `teams/tteso-agents-opentes`. Ela guarda só os agentes do mercado e
o Dockerfile do contêiner deles. Os exemplos do PADE, a negociação isolada e a
documentação da migração do PADE 2.2 para o 3.0 continuam na branch `main`.

Time TTESO (Sistemas Transativos e Otimização) do OpenTES, Grupo de Redes
Elétricas Inteligentes (GREI) da UFC.

## O papel no projeto

Os agentes, sobre o PADE 3.0 (`pade-agents` do PyPI), negociam a programação do
armazenamento por mensagens FIPA-ACL (Melo, 2022, seção 6.1.2).

| Agente | Papel |
|---|---|
| `market` | Agente de Mercado, coordena a decomposição dual e o preço sombra |
| `dso` | Agente da Distribuidora, verifica as restrições de tensão |
| `concentrator_<nome>` | Agente Concentrador, agrega os prosumidores do transformador |
| `prosumer<nó>` | Agente Prosumidor, um por nó com armazenamento |
| `solver` | resolve os modelos fora do reactor (serviço local, sem rádio) |

Todos rodam num único processo e formam um único simulador Mosaik
(`MarketMosaikSim`, tipo `hybrid`), com os modelos abaixo.

| Modelo | Ligado a | O que troca |
|---|---|---|
| `MarketMAS` | cargas do OpenDSS | potência de cada nó e porta (`P_kw`, `Q_kvar`) |
| `Regulador` | reguladores do OpenDSS | derivação (`tap`) |
| `Rede` / `AgenteRede` | nós do simulador de comunicação (TSCC) | mensagens (`msg_out`) e relatórios de entrega (`msg_in`) |

## As mensagens passam pelo Mosaik

Com `NET_BACKEND=omnet`, nenhuma mensagem vai direto de um agente para outro. A
camada de rede (`agentes/network_link.py`) as guarda numa fila de saída, e o
simulador Mosaik dos agentes as publica em `msg_out` da entidade `AgenteRede` do
remetente. O Mosaik as leva ao simulador de comunicação do TSCC, que consulta o
OMNeT++, e traz de volta em `msg_in` um relatório por mensagem (entregue ou
perdida, atraso e saltos). Só então a mensagem entregue segue para o agente de
destino.

Como a negociação inteira acontece dentro de um passo de 15 min, o laço se
repete no mesmo instante do Mosaik. O passo dos agentes responde com `None`
sempre que há uma leva de mensagens para a rede, e com o próximo instante quando
a fase (negociação ou operação) termina e a fila está vazia. O atraso de cada mensagem
entra na contabilidade dos três ciclos (`run.json`) e no traço
(`msg_trace.csv`), sem espera em relógio real.

Com `ideal` (entrega imediata) ou `lossy` (perda e atraso sorteados), o canal
fica dentro deste processo e não há simulador de comunicação.

## O que há aqui

```
agentes/
  market_agents.py   os agentes e o simulador Mosaik deles
  network_link.py    a camada de rede: fila para o Mosaik (omnet), ideal e lossy
Dockerfile           a imagem do contêiner pade (PADE 3.0, Pyomo, py-dss-interface)
```

Os modelos de otimização vêm do `tteso-market-opentes`, e o caso IEEE 13 do
`tsre-der-opentes`, montados por volume na co-simulação. O CPLEX vem do host
(`CPLEX_HOME`), porque a licença acadêmica é pessoal e não entra na imagem.

## Rodar

Na co-simulação, o `./run.sh market` da raiz sobe o contêiner `pade` e o liga
ao Mosaik.
