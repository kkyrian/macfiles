import base64
import io
import unittest
from unittest.mock import patch

from PIL import Image

from macfiles.media import extract_inline_images
from macfiles.common import ToolError
from macfiles.secrets import Scanner


def png():
    output = io.BytesIO()
    Image.new("RGB", (2, 2), "red").save(output, format="PNG")
    return output.getvalue()


class InlineImageTests(unittest.TestCase):
    def test_valid_raster_only_and_text_preserved(self):
        payload = base64.b64encode(png()).decode()
        markup = '<DIV>before &amp; after\n<img src="data:image/png;base64,' + payload + '" alt="a &amp; b" />\nTail</DIV>'
        calls = []
        result = extract_inline_images(markup, lambda raw, ext: calls.append((raw, ext)) or 'macfiles-inline:test')
        self.assertEqual(calls, [(png(), ".png")])
        self.assertEqual(result, '<DIV>before &amp; after\n<img src="macfiles-inline:test" alt="a &amp; b" />\nTail</DIV>')

    def test_non_image_fake_image_svg_and_other_attributes_stay_scannable(self):
        for raw in [b"plain text", b"\x89PNG\r\n\x1a\nsecret text", b'<svg><text>secret</text></svg>']:
            uri = "data:image/png;base64," + base64.b64encode(raw).decode()
            markup = '<img src="' + uri + '">'
            self.assertEqual(extract_inline_images(markup, lambda *args: self.fail("Not an image")), markup)
        markup = '<a href="data:image/png;base64,' + base64.b64encode(png()).decode() + '">link</a>'
        self.assertEqual(extract_inline_images(markup, lambda *args: self.fail("Not img src")), markup)

    def test_unmodified_html_is_byte_exact(self):
        markup = '<!-- comment -->\n<DIV>text &amp text &#95;<?pi test?>\nunfinished <'
        self.assertEqual(extract_inline_images(markup, lambda *args: None), markup)

    def test_parser_failure_has_content_free_error(self):
        with patch('macfiles.media.HTMLParser.feed', side_effect=AssertionError('private-source-content')):
            with self.assertRaisesRegex(ToolError, '^Unsupported Notes HTML; nothing published$'):
                extract_inline_images('<div>text</div>', lambda *args: None)

    def test_text_next_to_image_still_gets_real_secret_redaction(self):
        token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        markup = '<img alt="' + token + '" src="data:image/png;base64,' + base64.b64encode(png()).decode() + '">'
        cleaned = extract_inline_images(markup, lambda *args: 'macfiles-inline:test')
        self.assertNotIn(token, Scanner().sanitize({'html': cleaned})['html'])
