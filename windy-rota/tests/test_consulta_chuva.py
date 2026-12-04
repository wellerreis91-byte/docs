"""Testes com respostas simuladas da Windy Point Forecast API (sem rede)."""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import consulta_chuva as cc  # noqa: E402

CONFIG = Path(__file__).resolve().parent.parent / "rota.json"
SP = cc.ZoneInfo("America/Sao_Paulo")

# 4/12/2026: São Paulo está em UTC-3 (sem horário de verão).
# Passos de 3 h terminando em 15, 18, 21, 00 e 03 UTC
# = 12h, 15h, 18h, 21h e 0h no horário local.
TS_UTC = [datetime(2026, 12, 4, h, tzinfo=timezone.utc) for h in (15, 18, 21)] + [
    datetime(2026, 12, 5, h, tzinfo=timezone.utc) for h in (0, 3)
]
AGORA = datetime(2026, 12, 4, 12, 0, tzinfo=SP)


def resposta(chuva_mm_3h, rajada_ms=None, temp_k=None):
    """Monta uma resposta no formato da API (chuva em metros, como a Windy envia)."""
    n = len(TS_UTC)
    return {
        "ts": [int(t.timestamp() * 1000) for t in TS_UTC],
        "units": {
            "past3hprecip-surface": "m",
            "gust-surface": "m*s-1",
            "temp-surface": "K",
        },
        "past3hprecip-surface": [v / 1000 for v in chuva_mm_3h],
        "gust-surface": rajada_ms or [3.0] * n,
        "temp-surface": temp_k or [295.15] * n,
    }


def buscador_simulado(por_ponto_modelo, padrao=None):
    """Devolve um buscador que responde conforme (lat, lon, modelo)."""
    chamadas = []

    def buscar(corpo):
        chamadas.append(corpo)
        chave = (corpo["lat"], corpo["lon"], corpo["model"])
        if chave in por_ponto_modelo:
            return por_ponto_modelo[chave]
        return padrao

    buscar.chamadas = chamadas
    return buscar


SECO = resposta([0, 0, 0, 0, 0])
# Pancada forte só entre 18h e 21h (local), no passo que termina às 00 UTC.
PANCADA_18_21 = resposta([0, 0, 0, 15, 0])  # 15 mm em 3 h = 5 mm/h


def rodar(argv, buscar):
    saida, erro = io.StringIO(), io.StringIO()
    with redirect_stdout(saida), redirect_stderr(erro):
        codigo = cc.main(argv, buscar=buscar, agora=AGORA)
    return codigo, saida.getvalue(), erro.getvalue()


class TestRegra(unittest.TestCase):
    limites = {"chuva_amarela_mm_h": 0.2, "chuva_vermelha_mm_h": 2.5,
               "rajada_amarela_km_h": 30, "rajada_vermelha_km_h": 45}

    def test_cores(self):
        self.assertEqual(cc.classificar(0.0, 10, self.limites), "verde")
        self.assertEqual(cc.classificar(0.5, 10, self.limites), "amarelo")
        self.assertEqual(cc.classificar(3.0, 10, self.limites), "vermelho")
        self.assertEqual(cc.classificar(0.0, 32, self.limites), "amarelo")
        self.assertEqual(cc.classificar(0.0, 50, self.limites), "vermelho")
        self.assertEqual(cc.classificar(None, None, self.limites), "sem dados")

    def test_limite_exato_conta(self):
        self.assertEqual(cc.classificar(2.5, 0, self.limites), "vermelho")

    def test_pior(self):
        self.assertEqual(cc.pior(["verde", "amarelo", "verde"]), "amarelo")
        self.assertEqual(cc.pior(["sem dados"]), "sem dados")


class TestConversao(unittest.TestCase):
    def test_unidades(self):
        serie = cc.interpretar_resposta("gfs", resposta([6, 0, 0, 0, 0], rajada_ms=[10] * 5,
                                                         temp_k=[300.15] * 5))
        self.assertAlmostEqual(serie.chuva_mm_h[0], 2.0)  # 6 mm em 3 h
        self.assertAlmostEqual(serie.rajada_km_h[0], 36.0)
        self.assertAlmostEqual(serie.temp_c[0], 27.0)

    def test_valor_nulo(self):
        r = resposta([0, 0, 0, 0, 0])
        r["past3hprecip-surface"][1] = None
        serie = cc.interpretar_resposta("icon", r)
        self.assertIsNone(serie.chuva_mm_h[1])

    def test_passo_que_cobre_o_horario(self):
        serie = cc.interpretar_resposta("gfs", SECO)
        # 18h30 local = 21h30 UTC -> passo que termina 00 UTC (índice 3)
        self.assertEqual(serie.passo_para(datetime(2026, 12, 4, 18, 30, tzinfo=SP)), 3)
        # 18h00 em ponto pertence ao passo 15h-18h (índice 2)
        self.assertEqual(serie.passo_para(datetime(2026, 12, 4, 18, 0, tzinfo=SP)), 2)
        # fora da previsão
        self.assertIsNone(serie.passo_para(datetime(2026, 12, 6, 12, 0, tzinfo=SP)))


