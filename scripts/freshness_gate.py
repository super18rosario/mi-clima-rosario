"""Frescura de clima.yml / rayos.yml disparados por el pulso de Rosario SC.

Sin permisos nuevos ni dispatch: solo lee archivos del checkout de main y la
copia publicada en Pages. Tres modos:

  decidir <clima|rayos>    Trabajo «decidir» (sin cola, solo lectura). Deja
                           pasar el pulso solo si los datos están viejos y la
                           antigüedad cae en una ventana de reintento.
                           Salida: ejecutar=true|false
  revalidar <clima|rayos>  Primer paso del trabajo que publica, ya con la cola
                           tomada y main actualizado. Repite la evaluación SIN
                           ventanas: si otra ejecución ya actualizó, se omite
                           el resto. Salida: continuar=true|false
  observacion              ¿Falta la observación oficial diaria? (clima)
                           Salidas: pendiente=true|false (INUMET) y
                           pendiente_inia=true|false (INIA La Estanzuela)

Reglas (minutos):
  * Dato en main con antigüedad >= UMBRAL (clima 210, rayos 90) → hace falta.
    En «decidir» solo se intenta si la antigüedad entra en una ventana de
    WINDOW min que empieza en UMBRAL + 0, 30, 90, 210, 330, ... (huecos 30, 60
    y luego 120 indefinidamente: cálculo modular, sin horizonte). Un fallo no
    se reintenta cada 10 min. Cada regla tiene su propia ventana y basta que
    una esté en ventana (OR).
  * Main fresco pero Pages atrasado más de PAGES_LAG → hace falta (republica).
  * Observación diaria (clima): pendiente si observations.json es anterior a
    la última hora del cron diario (06:23 UTC) o tiene fecha futura. Si un pulso reemplazó al cron
    diario en la cola, o el cron no llegó a ejecutarse, la siguiente ejecución
    de clima la recupera.
  * Dato ausente, ilegible o con hora futura → ::error:: en cada pulso y un
    intento de recuperación cada MAX_GAP min (ventana por hora del día).
  * Pages inaccesible → se omite esa regla con ::warning::.
"""
import datetime as dt
import json
import os
import pathlib
import sys
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
KINDS = {
    # archivo, campo de hora, umbral de frescura en minutos
    "clima": ("data/latest.json", "collected_at_utc", 210),
    "rayos": ("data/lightning.json", "generated_at_utc", 90),
}
# Marcadores de éxito: observe.py e inia.py solo escriben su archivo si la
# lectura fue válida (si falla, conservan el anterior), así que fetched_at_utc
# indica el último éxito de cada fuente, no el último intento.
OBSERVATIONS = ("data/observations.json", "fetched_at_utc")          # INUMET (temp + lluvia)
INIA_OBSERVATIONS = ("data/inia_la_estanzuela.json", "fetched_at_utc")
DAILY_UTC = dt.time(6, 23)   # cron '23 6 * * *' de clima.yml
PAGES_LAG = 20               # minutos de atraso tolerado entre main y Pages
WINDOW = 20                  # ventana de intento: tolera pulsos separados hasta 20 min
FIRST_GAP = 30               # primer hueco entre intentos; luego se duplica
MAX_GAP = 120                # tope: con datos muy viejos, un intento cada 2 h
FUTURE_TOLERANCE = 5


