"""Entry point: starts the FastAPI backend and opens the browser."""
import threading
import webbrowser

import uvicorn

HOST = "127.0.0.1"
PORT = 8765


def _open_browser() -> None:
    webbrowser.open(f"http://{HOST}:{PORT}")


if __name__ == "__main__":
    threading.Timer(1.5, _open_browser).start()
    uvicorn.run("backend.main:app", host=HOST, port=PORT)