class TestRota(unittest.TestCase):
    def setUp(self):
        self.cfg = cc.carregar_config(CONFIG)

    def test_volta_comeca_no_centro(self):
        trajeto = cc.minutos_no_trajeto(self.cfg, "volta")
        self.assertTrue(trajeto[0][0]["nome"].startswith("Centro"))
        self.assertEqual(trajeto[0][1], 0)
        self.assertEqual(trajeto[-1][0]["nome"], "Campo Limpo")
        self.assertEqual(trajeto[-1][1], 50)

    def test_ida_comeca_no_campo_limpo(self):
        trajeto = cc.minutos_no_trajeto(self.cfg, "ida")
        self.assertEqual(trajeto[0][0]["nome"], "Campo Limpo")
        self.assertEqual(trajeto[0][1], 0)

    def test_link_windy_no_radar(self):
        link = cc.link_windy(self.cfg)
        self.assertTrue(link.startswith("https://www.windy.com/?radar,-23."))
        self.assertTrue(link.endswith(",11"))

    def test_corpo_da_requisicao(self):
        buscar = buscador_simulado({}, padrao=SECO)
        cc.buscar_previsoes(self.cfg, buscar)
        self.assertEqual(len(buscar.chamadas), 5 * 2)  # 5 pontos x GFS e ICON
        corpo = buscar.chamadas[0]
        self.assertEqual(corpo["parameters"], ["precip", "windGust", "temp"])
        self.assertEqual(corpo["levels"], ["surface"])
        self.assertEqual({c["model"] for c in buscar.chamadas}, {"gfs", "icon"})
        self.assertNotIn("key", corpo)  # a chave só entra no buscador HTTP


class TestConsultaCompleta(unittest.TestCase):
    def setUp(self):
        cfg = cc.carregar_config(CONFIG)
        campo_limpo = next(p for p in cfg["pontos"] if p["nome"] == "Campo Limpo")
        self.cl = (round(campo_limpo["lat"], 2), round(campo_limpo["lon"], 2))

    def test_dia_seco_fica_verde(self):
        codigo, out, _ = rodar(["--saida", "18:00", "--json"], buscador_simulado({}, padrao=SECO))
        self.assertEqual(codigo, 0)
        dados = json.loads(out)
        self.assertEqual(dados["saida_planejada"]["cor"], "verde")
        self.assertEqual(dados["melhor_saida"]["saida"], "2026-12-04T18:00:00-03:00")

    def test_pancada_no_fim_da_volta(self):
        # GFS prevê pancada no Campo Limpo das 18h às 21h; ICON seco.
        buscar = buscador_simulado({(*self.cl, "gfs"): PANCADA_18_21}, padrao=SECO)
        codigo, out, _ = rodar(["--saida", "18:00", "--json"], buscar)
        self.assertEqual(codigo, 0)
        dados = json.loads(out)
        planejada = dados["saida_planejada"]
        self.assertEqual(planejada["cor"], "vermelho")
        ultimo = planejada["pontos"][-1]
        self.assertEqual(ultimo["ponto"], "Campo Limpo")
        self.assertAlmostEqual(ultimo["chuva_mm_h"], 5.0)
        self.assertEqual(ultimo["por_modelo"]["icon"]["cor"], "verde")
        # Saindo às 17h você passa no Campo Limpo às 17h50, antes da pancada.
        self.assertEqual(dados["melhor_saida"]["saida"], "2026-12-04T17:00:00-03:00")
        self.assertEqual(dados["melhor_saida"]["cor"], "verde")

    def test_texto_em_portugues(self):
        buscar = buscador_simulado({(*self.cl, "gfs"): PANCADA_18_21}, padrao=SECO)
        codigo, out, _ = rodar(["--saida", "18:00"], buscar)
        self.assertEqual(codigo, 0)
        self.assertIn("VERMELHO", out)
        self.assertIn("Melhor horário: sair às 17:00", out)
        self.assertIn("https://www.windy.com/?radar,", out)

    def test_modelo_sem_dados_vira_aviso(self):
        icon_vazio = {}
        cfg = cc.carregar_config(CONFIG)
        for p in cfg["pontos"]:
            icon_vazio[(round(p["lat"], 2), round(p["lon"], 2), "icon")] = None
        buscar = buscador_simulado(icon_vazio, padrao=SECO)
        # buscador_simulado devolve `padrao` quando a chave não existe; aqui ela existe com None
        codigo, out, _ = rodar(["--saida", "18:00", "--json"], buscar)
        self.assertEqual(codigo, 0)
        dados = json.loads(out)
        self.assertEqual(dados["saida_planejada"]["cor"], "verde")
        self.assertTrue(any("ICON" in a for a in dados["avisos"]))

    def test_salvar_historico(self):
        with tempfile.TemporaryDirectory() as d:
            arquivo = Path(d) / "historico.jsonl"
            for _ in range(2):
                rodar(["--saida", "18:00", "--salvar", str(arquivo)],
                      buscador_simulado({}, padrao=SECO))
            linhas = arquivo.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(linhas), 2)
            self.assertIn("consultado_em", json.loads(linhas[0]))

    def test_sem_chave(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            codigo, _, err = rodar(["--saida", "18:00"], None)
        self.assertEqual(codigo, 2)
        self.assertIn(cc.ENV_KEY, err)


class TestBuscadorHttp(unittest.TestCase):
    def test_envia_chave_e_trata_204(self):
        enviado = {}

        class Resp:
            status = 204

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def falso_urlopen(req, timeout):
            enviado.update(json.loads(req.data))
            return Resp()

        with mock.patch.object(cc.urllib.request, "urlopen", falso_urlopen):
            r = cc.buscador_http("chave-teste")({"lat": -23.5, "lon": -46.6, "model": "gfs"})
        self.assertIsNone(r)
        self.assertEqual(enviado["key"], "chave-teste")


if __name__ == "__main__":
    unittest.main()