def parse_utc(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        when = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else None


def _prefix():
    """Desplazamientos iniciales (huecos que se duplican) y comienzo del tramo
    periódico, donde el hueco ya es MAX_GAP: ([0, 30], 90)."""
    offsets, offset, gap = [], 0, FIRST_GAP
    while gap < MAX_GAP:
        offsets.append(offset)
        offset += gap
        gap *= 2
    return offsets, offset


def attempt_offsets():
    """0, 30, 90, 210, 330, 450, ... minutos tras el umbral (sin fin)."""
    prefix, steady = _prefix()
    yield from prefix
    offset = steady
    while True:
        yield offset
        offset += MAX_GAP


def in_attempt_window(age_min, threshold):
    """Cálculo modular: vale para cualquier antigüedad, sin horizonte."""
    rel = age_min - threshold
    if rel < 0:
        return False
    prefix, steady = _prefix()
    if rel < steady:
        return any(o <= rel < o + WINDOW for o in prefix)
    return (rel - steady) % MAX_GAP < WINDOW


def in_recovery_window(now):
    """Sin hora de referencia (dato roto): un intento cada MAX_GAP min del día."""
    minute_of_day = now.hour * 60 + now.minute
    return minute_of_day % MAX_GAP < WINDOW


def last_daily_due(now):
    due = dt.datetime.combine(now.date(), DAILY_UTC, tzinfo=dt.timezone.utc)
    return due if now >= due else due - dt.timedelta(days=1)


def observation_pending(now, fetched_at):
    """True si no hubo observación válida desde el último 06:23 UTC.
    Una fecha futura (reloj o archivo corrupto) no cuenta como hecha."""
    if fetched_at is None or (fetched_at - now).total_seconds() / 60 > FUTURE_TOLERANCE:
        return True
    return fetched_at < last_daily_due(now)


def broken(now, main_time):
    return main_time is None or (main_time - now).total_seconds() / 60 > FUTURE_TOLERANCE


def needs_refresh(kind, now, main_time, pages_time):
    """Evaluación sin ventanas. Devuelve (hace_falta, motivo)."""
    _, _, threshold = KINDS[kind]
    if broken(now, main_time):
        return True, "dato en main ausente, ilegible o con hora futura"
    age = (now - main_time).total_seconds() / 60
    if age >= threshold:
        return True, f"dato en main con {age:.0f} min (umbral {threshold})"
    if pages_time is not None:
        lag = (main_time - pages_time).total_seconds() / 60
        if lag > PAGES_LAG:
            return True, f"Pages atrasado {lag:.0f} min respecto de main"
    return False, f"datos frescos ({age:.0f} min)"


def decide(kind, now, main_time, pages_time, observation_time=None):
    """Modo «decidir»: cada regla se evalúa por separado con su propia ventana
    y se ejecuta si CUALQUIERA está en ventana. Devuelve (ejecutar, motivo, nivel)."""
    _, _, threshold = KINDS[kind]
    candidates = []   # (hace falta, en ventana, motivo)
    level = "info"
    if broken(now, main_time):
        level = "error"
        candidates.append((True, in_recovery_window(now), "dato en main ausente o inválido"))
    else:
        age = (now - main_time).total_seconds() / 60
        candidates.append((age >= threshold, in_attempt_window(age, threshold),
                           f"dato en main con {age:.0f} min (umbral {threshold})"))
        if pages_time is not None:
            lag = (main_time - pages_time).total_seconds() / 60
            candidates.append((lag > PAGES_LAG, in_attempt_window(age, PAGES_LAG),
                               f"Pages atrasado {lag:.0f} min respecto de main"))
    if kind == "clima" and observation_pending(now, observation_time):
        late = (now - last_daily_due(now)).total_seconds() / 60
        candidates.append((True, in_attempt_window(late, 0),
                           f"falta la observación diaria ({late:.0f} min de atraso)"))
    due = [(w, r) for needed, w, r in candidates if needed]
    if not due:
        return False, candidates[0][2] if candidates else "sin datos", level
    hits = [r for w, r in due if w]
    if hits:
        return True, "; ".join(hits), level
    return False, "; ".join(r for _, r in due) + "; esperando la próxima ventana", level


def revalidate(kind, now, main_time, pages_time, observation_time=None):
    """Modo «revalidar»: sin ventanas, con main ya actualizado bajo la cola."""
    needed, reason = needs_refresh(kind, now, main_time, pages_time)
    if needed:
        return True, reason
    if kind == "clima" and observation_pending(now, observation_time):
        return True, "falta la observación diaria"
    return False, reason + "; otra ejecución ya actualizó"


def read_time(path, field):
    try:
        return parse_utc(json.loads((ROOT / path).read_text(encoding="utf-8")).get(field))
    except (OSError, ValueError, AttributeError):
        return None


def read_main(kind):
    path, field, _ = KINDS[kind]
    return read_time(path, field)


def read_pages(kind, base_url, timeout=15):
    path, field, _ = KINDS[kind]
    req = urllib.request.Request(base_url.rstrip("/") + "/" + path,
                                 headers={"User-Agent": "mi-clima-rosario-freshness-gate",
                                          "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return parse_utc(json.loads(response.read(2_000_000)).get(field))
    except Exception:  # red, HTTP, JSON: la regla de Pages se omite
        return None


def pages_base():
    owner, repo = os.environ["GITHUB_REPOSITORY"].split("/", 1)
    return os.environ.get("PAGES_URL") or f"https://{owner.lower()}.github.io/{repo}/"


def write_output(key, value):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"{key}={'true' if value else 'false'}\n")


def main(argv):
    mode = argv[1]
    now = dt.datetime.now(dt.timezone.utc)
    if mode == "observacion":
        # INUMET decide si hace falta una ejecución (decidir/revalidar). INIA,
        # fuente independiente que hoy falla por cambio de columnas, se
        # reintenta en cada ejecución de clima mientras esté pendiente, sin
        # generar ejecuciones propias.
        pending = observation_pending(now, read_time(*OBSERVATIONS))
        pending_inia = observation_pending(now, read_time(*INIA_OBSERVATIONS))
        write_output("pendiente", pending)
        write_output("pendiente_inia", pending_inia)
        print("Observación diaria INUMET " + ("pendiente" if pending else "al día")
              + "; INIA " + ("pendiente" if pending_inia else "al día"))
        return 0
    kind = argv[2]
    main_time = read_main(kind)
    pages_time = read_pages(kind, pages_base())
    if pages_time is None:
        print("::warning::No se pudo leer la copia publicada en Pages; se evalúa solo main")
    observation_time = read_time(*OBSERVATIONS) if kind == "clima" else None
    if mode == "decidir":
        run, reason, level = decide(kind, now, main_time, pages_time, observation_time)
        write_output("ejecutar", run)
    elif mode == "revalidar":
        run, reason = revalidate(kind, now, main_time, pages_time, observation_time)
        level = "error" if broken(now, main_time) else "info"
        write_output("continuar", run)
    else:
        raise SystemExit(f"modo desconocido: {mode}")
    prefix = "::error::" if level == "error" else ""
    print(f"{prefix}{'Ejecutar' if run else 'No ejecutar'} ({kind}): {reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
