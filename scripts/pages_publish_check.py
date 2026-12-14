"""Verifica la página recién publicada contra el artefacto subido (_publish).

El 13-dic, un despliegue que deploy-pages dio por exitoso sirvió durante media
hora archivos con HTTP 200 y 0 bytes (index.html y JSON distintos según el
momento). Este paso compara lo que sirve Pages con los archivos críticos del
artefacto: index.html y los JSON de primer nivel de data/.

Para cada archivo, en cada ronda se piden SAMPLES copias con un parámetro
distinto (evita la caché del borde). Clasificación de la última ronda:
  * igual: las SAMPLES copias son idénticas al artefacto.
  * corrupto: alguna copia, en cualquier ronda, es HTTP 200 vacía, JSON
    inválido, HTML truncado o 404 → ::error:: y la ejecución falla.
  * propagación: contenido válido pero distinto del artefacto (versión
    anterior todavía en tránsito) → se vuelve a medir.
  * transporte: red, tiempo agotado, 5xx o 429, o sin tiempo para medir →
    no se puede juzgar; se vuelve a medir.
Cada ronda mide todos los archivos; se repite hasta ROUNDS rondas, cada
PAUSE s, hasta lograr una ronda completa sin diferencias, dentro de un plazo total de DEADLINE s (pedidos incluidos, cada
uno con TIMEOUT s como máximo). Resultado (salida «verificacion»):
  * ok: todo igual al artefacto → éxito.
  * danada: algún archivo corrupto → ::error::, la ejecución falla.
  * no_verificada: propagación o transporte persistentes → ::error:: propio
    («NO verificada», distinto de «dañada»): no se deja en verde algo que no
    se pudo confirmar.
Los datos ya están guardados en main: el error solo hace visible la
publicación, y la compuerta de frescura la detecta y republica.

Uso: python scripts/pages_publish_check.py _publish   (lee PAGE_URL)
"""
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.request
import uuid

ROUNDS = 4
SAMPLES = 3
PAUSE = 20
TIMEOUT = 8       # s por pedido
DEADLINE = 140    # s en total (el paso tiene timeout-minutes: 3)


def critical_files(site):
    site = pathlib.Path(site)
    files = ["index.html"] if (site / "index.html").is_file() else []
    files += sorted(f"data/{p.name}" for p in (site / "data").glob("*.json") if p.is_file())
    return files


def fetch(url, timeout=TIMEOUT):
    """(http_status, cuerpo). http_status=None si falla la red."""
    req = urllib.request.Request(url, headers={"User-Agent": "mi-clima-rosario-publish-check",
                                               "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status, response.read(20_000_000)
    except urllib.error.HTTPError as error:
        return error.code, b""
    except Exception:  # red, tiempo agotado, TLS
        return None, b""


def valid(name, body):
    if not body.strip():
        return False
    if name.endswith(".json"):
        try:
            json.loads(body)
        except ValueError:
            return False
        return True
    if name.endswith(".html"):
        return b"</html>" in body.lower()
    return True


def classify(name, expected, status, body):
    if status is None or status == 429 or status >= 500:
        return "transporte"
    if status == 404 or (status == 200 and not valid(name, body)):
        return "corrupto"
    if status != 200:
        return "transporte"
    return "igual" if body == expected else "propagación"


def worst(states):
    for state in ("corrupto", "transporte", "propagación"):
        if state in states:
            return state
    return "igual"


def check(site, base_url, fetcher=fetch, sleep=time.sleep, rounds=ROUNDS, samples=SAMPLES, pause=PAUSE,
          deadline=DEADLINE, clock=time.monotonic):
    """Devuelve {archivo: estado}. Cada ronda mide TODOS los archivos (el
    incidente del 13/14-dic cambia de archivo entre pedidos y entre rondas).
    Éxito solo con una ronda completa en la que todo es igual al artefacto.
    Un archivo visto dañado en cualquier muestra queda «corrupto» (no se
    «cura» en una ronda posterior: la intermitencia es justamente el fallo).
    Nunca supera el plazo (salvo el último pedido en curso): lo que la última
    ronda no llegó a medir queda «transporte», es decir, sin cobertura."""
    site = pathlib.Path(site)
    base = base_url.rstrip("/") + "/"
    expected = {name: (site / name).read_bytes() for name in critical_files(site)}
    result = {name: "transporte" for name in expected}
    ever_corrupt = set()
    end = clock() + deadline
    for round_number in range(rounds):
        if round_number:
            if clock() + pause >= end:
                break
            sleep(pause)
        round_states = {}
        for name in expected:
            states = []
            for _ in range(samples):
                if clock() >= end:
                    break
                status, body = fetcher(f"{base}{name}?verificacion={uuid.uuid4().hex}")
                states.append(classify(name, expected[name], status, body))
            if "corrupto" in states:
                ever_corrupt.add(name)
            round_states[name] = worst(states) if len(states) == samples else (
                "corrupto" if "corrupto" in states else "transporte")
        result = round_states
        # Un daño visto en cualquier muestra decide: se corta aquí (no se
        # «cura» en una ronda posterior: la intermitencia es justamente el fallo).
        if ever_corrupt or set(round_states.values()) == {"igual"} or clock() >= end:
            break
    return result


def verdict(result):
    states = set(result.values())
    if not result:
        return "danada"
    if "corrupto" in states:
        return "danada"
    if states == {"igual"}:
        return "ok"
    return "no_verificada"


def write_output(value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as out:
            out.write(f"verificacion={value}\n")


def main(argv):
    if len(argv) != 2:
        raise SystemExit("uso: pages_publish_check.py <directorio publicado>")
    base_url = os.environ.get("PAGE_URL", "")
    if not base_url:
        write_output("no_verificada")
        print("::error::Publicación NO verificada: no hay URL de la página publicada")
        return 1
    result = check(argv[1], base_url)
    by_state = {}
    for name, state in sorted(result.items()):
        by_state.setdefault(state, []).append(name)
    for state, names in sorted(by_state.items()):
        print(f"{state}: {', '.join(names)}")
    outcome = verdict(result)
    write_output(outcome)
    if outcome == "danada":
        names = by_state.get("corrupto") or ["(el artefacto no contiene archivos críticos)"]
        print("::error::Pages sirve archivos dañados tras publicar: " + ", ".join(names)
              + ". Los datos quedaron guardados en main; la compuerta republicará.")
        return 1
    if outcome == "no_verificada":
        others = by_state.get("propagación", []) + by_state.get("transporte", [])
        print("::error::Publicación NO verificada (no dañada): Pages no sirvió la versión subida "
              "o no respondió a tiempo para: " + ", ".join(others))
        return 1
    print(f"Página verificada: {len(result)} archivos idénticos al artefacto")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
