# 25-dic de noche (18:00–21:30 hora de Uruguay): tormenta encima de Rosario

`python3 scripts/glm_incident_replay.py 2026-12-25T21:00Z 2026-12-26T00:30Z salida/`

**Cobertura:** 630 de 630 escenas, sin huecos ni ilegibles.

**Volumen:** 27.781 destellos a ≤150 km; aquí solo se guardan los 3.079 a ≤50 km (`flashes_50km.csv`). Las simulaciones con ese archivo son idénticas a las del archivo completo; la política solo usa ≤50 km.

| | Hora (UY) | Distancia | Disponible en NOAA |
|---|---|---|---|
| Primer destello ≤50 km | 18:04:55 | 48,8 km | 18:05:07 |
| Primer destello ≤25 km | 18:35:13 | 21,8 km | 18:35:36 |
| Primer destello ≤10 km | **19:22:11** | 5,6 km | 19:22:31 |
| Mínimo | 20:20–20:30 | **0,96 km** | |

En total hubo 192 destellos a ≤10 km. Lo más intenso fue de 20:10 a 20:40.

**Qué mostró el sitio**
- 18:20: 3 destellos a ≤50 km, mínimo 48,8 km.
- 19:10: 10 a ≤50 km, mínimo 34,2 km.
- **20:40:** 333 a ≤50 km, mínimo 1,8 km.
- 22:02: 0 a ≤50 km, mínimo 51,1 km.

Los destellos a ≤10 km de las 19:20–19:30, con un mínimo de 3,0 km, **nunca aparecieron**. La actividad a ≤10 km de las 20:10–20:40 apareció recién a las 20:40, **78 min** después del primer destello a ≤10 km.

**Prototipo** (política del PR #11 `238feff`):

| Cadencia | Prealerta | Alerta | Alerta inmediata | Reavisos |
|---|---|---|---|---|
| Cada 60 s | 18:06 (49 km) | 18:36 (22 km) | **19:23** (6 km) | alerta 19:15; inmediata 20:12 y 21:05 |
| Cada 300 s | 18:10 | 18:40 | 19:25 | alerta 19:15; inmediata 20:15 |

Los reavisos ocurren porque, tras 15 min por debajo del último nivel avisado, la tormenta volvió a acercarse.
