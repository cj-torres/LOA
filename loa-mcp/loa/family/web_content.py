"""Inert HTML extraction and RFC 6901 selection; never executes page content."""

import json
import re
from html.parser import HTMLParser
from urllib.parse import urljoin
from .common import Failure

BLOCKS = {
    "p",
    "div",
    "section",
    "article",
    "header",
    "footer",
    "main",
    "nav",
    "li",
    "ul",
    "ol",
    "table",
    "tr",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "br",
    "hr",
    "pre",
    "blockquote",
}
VOID = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}
HIDDEN = {"script", "style", "noscript", "template", "svg", "canvas"}


class Node:
    def __init__(self, tag="", attrs=()):
        self.tag = tag
        self.attrs = dict(attrs)
        self.children = []

    def text(self):
        if (
            self.tag in HIDDEN
            or "hidden" in self.attrs
            or self.attrs.get("aria-hidden") == "true"
        ):
            return ""
        value = "".join(c.text() if isinstance(c, Node) else c for c in self.children)
        return ("\n" + value + "\n") if self.tag in BLOCKS else value

    def walk(self):
        yield self
        for child in self.children:
            if isinstance(child, Node):
                yield from child.walk()


class Document(HTMLParser):
    def __init__(self, text, url):
        super().__init__(convert_charrefs=True)
        self.root = Node()
        self.stack = [self.root]
        self.nodes = 0
        self.complete = True
        self.skip = 0
        self.url = url
        self.feed(text)
        self.close()

    def handle_starttag(self, tag, attrs):
        if self.skip or len(self.stack) > 100 or self.nodes >= 30000:
            self.complete = False
            if tag not in VOID:
                self.skip += 1
            return
        node = Node(tag, attrs)
        self.nodes += 1
        self.stack[-1].children.append(node)
        if tag not in VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self.skip:
            self.skip -= 1
            return
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                self.stack = self.stack[:i]
                break

    def handle_data(self, data):
        if not self.skip and self.nodes < 30000:
            self.stack[-1].children.append(data)

    def nodes_of(self, *tags):
        return [n for n in self.root.walk() if n.tag in tags]

    def text(self):
        return "\n".join(
            " ".join(line.split())
            for line in self.root.text().splitlines()
            if line.strip()
        )

    def query(self, mode):
        if mode == "headings":
            return [
                {"level": int(n.tag[1]), "text": n.text().strip()}
                for n in self.nodes_of("h1", "h2", "h3", "h4", "h5", "h6")
            ]
        base = self.url
        for n in self.nodes_of("base"):
            if n.attrs.get("href"):
                base = urljoin(self.url, n.attrs["href"])
                break
        if mode == "links":
            return [
                {
                    "url": urljoin(base, n.attrs.get("href", "")),
                    "text": n.text().strip(),
                    "relation": n.attrs.get("rel"),
                    "source": "untrusted_page_link",
                }
                for n in self.nodes_of("a")
                if n.attrs.get("href")
            ]
        if mode == "forms":
            return [
                {
                    "method": n.attrs.get("method", "GET").upper(),
                    "action": urljoin(base, n.attrs.get("action", "")),
                    "fields": [
                        {
                            "name": c.attrs.get("name"),
                            "type": c.attrs.get("type", c.tag),
                        }
                        for c in n.walk()
                        if c.tag in ("input", "select", "textarea", "button")
                    ],
                    "submitted": False,
                }
                for n in self.nodes_of("form")
            ]
        if mode == "tables":
            return [
                {
                    "rows": [
                        [
                            c.text().strip()
                            for c in row.children
                            if isinstance(c, Node) and c.tag in ("th", "td")
                        ]
                        for row in n.walk()
                        if row.tag == "tr"
                    ]
                }
                for n in self.nodes_of("table")
            ]
        raise Failure("query_mode", "Unsupported HTML query mode.")

    def title(self):
        return next((n.text().strip() for n in self.nodes_of("title")), "")


def decode(snapshot, body):
    if not snapshot.get("decoded", True):
        raise Failure(
            "encoding_unsupported",
            "Use raw format for the retained encoded bytes.",
            "unavailable",
        )
    content_type = snapshot["headers"].get("content-type", "")
    found = re.search(r'charset\s*=\s*["\']?([a-zA-Z0-9._-]+)', content_type, re.I)
    charset = found.group(1) if found else "utf-8"
    try:
        return body.decode(charset), None
    except (LookupError, UnicodeError):
        return (
            body.decode("utf-8", errors="replace"),
            "Some bytes could not be decoded; use raw format for exact bytes.",
        )


MISSING = object()


def pointer_tokens(path):
    if not path:
        return ()
    if not path.startswith("/") or re.search(r"~(?![01])", path):
        raise Failure("json_pointer", "Use an RFC 6901 pointer with valid ~0 and ~1 escapes.")
    return tuple(part.replace("~1", "/").replace("~0", "~") for part in path[1:].split("/"))


def lookup(value, tokens):
    for token in tokens:
        if isinstance(value, dict) and token in value:
            value = value[token]
        elif (isinstance(value, list) and len(token) < 12
              and re.fullmatch(r"0|[1-9][0-9]*", token) and int(token) < len(value)):
            value = value[int(token)]
        else:
            return MISSING
    return value


def pointer(value, path):
    selected = lookup(value, pointer_tokens(path))
    if selected is MISSING:
        raise Failure("json_pointer_missing", "This pointer does not select a value.", "conflict")
    return selected


def matches(actual, op, expected, case_sensitive):
    both_strings = isinstance(actual, str) and isinstance(expected, str)
    both_numbers = type(actual) in (int, float) and type(expected) in (int, float)
    if both_strings and not case_sensitive:
        actual, expected = actual.casefold(), expected.casefold()
    if op == "contains":
        return both_strings and expected in actual
    if not (both_strings or both_numbers):
        return op == "eq" and type(actual) is type(expected) and actual == expected
    if op == "eq":
        return actual == expected
    if op == "gte":
        return actual >= expected
    return actual <= expected


def json_entries(body, args):
    try:
        value = json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        raise Failure("not_json", "The retained body is not valid, supported JSON.") from None
    selected = pointer(value, args.get("pointer", ""))
    if not (args.get("filters") or args.get("fields")):
        return selected if isinstance(selected, list) else [{"value": selected}]
    if not isinstance(selected, list):
        raise Failure("json_array_required", "Select an array with pointer before filtering or projecting rows.")
    filters = [(pointer_tokens(f["pointer"]), f["op"], f["value"]) for f in args.get("filters", ())]
    fields = [(p, pointer_tokens(p)) for p in args.get("fields", ())]
    case_sensitive = args.get("case_sensitive", True)
    entries = []
    output_bytes = 0
    for row in selected:
        if not all(
            matches(lookup(row, path), op, expected, case_sensitive)
            for path, op, expected in filters
        ):
            continue
        if fields:
            row = {p: val for p, path in fields if (val := lookup(row, path)) is not MISSING}
        output_bytes += len(json.dumps(row, ensure_ascii=False).encode("utf-8")) + 1
        if output_bytes > 8 * 1024 * 1024:
            raise Failure("projection_too_large", "The result exceeds 8 MiB. Select fewer fields or narrow the filters.")
        entries.append(row)
    return entries
