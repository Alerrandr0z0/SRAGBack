# Previsão de casos de SRAG

Previsão semanal de casos (1 a 4 semanas à frente) com validação *walk-forward*.
Código: `src/srag/data/analytics/forecast.py` · API: `GET /analytics/forecast` ·
validação com dados reais: `scripts/forecast_eval.py`.

## Série

Casos por semana epidemiológica (domingo a sábado, pela data dos primeiros sintomas), sem
buracos (semana sem caso = 0). As 2 últimas semanas são descartadas: o atraso de notificação
as deixa incompletas e o modelo aprenderia uma queda que não existe. São exigidas pelo menos
104 semanas (2 anos) para validar com sazonalidade. O filtro de ano não recorta a série.

## Modelos

| Modelo | O que faz |
|---|---|
| Última semana (`naive`) | Repete a última semana. É o piso: todo modelo precisa vencê-lo. |
| Mesma semana do ano anterior | Repete o valor de 52 semanas antes. |
| Média das últimas 4 semanas | Suaviza o ruído semanal. |
| Ridge | Regressão linear regularizada sobre os atributos abaixo. |
| Random Forest | 100–300 árvores; capta relações não lineares e ondas epidêmicas. |
| Gradient Boosting | `HistGradientBoostingRegressor`, raso (profundidade 3). |

Atributos (todos calculados só com o que era conhecido na semana de origem): os 8 últimos
valores semanais, médias móveis de 4, 8 e 13 semanas, variação em relação a 4 semanas atrás,
seno e cosseno da semana epidemiológica prevista e a média da mesma semana um ano antes.
O alvo é `log1p(casos)`, o que estabiliza a variância das ondas epidêmicas.
Um modelo por horizonte (estratégia direta), sem propagar o próprio erro.

## Validação

*Walk-forward* com janela expansiva: a partir da semana 78, para cada semana de origem o
modelo é treinado só com alvos já conhecidos naquela data e prevê o horizonte pedido;
re-treina a cada 4 semanas. Nunca usa o futuro (há um teste que altera as semanas
seguintes e confirma que a previsão não muda).

Métricas fora da amostra, por modelo e horizonte:

- **MAE / RMSE**: erro médio em casos por semana.
- **WAPE**: erro absoluto total / casos totais (erro relativo, comparável entre agentes).
- **Ganho vs. última semana**: `1 - MAE / MAE(naive)`. Acima de 0 vence o piso; perto de 0 ou
  negativo, o modelo não agrega.
- **Cobertura 80%**: fração dos casos reais dentro do intervalo de 80%. O intervalo vem dos
  quantis 10–90% dos resíduos (em log) das previsões anteriores; o ideal é perto de 80%.

O modelo usado na previsão é o de menor MAE médio. Se um baseline ganhar, ele é o escolhido:
é o resultado honesto para séries curtas ou muito ruidosas.

## Limitações

- Usa só o histórico de casos. O Arboviroses usa chuva, umidade e temperatura; para o SRAG
  (respiratório) esses dados não estão na base. Adicioná-los exige uma fonte (ex.: INMET).
- Anos atípicos (COVID-19 em 2020–2021) entram no treino e podem distorcer o aprendizado.
- Com poucos casos por semana (recortes por agente ou bairro) o ruído domina e os baselines
  costumam ser difíceis de vencer.
- O `/analytics/forecast` treina vários modelos: leva alguns segundos na primeira chamada e
  fica em cache por 30 minutos.
