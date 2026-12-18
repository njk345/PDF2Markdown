"""Tiny stand-in for httpx, used only so src/main.py imports offline (downloads are patched in tests)."""


class HTTPError(Exception):
    pass


class Timeout:
    def __init__(self, *args, **kwargs):
        pass


class AsyncClient:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False
