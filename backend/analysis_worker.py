import json
import sys
import traceback
from pathlib import Path

from analysis_core import analyze_video


def main():
    if len(sys.argv) != 3:
        raise SystemExit("Usage: analysis_worker.py <video_path> <result_path>")

    video_path = Path(sys.argv[1])
    result_path = Path(sys.argv[2])

    try:
        payload = {"ok": True, "result": analyze_video(video_path)}
    except Exception as error:
        traceback.print_exc()
        payload = {"ok": False, "error": str(error)}

    result_path.write_text(json.dumps(payload), encoding="utf-8")


if __name__ == "__main__":
    main()
