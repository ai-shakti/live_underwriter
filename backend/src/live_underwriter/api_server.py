"""Run the FastAPI server: ``live-underwriter-api`` or ``python -m live_underwriter.api_server``.

Secure by default: binds to loopback only, no auto-reload, and refuses to start
unauthenticated on any other interface (see ``security.check_startup_security``).

    API_HOST=0.0.0.0 API_KEYS="alice:reviewer:<key>" live-underwriter-api
"""

from __future__ import annotations

import os

import uvicorn

from live_underwriter import security


def main() -> None:
    host = os.getenv("API_HOST", "127.0.0.1")
    port = int(os.getenv("API_PORT", "8000"))
    security.check_startup_security(host)
    os.environ["LU_BIND_HOST"] = host  # lets the app lifespan re-verify (inherited by reload workers)
    reload = os.getenv("API_RELOAD", "").lower() in {"1", "true", "yes"}
    uvicorn.run("live_underwriter.api:app", host=host, port=port, reload=reload)


if __name__ == "__main__":
    main()
