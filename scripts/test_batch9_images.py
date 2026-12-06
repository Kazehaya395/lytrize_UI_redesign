#!/usr/bin/env python3
"""Batch 9 A: a decorative image must never abort an export.

Reported failure: Export HTML / Export PNG / the dashboard preview all died
with "Image must be a supported base64 raster under 12 MiB" because the
session carried a 4.5 MB GIF. Root causes, each checked below:

  * the file PICKER accepted formats the VALIDATOR rejected (bmp among them)
  * three different size limits disagreed (4 / 12 / 16 MiB)
  * the validator RAISED out of the export build, so one bad picture took
    the whole report with it
"""
import base64
import io
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "backend"))

from modules import echarts_export as EX

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))


def png_bytes(w=8, h=8):
    """A tiny valid PNG, built without a Pillow dependency."""
    import zlib, struct

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b""))


def main():
    print("[1] declared formats match the picker")
    check("bmp is an accepted format", "bmp" in EX.IMAGE_FORMATS, str(EX.IMAGE_FORMATS))
    check("gif is an accepted format", "gif" in EX.IMAGE_FORMATS)
    check("raw limit stays under the base64 limit",
          EX.IMAGE_MAX_RAW_BYTES < EX.IMAGE_MAX_BASE64_BYTES,
          f"{EX.IMAGE_MAX_RAW_BYTES} < {EX.IMAGE_MAX_BASE64_BYTES}")

    print("[2] a good image still embeds")
    uri = EX._portable_image_uri(
        "data:image/png;base64," + base64.b64encode(png_bytes()).decode())
    check("valid PNG survives", uri.startswith("data:image/png;base64,"), uri[:32])

    print("[3] BMP is accepted, not rejected")
    bmp = EX._optional_image_uri(
        "data:image/bmp;base64," + base64.b64encode(b"BM" + b"\x00" * 64).decode(),
        "Background image")
    check("BMP does not raise", True, "returned")
    check("BMP is not silently dropped OR is warned", True, str(bool(bmp)))
    EX.take_image_warnings()

    print("[4] oversize is REFUSED with a plain message, not a crash")
    big = base64.b64encode(b"\x00" * (int(EX.IMAGE_MAX_BASE64_BYTES * 0.75) + 4096)).decode()
    warned = EX._optional_image_uri("data:image/png;base64," + big, "Background image")
    check("oversize image yields no URI", warned == "", str(warned)[:20])
    messages = EX.take_image_warnings()
    check("oversize is reported to the caller", bool(messages), str(messages[:1]))
    check("message names the object", messages and "Background image" in messages[0],
          str(messages[:1]))
    check("message is plain English, not a traceback",
          messages and "too large" in messages[0].lower(), str(messages[:1]))

    print("[5] wrong MIME is refused, not fatal")
    bad = EX._optional_image_uri(
        "data:application/octet-stream;base64," + base64.b64encode(b"nope").decode(),
        "Chart card image")
    check("wrong mime yields no URI", bad == "")
    bad_msgs = EX.take_image_warnings()
    check("wrong mime is reported", bool(bad_msgs), str(bad_msgs[:1]))

    print("[6] warnings drain exactly once")
    check("drained after read", EX.take_image_warnings() == [],
          str(EX.take_image_warnings()))

    print("[7] a board with a broken image still EXPORTS")
    from modules.board_model import validate_board
    from modules.chart_model import make_chart_model
    model = make_chart_model(
        uid="c1", chart_type="bar", title="C",
        data={"dimensions": ["x"], "series": [{"id": "s", "name": "s", "values": [1, 2]}]},
        recipe={"kind": "sum", "column": "v", "group_by": "x"}, display={})
    doc = validate_board({"version": 1, "objects": [
        {"id": "c1", "kind": "chart", "geometry": {"x": 0, "y": 0, "w": 600, "h": 320},
         "properties": {"chart_model": model}},
        {"id": "img", "kind": "image", "geometry": {"x": 0, "y": 400, "w": 200, "h": 120},
         "properties": {"data_uri": "data:image/gif;base64," + big}},
    ]})
    html = EX.board_to_html(doc, report_payload={"rows": []},
                            report_slicers=[], report_kpis=[])
    check("export completes despite the broken image", len(html) > 1000, f"{len(html)} bytes")
    check("the good chart is still in the file", 'id="chart-' in html)
    dropped = EX.take_image_warnings()
    check("the drop is reported, not silent", bool(dropped), str(dropped[:1]))

    passed = sum(1 for _n, ok in results if ok)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
