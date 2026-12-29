"""Entry point kept at the repository root so existing commands still work:

    uvicorn main:app --host 0.0.0.0 --port 8000

The application lives in the ``mtrends`` package (see ARCHITECTURE.md).
"""
import os

from mtrends.app import create_app

app = create_app()

if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), proxy_headers=True)
