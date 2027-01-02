# 25-dic: aviso de RadSat a las 16:05 contra GLM original

Reconstrucción con `scripts/glm_incident_replay.py`, de 14:50 a 16:35 hora de Uruguay (17:50–19:35 UTC). Centro: Rosario, Colonia (−34,312; −57,351).

**Cobertura:** 315 de 315 escenas, sin huecos ni ilegibles.

**Aviso de RadSat:** «rayo a tierra a menos de 10 km», recibido a las 16:05. No se conoce la ubicación del dispositivo.

| Ventana (UY) | Destellos ≤150 km | ≤50 | ≤25 | ≤10 | Mínimo |
|---|---|---|---|---|---|
| 15:15 | 303 | 0 | 0 | 0 | 52,4 km |
| 15:20 | 344 | 1 | 0 | 0 | 48,7 km |
| 15:25 | 394 | 6 | 1 | 0 | 19,6 km |
| 15:40 | 441 | 24 | 4 | 1 | 9,3 km |
| 15:55 | 333 | 18 | 18 | 8 | 6,3 km |
| 16:00 | 347 | 23 | 21 | 3 | 5,8 km |
| **16:05** | 416 | 15 | 12 | 4 | **2,5 km** |
| 16:10 | 472 | 11 | 2 | 1 | 3,0 km |
| 16:15 | 407 | 14 | 4 | 1 | 8,2 km |
| 16:20 | 350 | 2 | 0 | 0 | 45,8 km |

Tabla completa en `linea_de_tiempo_5min.csv`.

**Primeros cruces y disponibilidad en NOAA:**
- ≤50 km: 15:21:28, disponible 15:21:47;
- ≤25 km: 15:25:15, disponible 15:25:35;
- ≤10 km: 15:44:49, disponible 15:45:12.

**Resultado**
- **GLM sí registró actividad a menos de 10 km de Rosario, Colonia, a la hora del aviso de RadSat.** Entre las 15:55 y las 16:20 hubo 17 destellos a ≤10 km, con un mínimo de 2,5 km. El total de destellos a ≤10 km en todo el período fue 19.
- Coincide en hora y distancia con el aviso. Que fuera para Rosario sigue sin confirmar, porque no se conoce la ubicación del dispositivo.
- **El sitio no lo mostró.** Producción publicó a las 15:20 (0 a ≤50 km, mínimo 52,4) y recién a las 16:50 (0 a ≤50 km, mínimo 55,7). Todo el paso de la tormenta, de 15:21 a 16:30, quedó entre las dos actualizaciones.

**Prototipo** (política del PR #11 `238feff`):

| Cadencia | Prealerta | Alerta | Alerta inmediata |
|---|---|---|---|
| Cada 60 s | 15:22 (49 km) | 15:26 (20 km) | 15:46 (9 km) |
| Cada 300 s | 15:25 | 15:30 | 15:50 |

Con la cadencia de 60 s, la alerta inmediata habría llegado 19 minutos antes del aviso de RadSat.
