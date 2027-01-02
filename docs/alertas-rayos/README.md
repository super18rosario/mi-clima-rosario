# Alerta activa de rayos: incidentes de diciembre de 2026 y propuesta (BORRADOR)

## Estado al 28-dic (resumen)

**Cinco tormentas reconstruidas con los archivos GLM originales.** En todas, el sitio, que actualiza cada ~85 min, no mostró la actividad cercana a tiempo. El prototipo, cada 1 min y simulado, habría avisado en minutos.

| Tormenta | Primer ≤10 km (GLM) | Mínimo | Qué mostró el sitio | Prototipo cada 60 s: alerta inmediata | Carpeta |
|---|---|---|---|---|---|
| 19-dic | 20:00:28 | 1,6 km | nunca ≤25 ni ≤10 km | 20:01 | `incidente-2026-12-19/` |
| 20-dic | 04:22:18 | 0,2 km | 2,6 km de 04:20–04:50 nunca aparecieron | 04:23 | `incidente-2026-12-20/` |
| 21-dic (referencias RadSat y Sigma) | — | 14,0 / 17,3 km | coincide en sus actualizaciones | alerta 20:38 / 22:57 | `referencias-2026-12-21/` |
| 25-dic, tarde | 15:44:49 | 2,5 km | 15:20 y 16:50, todo el paso quedó entre medio | 15:46 | `incidente-2026-12-25/` |
| 25-dic, noche | 19:22:11 | 0,96 km | ≤10 km recién a las 20:40, 78 min después | 19:23 | `incidente-2026-12-25-noche/` |

**Avisos externos de RadSat:**
- **21-dic, 20:55:** GLM **no** registró nada a ≤50 km de Rosario, Colonia. Probablemente fue otra ubicación del celular.
- **25-dic, 16:05:** GLM sí registró actividad a 2,5 km a esa hora.

En ninguno de los dos casos se conoce la ubicación del dispositivo.

**Correcciones derivadas de las auditorías de ChatGPT (27-dic, todas con prueba de regresión):**
- `find_gaps` ya no cuenta huecos posteriores a la ventana. Con eso reaparece el reaviso de las 06:24 del 20-dic.
- El simulador trata una escena ilegible como hueco, no como escena vacía.
- El vigía usa la cobertura que **cada ciclo vio en su momento**, y solo la de ciclos finalizados «ok»: verde, amarillo o rojo.
- La unidad systemd acepta el amarillo.

