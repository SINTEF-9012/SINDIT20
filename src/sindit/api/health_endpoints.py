from fastapi import Response
from fastapi.responses import JSONResponse
from sindit.api.api import app
from sindit.api.errors import KG_UNAVAILABLE
from sindit.initialize_kg_connectors import sindit_kg_connector


@app.get("/health/live", tags=["Health"], status_code=204)
async def get_live_status():
    return Response(status_code=204)


@app.get(
    "/health/ready",
    tags=["Health"],
    status_code=204,
    responses={503: {"description": KG_UNAVAILABLE}},
)
def get_ready_status():
    """204 while GraphDB answers a trivial query within a few seconds, 503
    otherwise (BE-77). A plain ``def``: the check blocks (BE-24)."""
    if sindit_kg_connector.is_ready():
        return Response(status_code=204)
    return JSONResponse(status_code=503, content={"detail": KG_UNAVAILABLE})
