"""Render HTML-only mail as local text without fetching external resources."""

from html.parser import HTMLParser
import sys


class Transcript(HTMLParser):
    blocks = {"p", "div", "br", "section", "li", "tr", "h1", "h2", "h3",
              "h4", "h5", "h6", "blockquote", "pre", "hr"}
    hidden = {"head", "script", "style", "template"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = []
        self.href = ""

    def handle_starttag(self, tag, attrs):
        if tag in self.hidden:
            self.skip.append(tag)
        if self.skip:
            return
        attrs = dict(attrs)
        if tag in self.blocks:
            sys.stdout.write("\n")
        elif tag in {"td", "th"}:
            sys.stdout.write("\t")
        elif tag == "a":
            self.href = attrs.get("href") or ""
        elif tag == "img":
            sys.stdout.write(attrs.get("alt") or "")

    def handle_endtag(self, tag):
        if self.skip:
            if self.skip[-1] == tag:
                self.skip.pop()
            return
        if tag in self.blocks:
            sys.stdout.write("\n")
        elif tag == "a" and self.href:
            sys.stdout.write(f" <{self.href}>")
            self.href = ""

    def handle_data(self, data):
        if not self.skip:
            sys.stdout.write(data)


parser = Transcript()
sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")
parser.feed(sys.stdin.read())
parser.close()
