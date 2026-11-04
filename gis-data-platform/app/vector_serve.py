"""ENGINE: vector sets - build queue (internal) and serving metadata
(TileJSON, MapLibre style, ArcGIS VectorTileServer; public read-only).
See docs/vector-contract.md."""
from __future__ import annotations

from fastapi import APIRouter

router = APIRouter()
