# Referencias externas del 21-dic (RadSat y Sigma) contra GLM original

Reconstrucción con `scripts/glm_incident_replay.py`. Centro: Rosario, Colonia (−34,312; −57,351). Horas en Uruguay.
Solo se guardan los resúmenes: los CSV completos se regeneran con el comando de cada sección.

## RadSat, push «Rayo a tierra a menos de 10 km», recibido ~20:55

`python3 scripts/glm_incident_replay.py 2026-12-21T23:25Z 2026-12-22T00:25Z salida/`

**Cobertura:** 179 de 180 escenas, 1 hueco de 20 s (20:49:00).

| Ventana | Destellos ≤150 km | ≤50 | ≤25 | ≤10 | Mínimo |
|---|---|---|---|---|---|
| 20:25 | 64 | 1 | 0 | 0 | 43,5 km |
| 20:35 | 205 | 1 | 1 | 0 | 14,0 km |
| 20:45 | 195 | 0 | 0 | 0 | 81,1 km |
| 20:50 | 294 | 0 | 0 | 0 | 107,2 km |
| 20:55 | 324 | 0 | 0 | 0 | 108,8 km |
| 21:00 | 328 | 0 | 0 | 0 | 77,2 km |
| 21:20 | 428 | 1 | 1 | 0 | 18,8 km |

**Resultado**
- Entre las 20:40 y las 21:15, GLM no detectó **ningún destello a ≤50 km de Rosario, Colonia**. A las 20:50–20:58 la actividad estaba a ≥107 km.
- Coincide con lo publicado por producción a las 21:01 (0 a ≤50 km, mínimo 77,2 km).

**Interpretación posible** (sin verificar)
- La ubicación del celular no estaba en Rosario; RadSat avisa según la ubicación del dispositivo.
- O la fuente de RadSat, que clasifica rayos a tierra con una red distinta, detectó algo que GLM no registró a esa distancia.

No se puede validar sin las coordenadas del aviso.

**Prototipo, cada 60 s:**
- 20:28 prealerta (43 km);
- **20:38 alerta (14 km)**;
- 21:15 cierre;
- 21:19 prealerta;
- 21:23 alerta (19 km).

## Sigma Meteorologia, imagen GOES-19 de las 23:30 con capa de actividad eléctrica

`python3 scripts/glm_incident_replay.py 2026-12-22T01:55Z 2026-12-22T03:05Z salida/`

**Cobertura:** 208 de 210 escenas, 1 ilegible y 3 huecos de 20 s.

| Ventana | Destellos ≤150 km | ≤50 | ≤25 | ≤10 | Mínimo |
|---|---|---|---|---|---|
| 22:55 | 375 | 24 | 13 | 0 | 18,1 km |
| 23:15 | 472 | 7 | 1 | 0 | 17,3 km |
| 23:25 | 348 | 34 | 0 | 0 | 37,3 km |
| 23:30 | 284 | 17 | 0 | 0 | 29,8 km |
| 23:45 | 170 | 2 | 0 | 0 | 43,6 km |
| 00:00 | 12 | 0 | 0 | 0 | 103,6 km |

**Resultado**
- A las 23:25–23:35 había actividad a ~30–37 km de Rosario, Colonia. Lo más cercano fue 17,3 km, a las 23:15.
- Coincide con producción a las 23:20 (18 a ≤50 km, mínimo 17,3 km).
- El contador de 5.603 en 5 min de Sigma corresponde a toda su área de mapa y no es comparable.

**Prototipo, cada 60 s:**
- 22:56 prealerta (27 km);
- 22:57 alerta (18 km).
