"""Verifica la página recién publicada contra el artefacto subido (_publish).

El 13-dic, un despliegue que deploy-pages dio por exitoso sirvió durante media
hora archivos con HTTP 200 y 0 bytes (index.html y JSON distintos según el
momento). Este paso compara lo que sirve Pages con los archivos críticos del
artefacto: index.html y los JSON de primer nivel de data/.

Para cada archivo, en cada ronda se piden SAMPLES copias con un parámetro
distinto (evita la caché del borde). Clasificación de la última ronda:
  * igual: las SAMPLES copias son idénticas al artefacto.
  * corrupto: alguna copia es HTTP 200 vacía, JSON inválido, HTML truncado o
    404. Pages está sirviendo algo dañado → ::error:: y la ejecución falla.
  * propagación: contenido válido pero distinto del artefacto (versión
    anterior todavía en tránsito) → se vuelve a medir; si persiste, ::warning::.
  * transporte: red, tiempo agotado, 5xx o 429 → no se puede juzgar; se
    vuelve a medir; si persiste, ::warning::.
Se repite hasta ROUNDS rondas, cada PAUSE s, mientras quede algo sin
confirmar. Los datos ya están guardados en main: un error aquí solo marca la
publicación como dañada para que se vea y la próxima ejecución republique.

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


def critical_files(site):
    site = pathlib.Path(site)
    files = ["index.html"] if (site / "index.html").is_file() else []
    files += sorted(f"data/{p.name}" for p in (site / "data").glob("*.json") if p.is_file())
    return files


def fetch(url, timeout=20):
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


def check(site, base_url, fetcher=fetch, sleep=time.sleep, rounds=ROUNDS, samples=SAMPLES, pause=PAUSE):
    """Devuelve {archivo: estado de la última ronda}."""
    site = pathlib.Path(site)
    base = base_url.rstrip("/") + "/"
    expected = {name: (site / name).read_bytes() for name in critical_files(site)}
    result = {name: "transporte" for name in expected}
    pending = list(expected)
    for round_number in range(rounds):
        if round_number:
            sleep(pause)
        for name in pending:
            states = []
            for _ in range(samples):
                status, body = fetcher(f"{base}{name}?verificacion={uuid.uuid4().hex}")
                states.append(classify(name, expected[name], status, body))
            result[name] = worst(states)
        pending = [name for name in pending if result[name] != "igual"]
        if not pending:
            break
    return result


def main(argv):
    if len(argv) != 2:
        raise SystemExit("uso: pages_publish_check.py <directorio publicado>")
    base_url = os.environ.get("PAGE_URL", "")
    if not base_url:
        print("::error::No hay URL de la página publicada para verificar")
        return 1
    result = check(argv[1], base_url)
    if not result:
        print("::error::El artefacto publicado no contiene archivos críticos")
        return 1
    by_state = {}
    for name, state in sorted(result.items()):
        by_state.setdefault(state, []).append(name)
    for state, names in sorted(by_state.items()):
        print(f"{state}: {', '.join(names)}")
    if "corrupto" in by_state:
        print("::error::Pages sirve archivos dañados tras publicar: " + ", ".join(by_state["corrupto"])
              + ". Los datos quedaron guardados en main; la próxima ejecución republicará.")
        return 1
    if "propagación" in by_state or "transporte" in by_state:
        others = by_state.get("propagación", []) + by_state.get("transporte", [])
        print("::warning::Pages todavía no sirve la versión subida (o no respondió) para: "
              + ", ".join(others))
        return 0
    print(f"Página verificada: {len(result)} archivos idénticos al artefacto")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
