import uvicorn

from app import config

if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host=config.BIND_HOST,
        port=config.BIND_PORT,
        log_level="info",
    )
