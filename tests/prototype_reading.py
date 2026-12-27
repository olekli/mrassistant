"""MIME selection and the isolated browser fragment. No network or provider required."""

import sys
import unittest
from email.message import EmailMessage
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples/pilot"))
from reading import reading


def mail(plain=None, html=None):
    msg = EmailMessage()
    if plain is not None:
        msg.set_content(plain)
        if html:
            msg.add_alternative(html, subtype="html")
    else:
        msg.set_content(html, subtype="html")
    return msg.as_bytes()


class ReadingTests(unittest.TestCase):
    def test_preview_keeps_link_numbers_stable_without_changing_original(self):
        long_url = "https://shop.example/offers?tracking=" + "a" * 250
        data = mail(
            html=f"""
            <p>Offers <a href="{long_url}">here</a> and
            <a href="https://other.example/">here</a>.</p>
            <a href="{long_url}"><table>
            <tr><td colspan="2">&nbsp;</td></tr>
            <tr><td><div>Winter game</div><div>Linux<div>Ends Friday</div></div></td>
                <td>-75% €5</td></tr>
            <tr><td colspan="2">-75% €5</td></tr>
            <tr><td></td><td>&nbsp;</td></tr>
            </table></a>
            <p><a href="{long_url}">{long_url}</a></p>
            <a href="https://third.example/"><img alt="Receipt"></a>
            <a href="javascript:bad()">Unsafe</a>"""
        )
        original = reading(data, True)
        view = reading(data, True, preview=True)
        self.assertIn(long_url, reading(data))
        self.assertEqual(view["links"], original["links"])
        self.assertEqual(view["markup"], original["markup"])
        self.assertEqual(len(view["links"]), 3)
        text = view["rendered"]
        self.assertEqual(reading(data, preview=True), text)
        self.assertIn("Offers here [1] and here [2].", text)
        self.assertIn("Winter game [1]\nLinux\nEnds Friday | -75% €5", text)
        self.assertIn("shop.example [1]", text)
        self.assertIn("Receipt [3]", text)
        self.assertNotIn("https:", text)
        self.assertNotIn("[4]", text)
        self.assertEqual(text.count("€5"), 1)
        self.assertEqual(text.count("|"), 1)

    def test_preview_preserves_ordinary_rows_and_paragraphs(self):
        data = mail(
            html="""
        <h2>Items</h2><table><tr><th>Qty</th><th>Price</th></tr>
        <tr><td>2</td><td>€5</td></tr><tr><td colspan="2">€5</td></tr></table>
        <p>First line<br>Second line</p><p>Another paragraph.</p>
        <ol><li>Ship</li><li>Pay</li></ol><pre>  example\n    indented</pre>
        <a href="https://other.example"><table><tr><td colspan="2"></td></tr>
        <tr><td>Qty</td><td>2</td></tr><tr><td>2</td></tr></table></a>"""
        )
        text = reading(data, preview=True)
        self.assertIn("## Items\n\nQty | Price\n2 | €5\n€5", text)
        self.assertIn("First line\nSecond line\n\nAnother paragraph.", text)
        self.assertIn("1. Ship\n2. Pay", text)
        self.assertIn("  example\n    indented", text)
        self.assertIn("Qty | 2 [1]\n2", text)

    def test_preview_labels_linked_tables_by_title(self):
        data = mail(
            html='See <a href="https://shop.example/item"><table>'
            "<tr><td>Game</td></tr><tr><td>€5</td></tr></table></a>"
        )
        view = reading(data, True, preview=True)
        self.assertEqual(view["links"], [("https://shop.example/item", "Game")])
        self.assertEqual(view["rendered"], "See\n\nGame [1]\n€5")

    def test_preview_preserves_plain_paragraphs_and_spends_limit_on_prose(self):
        paragraph = "An unwrapped paragraph. " * 120
        link = "https://shop.example/path?" + "w" * 2500
        html = f'<p><a href="{link}">Details</a></p>' * 100 + "<p>Ends Friday</p>"
        data = mail(paragraph, html)
        self.assertEqual(reading(data, preview=True), paragraph)
        view = reading(data, True, preview=True)
        self.assertFalse(view["use_html"])
        self.assertEqual(view["rendered"].count("Details [1]"), 100)
        self.assertTrue(view["rendered"].endswith("Ends Friday"))
        self.assertEqual(view["links"], [(link, "Details")])

    def test_select_and_render(self):
        html = """<h2>Invoice &amp; tax</h2><ol><li>Ship</li><li>Pay</li></ol>
        <table><tr><th>Qty</th><th>Price</th></tr><tr><td>2</td><td>€5</td></tr></table>
        <a href="https://shop.example/foo_(1)?a=2&amp;b=3">Details</a>"""
        for plain in [
            None,
            " ",
            "Please view this message in an HTML-capable email client.",
            "Eine Anzeige dieser E-Mail ist nur als HTML möglich.",
            "Diese Nachricht ist nur im HTML-Format darstellbar.",
            "Diese E-Mail kann nur als\nHTML angezeigt werden.",
        ]:
            data = mail(plain, html)
            view = reading(data, True)
            self.assertTrue(view["use_html"])
            self.assertEqual(reading(data), view["rendered"])
            for fragment in [
                "## Invoice & tax",
                "1. Ship",
                "2. Pay",
                "2 | €5",
                "Details <https://",
            ]:
                self.assertIn(fragment, view["rendered"])
            self.assertEqual(
                view["links"], [("https://shop.example/foo_(1)?a=2&b=3", "Details")]
            )
            self.assertIn("<table>", view["markup"])
        self.assertEqual(reading(mail("Useful plain text", html)), "Useful plain text")

    def test_german_placeholder_requires_usable_html(self):
        notice = "Eine Anzeige dieser E-Mail ist nur als HTML möglich."
        for html in [None, "<html><body></body></html>"]:
            self.assertEqual(reading(mail(notice, html)), notice)
        text = "Bitte schicken Sie die Datei nur als HTML."
        self.assertEqual(reading(mail(text, "<p>Other text</p>")), text)

    def test_active_markup_and_tracking(self):
        data = mail(
            html="""<head><base href="https://bad.example"><meta http-equiv=refresh content="1"></head>
        <style>@import 'https://bad.example'</style><script>alert()</script>
        <iframe src="//bad.example">hidden</iframe><img src="cid:test" alt="Logo" onerror="bad">
        <svg><script>alert()</script></svg><form><input type=password></form>
        <a href="jav&#x61;script:alert()">unsafe</a><a href="file:///tmp/x">unsafe</a>
        <a href="https://trusted.example@bad.example">impersonation</a>
        <p style="background:url(//bad.example)">&lt;img src=x&gt; visible</p>"""
        )
        view = reading(data, True)
        self.assertEqual(view["links"], [])
        self.assertIn("&lt;img src=x&gt; visible", view["markup"])
        for bad in [
            "bad.example",
            "alert",
            "hidden",
            "<img",
            "href=",
            "cid:test",
            "onerror",
            "<form",
            "style=",
        ]:
            self.assertNotIn(bad, view["markup"])

    def test_plain_text_fallback(self):
        view = reading(
            mail(
                "<script>not markup</script> (https://a.example/x). https://a.example/x"
            ),
            True,
        )
        self.assertEqual(view["links"], [("https://a.example/x", "")])
        self.assertIn("&lt;script&gt;", view["markup"])
        self.assertFalse(view["rendered"])
        msg = EmailMessage()
        msg.set_content("Body")
        msg.add_attachment(b"<b>Attachment</b>", maintype="text", subtype="html")
        self.assertFalse(reading(msg.as_bytes(), True)["rendered"])


if __name__ == "__main__":
    unittest.main()
