#!/usr/bin/env python3
"""Consulta de chuva na rota de bike (Fase 2 do projeto Windy + Claude).

Lê os pontos fixos da rota em `rota.json`, consulta a Windy Point Forecast API v2
(modelos GFS e ICON) por chuva, rajadas e temperatura, aplica a regra
verde/amarelo/vermelho e devolve o veredito, a melhor janela de saída e o link
do Windy aberto no radar da rota.

Só usa a biblioteca padrão do Python (3.9+). A chave vem da variável de ambiente
WINDY_POINT_FORECAST_KEY.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

API_URL = "https://api.windy.com/api/point-forecast/v2"
ENV_KEY = "WINDY_POINT_FORECAST_KEY"
PARAMETROS = ["precip", "windGust", "temp"]
PASSO_MODELO_H = 3  # a Point Forecast entrega passos de 3 horas

CORES = ["verde", "amarelo", "vermelho"]
EMOJI = {"verde": "🟢", "amarelo": "🟡", "vermelho": "🔴", "sem dados": "⚪"}

# Uma função que recebe o corpo do POST e devolve o JSON da resposta (ou None
# quando o modelo não tem os dados). Os testes trocam por uma resposta simulada.
Buscador = Callable[[dict], Optional[dict]]


class ErroConsulta(Exception):
    """Erro que deve ser mostrado ao usuário sem traceback."""


# --------------------------------------------------------------------------
# Configuração
# --------------------------------------------------------------------------

def carregar_config(caminho: Path) -> dict:
    with open(caminho, encoding="utf-8") as f:
        cfg = json.load(f)
    if not cfg.get("pontos"):
        raise ErroConsulta(f"{caminho}: a lista 'pontos' está vazia.")
    for p in cfg["pontos"]:
        for campo in ("nome", "lat", "lon", "minutos_desde_campo_limpo"):
            if campo not in p:
                raise ErroConsulta(f"{caminho}: ponto sem o campo '{campo}': {p}")
    limites = cfg.get("limites", {})
    for campo in ("chuva_amarela_mm_h", "chuva_vermelha_mm_h",
                  "rajada_amarela_km_h", "rajada_vermelha_km_h"):
        if campo not in limites:
            raise ErroConsulta(f"{caminho}: falta 'limites.{campo}'.")
    return cfg


def minutos_no_trajeto(cfg: dict, sentido: str) -> list[tuple[dict, int]]:
    """Devolve (ponto, minutos após a saída) na ordem em que você passa por eles."""
    pontos = sorted(cfg["pontos"], key=lambda p: p["minutos_desde_campo_limpo"])
    if sentido == "ida":  # Campo Limpo -> Centro
        return [(p, int(p["minutos_desde_campo_limpo"])) for p in pontos]
    total = max(p["minutos_desde_campo_limpo"] for p in pontos)
    return [(p, int(total - p["minutos_desde_campo_limpo"])) for p in reversed(pontos)]


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------

def buscador_http(chave: str, timeout: float = 20.0) -> Buscador:
    def buscar(corpo: dict) -> Optional[dict]:
        dados = json.dumps({**corpo, "key": chave}).encode("utf-8")
        req = urllib.request.Request(
            API_URL, data=dados, method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status == 204:
                    return None
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            detalhe = e.read().decode("utf-8", "replace")[:300]
            if e.code in (401, 403):
                raise ErroConsulta(
                    f"A Windy recusou a chave (HTTP {e.code}). Confira se é uma chave "
                    f"da Point Forecast API, não de mapa ou webcams. {detalhe}"
                ) from e
            raise ErroConsulta(f"Erro da Windy (HTTP {e.code}): {detalhe}") from e
        except urllib.error.URLError as e:
            raise ErroConsulta(f"Não consegui falar com a Windy: {e.reason}") from e
    return buscar


@dataclass
class SerieModelo:
    """Previsão de um modelo para um ponto, já convertida para mm/h, km/h e °C."""
    modelo: str
    ts: list[datetime]               # fim de cada passo de 3 h (UTC)
    chuva_mm_h: list[Optional[float]]
    rajada_km_h: list[Optional[float]]
    temp_c: list[Optional[float]]

    def passo_para(self, quando: datetime) -> Optional[int]:
        """Índice do passo de 3 h que cobre `quando`.

        `past3hprecip` em ts[i] é a chuva acumulada entre ts[i] - 3 h e ts[i],
        então o passo certo é o primeiro ts >= quando.
        """
        for i, t in enumerate(self.ts):
            if t >= quando and t - timedelta(hours=PASSO_MODELO_H) <= quando:
                return i
        return None


def _converter(valores: list, unidade: Optional[str], tipo: str) -> list[Optional[float]]:
    u = (unidade or "").strip()
    def conv(v):
        if v is None:
            return None
        v = float(v)
        if tipo == "chuva":  # acumulado de 3 h -> mm/h
            mm = v * 1000 if u == "m" else v
            return mm / PASSO_MODELO_H
        if tipo == "rajada":
            return v * 3.6 if u in ("m*s-1", "m/s", "") else v
        if tipo == "temp":
            return v - 273.15 if u in ("K", "") else v
        return v
    return [conv(v) for v in valores]


def interpretar_resposta(modelo: str, resposta: dict) -> SerieModelo:
    unidades = resposta.get("units", {}) or {}
    ts = [datetime.fromtimestamp(t / 1000, tz=timezone.utc) for t in resposta.get("ts", [])]
    n = len(ts)
    def serie(chave: str, tipo: str) -> list[Optional[float]]:
        valores = resposta.get(chave)
        if valores is None:
            return [None] * n
        return _converter(valores, unidades.get(chave), tipo)
    return SerieModelo(
        modelo=modelo,
        ts=ts,
        chuva_mm_h=serie("past3hprecip-surface", "chuva"),
        rajada_km_h=serie("gust-surface", "rajada"),
        temp_c=serie("temp-surface", "temp"),
    )


def buscar_previsoes(cfg: dict, buscar: Buscador) -> tuple[dict, list[str]]:
    """Consulta todos os pontos em todos os modelos.

    Devolve ({nome_ponto: [SerieModelo, ...]}, avisos).
    """
    previsoes: dict[str, list[SerieModelo]] = {}
    avisos: list[str] = []
    for p in cfg["pontos"]:
        previsoes[p["nome"]] = []
        for modelo in cfg.get("modelos", ["gfs", "icon"]):
            corpo = {
                "lat": round(float(p["lat"]), 2),
                "lon": round(float(p["lon"]), 2),
                "model": modelo,
                "parameters": PARAMETROS,
                "levels": ["surface"],
            }
            resposta = buscar(corpo)
            if resposta is None:
                avisos.append(f"{modelo.upper()} não tem dados para {p['nome']}.")
                continue
            previsoes[p["nome"]].append(interpretar_resposta(modelo, resposta))
    return previsoes, avisos


# --------------------------------------------------------------------------
# Regra verde / amarelo / vermelho
# --------------------------------------------------------------------------

def classificar(chuva: Optional[float], rajada: Optional[float], limites: dict) -> str:
    if chuva is None and rajada is None:
        return "sem dados"
    chuva = chuva or 0.0
    rajada = rajada or 0.0
    if chuva >= limites["chuva_vermelha_mm_h"] or rajada >= limites["rajada_vermelha_km_h"]:
        return "vermelho"
    if chuva >= limites["chuva_amarela_mm_h"] or rajada >= limites["rajada_amarela_km_h"]:
        return "amarelo"
    return "verde"


def pior(cores: list[str]) -> str:
    validas = [c for c in cores if c in CORES]
    if not validas:
        return "sem dados"
    return max(validas, key=CORES.index)


@dataclass
class LeituraPonto:
    ponto: str
    passagem: datetime
    cor: str
    chuva_mm_h: Optional[float]      # pior valor entre os modelos
    rajada_km_h: Optional[float]
    temp_c: Optional[float]
    por_modelo: dict = field(default_factory=dict)


@dataclass
class AvaliacaoSaida:
    saida: datetime
    cor: str
    pontos: list[LeituraPonto]

    @property
    def chuva_total(self) -> float:
        return sum(p.chuva_mm_h or 0.0 for p in self.pontos)


def _max(valores):
    v = [x for x in valores if x is not None]
    return max(v) if v else None


def avaliar_saida(cfg: dict, previsoes: dict, sentido: str, saida: datetime) -> AvaliacaoSaida:
    limites = cfg["limites"]
    leituras = []
    for ponto, minutos in minutos_no_trajeto(cfg, sentido):
        passagem = saida + timedelta(minutes=minutos)
        por_modelo = {}
        for serie in previsoes.get(ponto["nome"], []):
            i = serie.passo_para(passagem)
            if i is None:
                continue
            chuva, rajada, temp = serie.chuva_mm_h[i], serie.rajada_km_h[i], serie.temp_c[i]
            por_modelo[serie.modelo] = {
                "chuva_mm_h": chuva, "rajada_km_h": rajada, "temp_c": temp,
                "cor": classificar(chuva, rajada, limites),
            }
        leituras.append(LeituraPonto(
            ponto=ponto["nome"],
            passagem=passagem,
            cor=pior([m["cor"] for m in por_modelo.values()]),
            chuva_mm_h=_max(m["chuva_mm_h"] for m in por_modelo.values()),
            rajada_km_h=_max(m["rajada_km_h"] for m in por_modelo.values()),
            temp_c=_max(m["temp_c"] for m in por_modelo.values()),
            por_modelo=por_modelo,
        ))
    return AvaliacaoSaida(saida=saida, cor=pior([l.cor for l in leituras]), pontos=leituras)


def melhor_janela(cfg: dict, previsoes: dict, sentido: str, inicio: datetime,
                  fim: datetime, referencia: datetime) -> Optional[AvaliacaoSaida]:
    """Testa saídas de `passo_minutos` em `passo_minutos` e escolhe a mais segura.

    Critério: menor cor; empate, menos chuva somada nos pontos; empate, a mais
    perto do horário que você queria sair (`referencia`); empate, a mais cedo.
    """
    passo = timedelta(minutes=int(cfg.get("janela", {}).get("passo_minutos", 30)))
    candidatas = []
    t = inicio
    while t <= fim:
        av = avaliar_saida(cfg, previsoes, sentido, t)
        if av.cor in CORES:
            candidatas.append(av)
        t += passo
    if not candidatas:
        return None
    return min(candidatas, key=lambda a: (
        CORES.index(a.cor), round(a.chuva_total, 1), abs(a.saida - referencia), a.saida))


# --------------------------------------------------------------------------
# Link do Windy
# --------------------------------------------------------------------------

def link_windy(cfg: dict) -> str:
    pontos = cfg["pontos"]
    lat = sum(p["lat"] for p in pontos) / len(pontos)
    lon = sum(p["lon"] for p in pontos) / len(pontos)
    mapa = cfg.get("mapa", {})
    camada = mapa.get("camada", "radar")
    zoom = int(mapa.get("zoom", 11))
    return f"https://www.windy.com/?{camada},{lat:.3f},{lon:.3f},{zoom}"


# --------------------------------------------------------------------------
# Saída para o usuário
# --------------------------------------------------------------------------

def _fmt(v: Optional[float], unidade: str, casas: int = 1) -> str:
    return "—" if v is None else f"{v:.{casas}f} {unidade}"


def montar_resultado(cfg: dict, previsoes: dict, avisos: list[str], sentido: str,
                     saida: datetime, ate: datetime, agora: datetime) -> dict:
    planejada = avaliar_saida(cfg, previsoes, sentido, saida)
    # A janela vai do começo do dia (ou de agora, se for hoje) até `ate`.
    inicio_janela = max(agora, saida.replace(hour=0, minute=0, second=0, microsecond=0))
    # alinhar o início da janela ao passo (ex.: 17:42 -> 18:00 com passo de 30 min)
    passo = int(cfg.get("janela", {}).get("passo_minutos", 30))
    resto = inicio_janela.minute % passo
    if resto or inicio_janela.second or inicio_janela.microsecond:
        inicio_janela = (inicio_janela.replace(second=0, microsecond=0)
                         + timedelta(minutes=passo - resto))
    melhor = melhor_janela(cfg, previsoes, sentido, inicio_janela, ate, saida)
    return {
        "rota": cfg.get("nome", ""),
        "sentido": sentido,
        "saida_planejada": planejada,
        "melhor_saida": melhor,
        "link_windy": link_windy(cfg),
        "avisos": avisos,
    }


def texto_resultado(res: dict, fuso: ZoneInfo) -> str:
    p: AvaliacaoSaida = res["saida_planejada"]
    m: Optional[AvaliacaoSaida] = res["melhor_saida"]
    hora = lambda d: d.astimezone(fuso).strftime("%H:%M")
    sentido = "Campo Limpo → Centro" if res["sentido"] == "ida" else "Centro → Campo Limpo"
    linhas = [
        f"{EMOJI.get(p.cor, '')} Veredito para sair às {hora(p.saida)} ({sentido}): {p.cor.upper()}",
        "",
    ]
    for l in p.pontos:
        modelos = ", ".join(
            f"{k.upper()} {_fmt(v['chuva_mm_h'], 'mm/h')}" for k, v in l.por_modelo.items()
        ) or "sem dados"
        linhas.append(
            f"  {EMOJI.get(l.cor, '')} {hora(l.passagem)}  {l.ponto}: chuva {_fmt(l.chuva_mm_h, 'mm/h')}, "
            f"rajada {_fmt(l.rajada_km_h, 'km/h', 0)}, {_fmt(l.temp_c, '°C', 0)}  [{modelos}]"
        )
    linhas.append("")
    if m is None:
        linhas.append("Melhor horário: sem dados suficientes na janela pedida.")
    elif m.cor == "vermelho":
        linhas.append("Melhor horário: nenhuma saída na janela fica fora do vermelho hoje.")
    elif p.cor in CORES and CORES.index(m.cor) >= CORES.index(p.cor):
        linhas.append(f"Melhor horário: o seu ({hora(p.saida)}) já está entre os mais seguros.")
    else:
        linhas.append(f"Melhor horário: sair às {hora(m.saida)} ({m.cor}).")
    linhas.append(f"Radar da rota no Windy: {res['link_windy']}")
    for a in res["avisos"]:
        linhas.append(f"Aviso: {a}")
    linhas.append("Obs.: a Point Forecast vem em passos de 3 h; para a próxima 1–2 h, confira o radar.")
    return "\n".join(linhas)


def _avaliacao_json(a: Optional[AvaliacaoSaida], fuso: ZoneInfo) -> Optional[dict]:
    if a is None:
        return None
    return {
        "saida": a.saida.astimezone(fuso).isoformat(),
        "cor": a.cor,
        "pontos": [
            {
                "ponto": l.ponto,
                "passagem": l.passagem.astimezone(fuso).isoformat(),
                "cor": l.cor,
                "chuva_mm_h": l.chuva_mm_h,
                "rajada_km_h": l.rajada_km_h,
                "temp_c": l.temp_c,
                "por_modelo": l.por_modelo,
            }
            for l in a.pontos
        ],
    }


def json_resultado(res: dict, fuso: ZoneInfo) -> dict:
    return {
        "rota": res["rota"],
        "sentido": res["sentido"],
        "saida_planejada": _avaliacao_json(res["saida_planejada"], fuso),
        "melhor_saida": _avaliacao_json(res["melhor_saida"], fuso),
        "link_windy": res["link_windy"],
        "avisos": res["avisos"],
    }


# --------------------------------------------------------------------------
# Linha de comando
# --------------------------------------------------------------------------

def _hora(texto: str) -> time:
    try:
        h, m = texto.split(":")
        return time(int(h), int(m))
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"horário inválido: {texto!r} (use HH:MM)") from e


def main(argv: Optional[list[str]] = None, buscar: Optional[Buscador] = None,
         agora: Optional[datetime] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Vai chover na rota de bike? Consulta a Windy Point Forecast API.")
    parser.add_argument("--sentido", choices=["ida", "volta"], default="volta",
                        help="ida = Campo Limpo → Centro; volta = Centro → Campo Limpo (padrão)")
    parser.add_argument("--saida", type=_hora, required=True, help="horário de saída, HH:MM")
    parser.add_argument("--data", type=date.fromisoformat, help="AAAA-MM-DD (padrão: hoje)")
    parser.add_argument("--ate", type=_hora, help="último horário de saída a testar (padrão: rota.json)")
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("rota.json"))
    parser.add_argument("--json", action="store_true", help="imprime o resultado em JSON")
    parser.add_argument("--salvar", type=Path,
                        help="acrescenta o resultado (JSON) neste arquivo .jsonl para comparar depois")
    args = parser.parse_args(argv)

    try:
        cfg = carregar_config(args.config)
        fuso = ZoneInfo(cfg.get("fuso_horario", "America/Sao_Paulo"))
        agora = (agora or datetime.now(timezone.utc)).astimezone(fuso)
        dia = args.data or agora.date()
        saida = datetime.combine(dia, args.saida, tzinfo=fuso)
        ultimo = args.ate or _hora(cfg.get("janela", {}).get("ultimo_horario", "22:00"))
        ate = datetime.combine(dia, ultimo, tzinfo=fuso)

        if buscar is None:
            chave = os.environ.get(ENV_KEY, "").strip()
            if not chave:
                raise ErroConsulta(
                    f"Defina a variável de ambiente {ENV_KEY} com a sua chave da Point Forecast API.")
            buscar = buscador_http(chave)

        previsoes, avisos = buscar_previsoes(cfg, buscar)
        res = montar_resultado(cfg, previsoes, avisos, args.sentido, saida, ate, agora)
    except ErroConsulta as e:
        print(f"Erro: {e}", file=sys.stderr)
        return 2

    dados = json_resultado(res, fuso)
    if args.salvar:
        registro = {"consultado_em": agora.isoformat(), **dados}
        with open(args.salvar, "a", encoding="utf-8") as f:
            f.write(json.dumps(registro, ensure_ascii=False) + "\n")
    if args.json:
        print(json.dumps(dados, ensure_ascii=False, indent=2))
    else:
        print(texto_resultado(res, fuso))
    return 0


if __name__ == "__main__":
    sys.exit(main())