**Pruebas:** 312 en total (1 omitida en esta rama sin el PR #11; con el PR #11, 312 OK):
- 62 del servicio;
- 46 del adaptador;
- 3 del simulador;
- el resto, del sitio.

**Pendiente de Sergio:** elegir dónde corre el piloto. Recomendación de ChatGPT: Oracle Always Free (pide tarjeta; puede recuperar máquinas con poco uso) o, sin tarjeta, una computadora propia siempre prendida. Después: el transporte real y un vigía externo.

---

## Detalle de los incidentes del 19 y 20-dic

> **Segundo incidente, 20-dic:** reconstrucción en `incidente-2026-12-20/`; coincide con producción (9/119/27,5 y 68/80/0,2). La tormenta se formó encima de Rosario: el primer rayo, a las 04:17:48, ya estaba a 10,6 km; hubo rayos ≤10 km desde las 04:22 y un mínimo de 0,2 km. El sitio no mostró ninguno de los rayos a 2,6 km de 04:20–04:50. Con el prototipo cada 1 min: alerta a las 04:19 e inmediata a las 04:23. **Propuesta concreta de piloto: [`piloto.md`](piloto.md).**

> **Borrador para auditoría.** Nada de esto está conectado a producción. No hay workflow,
> no hay secretos ni notificaciones reales, y no se modifica el panel, el cron ni los datos.
> Integrar o desplegar algo requiere la autorización explícita de Sergio.

Todas las horas están en **hora de Uruguay (UY, UTC−3)**, salvo que diga UTC.

## 1. Reconstrucción del incidente con los archivos GLM originales

**Fuente:** el bucket público `noaa-goes19` (GLM-L2-LCFA), sin credenciales.
- **Período:** 17:00–20:30 UY (20:00–23:30 UTC).
- **Herramienta:** `scripts/glm_incident_replay.py`.
- **Escenas:** 628 de 630 esperadas, todas legibles.
- **Huecos en el bucket:** dos de 20 s, a las 18:10:40 y 18:31:20 UY.
- **Centro y filtro:** los mismos que `scripts/lightning.py`, es decir el mismo centro, calidad 0 y ≤150 km.
- **Hora de cada destello:** se usa la hora real de su primer evento (`flash_time_offset_of_first_event`), no la de la escena.

**Control cruzado con producción:** los tres `lightning.json` publicados en el período coinciden con la reconstrucción.

| Publicado | Producción ≤50 / ≤150 / mín. | Reconstrucción |
|---|---|---|
| `f002cd4` (escena 17:10:20) | 0 / 176 / 57,6 km | 0 / 176 / 57,6 km |
| `75a5e1e` (escena 18:40:20) | 177 / 259 / 33,0 km | 177 / 259 / 33,0 km |
| `c7459b0` (escena 19:31:00) | 289 / 292 / 14,1 km | 289 / 292 / 14,1 km |

Las distancias se guardan con precisión completa. Una primera versión las redondeaba a 2 decimales y daba 178 por un destello en 50,004 km; corregido tras la auditoría de ChatGPT.

### Cruces de umbral (hora real del destello)

| Umbral | Primer destello | Disponible en NOAA | Lo que mostró el sitio |
|---|---|---|---|
| ≤50 km | **17:16:35** (49,5 km) | 17:16:47 (+12 s) | **18:41**: 85 min después |
| ≤25 km | **19:02:05** (23,6 km) | 19:02:26 (+21 s) | Nunca: el panel solo muestra los recuentos ≤50 y ≤150 |
| ≤10 km | **20:00:28** (9,9 km) | 20:00:49 (+21 s) | Nunca: a las 20:10 la compuerta decidió «39 min, no ejecutar» |

- **Mínimo del período:** 1,6 km a las 20:20:34.
- **Destellos a ≤10 km:** 7, entre las 20:00 y las 20:21.
- **Totales:** 5783 destellos ≤150 km, 3561 ≤50 km y 1036 ≤25 km.

El detalle está en `incidente-2026-12-19/linea_de_tiempo_10min.csv`. Los datos crudos están en `flashes.csv` y `scenes.csv`.

**Latencia del proveedor** (fin de escena → `LastModified` en S3):
- mediana 11 s, p95 21 s, p99 27 s, máximo 39 s;
- se mide desde el fin de la escena, no desde el destello.

**Conclusión:**
- NOAA tuvo los datos a tiempo, con unos 20 s de demora.
- El retraso de 85 min, y los cruces de 25 y 10 km que nunca se mostraron, son del diseño del sitio, no del proveedor.

## 2. Ejecuciones reales de Actions y latencia hasta la pantalla

**Tarea `rayos` ejecutada de verdad** (el resto de los pulsos los omitió la compuerta):
- 15:48 (cron);
- 17:10 (run 50534105647);
- 18:40 (50543155433);
- 19:31 (50548178567, cron con 44 min de atraso).

**Huecos sin barrido:**
- unos 82, 90 y 50 min;
- después de las 19:31, ninguno más al menos hasta las 20:50, la hora de esta revisión.

**Cron de GitHub:** `46 * * * *` debía disparar 48 veces entre el 18 y el 19-dic. Disparó **10**, ninguna en su minuto. **No sirve para alertas.**

**Pulso de cron-job.org:** 149 ejecuciones el 19-dic (~cada 10 min), estable.

**Del GLM a la página verificada:** 11–43 s, según los registros de los runs 50548178567 y 50543155433.

**Hasta la pantalla:**
- `index.html` lee `lightning.json` **solo al cargar la página**; no lo refresca con la página abierta.
- `service-worker.js` no tiene manejador de push.
- **Aceptación del proveedor ≠ entrega al dispositivo ≠ que la persona lo vea.** Hoy no existe ninguno de los tres pasos.

## 3. Revisión independiente del PR #11 (política 50/25/10 km)

**Correcto:**
- Los límites son inclusivos.
- Se usa la distancia mínima, no el promedio.
- La falta de datos o un dato viejo da `unknown`, nunca «sin peligro».
- Una detección positiva con cobertura parcial igual alerta.
- `no_detection_within_50km` no es un cese.
- Sus 10 pruebas pasan.

**Hallazgo importante (interfaz), reproducido:**
- `observed_at_utc` debe ser el destello **más antiguo** y se rechaza si tiene más de 5 min.
- Si el llamador entrega una ventana con un destello de 5 min 10 s y otro a **3 km de hace 30 s**, el resultado es **`unknown`** en lugar de `immediate`.
- El fallo es silencioso: no alerta.

```
3 km hace 30 s                      -> immediate
3 km hace 30 s + 40 km hace 5:10    -> unknown   (debería ser immediate)
```

Propuestas para el PR #11, a decisión de ChatGPT:
- recibir `[(hora, km)]` y filtrar por edad dentro de `evaluate`; o
- usar el destello más reciente y que el llamador declare la ventana.

**Corregido en el PR #11 (`238feff`, formato v2):** `detections: [[hora, km], ...]` filtrado destello por destello, más `coverage_end_utc`. Este prototipo ya envía el formato v2: todos los destellos con su hora real, sin recorte previo, y `coverage_end_utc` solo si no hay huecos. El formato v1 no se usa.

**Observación:** `coverage_complete=True` depende enteramente del llamador. El prototipo la calcula a partir de huecos reales entre escenas legibles.

## 4. Prototipo del servicio (`scripts/glm_alert_service.py`)

El servicio es independiente del panel, de Pages y del pronóstico. La política se **inyecta** desde el PR #11; no está duplicada aquí.

**Ingesta**
- Listado S3 deduplicado por clave y por inicio de escena.
- Las escenas ilegibles se reintentan hasta 3 veces durante 15 min.

**Cobertura**
- El intervalo verificado va de now−5 min a now−90 s.
- `coverage_end_utc` se envía solo si no hay huecos; si los hay, `None`, sin evidencia negativa.
- Cualquier hueco de escenas hace que la cobertura cuente como incompleta.

**Episodio**
- Avisa una vez por cada nivel nuevo, al instante.
- No repite avisos ni los degrada con ruido.
- La **calidad de cobertura** se vigila aparte del **nivel de peligro**.
- Avisa de **servicio degradado** tras 10 min de `unknown` **o** de cobertura incompleta, aunque haya un nivel positivo («NO significa que no haya peligro»).
- Cierra el episodio solo tras **20 min continuos** sin detecciones y con cobertura completa («no es un cese oficial»). Cualquier minuto degradado reinicia el plazo.
- Si pasan más de 5 min entre evaluaciones (pulso perdido o reinicio), el plazo también se reinicia.
- Antes de cerrar, se verifica en los datos guardados que no haya huecos de escenas ni destellos ≤50 km desde el inicio de la calma menos 5 min. No alcanza con que «hubo dos evaluaciones tranquilas».

**Entrega**
- La entrega es **al menos una vez**. Cada mensaje tiene un id estable entre reintentos y reenvíos, que el transporte real debe usar como clave de idempotencia del proveedor.
- Si el proceso cae entre la aceptación del proveedor y el guardado del estado, el mensaje puede repetirse con el mismo id. Es una limitación documentada.
- El estado se guarda de forma atómica (archivo temporal + rename).
- Reintentos con backoff de 30 s, 60 s, 120 s, 300 s y 600 s.
- **Aceptado sin ack:** se reenvía a los 5 min, hasta 2 veces. El historial de aceptaciones (`accepted`) se guarda aparte del estado de reintento (`pending_send`).
- **Vigencia revalidada antes de cada envío o reenvío**, contra el estado actual:
  - más de 30 min desde su creación: vencido, aunque ya se hubiera aceptado;
  - aviso de nivel con el episodio cerrado, o con un nivel mayor ya emitido: obsoleto;
  - aviso de degradación tras recuperar la cobertura: obsoleto;
  - cierre con un episodio nuevo activo: obsoleto.
- Los avisos reemplazados se invalidan aunque ya hubieran sido aceptados sin ack.
- **No entregado en 30 min:** expira; nunca llega tarde como si fuera actual. Si el peligro sigue, en el mismo ciclo se emite un aviso **nuevo** con la hora y la distancia actuales.
- **Un nivel mayor** deja obsoletos los avisos menores aún no entregados.
- **Riesgo actual separado del rango avisado:** cada ciclo guarda nivel, distancia y hora de la evidencia. Los reenvíos y los primeros envíos demorados se revalidan contra ese riesgo.
- **Reescalado dentro del episodio:** si el nivel queda 15 min por debajo del último aviso, el umbral baja; si vuelve a subir, se avisa otra vez. Es lo que pasó el 20-dic: la tormenta se alejó a 17–33 km y volvió a 0,2 km. El descenso exige 15 min **continuos**, sin `unknown`, degradación ni huecos. En la simulación cada 60 s del 20-dic, el reaviso de alerta de las 06:24 ocurre (igual que con 300 s). *Corrección del 27-dic:* antes se perdía porque `find_gaps` contaba como hueco una escena faltante **posterior** a la ventana evaluada (06:11); no era un hueco real.
- **Un episodio nuevo** deja obsoleto un aviso de cierre viejo que no se entregó.
- **Un cierre** deja obsoletos los avisos de nivel pendientes.
- **Limitación:** el recordatorio por falta de ack (a los 5 y 10 min) repite el texto original, con la distancia de ese momento. A los 30 min ese aviso vence; si el peligro sigue, sale uno nuevo con la hora y la distancia actuales. Sin ack, eso da un aviso fresco cada ~30 min mientras dure el peligro (ver `simulacion_60s_sin_ack.json`).
- Cada intento queda registrado.
- La **aceptación del proveedor** se registra aparte de la **confirmación (ack)** del dispositivo.
- El único transporte incluido escribe en un archivo local.

### Simulación sobre el incidente real (`scripts/glm_alert_simulate.py`)

Cada escena se usa recién desde su `LastModified` real, con la política del PR #11 en `238feff` (formato v2). Los horarios coinciden con los obtenidos con `5e4a1fe`.

| Cadencia del servicio | Prealerta (≤50) | Alerta (≤25) | Inmediata (≤10) |
|---|---|---|---|
| 1 min | 17:17 | 19:03 | 20:01 |
| 5 min | 17:20 | 19:05 | 20:05 |
| **Sitio actual** | 18:41 (solo si se recargaba la página) | — | — |

La simulación supone que el dispositivo confirma al recibir. Sin confirmación (`simulacion_60s_sin_ack.json`), cada aviso se reenvía a los 5 y a los 10 min; a los ~31 min sale uno nuevo si el peligro persiste.

Los resultados están en `incidente-2026-12-19/simulacion_60s.json` y `simulacion_300s.json`.

## 5. Arquitectura propuesta y límites

| Opción | Latencia típica | Costo | Dependencias / riesgos |
|---|---|---|---|
| **A. GitHub Actions disparado cada 5 min por cron-job.org** (`workflow_dispatch`) | 1–7 min | 0 (repo público) | Sin SLA: arranque del runner de 10–60 s, colas y caídas de GitHub. Necesita un token en cron-job.org y un secreto de entrega en Actions (decisión de Sergio). El estado se guarda en caché o rama aparte. |
| **B. Función serverless junto al bucket** (p. ej. AWS us-east-1, cada 1 min o por aviso de objeto nuevo de NOAA) | ~0,5–2 min | Probablemente dentro de la capa gratuita (~130 mil invocaciones/mes); exige cuenta con tarjeta | Contratar un servicio nuevo: decisión de Sergio. Es la opción más robusta. |
| **C. Equipo propio en Rosario** (Raspberry Pi o PC, cada 1 min) | ~0,5–2 min | Hardware existente | Depende de la luz y del internet del lugar, que justo fallan en tormentas. Requiere vigilancia externa (heartbeat). |

**Entrega al teléfono**
- Hay que elegir una; todas necesitan un secreto fuera del repositorio.
- **Telegram:** bot con token.
- **ntfy:** el nombre de tema funciona como secreto.
- **Web Push en la PWA:** claves VAPID. En iPhone exige instalar el sitio en la pantalla de inicio.
- El ack sería un botón «Recibido». Sin ack en N min, se reenvía.

**Vigilancia obligatoria (heartbeat)**
- Un vigilante independiente avisa si el servicio deja de correr. Si no, un servicio caído se confunde con «sin rayos».

**Límites físicos del GLM**
- Detecta rayos totales (nube-nube y nube-tierra).
- Su píxel es del orden de 8–10 km o más fuera del nadir, así que el umbral de 10 km está cerca de su resolución.
- No detecta todos los rayos.
- **No reemplaza los avisos de INUMET.**

## 6. Pruebas sandbox (`tests/test_glm_alert_service.py`)

**62 pruebas, sin red ni secretos:**
- deduplicación y huecos;
- demora del proveedor fuera de tolerancia;
- reintento de escenas;
- poda de destellos viejos;
- escalado sin repetición;
- degradación a los 10 min y no antes;
- cierre a los 20 min;
- cero sin episodio = ningún mensaje;
- backoff, entrega y ack por separado;
- regresiones de la auditoría de ChatGPT (9): un `unknown` interrumpe el plazo de cierre; un positivo degradado activa la vigilancia y nunca cuenta como calma; reenvío sin ack con el mismo id; expiración; reemplazo por un nivel mayor; guardado atómico; precisión de distancia. Con el código anterior fallan 8 de 9; la novena es una salvaguarda;
- transporte local.

**Prueba de punta a punta (E2E) con la política del PR #11:** se activa sola si `scripts/lightning_alert_policy.py` existe. Corrida localmente con `238feff`: OK.

**Segunda auditoría de ChatGPT (6 regresiones):** continuidad real para cerrar; hueco entre evaluaciones; hueco en los datos guardados; reemisión tras vencimiento si el peligro sigue; ninguna reemisión si terminó; cierre viejo reemplazado por un episodio nuevo. Con `68bf53d` fallan 4 de 6; las otras 2 son salvaguardas.

**Tercera auditoría de ChatGPT (5 regresiones):** una prealerta vieja aceptada nunca se reenvía tras la inmediata; ningún reenvío pasado su vencimiento tras 40 min con el proceso detenido; aviso nuevo si el peligro persiste; ningún aviso de degradación tras la recuperación; historial de aceptación separado. Con `c63492d` fallan las 5.

**Segundo incidente (3 pruebas):** tras 15 min por debajo del último nivel avisado, un nuevo ascenso vuelve a avisar; una baja breve no. Con `67fe200` fallan 2 de 3; la tercera es una salvaguarda.

**Cuarta auditoría de ChatGPT (11 regresiones; con `6f97d04` fallan las 11):**
- El descenso se interrumpe ante `unknown`, una cobertura degradada o un hueco entre evaluaciones.
- Un reenvío exige riesgo actual: evidencia de hace ≤2 min, con un nivel ≥ al del aviso.
- El recordatorio se reformula con la distancia y la hora actuales, con el mismo id.
- Un aviso mayor pendiente se descarta si el riesgo actual es menor. Si no hay datos, se envía igual, con la hora de detección en el texto.
- La recepción automática en el dispositivo no es un ack.
- Una invocación repetida en el mismo minuto no envía nada.
- Ante un compare-and-swap fallido, se aborta antes de enviar.

**Quinta auditoría de ChatGPT (7 regresiones; con `cfff3c5` fallan 5, y las 2 de ráfaga son salvaguardas):**
- **Se avisa por cobertura, no solo por rango.** Se avisa si sube el nivel **o** si no queda ningún aviso vigente del episodio que cubra el peligro actual: uno anulado por `risk_dropped` o vencido no cubre.
- **Un aviso ya aceptado no se anula** porque el riesgo baje un momento: sigue cubriendo el peligro y solo se **pospone** su recordatorio hasta que haya evidencia actual. Así, un riesgo que oscila entre alerta e inmediata no genera ráfagas: 1 envío con ack, como máximo 3 sin ack en 30 min.
- **El *lease* cubre todo el ciclo:** cargar, evaluar, guardar, enviar y guardar. Cada invocación tiene un dueño único, y otra del mismo minuto o del siguiente recibe «busy».
- Tras una caída dura después del primer guardado, el lease vence (55 s) y el ciclo siguiente reintenta con el mismo id.

**Sexta revisión (4 pruebas):** límite duro de ciclo de 45 s (< TTL de 55 s), que no guarda ni envía si se supera; fencing en cada guardado, de modo que un dueño con el lease vencido recibe `Conflict`.

**Suite completa del repo (28-dic):** 312 pruebas OK, con 1 omitida en esta rama sin el PR #11; junto con los archivos del PR #11 (`238feff`), 312 OK. Incluye `tests/test_glm_alert_runner.py` (46, adaptador y vigía) y `tests/test_glm_alert_simulate.py` (3, escenas ilegibles).

## 7. Reproducir

```bash
pip install netCDF4
python3 scripts/glm_incident_replay.py 2026-12-19T20:00Z 2026-12-19T23:30Z /tmp/replay
python3 scripts/glm_alert_simulate.py /tmp/replay <carpeta con lightning_alert_policy.py del PR #11> 60
```

## 8. Decisiones pendientes de Sergio

1. Dónde corre el piloto: Oracle Always Free o una computadora propia (ver resumen al inicio). Los dos usan el mismo adaptador Linux (`piloto-linux/`).
2. El canal de entrega y quién lo recibe.
3. La creación de los secretos necesarios, fuera del repositorio.
4. Mientras tanto, opcional y en un PR aparte: que el panel se refresque solo y muestre la distancia mínima. Aun así, eso **no** es una alerta.
