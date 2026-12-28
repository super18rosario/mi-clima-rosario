# Propuesta de piloto independiente de alerta de rayos (BORRADOR, sin activar)

> **Nada de esto está creado ni contratado.** Cada paso marcado con **[Sergio]** requiere su
> autorización explícita. No se toca el sitio publicado, el cron, los secretos del repositorio
> ni los datos. Las pruebas en verde (CI) **no** demuestran entrega al celular: eso solo se
> prueba con el piloto real.

Horas en Uruguay (UY).

## Por qué hace falta

> **Actualización 28-dic:** el 25-dic hubo dos casos más. A la tarde, la actividad llegó a 2,5 km y el prototipo habría dado la alerta inmediata a las 15:46, mientras el sitio publicó a las 15:20 y a las 16:50. A la noche, llegó a 0,96 km: el prototipo habría avisado a las 19:23 y el sitio mostró ≤10 km recién a las 20:40. El resumen de las cinco tormentas está en [`README.md`](README.md).

### Los dos primeros incidentes, en 14 horas

| | 19-dic | 20-dic |
|---|---|---|
| **Primer rayo ≤50 km** | 17:16:35 (49,5 km) | 04:17:48, **ya a 10,6 km**: la tormenta se formó encima |
| **Primer rayo ≤10 km** | 20:00:28 | 04:22:18 (5,5 km) |
| **Mínimo** | 1,6 km | **0,2 km** (06:50 y 07:00) |
| **Qué mostró el sitio** | ≤50 km recién a las 18:41; nunca 25 ni 10 km | Publicó a las 04:05 (0 a ≤50 km) y a las 05:30 (27,5 km). Los rayos a 2,6 km de 04:20–04:50 **nunca aparecieron**. |
| **Prototipo, cada 1 min (simulado)** | 17:17 prealerta · 19:03 alerta · 20:01 inmediata | **04:19 alerta · 04:23 inmediata** · 05:53 alerta · 06:24 alerta · 06:45 inmediata |

**Lección del 20-dic:**
- Una tormenta puede **nacer** sobre Rosario. La prealerta a 50 km no siempre da margen.
- La latencia total importa más que el umbral.
- El sitio actual revisa cada ~85 min: no sirve como alerta.

## Diseño del piloto

```
NOAA S3 (GLM, cada 20 s) ──► ejecutor cada 1 min ──► política #11 ──► servicio #12 ──► transporte ──► celular
                                   │                                     │                      │
                                   └─► latido (ping) ──► vigilante externo ┘   estado (archivo)  └─► "Recibido" (ack)
```

### 1. Ejecutor cada 1 minuto (elegir uno)

| | **B. AWS Lambda + EventBridge Scheduler (recomendado)** | **C. Equipo propio (Raspberry Pi o PC)** |
|---|---|---|
| **Dónde** | us-east-1, la misma región del bucket `noaa-goes19`: descarga rápida y sin costo de transferencia entre servicios de la región | En Rosario o en otra casa |
| **Cadencia** | `rate(1 minute)` | `cron` cada minuto |
| **Estado** | DynamoDB con condición de versión, o S3 con escritura condicional (If-Match con ETag). Un rename local **no** sirve en S3. | Archivo local + bloqueo (`flock`) |
| **Costo estimado** | Unas 43 200 ejecuciones al mes, de ~5–10 s con 512 MB, son ~108–216 mil GB-s. Páginas oficiales: https://aws.amazon.com/lambda/pricing/ y https://aws.amazon.com/eventbridge/pricing/. Cabe en las cuotas gratuitas publicadas de Lambda (1 M de solicitudes y 400 mil GB-s al mes) y de EventBridge Scheduler. Sin cuota gratuita, del orden de 1–4 USD/mes. **[Sergio] verificar en la página oficial de precios de AWS antes de decidir**: las condiciones de la cuota gratuita cambian. | 0 USD si el equipo ya existe; luz e internet propios |
| **Riesgo principal** | Hace falta una cuenta con tarjeta, lo que equivale a contratar un servicio nuevo: **[Sergio]** | Falla justo cuando una tormenta corta la luz o internet. Necesita UPS. |
| **Dependencias** | `netCDF4` o `h5py` empaquetados en una capa de Lambda | Python 3 + `netCDF4` |

**Invocaciones repetidas:** el planificador entrega al menos una vez, así que `run_cycle` es idempotente:
- **lease exclusivo durante todo el ciclo**, con dueño único por invocación y vencimiento de 55 s. Un lease vence aunque su dueño siga vivo, por eso:
  - **límite duro de 45 s** por ciclo, menor que el TTL, con timeouts de red incluidos: si se supera, no se guarda ni se envía, y lo pendiente pasa al ciclo siguiente;
  - **fencing:** cada guardado exige que el lease siga siendo del dueño en ese instante (`save(..., owner, at)`); un dueño vencido no puede pisar a otro;
  - en Lambda, el *timeout* de la función debe ser ≤45 s. En el adaptador real: un ítem DynamoDB con escritura condicional «libre o vencido», o un consumidor único;
