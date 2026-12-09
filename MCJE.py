import argparse
import asyncio
import json
import os
import time
from typing import Any

from aiohttp import web
from aiortc import RTCPeerConnection, RTCSessionDescription, VideoStreamTrack
from av import VideoFrame


def mission_log(level: str, message: str) -> None:
    """探検ログ出力"""
    print(f"[{level}] {message}", flush=True)


class ScreenCaptureTrack(VideoStreamTrack):
    """仮想画面のフレームを WebRTC VideoStreamTrack として流す土台"""

    kind = "video"

    def __init__(self, width: int = 1280, height: int = 720, fps: int = 15, display: str = ":99") -> None:
        super().__init__()
        self.width = width
        self.height = height
        self.fps = fps
        self.display = display
        self._frame_count = 0
        self._last_log_t = 0.0
        mission_log("CAPTURE_INIT", f"画面トラック初期化: display={display}, size={width}x{height}, fps={fps}")

    async def _capture_frame(self) -> VideoFrame:
        """
        ここで仮想画面(self.display)からフレームを取得する。
        まずは疎通確認用にカラーバー/ステータス付きフレームを生成し、
        実キャプチャ(mss / x11grab / PIL 等)へ差し替えやすい形にしている。
        """
        now = time.monotonic()
        if now - self._last_log_t >= 10.0:
            self._last_log_t = now
            mission_log("CAPTURE_HEARTBEAT", f"フレーム生成中: count={self._frame_count}, display={self.display}")

        import numpy as np

        img = np.zeros((self.height, self.width, 3), dtype=np.uint8)
        shift = (self._frame_count * 4) % max(1, self.width)
        img[:, shift : min(self.width, shift + 40)] = [56, 189, 248]
        img[0:24, 0:24] = [34, 197, 94]

        frame = VideoFrame.from_ndarray(img, format="rgb24")
        self._frame_count += 1
        return frame

    async def recv(self) -> VideoFrame:
        pts, time_base = await self.next_timestamp()
        frame = await self._capture_frame()
        frame.pts = pts
        frame.time_base = time_base
        return frame


def handle_input_payload(payload: dict[str, Any]) -> None:
    """DataChannel 'input' で届いた JSON イベントを処理するフック"""
    ev_type = payload.get("type", "unknown")
    if ev_type == "key":
        mission_log(
            "INPUT_KEY",
            f"state={payload.get('state')} code={payload.get('code')} key={payload.get('key')} repeat={payload.get('repeat', False)}",
        )
    elif ev_type.startswith("pointer_"):
        mission_log(
            "INPUT_PTR",
            f"type={ev_type} ptr={payload.get('pointerType')} btn={payload.get('button')} x={payload.get('x')} y={payload.get('y')} nx={payload.get('nx')} ny={payload.get('ny')}",
        )
    else:
        mission_log("INPUT_OTHER", f"payload={json.dumps(payload, ensure_ascii=False)}")


