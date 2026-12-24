"""Modular FastAPI route registrars for the OARadar local Web console."""

from oa_knowledge.web.routers.collection import register_collection_routes
from oa_knowledge.web.routers.overview import register_overview_routes
from oa_knowledge.web.routers.settings import register_settings_routes
from oa_knowledge.web.routers.workflows import register_workflow_routes

__all__ = [
    "register_collection_routes",
    "register_overview_routes",
    "register_settings_routes",
    "register_workflow_routes",
]
