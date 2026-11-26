"""Read XLSX cell text without executing formulas, scripts, or external links."""

import re
from html.parser import HTMLParser
from io import BytesIO
from pathlib import PurePosixPath
from urllib.parse import urlsplit
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from app.errors import ApiError

NS = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
MAX_UPLOAD = 5_000_000


def invalid(message):
    return ApiError(422, "INVALID_WORKBOOK", message)


class TagReader(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags = []

    def handle_starttag(self, tag, attributes):
        values = dict(attributes)
        host = urlsplit(values.get("src") or "").hostname or ""
        if tag != "script" or not (host == "viewsense.ai" or host.endswith(".viewsense.ai")):
            return
        if len(values) != len(attributes):
            raise invalid("A ViewSense tag contains duplicate attributes. Correct that tag before uploading.")
        publisher = values.get("data-pub-id") or ""
        slot = values.get("data-slotid") or ""
        if not re.fullmatch(r"[0-9]{1,32}", publisher) or not re.fullmatch(r"[0-9]{1,32}", slot):
            raise invalid("A ViewSense tag is missing its digit-only Publisher ID or Slot ID.")
        width, height = values.get("data-width") or "", values.get("data-height") or ""
        size = f"{width}x{height}" if width.isdigit() and height.isdigit() else ""
        self.tags.append({"publisher_id": publisher, "slot_id": slot, "size": size})


def read_workbook(data, filename):
    if not data or len(data) > MAX_UPLOAD or not filename.lower().endswith(".xlsx"):
        raise invalid("Choose an .xlsx workbook up to 5 MB.")
    try:
        return parse_workbook(data, filename)
    except ApiError:
        raise
    except (BadZipFile, ElementTree.ParseError, ValueError, KeyError, IndexError, OSError, RuntimeError):
        raise invalid("This workbook could not be read. Save it as a standard .xlsx file.") from None


def parse_workbook(data, filename):
    with ZipFile(BytesIO(data)) as archive:
        parts = archive.infolist()
        if len(parts) > 250 or sum(part.file_size for part in parts) > 20_000_000:
            raise invalid("This workbook is too large after decompression.")
        if any(part.file_size > 4_000_000 or part.flag_bits & 1 for part in parts):
            raise invalid("Workbook parts are too large or encrypted.")

        def xml(name):
            content = archive.read(name).decode("utf-8-sig")
            if "<!DOCTYPE" in content.upper() or "<!ENTITY" in content.upper():
                raise invalid("XML entity definitions are not supported.")
            return ElementTree.fromstring(content)

        strings = []
        if "xl/sharedStrings.xml" in archive.namelist():
            strings = ["".join(node.itertext()) for node in xml("xl/sharedStrings.xml").findall("s:si", NS)]
        workbook = xml("xl/workbook.xml")
        relations = xml("xl/_rels/workbook.xml.rels")
        targets = {node.get("Id"): node.get("Target", "") for node in relations}
        cells = []
        text_length = 0
        for sheet in workbook.findall("s:sheets/s:sheet", NS):
            relation = sheet.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
            target = targets.get(relation, "")
            path = target.lstrip("/") if target.startswith("/") else "xl/" + target
            if ".." in PurePosixPath(path).parts or not path.startswith("xl/worksheets/"):
                raise invalid("Unsupported worksheet reference.")
            for cell in xml(path).findall(".//s:c", NS):
                # Formula cells are deliberately ignored, including cached results.
                if cell.find("s:f", NS) is not None:
                    continue
                inline, value = cell.find("s:is", NS), cell.find("s:v", NS)
                text = "".join(inline.itertext()) if inline is not None else (value.text or "" if value is not None else "")
                if cell.get("t") == "s":
                    text = strings[int(text)]
                if not text.strip():
                    continue
                text_length += len(text)
                if text_length > 100_000 or len(cells) >= 5000:
                    raise invalid("Workbook text exceeds the extraction limit.")
                cells.append({"source": f"{sheet.get('name', '')}!{cell.get('r', '')}", "text": text})

    tags, websites = [], []
    domain_pattern = r"(?<![\w@.-])(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?\.)+[a-zA-Z]{2,24}(?![\w.-])"
    for cell in cells:
        reader = TagReader()
        reader.feed(cell["text"])
        for tag in reader.tags:
            tags.append({**tag, "tag_id": f"tag-{len(tags) + 1}", "source": cell["source"]})
        # A script's CDN is not a publisher website.
        if "<script" not in cell["text"].lower():
            for domain in re.findall(domain_pattern, cell["text"]):
                domain = domain.lower()
                if domain != "viewsense.ai" and not domain.endswith(".viewsense.ai"):
                    websites.append("https://" + domain + "/")
    for domain in re.findall(domain_pattern, filename[:-5]):
        if "viewsense.ai" not in domain.lower():
            websites.append("https://" + domain.lower() + "/")
    websites = list(dict.fromkeys(websites))
    if not tags or len(tags) > 40:
        raise invalid("Provide between 1 and 40 ViewSense ad tags with Publisher ID and Slot ID attributes.")
    if not websites or len(websites) > 50:
        raise invalid("The workbook or its filename must identify the publisher domain.")
    return {"cells": cells, "tags": tags, "websites": [
        {"website_id": f"site-{index + 1}", "url": url} for index, url in enumerate(websites)
    ]}
