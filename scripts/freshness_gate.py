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
  * Dato en main con antigüedad >= UMBRAL (clima 210, rayos 80) → hace falta.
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
  * Pages sirve el JSON propio vacío, inválido, sin hora, con hora futura o
    con 404, o cualquier otro archivo crítico de main (index.html y
    data/*.json de primer nivel) vacío, inválido, truncado o 404 → «corrupto»:
    hace falta republicar. Backoff por despliegue: la antigüedad del
    despliegue servido (Last-Modified) debe caer en una ventana que empieza en
    PAGES_LAG + 0, 30, 90, 210, ... Nunca en cada pulso. Visto el 13-dic: HTTP
    200 con 0 bytes en archivos distintos según el momento.
  * Pages inaccesible (red, tiempo agotado, 5xx, 429, otros 4xx) → fallo de
    transporte: no se puede juzgar, se omite esa regla con ::warning::.
"""
import collections
import datetime as dt
import email.utils
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
KINDS = {
    # archivo, campo de hora, umbral de frescura en minutos
    "clima": ("data/latest.json", "collected_at_utc", 210),
    # Margen antes de que el cliente oculte recuentos con barrido >100 min.
    "rayos": ("data/lightning.json", "generated_at_utc", 80),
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
PAGES_TIMEOUT = 5            # s por pedido a Pages
PAGES_BUDGET = 45            # s en total para revisar los archivos críticos

# Lectura de Pages: estado «ok» | «corrupto» | «transporte»; time = hora del
# JSON (solo con «ok»); deploy_age = minutos desde el Last-Modified servido.
PagesRead = collections.namedtuple("PagesRead", "state time deploy_age detail")
PAGES_TRANSPORT = PagesRead("transporte", None, None, "sin lectura")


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


def needs_refresh(kind, now, main_time, pages_time, pages_problem=None):
    """Evaluación sin ventanas. Devuelve (hace_falta, motivo)."""
    _, _, threshold = KINDS[kind]
    if broken(now, main_time):
        return True, "dato en main ausente, ilegible o con hora futura"
    if pages_problem is not None:
        return True, f"Pages sirve contenido dañado ({pages_problem.detail})"
    age = (now - main_time).total_seconds() / 60
    if age >= threshold:
        return True, f"dato en main con {age:.0f} min (umbral {threshold})"
    if pages_time is not None:
        lag = (main_time - pages_time).total_seconds() / 60
        if lag > PAGES_LAG:
            return True, f"Pages atrasado {lag:.0f} min respecto de main"
    return False, f"datos frescos ({age:.0f} min)"


def decide(kind, now, main_time, pages_time, observation_time=None, pages_problem=None):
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
    if pages_problem is not None:
        level = "error"
        window = (in_attempt_window(pages_problem.deploy_age, PAGES_LAG)
                  if pages_problem.deploy_age is not None else in_recovery_window(now))
        candidates.append((True, window, f"Pages sirve contenido dañado ({pages_problem.detail})"))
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


def revalidate(kind, now, main_time, pages_time, observation_time=None, pages_problem=None):
    """Modo «revalidar»: sin ventanas, con main ya actualizado bajo la cola."""
    needed, reason = needs_refresh(kind, now, main_time, pages_time, pages_problem)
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


def _fetch(url, timeout):
    """(http_status, cuerpo, last_modified). http_status=None si falla la red."""
    req = urllib.request.Request(url, headers={"User-Agent": "mi-clima-rosario-freshness-gate",
                                               "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status, response.read(2_000_000), response.headers.get("Last-Modified")
    except urllib.error.HTTPError as error:
        return error.code, b"", error.headers.get("Last-Modified") if error.headers else None
    except Exception:  # red, tiempo agotado, TLS
        return None, b"", None


def _deploy_age(now, last_modified):
    try:
        when = email.utils.parsedate_to_datetime(last_modified)
    except (TypeError, ValueError):
        return None
    if when is None or when.tzinfo is None:
        return None
    age = (now - when).total_seconds() / 60
    return age if age >= -FUTURE_TOLERANCE else None


def classify_json(http_status, body, field, now):
    """«ok» con hora, «corrupto» o «transporte» para un JSON publicado."""
    if http_status is None or http_status == 429 or http_status >= 500:
        return "transporte", None, f"HTTP {http_status}"
    if http_status == 404:
        return "corrupto", None, "404: el archivo no está publicado"
    if http_status != 200:
        return "transporte", None, f"HTTP {http_status}"
    if not body.strip():
        return "corrupto", None, "HTTP 200 con 0 bytes"
    try:
        data = json.loads(body)
    except ValueError:
        return "corrupto", None, "JSON inválido"
    when = parse_utc(data.get(field)) if isinstance(data, dict) else None
    if when is None:
        return "corrupto", None, f"sin «{field}» válido"
    if (when - now).total_seconds() / 60 > FUTURE_TOLERANCE:
        return "corrupto", None, f"«{field}» con hora futura"
    return "ok", when, "ok"


def classify_html(http_status, body):
    if http_status is None or http_status == 429 or http_status >= 500 or http_status not in (200, 404):
        return "transporte", f"HTTP {http_status}"
    if http_status == 404:
        return "corrupto", "404"
    if not body.strip():
        return "corrupto", "HTTP 200 con 0 bytes"
    if b"</html>" not in body.lower():
        return "corrupto", "HTML truncado"
    return "ok", "ok"


def critical_files():
    """index.html y data/*.json de primer nivel que existen en main (checkout).
    Lo que no está en main (p. ej. INIA hoy) no se exige a Pages."""
    files = ["index.html"] if (ROOT / "index.html").is_file() else []
    files += sorted(f"data/{p.name}" for p in (ROOT / "data").glob("*.json") if p.is_file())
    return files


def classify_file(name, http_status, body):
    """Validez mínima de un archivo crítico: «ok», «corrupto» o «transporte»."""
    if name.endswith(".html"):
        return classify_html(http_status, body)
    if http_status is None or http_status == 429 or http_status >= 500:
        return "transporte", f"HTTP {http_status}"
    if http_status == 404:
        return "corrupto", "404"
    if http_status != 200:
        return "transporte", f"HTTP {http_status}"
    if not body.strip():
        return "corrupto", "HTTP 200 con 0 bytes"
    try:
        json.loads(body)
    except ValueError:
        return "corrupto", "JSON inválido"
    return "ok", "ok"


def read_pages(kind, base_url, now=None, timeout=PAGES_TIMEOUT, budget=PAGES_BUDGET,
               clock=time.monotonic, files=None):
    """Lee la copia publicada. Devuelve PagesRead; nunca lanza excepción.

    Primero el JSON propio (da la hora publicada); después, mientras quede
    presupuesto, el resto de archivos críticos de main (la incidencia del
    13-dic dejó vacíos archivos distintos según el momento). Prioridad del
    estado: corrupto > transporte > ok. Lo que no se alcanza a leer dentro del
    presupuesto no se juzga (no cuenta como daño)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    deadline = clock() + budget
    path, field, _ = KINDS[kind]
    base = base_url.rstrip("/") + "/"
    status, body, last_modified = _fetch(base + path, timeout)
    state, when, detail = classify_json(status, body, field, now)
    detail = f"{path}: {detail}"
    deploy_age = _deploy_age(now, last_modified)
    corrupt = [(detail, deploy_age)] if state == "corrupto" else []
    transport = state == "transporte"
    unread = []
    others = [f for f in (critical_files() if files is None else files) if f != path]
    for name in others:
        if clock() >= deadline:
            unread.append(name)
            continue
        f_status, f_body, f_lm = _fetch(base + name, timeout)
        f_state, f_detail = classify_file(name, f_status, f_body)
        if f_state == "corrupto":
            corrupt.append((f"{name}: {f_detail}", _deploy_age(now, f_lm)))
        elif f_state == "transporte":
            transport = True
    if unread:
        print(f"::warning::Sin tiempo para revisar en Pages: {', '.join(unread)}")
    if corrupt:
        ages = [age for _, age in corrupt if age is not None]
        return PagesRead("corrupto", when if state == "ok" else None,
                         min(ages) if ages else None, "; ".join(d for d, _ in corrupt))
    if state == "ok" and not transport:
        return PagesRead("ok", when, deploy_age, "ok")
    if state == "ok":
        # La hora propia es válida; otro archivo no respondió: se usa la hora.
        return PagesRead("ok", when, deploy_age, "ok (algún archivo sin respuesta)")
    return PagesRead("transporte", None, None, detail)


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
    pages = read_pages(kind, pages_base(), now)
    problem = pages if pages.state == "corrupto" else None
    if pages.state == "transporte":
        print(f"::warning::No se pudo leer la copia publicada en Pages ({pages.detail}); se evalúa solo main")
    elif problem is not None:
        print(f"::error::Pages sirve contenido dañado: {pages.detail}")
    observation_time = read_time(*OBSERVATIONS) if kind == "clima" else None
    if mode == "decidir":
        run, reason, level = decide(kind, now, main_time, pages.time, observation_time, problem)
        write_output("ejecutar", run)
    elif mode == "revalidar":
        run, reason = revalidate(kind, now, main_time, pages.time, observation_time, problem)
        level = "error" if broken(now, main_time) else "info"
        write_output("continuar", run)
    else:
        raise SystemExit(f"modo desconocido: {mode}")
    prefix = "::error::" if level == "error" else ""
    print(f"{prefix}{'Ejecutar' if run else 'No ejecutar'} ({kind}): {reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
