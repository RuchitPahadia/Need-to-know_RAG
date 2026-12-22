"""Create, find and delete OpenFGA stores, and upload authz/model.json."""

from __future__ import annotations

import json

import httpx

from core.config import PROJECT_ROOT, Settings

MODEL_JSON = PROJECT_ROOT / "authz" / "model.json"


def init_authz_store(settings: Settings, *, name: str = "nkrag") -> tuple[str, str]:
    """Create (or reuse) an OpenFGA store and upload authz/model.json. Returns (store_id, model_id)."""
    model = json.loads(MODEL_JSON.read_text(encoding="utf-8"))
    with httpx.Client(base_url=settings.openfga_api_url, timeout=10) as http:
        store_id = settings.openfga_store_id
        if not store_id or http.get(f"/stores/{store_id}").status_code != 200:
            resp = http.post("/stores", json={"name": name})
            resp.raise_for_status()
            store_id = resp.json()["id"]
        resp = http.post(f"/stores/{store_id}/authorization-models", json=model)
        resp.raise_for_status()
        return store_id, resp.json()["authorization_model_id"]


def find_stores(api_url: str, name: str) -> list[str]:
    """Ids of every store with exactly this name (OpenFGA does not keep names unique)."""
    found: list[str] = []
    token = ""
    with httpx.Client(base_url=api_url, timeout=10) as http:
        while True:
            params: dict[str, str | int] = {"page_size": 100}
            if token:
                params["continuation_token"] = token
            resp = http.get("/stores", params=params)
            resp.raise_for_status()
            body = resp.json()
            found += [s["id"] for s in body.get("stores", []) if s.get("name") == name]
            token = body.get("continuation_token") or ""
            if not token:
                return found


def delete_store(api_url: str, store_id: str) -> None:
    """Delete one store. A store that is already gone is not an error."""
    with httpx.Client(base_url=api_url, timeout=10) as http:
        resp = http.delete(f"/stores/{store_id}")
        if resp.status_code != 404:
            resp.raise_for_status()
