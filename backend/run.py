import os
import uvicorn

if __name__ == "__main__":
    # Local development helper. Auto-reload and binding to all interfaces are
    # opt-in so a stray `python run.py` never exposes a reloading server.
    #   DEV_RELOAD=1   -> enable auto-reload
    #   HOST=0.0.0.0   -> listen on all interfaces (default: 127.0.0.1)
    #   PORT=8000
    uvicorn.run(
        "app:app",
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "8000")),
        reload=os.getenv("DEV_RELOAD") == "1",
    )