def build_app(
    pcs: set[RTCPeerConnection],
    width: int,
    height: int,
    fps: int,
    display: str,
) -> web.Application:
    """Offer 受信とヘルス確認を行う HTTP アプリを構築する"""
    cors_headers = {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "POST, GET, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
    }

    async def options_handler(_request: web.Request) -> web.Response:
        return web.Response(status=204, headers=cors_headers)

    async def health_handler(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "peers": len(pcs)}, headers=cors_headers)

    async def offer_handler(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception as exc:
            mission_log("SIGNAL_ERR", f"Offer JSON パース失敗: {exc}")
            return web.json_response({"error": "invalid json"}, status=400, headers=cors_headers)

        sdp = body.get("sdp")
        sdp_type = body.get("type")
        if not sdp or not sdp_type:
            mission_log("SIGNAL_ERR", "Offer に sdp または type がありません")
            return web.json_response({"error": "missing sdp or type"}, status=400, headers=cors_headers)

        pc = RTCPeerConnection()
        pcs.add(pc)
        mission_log("PEER_ADD", f"新規 PeerConnection 登録 (接続数={len(pcs)})")

        prev_conn_state = ""
        prev_ice_state = ""

        @pc.on("connectionstatechange")
        async def on_connectionstatechange() -> None:
            nonlocal prev_conn_state
            cur = pc.connectionState
            if cur != prev_conn_state:
                mission_log("CONN_STATE", f"PeerConnection 状態変化: {prev_conn_state or 'INIT'} -> {cur}")
                prev_conn_state = cur
            if cur in ("failed", "closed", "disconnected"):
                pcs.discard(pc)
                await pc.close()
                mission_log("PEER_REMOVE", f"PeerConnection 終了・解除 (残り接続数={len(pcs)})")

        @pc.on("iceconnectionstatechange")
        async def on_iceconnectionstatechange() -> None:
            nonlocal prev_ice_state
            cur = pc.iceConnectionState
            if cur != prev_ice_state:
                mission_log("ICE_STATE", f"ICE 状態変化: {prev_ice_state or 'INIT'} -> {cur}")
                prev_ice_state = cur

        @pc.on("datachannel")
        def on_datachannel(channel) -> None:
            mission_log("DC_OPEN_EVT", f"DataChannel 受信: label={channel.label}")

            @channel.on("open")
            def on_open() -> None:
                mission_log("DC_STATE", f"DataChannel '{channel.label}' -> OPEN")
                channel.send(json.dumps({"type": "hello", "message": "Action WebRTC bridge ready"}))

            @channel.on("close")
            def on_close() -> None:
                mission_log("DC_STATE", f"DataChannel '{channel.label}' -> CLOSE")

            @channel.on("message")
            def on_message(message: Any) -> None:
                if isinstance(message, bytes):
                    text = message.decode("utf-8", errors="replace")
                else:
                    text = str(message)
                try:
                    data = json.loads(text)
                    if isinstance(data, dict):
                        handle_input_payload(data)
                        return
                except json.JSONDecodeError:
                    pass
                mission_log("DC_RAW", f"非JSONメッセージ受信: {text}")

        video_track = ScreenCaptureTrack(width=width, height=height, fps=fps, display=display)
        pc.addTrack(video_track)
        mission_log("TRACK_ADD", "VideoStreamTrack を PeerConnection に追加完了")

        await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type=sdp_type))
        answer = await pc.createAnswer()
        await pc.setLocalDescription(answer)
        mission_log("ANSWER_READY", "SDP Answer 生成完了 -> HTML へ返却")

        return web.json_response(
            {
                "sdp": pc.localDescription.sdp,
                "type": pc.localDescription.type,
            },
            headers=cors_headers,
        )

    app = web.Application()
    app.router.add_route("OPTIONS", "/offer", options_handler)
    app.router.add_route("OPTIONS", "/health", options_handler)
    app.router.add_get("/health", health_handler)
    app.router.add_post("/offer", offer_handler)
    return app


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Gemini programming隊 WebRTC Bridge (Actions側)")
    parser.add_argument("--host", default="127.0.0.1", help="リッスンホスト")
    parser.add_argument("--port", type=int, default=8080, help="リッスンポート")
    parser.add_argument("--width", type=int, default=1280, help="映像幅")
    parser.add_argument("--height", type=int, default=720, help="映像高さ")
    parser.add_argument("--fps", type=int, default=15, help="目標FPS")
    parser.add_argument("--display", default=os.environ.get("DISPLAY", ":99"), help="対象ディスプレイ")
    return parser.parse_args()


async def run_server(args: argparse.Namespace) -> None:
    pcs: set[RTCPeerConnection] = set()
    app = build_app(
        pcs=pcs,
        width=args.width,
        height=args.height,
        fps=args.fps,
        display=args.display,
    )
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, args.host, args.port)
    await site.start()
    mission_log("SERVER_START", f"WebRTC ブリッジ起動完了: http://{args.host}:{args.port} (display={args.display})")

    try:
        while True:
            await asyncio.sleep(3600)
    except (asyncio.CancelledError, KeyboardInterrupt):
        mission_log("SERVER_STOP", "終了シグナル受信 -> クリーンアップ開始")
    finally:
        for pc in list(pcs):
            await pc.close()
        pcs.clear()
        await runner.cleanup()
        mission_log("SERVER_EXIT", "WebRTC ブリッジ停止完了")


def main() -> None:
    args = parse_args()
    asyncio.run(run_server(args))


if __name__ == "__main__":
    main()
