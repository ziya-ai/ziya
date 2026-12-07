"""The transcript's copy of a tool image is bounded (app/utils/display_image.py).

Flight report of 2026-12-07: one in-flight turn held 96.8 MB of text and the
tab died.  The text grew by 6216 and 3378 KB at a time: each rendered
diagram was inlined at full size as a base64 data URI.
"""
import base64
import inspect
import io
import os

from PIL import Image, ImageDraw

from app.utils import display_image as di


def _png(size, noise_rows=0, mode="RGBA"):
    image = Image.new(mode, size, (30, 30, 30, 255) if mode == "RGBA" else (30, 30, 30))
    draw = ImageDraw.Draw(image)
    for i in range(60):
        draw.rectangle([40 + i * 37 % size[0], 40 + i * 53 % size[1],
                        200 + i * 37 % size[0], 120 + i * 53 % size[1]], outline=(200, 200, 255))
    if noise_rows:
        channels = len(mode)
        strip = Image.frombytes(mode, (size[0], noise_rows), os.urandom(size[0] * noise_rows * channels))
        image.paste(strip, (0, size[1] - noise_rows))
    out = io.BytesIO()
    image.save(out, "PNG")
    return base64.b64encode(out.getvalue()).decode("ascii")


def _decode(uri):
    head, data = uri.split(",", 1)
    return head, Image.open(io.BytesIO(base64.b64decode(data)))


def test_a_small_image_is_passed_through_unchanged():
    data = _png((400, 300))
    assert len(data) <= di.MAX_INLINE_CHARS                     # control: it is small
    assert di.display_data_uri("image/png", data) == f"data:image/png;base64,{data}"


def test_a_large_image_is_scaled_under_the_limit_and_keeps_its_shape():
    data = _png((5000, 9000), noise_rows=300)
    assert len(data) > 4 * di.MAX_INLINE_CHARS                  # control: it is large
    uri = di.display_data_uri("image/png", data)
    head, shown = _decode(uri)
    assert head == "data:image/webp;base64"
    assert len(uri) <= di.MAX_INLINE_CHARS + len(head) + 1
    assert max(shown.size) <= di.MAX_EDGE
    assert abs(shown.size[0] / shown.size[1] - 5000 / 9000) < 0.01
    assert shown.mode == "RGBA"                                  # transparency kept


def test_an_image_that_does_not_fit_at_first_is_scaled_further():
    data = _png((3000, 3000), noise_rows=3000, mode="RGB")      # noise: compresses badly
    uri = di.display_data_uri("image/png", data)
    assert uri is not None
    _head, shown = _decode(uri)
    assert max(shown.size) < di.MAX_EDGE                        # the first size was too big
    assert len(uri.split(",", 1)[1]) <= di.MAX_INLINE_CHARS


def test_data_that_is_not_an_image_gives_no_picture():
    assert di.display_data_uri("image/png", "AAAA" * 200_000) is None


def test_the_tool_display_event_carries_the_bounded_copy():
    from app import tool_execution
    src = inspect.getsource(tool_execution.execute_single_tool)
    assert "asyncio.to_thread(" in src and "display_data_uri, _media, _src['data'])" in src
    # The full-size URI is no longer built for display.
    assert 'f"data:{_media};base64,' not in src
    # ... and the event still carries the field the frontend inlines.
    assert "'image_data': _image_data_uri" in src
    renderer = os.path.join(os.path.dirname(tool_execution.__file__), "..", "frontend", "src", "utils", "renderToolPart.ts")
    assert "imageData: event.image_data," in open(renderer, encoding="utf-8").read()
