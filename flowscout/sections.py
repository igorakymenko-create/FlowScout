"""Which part of a site an address belongs to, for sharing the walk's budget between the start pages of a sitemap.

A section is the first part of the path after the language and after what all the addresses have in common. The start
page is a section of its own, walked first."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

# ISO 639-1 codes a site is likely to publish under: a two-letter folder that is no language ("/qa/", "/go/") stays.
_LANGUAGES = ("ar bg bn cs da de el en es et fa fi fr he hi hr hu id is it ja ka kk ko lt lv ms nl no pl pt ro ru sk sl "
              "sr sv th tr uk ur vi zh").split()
_LANGUAGE = re.compile(rf"^(?:{'|'.join(_LANGUAGES)})(?:[-_][A-Za-z]{{2}})?$", re.IGNORECASE)


def _parts(url: str) -> list[str]:
    parts = [p for p in urlsplit(url).path.split("/") if p]
    return parts[1:] if parts and _LANGUAGE.match(parts[0]) else parts


def names(urls: list[str]) -> list[str]:
    """The section of each address, in the order given: "/audit", "/blog", "/" for one that is nothing but the common
    part."""
    split = [_parts(u) for u in urls]
    common = 0
    deep = [p for p in split if p]
    while deep and all(len(p) > common + 1 for p in deep) and len({p[common] for p in deep}) == 1:
        common += 1
    return ["/" + p[common] if len(p) > common else "/" for p in split]
