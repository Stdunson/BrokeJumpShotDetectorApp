import asyncio
import json
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from slowapi import Limiter
from slowapi.middleware import SlowAPIMiddleware
from slowapi.util import get_remote_address

load_dotenv()

logger = logging.getLogger(__name__)
MODEL_WEIGHTS_PATH = Path(os.getenv(
    "MODEL_WEIGHTS_PATH",
    Path(__file__).parent.parent / "MLweights" / "broke_jump_shot_detector_weights_v5.pth"
))
API_KEY = os.getenv("API_KEY")
MAX_VIDEO_MB = int(os.getenv("MAX_VIDEO_MB", "25"))
MAX_ADMITTED_ANALYSES = 2

analysis_semaphore = asyncio.Semaphore(1)
admitted_analyses = 0
limiter = Limiter(
    key_func=get_remote_address,
    default_limits=["10/minute"]
)

app = FastAPI(
    title="Broke Jumpshot Detector API",
    version="1.0.0"
)

app.state.limiter = limiter
app.add_middleware(SlowAPIMiddleware)


async def _write_upload(file: UploadFile, destination: Path):
    size = 0
    with destination.open("wb") as output:
        while chunk := await file.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_VIDEO_MB * 1024 * 1024:
                raise HTTPException(
                    status_code=413,
                    detail=f"Video file size exceeds the maximum limit of {MAX_VIDEO_MB} MB"
                )
            output.write(chunk)


async def _run_analysis_worker(video_path: Path, result_path: Path):
    worker_path = Path(__file__).with_name("analysis_worker.py")
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(worker_path),
        str(video_path),
        str(result_path),
        cwd=str(Path(__file__).parent.parent),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )

    try:
        stdout, stderr = await process.communicate()
    except asyncio.CancelledError:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except asyncio.TimeoutError:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
        raise

    if process.returncode != 0 or not result_path.is_file():
        logger.error(
            "Analysis worker failed (exit=%s). stdout=%s stderr=%s",
            process.returncode,
            stdout.decode(errors="replace")[-2000:],
            stderr.decode(errors="replace")[-2000:]
        )
        raise HTTPException(status_code=500, detail="Analysis worker failed")

    try:
        payload = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        logger.exception("Could not read the analysis worker result")
        raise HTTPException(status_code=500, detail="Invalid analysis worker response") from error

    if not payload.get("ok"):
        logger.error(
            "Video analysis failed: %s. Worker stderr=%s",
            payload.get("error", "Unknown worker error"),
            stderr.decode(errors="replace")[-2000:]
        )
        raise HTTPException(status_code=400, detail=f"Error processing video: {payload.get('error', 'Unknown error')}")

    result = payload.get("result")
    if not isinstance(result, dict):
        logger.error("Analysis worker returned an invalid result payload")
        raise HTTPException(status_code=500, detail="Invalid analysis worker response")

    return result


@app.get("/health")
async def health_check():
    return {
        "status": "healthy",
        "model_loaded": False,
        "model_available": MODEL_WEIGHTS_PATH.is_file(),
        "model_load_mode": "isolated per request",
        "device": "selected per worker"
    }


@app.post("/analyze")
@limiter.limit("5/minute")
async def analyze_video(request: Request, file: UploadFile = File(...)):
    global admitted_analyses

    if request.headers.get("X-API-KEY") != API_KEY:
        raise HTTPException(status_code=401, detail="Unauthorized")

    filename = file.filename or ""
    suffix = Path(filename).suffix.lower()
    if suffix not in {".mp4", ".mov", ".avi", ".mkv"}:
        raise HTTPException(status_code=400, detail="Invalid video format. Supported: mp4, mov, avi, mkv")

    if admitted_analyses >= MAX_ADMITTED_ANALYSES:
        raise HTTPException(
            status_code=503,
            detail="Analysis queue is full. Please retry shortly.",
            headers={"Retry-After": "5"}
        )

    if not MODEL_WEIGHTS_PATH.is_file():
        raise HTTPException(status_code=500, detail="Model weights are not available")

    admitted_analyses += 1
    temp_dir = None
    acquired_worker_slot = False

    try:
        temp_dir = tempfile.mkdtemp(prefix="broke-shot-")
        request_dir = Path(temp_dir)
        video_path = request_dir / f"upload{suffix}"
        result_path = request_dir / "result.json"
        await _write_upload(file, video_path)

        await analysis_semaphore.acquire()
        acquired_worker_slot = True
        result = await _run_analysis_worker(video_path, result_path)
        return JSONResponse(result)
    finally:
        try:
            await file.close()
        finally:
            if acquired_worker_slot:
                analysis_semaphore.release()
            admitted_analyses -= 1
            if temp_dir is not None:
                shutil.rmtree(temp_dir)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