- id de ciclo por minuto y un registro de ciclos hechos: la repetición se omite;
- compare-and-swap antes de enviar: ante un conflicto se aborta sin enviar;
- el id del mensaje es estable y sirve como clave de idempotencia del proveedor;
- si hay un conflicto después de enviar, puede haber un duplicado con el mismo id. Es una limitación conocida.

Todo esto está probado con `MemoryStore`. El adaptador real (DynamoDB o S3) queda pendiente.

El cron de GitHub Actions se **descarta** como canal crítico: el 18 y 19-dic disparó 10 de 48 veces, sin SLA.

### 2. Vigilancia externa de salud (obligatoria)

- **Latido:** el ejecutor hace un ping al terminar cada ciclo. Si faltan 3 pings (3 min), el vigilante avisa por **otro** canal: «el servicio de rayos NO está funcionando».
- **Opciones:** un servicio de tipo *dead man's switch*, como Healthchecks.io, con un plan gratuito para pocos chequeos, o un segundo ejecutor independiente.
- Sin esto, un servicio caído se confunde con «no hay rayos».

### 3. Transporte al celular

| | **ntfy (recomendado para el piloto)** | **Web Push en la PWA** | **Telegram** |
|---|---|---|---|
| **Qué instala Sergio** | La app ntfy (Android o iPhone) | Nada; en iPhone hay que agregar el sitio a la pantalla de inicio (iOS 16.4+) | La app Telegram |
| **Secreto** | Nombre de tema largo e imposible de adivinar, o un token de acceso | Par de claves VAPID (la privada, en el ejecutor) | Token del bot |
| **Cambios en el sitio** | Ninguno | **Sí**: `service-worker.js` (manejador de push) e `index.html` (suscripción). Cambia producción: **[Sergio]** | Ninguno |
| **Ack** | Botón de acción «Recibido», que llama a una URL del ejecutor: es un ack **manual**. La entrega automática a la app solo cuenta como recepción (`receipt`) y no detiene los recordatorios. | Clic en la notificación → URL del ejecutor | Botón del bot (requiere webhook o consulta periódica) |
| **Prioridad / sonido** | Prioridad máxima configurable | Depende del sistema | Normal |

Recomendación: **ntfy en el piloto**, sin tocar el sitio. Web Push puede venir en una segunda fase.

### 4. Fases y criterios verificables

1. **Sombra (7 días, sin notificaciones).**
   - El ejecutor corre cada minuto y solo registra.
   - **Criterio:** ≥99 % de minutos ejecutados; cobertura y huecos registrados; ningún «cierre» con huecos.
   - Comparación con la reconstrucción NOAA (`glm_incident_replay.py`) de cualquier tormenta ocurrida en esos días.
2. **Prueba de entrega con un tema de prueba.**
   - Mensajes marcados «PRUEBA» al celular de Sergio.
   - **Criterio:** latencia medida de punta a punta, desde la hora real del destello, pasando por la aceptación del proveedor, hasta el ack en el celular. Se registran las tres marcas por separado.
3. **Piloto real** con los umbrales 50/25/10 km.
   - Cada mensaje aclara: «GLM estima rayos totales; no es aviso de INUMET».
   - Revisión de cada episodio.
4. **Integración con el sitio** (opcional): Web Push, refresco del panel. Va en un PR aparte.

### 5. Prerrequisitos **[Sergio]**

- Elegir el ejecutor: B (cuenta AWS con tarjeta) o C (equipo).
- Instalar ntfy y elegir el tema, o elegir otro transporte.
- Crear la cuenta del vigilante externo.
- Guardar los secretos solo en el ejecutor (variables cifradas de Lambda o un archivo local con permisos 600). **Nunca en este repositorio.**
- Autorizar cada fase por separado.

### 6. Lo que ya está listo y probado (sandbox)

> **Adaptador portable Linux** (22-dic): [`piloto-linux/`](piloto-linux/README.md). Incluye estado SQLite con lease y fencing, reloj real, timeouts de red, presupuesto de descargas, límite duro de 50 s, entrega simulada con deduplicación, vigía y unidades systemd (sin instalar). Tiene 39 pruebas, con reinicios reales (`SIGKILL` y `SIGALRM`). El vigía da verde, amarillo o rojo según la cobertura vista en cada ciclo finalizado. Sirve igual en la nube gratuita o en un equipo propio.

- `scripts/glm_alert_service.py`, con 62 pruebas:
  - ingesta y cobertura;
  - episodios y reescalado tras alejamiento;
  - riesgo actual separado del rango avisado;
  - degradación;
  - entrega, reintentos y vencimiento;
  - recordatorios reformulados;
  - recepción ≠ ack;
  - ciclo idempotente con lease y compare-and-swap;
  - pruebas de intercalación y de caída tras el primer guardado;
  - límite de 45 s y fencing.
- La política del PR #11 (`238feff`), formato v2.
- **Reproducciones con datos NOAA reales:** las dos tormentas reconstruidas coinciden exactamente con lo que publicó producción.
- **Falta para el piloto:**
  - ~~el adaptador del ejecutor~~: hecho (`piloto-linux/`);
  - el transporte real;
  - el endpoint de ack;
  - el latido.

  Son piezas chicas, pero necesitan las decisiones anteriores.
