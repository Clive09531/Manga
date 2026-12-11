"""Persistent warm Mokuro (`MangaPageOcr`) worker executed inside MangaOCRTool's venv.

Keeping `MangaPageOcr` loaded in memory eliminates the 8-12s PyTorch cold-start penalty,
allowing live browser screenshots from online manga readers (e.g. lulumiru.com) to be
OCR'd offline in ~0.5-1.2s with 0 Gemini image tokens.
"""

from __future__ import annotations

import json
import sys


def main() -> None:
    from mokuro import MangaPageOcr

    mpocr = MangaPageOcr()
    sys.stdout.write("MOKURO_READY\n")
    sys.stdout.flush()

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            if req.get("cmd") == "quit":
                break
            img_path = req["img_path"]
            result = mpocr(img_path)
            payload = json.dumps({"ok": True, "result": result}, ensure_ascii=False)
        except Exception as exc:
            payload = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

        sys.stdout.write(f"MOKURO_JSON:{payload}\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
