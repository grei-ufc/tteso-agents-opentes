#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Camada de rede para as mensagens FIPA: atraso, perda e telemetria.

No PADE 3.0 o `Agent.send` vai direto para `reactor.connectTCP`, e nenhuma
mensagem passa por simulador de rede. Esta camada poe um modelo de rede no
caminho SEM tocar no nucleo do PADE: o `_send` de cada agente e substituido em
tempo de execucao (`install`), e a entrega passa a ser agendada pelo backend.

BACKENDS
--------
`ideal`    entrega tudo, sem atraso. E o caso de controle.
`lossy`    modelo fenomenologico, sem o OMNeT++:
           sorteia a perda, e o atraso e propagacao + transmissao (tamanho da
           mensagem sobre a banda) + jitter exponencial. Permite rodar o
           experimento de perda sem depender do OMNeT++.
`omnet`    a rede de comunicacao do OMNeT++, pelo Mosaik. As mensagens NAO saem
           daqui: vao para uma fila de saida que o simulador Mosaik dos agentes
           (`market_agents.MarketMosaikSim`) publica a cada passo para o
           simulador de comunicacao do TSCC (`omnet_consulta.py`), o unico que
           conversa com o OMNeT++, por ZeroMQ. O relatorio de cada mensagem
           volta pelo Mosaik no mesmo instante (laco `weak` do cenario), e so
           entao a mensagem entregue segue para o agente de destino.

TEMPO
-----
A negociacao inteira acontece DENTRO de um passo do Mosaik, com o relogio da
co-simulacao parado. No `omnet`, o laco entre agentes e rede gira no mesmo
instante, e o atraso de cada mensagem e o tempo simulado pelo OMNeT++: vai para
a contabilidade dos ciclos e para o traco, sem espera em relogio real.
No `lossy`, o atraso e aplicado no relogio do reactor do Twisted, comprimido por
`time_scale`.

