"""WebSocket endpoints — clients subscribe to a flow's run events, and to the
edits made to a project (app.services.flow_ops)."""
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from app.auth.guard import authorize_ws
from app.auth.providers import get_provider
from app.core.ws_manager import ws_manager
from app.services import flow_ops
from starlette.concurrency import run_in_threadpool

router = APIRouter()


@router.websocket("/flow/{flow_id}")
async def flow_ws(flow_id: str, websocket: WebSocket):
    # Run events carry node names, row counts and errors
    await _serve(websocket, flow_id, "data.view", lambda: flow_ops.project_of_flow(flow_id))


@router.websocket("/project/{project_id}")
async def project_ws(project_id: str, websocket: WebSocket):
    # Edits carry node code
    await _serve(websocket, f"project:{project_id}", "projects.view", lambda: project_id)


async def _serve(websocket: WebSocket, channel: str, permission: str, project) -> None:
    async def allowed() -> bool:
        pid = await run_in_threadpool(project) if get_provider().scoped else None
        return await authorize_ws(websocket, permission, pid) is not None

    # Signed-in only. 4401 tells the app to show the sign-in screen.
    if not await allowed():
        await websocket.accept()              # accepted first, so the browser sees the code
        await websocket.close(code=4401)
        return
    await ws_manager.connect(channel, websocket)
    try:
        while True:
            # Keep connection alive; client can send "ping"
            data = await websocket.receive_text()
            if data == "ping":
                # The app pings every 20 s: a session ended since (signed out,
                # password changed, idle) closes the socket within that time
                if not await allowed():
                    ws_manager.disconnect(channel, websocket)
                    await websocket.close(code=4401)
                    return
                await websocket.send_text('{"type":"pong"}')
    except WebSocketDisconnect:
        ws_manager.disconnect(channel, websocket)
