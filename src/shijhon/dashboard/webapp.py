"""Install the dashboard under its public path, including any server prefix."""

from __future__ import annotations

from jinja2 import Environment
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from shijhon.dashboard.context import legal_context


def routes(path: str, env: Environment) -> list[Route]:
    headers = {"cache-control": "no-cache", "x-content-type-options": "nosniff"}

    async def manifest(request: Request) -> Response:
        return JSONResponse(
            {
                "name": "Shijhon",
                "short_name": "Shijhon",
                "id": f"{path}/",
                "start_url": f"{path}/home",
                "scope": f"{path}/",
                "display": "standalone",
                "background_color": "#ecefed",
                "theme_color": "#285746",
                "icons": [
                    {
                        "src": f"{path}/static/shijhon-{size}.png",
                        "sizes": f"{size}x{size}",
                        "type": "image/png",
                        "purpose": purpose,
                    }
                    for size, purpose in ((192, "any"), (512, "any"), (512, "maskable"))
                ],
            },
            media_type="application/manifest+json",
            headers=headers,
        )

    async def worker(request: Request) -> Response:
        # Embed only public, account-independent markup. The browser can start
        # offline without keeping a copy of any dashboard response.
        offline = env.get_template("offline.html").render(prefix=path, **legal_context())
        script = env.get_template("worker.js").render(offline=offline)
        return Response(script, media_type="text/javascript", headers=headers)

    return [Route("/manifest.webmanifest", manifest), Route("/worker.js", worker)]
