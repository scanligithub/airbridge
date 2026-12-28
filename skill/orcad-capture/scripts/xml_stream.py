# -*- coding: utf-8 -*-
"""Encoding-safe and streaming (``ET.iterparse``) XML helpers for Capture 17.2.

Chinese Windows exports from ``XMATIC_DSN2XML`` / ``XMATIC_OLB2XML`` may claim
``encoding="UTF-8"`` while containing raw GBK/GB18030 bytes or illegal XML 1.0
control characters.  These helpers transparently decode, sanitize, and stream
large multi-megabyte XML exports without loading full DOM trees into memory.
"""
from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Iterator


# XML 1.0 forbids C0 control characters except TAB (0x09), LF (0x0A), CR (0x0D).
_ILLEGAL_XML_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_XML_DECL_ENCODING_RE = re.compile(
    r'^(<\?xml\b[^>]*?\bencoding\s*=\s*["\'])([^"\']+)(["\'])',
    re.IGNORECASE,
)


def decode_and_sanitize_xml_bytes(raw: bytes) -> tuple[str, str]:
    """Decode raw Capture XML bytes safely and strip illegal XML 1.0 controls.

    Returns ``(sanitized_text, detected_encoding)``. Tries UTF-8 (with BOM
    support) first; falls back to GB18030 (superset of CP936/GBK) on decode
    failure and normalizes any ``encoding="..."`` declaration to ``UTF-8``.
    """
    if raw.startswith(b"\xef\xbb\xbf"):
        text = raw[3:].decode("utf-8")
        encoding = "utf-8-sig"
    else:
        try:
            text = raw.decode("utf-8")
            encoding = "utf-8"
        except UnicodeDecodeError:
            text = raw.decode("gb18030", errors="replace")
            encoding = "gb18030"
    cleaned = _ILLEGAL_XML_CTRL_RE.sub("", text)
    cleaned = _XML_DECL_ENCODING_RE.sub(r"\1UTF-8\3", cleaned, count=1)
    return cleaned, encoding


def open_sanitized_xml(xml_path: Path | str) -> tuple[io.BytesIO, str]:
    """Return a UTF-8 byte stream safe for ``ET.parse`` / ``ET.iterparse``."""
    path = Path(xml_path)
    raw = path.read_bytes()
    text, encoding = decode_and_sanitize_xml_bytes(raw)
    return io.BytesIO(text.encode("utf-8")), encoding


def iter_cache_elements(xml_path: Path | str) -> Iterator[tuple[str, ET.Element]]:
    """Stream ``<Package>``, ``<GlobalSymbol>``, and ``<DefaultValues>`` elements.

    Only direct children of ``<Cache>`` (or root ``<Lib>``) and top-level
    ``<DefaultValues>`` are yielded; callers can inspect/copy each element
    while the rest of a 40–80 MB ``<Design>`` XML is discarded immediately.
    """
    stream, _encoding = open_sanitized_xml(xml_path)
    stack: list[str] = []
    for event, elem in ET.iterparse(stream, events=("start", "end")):
        if event == "start":
            stack.append(elem.tag)
            continue
        tag = stack.pop() if stack else elem.tag
        parent_tag = stack[-1] if stack else ""
        if tag == "DefaultValues" and parent_tag == "Design":
            yield ("DefaultValues", elem)
        elif tag in ("Package", "GlobalSymbol") and parent_tag in ("Cache", "Lib"):
            yield (tag, elem)
        elif tag == "Page" and parent_tag == "Schematic":
            elem.clear()
        elif tag == "Schematic" and parent_tag == "Design":
            elem.clear()


def extract_catalog_streaming(xml_path: Path | str) -> dict[str, Any]:
    """Streaming replacement for full-DOM ``extract_catalog`` on large XML files."""
    stream, encoding = open_sanitized_xml(xml_path)
    packages: dict[str, dict[str, Any]] = {}
    global_symbols: dict[str, dict[str, Any]] = {}
    pages: list[dict[str, Any]] = []
    current_sch = ""
    stack: list[str] = []

    for event, elem in ET.iterparse(stream, events=("start", "end")):
        if event == "start":
            stack.append(elem.tag)
            continue
        tag = stack.pop() if stack else elem.tag
        parent_tag = stack[-1] if stack else ""

        if tag == "Defn" and parent_tag == "Schematic":
            current_sch = elem.attrib.get("name", "")
            continue

        if tag == "Package" and parent_tag in ("Cache", "Lib"):
            defn = elem.find("Defn")
            if defn is not None:
                name = defn.attrib.get("name", "")
                nv = elem.find("LibPart/NormalView")
                bbox = None
                pins = []
                if nv is not None:
                    bb = nv.find("SymbolBBox/Defn")
                    if bb is not None:
                        bbox = {
                            k: int(v)
                            for k, v in bb.attrib.items()
                            if k in ("x1", "y1", "x2", "y2")
                        }
                    for sp in nv.findall("SymbolPinScalar/Defn"):
                        pins.append(
                            {
                                "name": sp.attrib.get("name", ""),
                                "position": int(sp.attrib.get("position", 0)),
                                "hotpt": [
                                    int(sp.attrib.get("hotptX", 0)),
                                    int(sp.attrib.get("hotptY", 0)),
                                ],
                                "start": [
                                    int(sp.attrib.get("startX", 0)),
                                    int(sp.attrib.get("startY", 0)),
                                ],
                                "type": int(sp.attrib.get("type", 4)),
                            }
                        )
                packages[name] = {
                    "refdes_prefix": defn.attrib.get("refdesPrefix", ""),
                    "pcb_footprint": defn.attrib.get("pcbFootprint", ""),
                    "source_lib": defn.attrib.get("sourceLibName", ""),
                    "bbox": bbox,
                    "pins": pins,
                }
            elem.clear()
        elif tag == "GlobalSymbol" and parent_tag in ("Cache", "Lib"):
            defn = elem.find("Defn")
            if defn is not None:
                nm = defn.attrib.get("name", "")
                pin = elem.find("SymbolPinScalar/Defn")
                global_symbols[nm] = {
                    "source_lib": defn.attrib.get("sourceLibName", ""),
                    "hotpt": (
                        [int(pin.attrib.get("hotptX", 0)), int(pin.attrib.get("hotptY", 0))]
                        if pin is not None
                        else [0, 0]
                    ),
                }
            elem.clear()
        elif tag == "Page" and parent_tag == "Schematic":
            pdef = elem.find("Defn")
            psize = elem.find("PageSize/Defn")
            pinfo = elem.find("PageSizeInfo/Defn")
            pages.append(
                {
                    "schematic": current_sch,
                    "name": pdef.attrib.get("name", "") if pdef is not None else "",
                    "size_name": psize.attrib.get("val", "") if psize is not None else "",
                    "is_metric": int(pinfo.attrib.get("IsMetric", 0)) if pinfo is not None else 0,
                    "width": int(pinfo.attrib.get("width", 0)) if pinfo is not None else 0,
                    "height": int(pinfo.attrib.get("height", 0)) if pinfo is not None else 0,
                    "part_count": len(elem.findall("PartInst")),
                }
            )
            elem.clear()
        elif tag == "Schematic":
            current_sch = ""
            elem.clear()

    return {
        "detected_encoding": encoding,
        "global_symbols": global_symbols,
        "packages": packages,
        "pages": pages,
    }