IDENTIDADE DOS AGENTES
----------------------
O canal `lossy` so precisa do tamanho da mensagem. A rede do OMNeT++ precisa
saber QUEM fala com QUEM, porque o PER depende da distancia entre os dois
radios: cada agente e uma entidade do Mosaik ligada ao no dele na topologia, e
`node_map_from_case` traduz o nome do agente para o nome da posicao dele no
`nodes_xy.csv` do caso.
"""

import csv
import os
import random
import threading
import time

from pade.acl.messages import ACLMessage
from twisted.internet import reactor

# Parametros do canal `lossy`.
BANDWIDTH_BPS = float(os.environ.get("NET_BANDWIDTH_BPS", "50000"))
DROP_PROBABILITY = float(os.environ.get("NET_DROP_PROBABILITY", "0.0"))
JITTER_MEAN_S = float(os.environ.get("NET_JITTER_MEAN", "0.05"))
PROPAGATION_S = float(os.environ.get("NET_PROPAGATION", "0.010"))
TIME_SCALE = float(os.environ.get("NET_TIME_SCALE", "1.0"))
SEED = int(os.environ.get("NET_SEED", "0"))

# Tamanho da mensagem informado a rede. `real` (padrao) usa o conteudo
# serializado, que e o que de fato trafega. `declarado` usa tres classes de
# tamanho fixas, as da implementacao de referencia (Melo, 2022), que nao tem
# relacao com o conteudo; serve para comparar com os resultados de comunicacao
# de la.
#
#   100 bytes fixos        CFP, AGREE, SUBSCRIBE e INFORM de confirmacao. E a
#                          classe mais frequente, porque um CFP enderecado a N
#                          destinatarios conta N vezes.
#   uniforme 100 a 500     um caso so: a PROPOSE do prosumidor no leilao de tempo
#                          real, ou seja, na fase de OPERACAO.
#   uniforme 1000 a 1500   PROPOSE, REQUEST e INFORM que carregam conteudo
#                          serializado, e ACCEPT/REJECT_PROPOSAL que carregam o
#                          multiplicador de Lagrange.
#
# A distincao entre as classes importa: o tempo de entrega no 6TiSCH cresce com
# o numero de quadros, e 100 bytes cabem em um quadro contra 8 a 12 para 1000 a
# 1500.
MESSAGE_SIZE = os.environ.get("NET_MESSAGE_SIZE", "real")
DECLARADO_CONTROL_BYTES = 100
DECLARADO_BID_RANGE = (100, 500)
DECLARADO_PAYLOAD_RANGE = (1000, 1500)
# Abaixo disto um INFORM e confirmacao, e nao carga util.
DECLARADO_CONTROL_MAX_BYTES = 64
# Performativas da classe de 100 bytes.
CONTROLE = frozenset(x for x in (
    getattr(ACLMessage, n, None)
    for n in ("CFP", "AGREE", "SUBSCRIBE", "REFUSE", "FAILURE")) if x is not None)


class IdealBackend:
    """Canal perfeito: nada se perde, nada atrasa."""

    name = "ideal"

    def transmit(self, size_bytes, sender=None, receiver=None):
        return 0.0, False


class LossyBackend:
    """Perda por sorteio e atraso de propagacao, transmissao e jitter."""

    name = "lossy"

    def __init__(self, drop_probability=DROP_PROBABILITY, bandwidth_bps=BANDWIDTH_BPS,
                 jitter_mean=JITTER_MEAN_S, propagation=PROPAGATION_S, seed=SEED):
        self.drop_probability = drop_probability
        self.bandwidth_bps = bandwidth_bps
        self.jitter_mean = jitter_mean
        self.propagation = propagation
        self.rng = random.Random(seed)

    def transmit(self, size_bytes, sender=None, receiver=None):
        if self.rng.random() < self.drop_probability:
            return 0.0, True
        transmission = (size_bytes * 8.0) / self.bandwidth_bps
        jitter = self.rng.expovariate(1.0 / self.jitter_mean) if self.jitter_mean > 0 else 0.0
        return self.propagation + transmission + jitter, False


class OmnetMosaikBackend:
    """Rede do OMNeT++ alcancada pelo Mosaik.

    Nao calcula nada: marca que as mensagens vao para a fila de saida do
    `NetworkLink`, que o simulador Mosaik dos agentes publica para o simulador de
    comunicacao. Atraso, perda e saltos chegam depois, nos relatorios.
    """

    name = "omnet"
    via_mosaik = True


BACKENDS = {"ideal": IdealBackend, "lossy": LossyBackend, "omnet": OmnetMosaikBackend}


class NetworkLink:
    """Desvia o envio de mensagens dos agentes para o modelo de rede."""

    def __init__(self, backend, trace_path=None, time_scale=TIME_SCALE):
        self.backend = backend
        self.time_scale = time_scale
        self._rng = random.Random(SEED)
        # Contabilidade por ciclo. Os tres ciclos de troca de mensagens comecam
        # nos minutos 1, 5 e 10 da janela de 15 min, o que so significa alguma
        # coisa se der para dizer QUANTO tempo de rede cada ciclo gastou.
        # Como as mensagens de um ciclo viajam em paralelo, o custo do ciclo e o
        # MAIOR atraso dele, nao a soma.
        self.cycle = None
        self.cycles = []
        # Intervalo de 15 min em curso, quando a fase de operacao esta rodando.
        # Serve para duas coisas: separar a PROPOSE do leilao de tempo real, que
        # no modo `declarado` e menor, e dar ao traco o tempo de CO-SIMULACAO,
        # que e o eixo da figura de mensagens.
        self.ctx_t = None
        self.sent = 0
        self.dropped = 0
        self.delays = []
        self._trace = None
        self._writer = None
        # Pelo Mosaik: mensagens aguardando relatorio (id -> registro) e fila de
        # saida da leva corrente. A trava protege as duas, porque o PADE pode
        # enviar de fora da thread do reactor (o `defer_to_thread` do solver).
        self.via_mosaik = getattr(backend, "via_mosaik", False)
        self._trava = threading.Lock()
        self._proximo_id = 0
        self.pendentes = {}
        self.saida = []
        self.saltos = []
        if trace_path:
            self._trace = open(trace_path, "w", newline="")
            self._writer = csv.writer(self._trace)
            self._writer.writerow(["wall_time", "t", "ciclo", "sender", "receiver",
                                   "performative", "bytes", "delay_s", "dropped"])

    def begin_cycle(self, name, t=None):
        """Abre um balde de contabilidade para o ciclo dado."""
        self.ctx_t = t
        self.cycle = {"name": name, "messages": 0, "dropped": 0, "max_delay": 0.0,
                      "bytes": 0, "t": t}
        self.cycles.append(self.cycle)
        return self.cycle

    def end_cycle(self):
        c, self.cycle = self.cycle, None
        return c

    def _conteudo(self, message):
        """Tamanho do conteudo serializado, em bytes."""
        size = getattr(message, "message_length", None)
        if size:
            return int(size)
        content = message.content or ""
        return len(content.encode("utf-8")) if isinstance(content, str) else len(content)

    def _size(self, message):
        real = self._conteudo(message)
        if MESSAGE_SIZE != "declarado":
            return real
        perf = message.performative
        if perf in CONTROLE:
            return DECLARADO_CONTROL_BYTES
        if perf == ACLMessage.INFORM and real <= DECLARADO_CONTROL_MAX_BYTES:
            return DECLARADO_CONTROL_BYTES
        # A unica PROPOSE de faixa curta e a do PROSUMIDOR no leilao de tempo
        # real. As propostas do concentrador ao DSO e ao agente de mercado
        # carregam programacao e ficam na faixa alta. Duas condicoes, portanto:
        # fase de operacao (ha intervalo corrente) e remetente prosumidor.
        if (perf == ACLMessage.PROPOSE and self.ctx_t is not None
                and str(getattr(message.sender, "localname", "")).startswith(
                    "prosumer")):
            return self._rng.randint(*DECLARADO_BID_RANGE)
        return self._rng.randint(*DECLARADO_PAYLOAD_RANGE)

    @staticmethod
    def _instrumentacao(message, receiver):
        """A mensagem e do PADE, e nao da arquitetura?

        O `Agent.react` do PADE reenvia uma COPIA de tudo o que recebe para o
        agente `sniffer`, embrulhada num INFORM marcado como mensagem de sistema.
        O sniffer e ferramenta de depuracao do framework: nao faz parte da
        arquitetura do mercado, nao e no da rede 6TiSCH e nao consome o meio
        LPWA. Modelar essas copias como trafego distorceria tudo o que se mede:
        elas chegam a metade das mensagens, todas grandes porque embrulham a
        original, e todas com atraso zero porque o destino nao tem no na rede.

        Elas continuam sendo ENTREGUES; apenas nao passam pelo modelo de rede.
        """
        if getattr(message, "system_message", False):
            return True
        nome = getattr(receiver, "localname", "") or ""
        rem = getattr(getattr(message, "sender", None), "localname", "") or ""
        # O SOLVER tambem nao e da arquitetura. Ele existe porque o
        # `py_dss_interface` e o Pyomo nao podem rodar na thread do reactor: e
        # um servico de calculo local, sem posicao no `nodes_xy.csv`, e o
        # trafego dele (grande, porque carrega os modelos inteiros) nao passa
        # pelo radio.
        for x in (nome, rem):
            if x.startswith(("sniffer", "ams", "solver")):
                return True
        return False

    def route(self, agent, original_send, message, receivers):
        """Chamado no lugar do `Agent._send`."""
        for receiver in receivers:
            if self._instrumentacao(message, receiver):
                original_send(message, [receiver])
                continue
            size = self._size(message)
            src = getattr(message.sender, "localname", None)
            dst = getattr(receiver, "localname", None)
            if self.via_mosaik:
                self._enfileirar(original_send, message, receiver, size, src, dst)
                continue
            delay, dropped = self.backend.transmit(size, src, dst)
            self.sent += 1
            if self.cycle is not None:
                self.cycle["messages"] += 1
                self.cycle["bytes"] += size
                if dropped:
                    self.cycle["dropped"] += 1
                else:
                    self.cycle["max_delay"] = max(self.cycle["max_delay"], delay)
            if self._writer:
                self._writer.writerow([
                    f"{time.time():.6f}",
                    "" if self.ctx_t is None else self.ctx_t,
                    self.cycle["name"] if self.cycle else "",
                    getattr(message.sender, "localname", "?"),
                    getattr(receiver, "localname", "?"),
                    message.performative, size, f"{delay:.6f}", int(dropped)])
                self._trace.flush()
            if dropped:
                self.dropped += 1
                continue
            self.delays.append(delay)
            if delay <= 0.0:
                original_send(message, [receiver])
            else:
                reactor.callLater(delay * self.time_scale, original_send,
                                  message, [receiver])

    # ---- pelo Mosaik -------------------------------------------------------
    def _enfileirar(self, original_send, message, receiver, size, src, dst):
        """Guarda a mensagem para o proximo passo do Mosaik."""
        with self._trava:
            self._proximo_id += 1
            mid = self._proximo_id
            self.pendentes[mid] = {
                "send": original_send, "message": message, "receiver": receiver,
                "bytes": size, "de": src, "para": dst, "ciclo": self.cycle,
                "t": self.ctx_t, "performative": message.performative,
            }
            self.saida.append({"id": mid, "de": src, "para": dst, "bytes": size,
                               "tipo": message.performative})
            self.sent += 1
            if self.cycle is not None:
                self.cycle["messages"] += 1
                self.cycle["bytes"] += size

    def tem_saida(self):
        with self._trava:
            return bool(self.saida)

    def drenar(self):
        """Mensagens da leva corrente, por agente de origem; esvazia a fila."""
        with self._trava:
            leva, self.saida = self.saida, []
        por_agente = {}
        for m in leva:
            por_agente.setdefault(m["de"], []).append(m)
        return por_agente

    def aplicar_relatorios(self, relatorios):
        """Relatorios do simulador de comunicacao: contabiliza e entrega."""
        for r in sorted(relatorios, key=lambda x: x["id"]):
            with self._trava:
                reg = self.pendentes.pop(r["id"], None)
            if reg is None:
                continue
            delay, dropped = float(r.get("atraso", 0.0)), not r.get("entregue", True)
            self.saltos.append(int(r.get("saltos", 0)))
            ciclo = reg["ciclo"]
            if ciclo is not None:
                if dropped:
                    ciclo["dropped"] += 1
                else:
                    ciclo["max_delay"] = max(ciclo["max_delay"], delay)
            if self._writer:
                self._writer.writerow([
                    f"{time.time():.6f}", "" if reg["t"] is None else reg["t"],
                    ciclo["name"] if ciclo else "", reg["de"] or "?", reg["para"] or "?",
                    reg["performative"], reg["bytes"], f"{delay:.6f}", int(dropped)])
                self._trace.flush()
            if dropped:
                self.dropped += 1
                continue
            self.delays.append(delay)
            reg["send"](reg["message"], [reg["receiver"]])

    def summary(self):
        delivered = self.sent - self.dropped
        out = {
            "backend": self.backend.name,
            "sent": self.sent,
            "delivered": delivered,
            "dropped": self.dropped,
            "drop_rate": self.dropped / self.sent if self.sent else 0.0,
            "delay_mean_s": sum(self.delays) / len(self.delays) if self.delays else 0.0,
            "delay_max_s": max(self.delays) if self.delays else 0.0,
        }
        if self.cycles:
            por_nome = {}
            for c in self.cycles:
                d = por_nome.setdefault(c["name"], {"n": 0, "delay": 0.0})
                d["n"] += 1
                d["delay"] += c["max_delay"]
            out["cycle_mean_s"] = {k: v["delay"] / v["n"] for k, v in por_nome.items()}
        hops = self.saltos or getattr(self.backend, "hops", None)
        if hops:
            out["hops_mean"] = sum(hops) / len(hops)
            out["hops_max"] = max(hops)
        return out

    def close(self):
        if self._trace:
            self._trace.close()
        if hasattr(self.backend, "close"):
            self.backend.close()


def node_map_from_case(case):
    """Nome local do agente para o nome da posicao dele no `nodes_xy.csv`.

    O AM e o AD ficam na subestacao. O agente de solucao e um servico de calculo
    do proprio AM, entao divide a posicao dele e nao gasta radio.
    """
    mapping = {"market": "Market", "dso": "DSO", "solver": "Market"}
    for c in case.concentrators:
        # O concentrador fica no transformador, ou seja, no no de media tensao.
        mapping[f"concentrator_{c.name}"] = str(c.mv_node)
    for node in case.lv_nodes:
        mapping[f"prosumer{node}"] = str(node)
    return mapping


def install(agents, backend_name=None, trace_path=None, time_scale=TIME_SCALE,
            node_map=None):
    """Instala a camada de rede nos agentes dados.

    Substitui `agent._send` por uma versao que consulta o backend. Nao toca no
    `pade/core/agent.py`, que segue igual ao do PADE.
    """
    backend_name = backend_name or os.environ.get("NET_BACKEND", "ideal")
    if backend_name not in BACKENDS:
        raise ValueError(f"backend de rede desconhecido: {backend_name}")
    link = NetworkLink(BACKENDS[backend_name](), trace_path, time_scale)

    for agent in agents:
        original = agent._send

        def routed(message, receivers, _agent=agent, _original=original):
            link.route(_agent, _original, message, receivers)

        agent._send = routed

    print(f"[rede] backend={backend_name} tamanho={MESSAGE_SIZE} time_scale={time_scale}"
          + (f" trace={trace_path}" if trace_path else ""), flush=True)
    return link
