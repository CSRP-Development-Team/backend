import httpx

_clients: dict[str, httpx.AsyncClient] = {}


def client(name: str, **kwargs) -> httpx.AsyncClient:
    existing = _clients.get(name)
    if existing is not None and not existing.is_closed:
        return existing

    kwargs.setdefault("timeout", httpx.Timeout(15.0, connect=5.0))
    kwargs.setdefault("follow_redirects", True)
    created = httpx.AsyncClient(**kwargs)
    _clients[name] = created
    return created


async def close_all() -> None:
    for existing in _clients.values():
        if not existing.is_closed:
            await existing.aclose()
    _clients.clear()
