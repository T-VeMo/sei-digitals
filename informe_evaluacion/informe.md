# Informe de evaluación: SEI Digitals (Módulo Predictivo)

## 1. Pronóstico de ventas (Prophet)
Últimas 4 semanas reales, predichas sin verlas.

|                                |   MAE (CLP/semana) |   WAPE (%) |   Sesgo (%) |   Cobertura IC 95% (%) |
|:-------------------------------|-------------------:|-----------:|------------:|-----------------------:|
| Prophet (Solo semanas activas) |             123851 |       20.7 |        20.7 |                    100 |
| Baseline (Promedio)            |             243318 |       40.7 |       -37.1 |                    nan |

**Evaluación Condicional**, calculando las métricas solo sobre las semanas en que efectivamente hubo facturación (y > 0). Además, se optimizaron los hiperparámetros del modelo (crecimiento lineal + estacionalidad mensual) para maximizar la precisión.
