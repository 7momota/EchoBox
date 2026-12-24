"""Provide negotiation context while FastAPI runs authentication, validation and the endpoint."""

from fastapi import Request, Response
from fastapi.routing import APIRoute

from app.core.response_cache import ReadRequest, accepts_gzip, matches, read_request, weak_tag


# Only stable read models. Never tag exports, transient device state or streams.
_READS = {
    "list_items", "get_item", "get_item_facets", "get_item_snapshot", "get_review_items",
    "plan", "overview", "list_todos", "replacements", "list_collections", "list_digests",
    "get_token_usage", "get_knowledge_graph", "get_graph_neighbors", "get_telemetry_analytics",
    "list_dossiers", "get_dossier", "list_rules", "get_settings_snapshot", "list_backups",
}


class ConditionalRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()
        if self.name not in _READS:
            return handler

        async def conditional(request: Request) -> Response:
            if request.method != "GET":
                return await handler(request)
            ctx = ReadRequest(self.name, request.headers.get("if-none-match", ""),
                              accepts_gzip(request.headers.get("accept-encoding", "")))
            token = read_request.set(ctx)
            try:
                response = await handler(request)
            finally:
                read_request.reset(token)
            if ("etag" in response.headers or response.status_code != 200
                    or response.media_type != "application/json" or not hasattr(response, "body")):
                return response
            tag = weak_tag(response.body)
            response.headers["ETag"] = tag
            if matches(ctx.if_none_match, tag):
                headers = {"ETag": tag}
                if cache_control := response.headers.get("cache-control"):
                    headers["Cache-Control"] = cache_control
                return Response(status_code=304, headers=headers)
            return response

        return conditional
