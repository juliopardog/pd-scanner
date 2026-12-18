"""Authenticated portal and account registry."""
from fastapi import APIRouter, Depends, HTTPException

from . import portals


def make_router(auth):
    router = APIRouter(prefix="/api/portals", tags=["portals"], dependencies=[Depends(auth)])

    def call(fn, *args):
        try:
            return fn(*args)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except LookupError:
            raise HTTPException(404, "Portal not found.") from None

    @router.get("")
    def listing(category: str | None = None, status: str | None = None,
                state_region: str | None = None, q: str | None = None):
        """Filters narrow items and filtered_count. Summary counts the entire registry."""
        return call(portals.registry, category, status, state_region, q)

    @router.post("", status_code=201)
    def create(body: dict):
        return call(portals.save, body)

    @router.get("/{portal_id}")
    def detail(portal_id: int):
        return call(portals.get, portal_id)

    @router.patch("/{portal_id}")
    @router.put("/{portal_id}")
    def update(portal_id: int, body: dict):
        return call(portals.save, body, portal_id)

    @router.delete("/{portal_id}")
    def delete(portal_id: int):
        return call(portals.remove, portal_id)

    return router
