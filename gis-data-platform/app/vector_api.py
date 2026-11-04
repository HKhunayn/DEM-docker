"""DATA-PLATFORM: vector sets (borders, OSM basemap, imported files) -
providers, download/import jobs, list, delete, hand-off to the engine.
See docs/vector-contract.md."""
from __future__ import annotations

from fastapi import APIRouter

router = APIRouter()
