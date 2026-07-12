#!/usr/bin/env python3
"""
hreflang-check — validate hreflang reciprocity across an international site.

The #1 hreflang bug isn't a typo — it's a *missing return tag*: page A says
"my French version is B," but B never points back to A. Google then quietly
ignores the whole cluster. This tool starts from one URL, follows every
hreflang alternate, fetches each one, and checks that the annotations agree
in both directions.

It verifies:
  • self-reference   — every page must list itself
  • reciprocity      — if A lists B, B must list A (return tags)
  • x-default        — recommended fallback is present
  • code validity    — hreflang values are well-formed (lang / lang-REGION)
  • absolute URLs    — hrefs are absolute, as Google requires

Zero dependencies. Standard library only.

Usage:
    python3 hreflang_check.py https://example.com/
    python3 hreflang_check.py https://example.com/fr/ --json

MIT License. https://github.com/spc-serprank/hreflang-check
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from html.parser import HTMLParser
from urllib.parse import urldefrag, urljoin
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

__version__ = "1.0.0"

UA = f"hreflang-check/{__version__} (+https://github.com/spc-serprank/hreflang-check)"
CODE_RE = re.compile(r"^[a-z]{2,3}(-[A-Za-z]{2}|-[A-Za-z]{4})?$")
# Common mistakes: wrong region/language tokens people reach for.
KNOWN_BAD = {
    "en-uk": "use en-GB (UK is not an ISO 3166 country code)",
    "en-eu": "EU is not a country; use a specific region or x-default",
    "gb": "looks like a region used as a language; language comes first",
    "us": "looks like a region used as a language; language comes first",
}


class HreflangParser(HTMLParser):
    """Extract <link rel=alternate hreflang=.. href=..> from <head>."""
    def __init__(self) -> None:
        super().__init__()
        self.alternates: list[tuple[str, str]] = []  # (hreflang, href)
        self._in_body = False

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            self._in_body = True
        if tag != "link" or self._in_body:
            return
        a = {k.lower(): (v or "") for k, v in attrs}
        rel = a.get("rel", "").lower()
        if "alternate" in rel and "hreflang" in a:
            self.alternates.append((a["hreflang"].strip(), a.get("href", "").strip()))


def normalize(url: str) -> str:
    url, _ = urldefrag(url)
    if url.endswith("/") and url.count("/") > 3:
        url = url.rstrip("/")
    return url


def fetch_alternates(url: str, timeout: int = 15) -> list[tuple[str, str]]:
    req = Request(url, headers={"User-Agent": UA})
    with urlopen(req, timeout=timeout) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        html = resp.read().decode(charset, errors="replace")
    p = HreflangParser()
    p.feed(html)
    # Resolve relative hrefs against the page and de-fragment.
    out = []
    for lang, href in p.alternates:
        resolved = normalize(urljoin(url, href)) if href else ""
        out.append((lang, resolved, href))
    return out


def audit(start_url: str, max_pages: int = 25) -> dict:
    start = normalize(start_url)
    findings: list[dict] = []
    pages: dict[str, list[tuple[str, str, str]]] = {}   # url -> [(lang, abs_href, raw_href)]
    errors: dict[str, list[str]] = {}
    truncated = False

    try:
        pages[start] = fetch_alternates(start)
    except (URLError, HTTPError, OSError) as e:
        raise RuntimeError(f"could not fetch {start}: {e}")

    # Cluster = start + everything it references.
    cluster = {start} | {abs_href for _, abs_href, _ in pages[start] if abs_href}

    # Fetch the rest of the cluster (bounded, so a 60-locale site can't run away).
    for url in list(cluster):
        if url in pages:
            continue
        if len(pages) >= max_pages:
            truncated = True
            break
        try:
            pages[url] = fetch_alternates(url)
            cluster |= {h for _, h, _ in pages[url] if h}
        except (URLError, HTTPError, OSError) as e:
            errors.setdefault(url, []).append(f"unreachable: {e}")
            pages[url] = []

    def add(url: str, level: str, msg: str) -> None:
        findings.append({"url": url, "level": level, "msg": msg})

    # Per-page structures + each page's primary (self-referencing) language.
    declared: dict[str, set[tuple[str, str]]] = {}     # url -> {(lang.lower(), abs_href)}
    declared_urls: dict[str, set[str]] = {}            # url -> {abs_href}
    primary_lang: dict[str, str] = {}                  # url -> lang it self-references with
    has_xdefault = False

    for url, alts in pages.items():
        declared[url] = {(lang.lower(), ah) for lang, ah, _ in alts if ah}
        declared_urls[url] = {ah for _, ah, _ in alts if ah}
        for lang, ah, _ in alts:
            if lang.lower() != "x-default" and ah == url:
                primary_lang[url] = lang.lower()

    for url in sorted(cluster):
        if url not in pages and url not in errors:
            continue  # not fetched (cluster truncated) — don't false-flag it
        if url in errors:
            add(url, "error", errors[url][0])
            continue
        alts = pages.get(url, [])
        if not alts:
            add(url, "error", "no hreflang annotations found on this page")
            continue

        # self-reference
        if url not in declared_urls[url]:
            add(url, "error", "missing self-referencing hreflang (page must list itself)")

        # reciprocity: must reference every other page with that page's own language
        for other in sorted(cluster - {url}):
            exp_lang = primary_lang.get(other)
            if exp_lang is not None:
                if (exp_lang, other) not in declared[url]:
                    add(url, "error",
                        f"missing return tag to {other} (expected hreflang=\"{exp_lang}\")")
            elif other not in declared_urls[url]:
                add(url, "error", f"missing return tag to {other}")

        # code validity + absolute-URL check
        for lang, _, raw in alts:
            low = lang.lower()
            if low == "x-default":
                has_xdefault = True
                continue
            if low in KNOWN_BAD:
                add(url, "warn", f"hreflang '{lang}': {KNOWN_BAD[low]}")
            elif not CODE_RE.match(lang):
                add(url, "error", f"invalid hreflang code '{lang}'")
            if raw and not raw.lower().startswith(("http://", "https://")):
                add(url, "warn", f"relative href '{raw}' — Google requires absolute URLs")

    if not has_xdefault:
        add(start, "warn", "no x-default hreflang in the cluster (recommended fallback)")

    errs = sum(1 for f in findings if f["level"] == "error")
    warns = sum(1 for f in findings if f["level"] == "warn")
    return {
        "start": start,
        "cluster": sorted(cluster),
        "pages_checked": len([u for u in cluster if pages.get(u)]),
        "truncated": truncated,
        "ok": errs == 0,
        "errors": errs,
        "warnings": warns,
        "findings": findings,
    }


class C:
    on = sys.stdout.isatty()
    RED = "\033[31m" if on else ""
    GRN = "\033[32m" if on else ""
    YEL = "\033[33m" if on else ""
    DIM = "\033[2m" if on else ""
    BLD = "\033[1m" if on else ""
    RST = "\033[0m" if on else ""


def print_report(r: dict) -> None:
    print(f"\n{C.BLD}hreflang reciprocity audit{C.RST}  {C.DIM}{r['start']}{C.RST}")
    print("=" * 64)
    trunc = f" {C.YEL}(truncated at max){C.RST}" if r.get("truncated") else ""
    print(f"  cluster: {len(r['cluster'])} URL(s), {r['pages_checked']} reachable{trunc}")
    for u in r["cluster"]:
        print(f"    {C.DIM}· {u}{C.RST}")
    print("-" * 64)
    icon = {"error": f"{C.RED}✗{C.RST}", "warn": f"{C.YEL}!{C.RST}"}
    if not r["findings"]:
        print(f"  {C.GRN}✓ all reciprocal, self-referenced, and well-formed{C.RST}")
    else:
        last = None
        for f in r["findings"]:
            if f["url"] != last:
                print(f"  {C.BLD}{f['url']}{C.RST}")
                last = f["url"]
            print(f"    {icon[f['level']]} {f['msg']}")
    verdict = f"{C.GRN}PASS{C.RST}" if r["ok"] else f"{C.RED}FAIL{C.RST}"
    print("-" * 64)
    print(f"  {verdict}  ·  {r['errors']} error(s), {r['warnings']} warning(s)\n")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="hreflang-check",
        description="Validate hreflang reciprocity across an international site.")
    p.add_argument("url", help="any URL in the hreflang cluster to start from")
    p.add_argument("--json", action="store_true")
    p.add_argument("--max", type=int, default=25,
                   help="max pages to fetch in a cluster (default 25)")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = p.parse_args(argv)

    if not args.url.startswith(("http://", "https://")):
        args.url = "https://" + args.url

    try:
        report = audit(args.url, max_pages=args.max)
    except (RuntimeError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print_report(report)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
