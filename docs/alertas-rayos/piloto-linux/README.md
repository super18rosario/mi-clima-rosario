# Adaptador portable del piloto (Linux) — BORRADOR, sin instalar ni activar

Funciona igual en una computadora propia con Linux o en una máquina gratuita en la nube. Nada de esto está instalado ni contratado, y **no envía avisos reales**: la salida es un archivo SQLite simulado.

## Piezas

| Pieza | Archivo | Qué hace |
|---|---|---|
| Ciclo por minuto | `scripts/glm_alert_runner.py ciclo` | Lista NOAA, descarga escenas nuevas, evalúa con la política del PR #11 y entrega en simulado. |
| Estado | `SqliteStore` | SQLite transaccional (`BEGIN IMMEDIATE`) con compare-and-swap y lease con fencing. Un solo consumidor por máquina. |
| Entrega simulada | `SimulatedTransport` | Deduplica por (id, reenvío), como la clave de idempotencia de un proveedor. Registra también las llamadas repetidas. |
| Vigía | `scripts/glm_alert_runner.py vigia` | Sale con error si no hubo un ciclo completo en 3 min, si ningún ciclo correcto de los últimos 10 min tuvo cobertura NOAA completa, o si hay avisos pendientes de aceptación simulada. Una escena faltante de 20 s deja la ventana incompleta hasta ~4 min. Medido en 5 tormentas, eso ocurre en 0–17 % de los minutos; se informa «hueco breve» y no es una falla. Los duplicados no renuevan el pulso. No certifica recepción real. |
| Programación | `glm-alerta.timer` / `.service`, `glm-vigia.timer` / `.service` | systemd: ciclo cada minuto y vigía cada 5 min. |

## Presupuestos y límites de tiempo (el proceso debe terminar antes del lease de 55 s)

| Límite | Valor | Tipo |
|---|---|---|
| Cada pedido HTTP (listado, descarga) | 10 s | timeout de socket, no límite total de la petición |
| Descargas por ciclo | 25 s | presupuesto blando para iniciar descargas (incluye el listado); una llamada en curso puede sobrepasarlo. Se registra `prefetch_elapsed` al superar el presupuesto o saltar escenas. Lo omitido queda como hueco sin gastar intentos; primero lo más reciente. |
| Ciclo | 45 s | cooperativo: no guarda ni envía si se pasó |
| Proceso | 50 s | **duro**: `signal.alarm`, el sistema mata el proceso aunque una llamada quede colgada |
| systemd | 52 s | **duro** externo (`TimeoutStartSec`) |

Si el proceso muere a mitad, el lease vence solo y el ciclo siguiente retoma. Lo aceptado y no guardado se reenvía con la misma clave, y la deduplicación evita el aviso doble. Está probado con procesos reales (`SIGKILL` y `SIGALRM`) en `tests/test_glm_alert_runner.py`.

## Medido en el sandbox (22-dic, 01:17–01:20 hora de Uruguay, datos NOAA reales, sin envíos)

- **Primer ciclo:** 6,3 s. Pone al día 16 min de escenas.
- **Siguientes:** 0,3–0,9 s.
- **Escenas:** 52 legibles de 55. Las 3 restantes tenían más de 15 min y ya no se reintentan.
- **Vigía anterior:** «FALLA» antes del primer ciclo y «OK» después. Esa medición no valida el nuevo vigía de cobertura y entrega.

## Instalación cuando Sergio lo autorice (referencia, no ejecutar todavía)

1. Usuario sin privilegios `glm-alerta` y carpeta `/opt/glm-alerta`.
2. Copia del repositorio en `/opt/glm-alerta/repo`.
3. Política del PR #11 en `/opt/glm-alerta/politica/lightning_alert_policy.py`.
4. `python3 -m venv /opt/glm-alerta/venv && /opt/glm-alerta/venv/bin/pip install netCDF4`
5. Copiar los 4 archivos de esta carpeta a `/etc/systemd/system/` y activar con `systemctl enable --now glm-alerta.timer glm-vigia.timer`.
6. Sin systemd, la alternativa es cron. La línea, con el límite duro externo:
   `* * * * * cd /opt/glm-alerta/repo && timeout -s KILL 52 /opt/glm-alerta/venv/bin/python3 scripts/glm_alert_runner.py ciclo ...`

En Windows no está probado. La vía sería WSL o el Programador de tareas, y habría que validarla antes.

## Pendiente antes de la entrega real

- **Elegir dónde corre** (Sergio): computadora propia o nube gratuita. Antes de cualquier despliegue hay que validar el cupo, el costo y la estabilidad de la nube.
- **Transporte real con deduplicación:** ntfy solo para prueba.
- **Vigía con un canal independiente** de aviso.
- **Vigía en otra máquina:** si corre en la misma, no detecta que la máquina entera se apagó.
