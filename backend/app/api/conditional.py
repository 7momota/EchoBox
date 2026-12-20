"""Conditional reads run after authentication and FastAPI response validation."""
import hashlib

from fastapi import Request, Response
from fastapi.routing import APIRoute


# Only stable read models. Never tag exports, transient device state or streams.
_READS = {
    "list_items", "get_item", "get_item_facets", "get_review_items", "plan", "overview",
    "list_todos", "replacements", "list_collections", "list_digests", "get_token_usage",
    "get_knowledge_graph", "get_telemetry_analytics", "list_dossiers", "list_rules",
    "get_settings_snapshot", "list_backups",
}


class ConditionalRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()
        if self.name not in _READS:
            return handler

        async def conditional(request: Request) -> Response:
            response = await handler(request)
            if (request.method != "GET" or response.status_code != 200
                    or response.media_type != "application/json" or not hasattr(response, "body")):
                return response
            digest = hashlib.sha256(response.body).hexdigest()[:32]
            tag = f'W/"{digest}"'
            response.headers["ETag"] = tag
            candidates = request.headers.get("if-none-match", "").split(",")
            if any(c.strip().removeprefix("W/") in ("*", tag[2:]) for c in candidates):
                headers = {"ETag": tag}
                if cache_control := response.headers.get("cache-control"):
                    headers["Cache-Control"] = cache_control
                return Response(status_code=304, headers=headers)
            return response

        return conditional
