# Consulta de chuva na rota de bike

Script da Fase 2 do projeto Windy + Claude. Ele responde "vai chover no meu caminho?" para o trajeto Campo Limpo ↔ Centro (Rua da Cantareira, 361), usando a [Windy Point Forecast API](https://api.windy.com/point-forecast/docs).

Para cada ponto da rota, o script pergunta à Windy a chuva, as rajadas de vento e a temperatura nos modelos GFS e ICON. Depois cruza os pontos com o horário em que você passa por cada um e devolve:

- o veredito da sua saída: 🟢 verde, 🟡 amarelo ou 🔴 vermelho;
- o melhor horário de saída no dia;
- o link do Windy aberto no radar da rota.

## O que você precisa

- Python 3.9 ou mais novo. Não há dependências para instalar.
- Uma chave da **Point Forecast API**. Chaves de mapa ou de webcams não funcionam aqui.

Crie a chave em [api.windy.com/keys](https://api.windy.com/keys). A chave de teste é gratuita, mas devolve dados embaralhados de propósito: serve para montar e testar o fluxo, não para decidir se você vai sair. Para dados reais, assine o plano profissional.

## Como usar

Guarde a chave numa variável de ambiente:

```bash
export WINDY_POINT_FORECAST_KEY="sua-chave"
```

Pergunte pela volta das 18h (Centro → Campo Limpo):

```bash
python3 windy-rota/consulta_chuva.py --saida 18:00
```

Exemplo de resposta:

```text
🔴 Veredito para sair às 18:00 (Centro → Campo Limpo): VERMELHO

  🟢 18:00  Centro (Rua da Cantareira, 361): chuva 0.0 mm/h, rajada 11 km/h, 22 °C  [GFS 0.0 mm/h, ICON 0.0 mm/h]
  🟢 18:15  Paulista: chuva 0.0 mm/h, rajada 11 km/h, 22 °C  [GFS 0.0 mm/h, ICON 0.0 mm/h]
  🟢 18:28  Marginal Pinheiros: chuva 0.0 mm/h, rajada 11 km/h, 22 °C  [GFS 0.0 mm/h, ICON 0.0 mm/h]
  🟢 18:38  Meio do caminho (Morumbi): chuva 0.0 mm/h, rajada 11 km/h, 22 °C  [GFS 0.0 mm/h, ICON 0.0 mm/h]
  🔴 18:50  Campo Limpo: chuva 5.0 mm/h, rajada 11 km/h, 22 °C  [GFS 5.0 mm/h, ICON 0.0 mm/h]

Melhor horário: sair às 17:00 (verde).
Radar da rota no Windy: https://www.windy.com/?radar,-23.587,-46.694,11
Obs.: a Point Forecast vem em passos de 3 h; para a próxima 1–2 h, confira o radar.
```

Os números acima são de um teste simulado, não de uma previsão real.

### Opções

| Opção | O que faz |
| --- | --- |
| `--saida HH:MM` | Horário em que você pretende sair. Obrigatória. |
| `--sentido ida\|volta` | `ida` é Campo Limpo → Centro; `volta` é Centro → Campo Limpo. Padrão: `volta`. |
| `--data AAAA-MM-DD` | Dia da viagem. Padrão: hoje. |
| `--ate HH:MM` | Último horário de saída a testar na busca do melhor horário. Padrão: `janela.ultimo_horario` do `rota.json`. |
| `--json` | Imprime o resultado em JSON, para outro programa (ou a IA) ler. |
| `--salvar arquivo.jsonl` | Acrescenta cada resposta no arquivo, para comparar depois com o que de fato aconteceu. |
| `--config caminho.json` | Usa outro arquivo de rota. Padrão: `rota.json` ao lado do script. |

## Como o veredito é calculado

1. A rota é uma lista de pontos fixos em `rota.json`. Cada ponto diz quantos minutos depois do Campo Limpo você passa por ele. Na volta, a ordem é invertida.
2. Para cada ponto e cada modelo, o script faz um POST em `https://api.windy.com/api/point-forecast/v2` pedindo `precip`, `windGust` e `temp`.
3. A Windy devolve a chuva acumulada nas últimas 3 h. O script converte para mm/h (divide por 3), as rajadas para km/h e a temperatura para °C, lendo as unidades que vêm na própria resposta.
4. Para o horário em que você passa em cada ponto, o script pega o passo de 3 h que cobre esse horário e aplica a regra:
   - 🔴 **vermelho**: chuva ≥ `chuva_vermelha_mm_h` ou rajada ≥ `rajada_vermelha_km_h`;
   - 🟡 **amarelo**: chuva ≥ `chuva_amarela_mm_h` ou rajada ≥ `rajada_amarela_km_h`;
   - 🟢 **verde**: abaixo disso.
5. Entre GFS e ICON vale o pior dos dois, e o veredito da viagem é o pior ponto da rota. É uma escolha conservadora: se um modelo prevê chuva, você fica sabendo.
6. Para o melhor horário, o script testa saídas a cada `janela.passo_minutos` (30 min por padrão), de agora até `ultimo_horario`. Ganha a de melhor cor; no empate, a com menos chuva; no empate, a mais perto do horário que você pediu.

## Como ajustar

Tudo fica em `rota.json`:

- **`pontos`**: as coordenadas são aproximadas. Troque pelos pontos exatos do seu caminho e ajuste `minutos_desde_campo_limpo` ao seu tempo real de bike.
- **`limites`**: os valores iniciais são um ponto de partida. 0,2 mm/h já é garoa; 2,5 mm/h é chuva moderada que molha de verdade. Mude conforme o que você aguenta pedalar.
- **`modelos`**: `gfs` e `icon` são globais e cobrem São Paulo. O `iconEu` cobre só a Europa, e o ECMWF não está na Point Forecast por licença.
- **`mapa`**: camada e zoom do link do Windy.

## Testes

Os testes usam respostas simuladas da API e não precisam de rede nem de chave:

```bash
cd windy-rota
python3 -m unittest discover -s tests -v
```

## Limitações

- A Point Forecast vem em passos de 3 h. Ela não distingue uma pancada às 18h de outra às 19h30. Para a próxima 1–2 h, abra o link do radar.
- A API só devolve a previsão mais recente, sem histórico. Use `--salvar` para guardar as respostas e medir o acerto depois.
- A chave de teste devolve dados embaralhados. Com ela, o veredito não vale para decidir a saída.
