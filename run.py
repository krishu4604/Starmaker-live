"""Entrypoint for StarMaker Go Live standalone web studio."""
import os
import uvicorn


def _default_host() -> str:
    if any(os.environ.get(k) for k in ("PORT", "RENDER", "RAILWAY_ENVIRONMENT", "FLY_APP_NAME", "K_SERVICE")):
        return "0.0.0.0"
    return "127.0.0.1"


if __name__ == "__main__":
    host = os.environ.get("GOLIVE_HOST") or _default_host()
    port = int(os.environ.get("PORT") or os.environ.get("GOLIVE_PORT") or "8080")
    uvicorn.run("app.main:app", host=host, port=port, workers=1, reload=False)
