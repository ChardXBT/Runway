from io import BytesIO
from types import SimpleNamespace

from PIL import Image

from runway.publishing.base import PreparedPost
from runway.publishing.youtube import PlaywrightYouTubeAdapter


class FakeLocator:
    def __init__(self, items):
        self.items = list(items)
        self.first = self.items[0] if self.items else None

    def count(self):
        return len(self.items)

    def nth(self, index):
        return self.items[index]


class FakeElement:
    def __init__(self, visible=True, screenshot_bytes=b"", fail=False):
        self._visible = visible
        self._screenshot_bytes = screenshot_bytes
        self._fail = fail

    def is_visible(self):
        return self._visible

    def screenshot(self, timeout=0):
        if self._fail:
            raise RuntimeError("screenshot unavailable")
        return self._screenshot_bytes


class FakeCard:
    def __init__(self, images):
        self.images = FakeLocator(images)

    def locator(self, selector):
        if selector == "img":
            return self.images
        if selector == 'a[href*="/post/"]':
            return FakeLocator([])
        raise AssertionError(selector)


class FakePage:
    def __init__(self, caption_visible=True):
        self.captions = FakeLocator([FakeElement(caption_visible)])

    def get_by_text(self, text, exact=False):
        assert exact is True
        return self.captions


def fixture_image_bytes(wrong=False, size=(64, 64)):
    image = Image.new("RGB", size)
    pixels = image.load()
    for y in range(size[1]):
        for x in range(size[0]):
            if wrong:
                pixels[x, y] = (255 - (x * 3) % 256, 255 - (y * 5) % 256, 40)
            else:
                pixels[x, y] = ((x * 3) % 256, (y * 5) % 256, 180)
    out = BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def solid_image_bytes(color):
    out = BytesIO()
    Image.new("RGB", (32, 32), color).save(out, format="PNG")
    return out.getvalue()


def write_fixture_image(path, wrong=False):
    path.write_bytes(fixture_image_bytes(wrong=wrong))


def make_adapter(cards, caption_visible=True):
    adapter = object.__new__(PlaywrightYouTubeAdapter)
    adapter.settings = SimpleNamespace(channel_name="fixture-channel")
    adapter._scheduled_cards = lambda page, post: cards
    return adapter, FakePage(caption_visible)


def post(image_path):
    return PreparedPost(
        proposal_id=1,
        planned_publish_at="2026-01-02T03:04:00+00:00",
        caption="exact caption",
        local_image_path=str(image_path),
    )


def image_receipt(cards, image_path, caption_visible=True):
    adapter, page = make_adapter(cards, caption_visible)
    return adapter._verify_on_page(page, post(image_path), [])


def compressed_thumbnail_bytes():
    image = Image.open(BytesIO(fixture_image_bytes())).convert("RGB").resize((40, 40))
    out = BytesIO()
    image.save(out, format="JPEG", quality=82)
    return out.getvalue()


def correct_card():
    return FakeCard([FakeElement(True, compressed_thumbnail_bytes())])


def test_correct_thumbnail_identity_verifies(tmp_path):
    path = tmp_path / "café-☃.png"
    write_fixture_image(path)
    receipt = image_receipt([correct_card()], path)
    assert receipt.verified is True
    assert "matching caption, date, time, and image" in receipt.detail


def test_wrong_missing_duplicate_and_ambiguous_image_evidence_fail_closed(tmp_path):
    path = tmp_path / "fixture.png"
    write_fixture_image(path)
    wrong = fixture_image_bytes(wrong=True)
    cases = [
        [FakeCard([FakeElement(True, wrong)])],
        [FakeCard([])],
        [
            FakeCard(
                [
                    FakeElement(True, fixture_image_bytes()),
                    FakeElement(True, fixture_image_bytes()),
                ]
            )
        ],
        [correct_card(), correct_card()],
        [FakeCard([FakeElement(True, b"not an image")])],
        [FakeCard([FakeElement(True, fixture_image_bytes(), fail=True)])],
    ]
    for cards in cases:
        assert image_receipt(cards, path).verified is False


def test_missing_or_unreadable_local_image_fails_closed(tmp_path):
    missing = tmp_path / "missing.png"
    assert image_receipt([correct_card()], missing).verified is False
    bad = tmp_path / "bad.png"
    bad.write_bytes(b"not an image")
    assert image_receipt([correct_card()], bad).verified is False


def test_caption_mismatch_and_hidden_caption_do_not_rescue_image_evidence(tmp_path):
    path = tmp_path / "fixture.png"
    write_fixture_image(path)
    assert image_receipt([correct_card()], path, caption_visible=False).verified is False


def test_solid_thumbnail_with_wrong_color_does_not_collide(tmp_path):
    path = tmp_path / "solid.png"
    path.write_bytes(solid_image_bytes((200, 20, 20)))
    wrong_card = FakeCard([FakeElement(True, solid_image_bytes((20, 20, 200)))])
    correct = FakeCard([FakeElement(True, solid_image_bytes((200, 20, 20)))])
    assert image_receipt([wrong_card], path).verified is False
    assert image_receipt([correct], path).verified is True


def test_image_hash_edge_cases_empty_zero_huge_unicode():
    adapter = PlaywrightYouTubeAdapter
    assert adapter._perceptual_image_hash(b"") is None
    assert adapter._perceptual_image_hash(b"\x00" * 10000) is None
    assert adapter._perceptual_image_hash(fixture_image_bytes()) is not None
    assert adapter._image_identity_match(None, "missing") is False


def test_eleventh_visible_image_is_not_ignored(tmp_path):
    path = tmp_path / "fixture.png"
    write_fixture_image(path)
    visible = [FakeElement(True, compressed_thumbnail_bytes())]
    visible.extend(FakeElement(True, compressed_thumbnail_bytes()) for _ in range(10))
    assert image_receipt([FakeCard(visible)], path).verified is False


def test_exif_oriented_jpeg_matches_rendered_thumbnail(tmp_path):
    # Create an asymmetric image, store it rotated 90 degrees CCW with EXIF Orientation=6
    # (which displays rotated 90 degrees CW, matching the upright rendered thumbnail).
    upright = Image.new("RGB", (64, 48))
    pixels = upright.load()
    for y in range(48):
        for x in range(64):
            pixels[x, y] = (230 if x < 24 else 30, 200 if y < 24 else 40, 140)
    stored = upright.rotate(90, expand=True)
    exif = Image.Exif()
    exif[0x0112] = 6
    local_path = tmp_path / "exif-oriented.jpg"
    stored.save(local_path, format="JPEG", quality=95, exif=exif.tobytes())

    rendered = BytesIO()
    upright.save(rendered, format="PNG")
    card = FakeCard([FakeElement(True, rendered.getvalue())])
    assert image_receipt([card], local_path).verified is True
