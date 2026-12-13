"""Decide si es seguro reintentar la publicación en GitHub Pages.

Se ejecuta solo cuando el intento 1 de actions/deploy-pages falló. Consulta el
estado del despliegue de Pages de esta ejecución (deploy-pages usa GITHUB_SHA
como versión) y únicamente permite reintentar si la API confirma que no existe
despliegue (HTTP 200 con status vacío). Si ya terminó con éxito, no reintenta
y no da error. En cualquier otro caso (estado final fallido, activo,
desconocido, 404 o error de API) no se reintenta y la ejecución termina en
error de forma explícita. Así el reintento no se superpone al intento 1 de
esta misma ejecución. Límite: solo consulta el despliegue de este
GITHUB_SHA; no detecta uno que haya quedado activo de una ejecución anterior
con otro SHA (riesgo que ya existía antes del reintento). Solo se reintenta si
el intento 1 no llegó a crear despliegue: con un estado final del mismo SHA,
reintentar no sirve (verificado en producción).

Modo «previo» (antes de subir y publicar, con la cola mi-clima-publicar
tomada): solo publica si NO existe ningún despliegue de Pages para este
GITHUB_SHA. El 13-dic, un segundo despliegue con el mismo SHA tras un
«deployment_failed» (rayos y clima del mismo push) quedó «exitoso» pero sirvió
archivos de 0 bytes. Por eso cualquier despliegue previo de esta versión,
también «succeed», hace omitir la publicación (los datos ya quedaron guardados;
publica la próxima ejecución, con otro SHA). Si la API no responde lo
esperado, tampoco se publica y la ejecución termina en error.

Uso: python scripts/pages_retry_guard.py [previo]  (lee GITHUB_REPOSITORY,
GITHUB_SHA, GITHUB_TOKEN y GITHUB_OUTPUT). Sin argumento escribe
reintentar=true|false y publicado=true|false; con «previo», publicar=true|false.
"""
import json
import os
import sys
import urllib.error
import urllib.request

# Estados finales según actions/deploy-pages v4 (src/internal/deployment.js):
# «succeed» y los de finalErrorStatus. Cualquier otro se considera activo.
FINAL_STATES = frozenset({
    "succeed",
    "deployment_failed",
    "deployment_perms_error",
    "deployment_content_failed",
    "deployment_cancelled",
    "deployment_lost",
})


def decide(http_status, pages_status):
    """Devuelve (decisión, motivo); decisión: «reintentar», «publicado» o «detener».

    Solo se reintenta si el intento 1 NO llegó a crear despliegue (p. ej. «No
    artifacts named github-pages»). Pages identifica el despliegue por la
    versión (GITHUB_SHA): verificado en producción (ejecuciones 49157452371 y
    49157452485), un nuevo despliegue con un SHA cuyo despliegue ya terminó
    cancelado lee ese mismo estado y falla en 5 s. Por eso un estado final no
    se reintenta. Ante cualquier duda, no reintentar.
    """
    # Verificado en Actions (ejecución 49128822949): para una versión sin
    # despliegue la API responde HTTP 200 con status "" (cadena vacía). Solo esa
    # forma comprobada permite reintentar: un 404 también puede significar falta
    # de acceso, así que se trata como estado desconocido. Un status ausente
    # (None) no se da por vacío.
    if http_status == 200 and pages_status == "":
        return "reintentar", "no existe despliegue de Pages para esta versión (falló antes de crearse)"
    if http_status == 200 and pages_status == "succeed":
        return "publicado", "el despliegue de esta versión terminó con éxito; no hace falta reintentar"
    if http_status == 200 and pages_status in FINAL_STATES:
        return "detener", (f"el despliegue de esta versión terminó en «{pages_status}»; reintentar con el "
                           "mismo SHA leería el mismo estado final")
    if http_status == 200:
        return "detener", f"el despliegue anterior sigue en estado «{pages_status}»; reintentar podría solaparse"
    return "detener", f"no se pudo conocer el estado del despliegue anterior (HTTP {http_status})"


def decide_before(http_status, pages_status):
    """Antes de publicar. Devuelve (decisión, motivo); «publicar», «omitir» o «detener»."""
    if http_status == 200 and pages_status == "":
        return "publicar", "no hay despliegue de Pages para esta versión"
    if http_status == 200 and isinstance(pages_status, str):
        return "omitir", (f"esta versión ya tiene un despliegue de Pages («{pages_status}»); "
                          "no se reutiliza el mismo SHA. Publicará la próxima ejecución")
    return "detener", f"no se pudo confirmar que esta versión no tenga despliegue (HTTP {http_status})"


def fetch_status(repo, sha, token, timeout=20):
    """Devuelve (http_status, status). http_status=None si falla la red."""
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/pages/deployments/{sha}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "mi-clima-rosario-pages-retry-guard",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            data = json.loads(response.read(65536) or b"{}")
            return response.status, data.get("status") if isinstance(data, dict) else None
    except urllib.error.HTTPError as error:
        return error.code, None
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None, None


def main(argv=None):
    argv = sys.argv if argv is None else argv
    mode = argv[1] if len(argv) > 1 else "reintento"
    repo = os.environ["GITHUB_REPOSITORY"]
    sha = os.environ["GITHUB_SHA"]
    token = os.environ["GITHUB_TOKEN"]
    http_status, pages_status = fetch_status(repo, sha, token)
    if mode == "previo":
        decision, reason = decide_before(http_status, pages_status)
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            out.write(f"publicar={'true' if decision == 'publicar' else 'false'}\n")
        if decision == "publicar":
            print(f"Se publica: {reason}")
            return 0
        if decision == "omitir":
            print(f"::warning::No se publica: {reason}")
            return 0
        print(f"::error::No se publica: {reason}")
        return 1
    if mode != "reintento":
        raise SystemExit(f"modo desconocido: {mode}")
    decision, reason = decide(http_status, pages_status)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"reintentar={'true' if decision == 'reintentar' else 'false'}\n")
        out.write(f"publicado={'true' if decision == 'publicado' else 'false'}\n")
    if decision == "reintentar":
        print(f"::warning::Se reintenta la publicación: {reason}")
        return 0
    if decision == "publicado":
        print(f"::warning::No se reintenta: {reason}")
        return 0
    print(f"::error::No se reintenta la publicación: {reason}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
