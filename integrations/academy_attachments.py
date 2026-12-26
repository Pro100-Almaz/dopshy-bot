"""File store for academy comment attachments. Files are never served directly:
the comments route reads them back through `load`."""

import os
import uuid


def _base() -> str:
    return os.getenv("ACADEMY_ATTACHMENTS_DIR", "data/academy_attachments")


def _path(name: str) -> str:
    # basename: a stored value can never point outside the store.
    return os.path.join(_base(), os.path.basename(name))


def save(data: bytes) -> str:
    """Write `data` under a fresh uuid4 name; return that name (stored in the DB)."""
    os.makedirs(_base(), exist_ok=True)
    name = uuid.uuid4().hex
    with open(_path(name), "wb") as f:
        f.write(data)
    return name


def load(name: str) -> bytes:
    with open(_path(name), "rb") as f:
        return f.read()


def delete(name: str) -> None:
    try:
        os.remove(_path(name))
    except FileNotFoundError:
        pass
