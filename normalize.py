"""Decode Tally exports and map direct children to the voucher contract."""

import codecs
import re
from xml.etree.ElementTree import TreeBuilder
from xml.parsers import expat


class ImportError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


# Skip XML constructs in which numeric references are literal.
REFERENCES = re.compile(
    r"<!--.*?-->|<!\[CDATA\[.*?\]\]>|<\?.*?\?>|&#(?:x(0*[0-9a-fA-F]{1,2})|(0*[0-9]{1,2}));",
    re.DOTALL,
)


def parse_xml(raw):
    codec, encoding = "utf-8", "UTF-8"
    if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        raise ImportError("invalid_encoding", "Expected UTF-8 or BOM-marked UTF-16.")
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        codec, encoding = "utf-16", "UTF-16"
    elif raw.startswith(codecs.BOM_UTF8):
        codec = "utf-8-sig"
    try:
        xml = raw.decode(codec)
    except UnicodeError:
        raise ImportError("invalid_encoding", "Expected UTF-8 or BOM-marked UTF-16.") from None

    repaired = 0

    def replace(match):
        nonlocal repaired
        hexadecimal, decimal = match.groups()
        if hexadecimal is not None or decimal is not None:
            digits, base = (hexadecimal, 16) if hexadecimal is not None else (decimal, 10)
            value = int(digits.lstrip("0") or "0", base)
            if value < 32 and value not in (9, 10, 13):
                repaired += 1
                return "&#xFFFD;"
        return match[0]

    tree = TreeBuilder()
    parser = expat.ParserCreate("UTF-8")
    depth = 0

    def start(tag, attributes):
        nonlocal depth
        depth += 1
        if depth > 128:
            raise ImportError("xml_depth", "XML nesting exceeds 128 elements.")
        tree.start(tag, attributes)

    def end(tag):
        nonlocal depth
        tree.end(tag)
        depth -= 1

    def reject_dtd(*_):
        raise ImportError("unsafe_xml", "XML document type declarations are forbidden.")

    def check_declaration(_version, declared, _standalone):
        matching_encodings = {encoding}
        if encoding == "UTF-16":
            matching_encodings.add("UTF-16LE" if raw.startswith(codecs.BOM_UTF16_LE) else "UTF-16BE")
        if declared and declared.upper() not in matching_encodings:
            raise ImportError("invalid_encoding", "The XML declaration does not match the detected encoding.")

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = tree.data
    parser.buffer_text = True
    parser.StartDoctypeDeclHandler = reject_dtd
    parser.ExternalEntityRefHandler = reject_dtd
    parser.XmlDeclHandler = check_declaration
    try:
        if "&#" in xml:
            source = REFERENCES.sub(replace, xml).encode("utf-8")
        else:
            source = raw if encoding == "UTF-8" else xml.encode("utf-8")
        parser.Parse(source, True)
    except expat.ExpatError:
        raise ImportError("invalid_xml", "The uploaded document is malformed XML.") from None
    warnings = []
    if repaired:
        warnings.append({"code": "illegal_control_reference", "count": repaired})
    return tree.close(), encoding, warnings


def warn_unknown(warnings, path, tag):
    warnings.append({"code": "unmapped_child", "parent": path, "tag": tag})


def normalize_node(node, fields, lists, warnings, path):
    result = dict.fromkeys(fields.values())
    result.update({key: [] for key, _ in lists.values()})
    seen = set()
    for child in node:
        tag = child.tag
        if tag in fields and tag not in seen and not len(child):
            result[fields[tag]] = child.text or ""
            seen.add(tag)
        elif tag in lists:
            key, normalize = lists[tag]
            rows = result[key]
            rows.append(normalize(child, warnings, f"{path}/{tag}[{len(rows)}]"))
        else:
            warn_unknown(warnings, path, tag)
    return result


def mapping(fields, lists=None, source_tag=False):
    lists = lists or {}

    def normalize(node, warnings, path):
        result = normalize_node(node, fields, lists, warnings, path)
        if source_tag:
            result["sourceTag"] = node.tag
        return result

    return normalize


amount = {"AMOUNT": "amount"}
quantity = {"ACTUALQTY": "actualQty", "BILLEDQTY": "billedQty"}
ledger_fields = {"LEDGERNAME": "ledgerName", "ISDEEMEDPOSITIVE": "isDeemedPositive", **amount}
rate_details = {
    "RATEDETAILS.LIST": ("rateDetails", mapping({"GSTRATEDUTYHEAD": "dutyHead", "GSTRATE": "rate"}))
}
bill = mapping({"NAME": "name", "BILLTYPE": "billType", **amount})
bank = mapping({"DATE": "date", "NAME": "name", "TRANSACTIONTYPE": "transactionType", **amount})
ledger = mapping(ledger_fields, {
    "BILLALLOCATIONS.LIST": ("billAllocations", bill),
    "BANKALLOCATIONS.LIST": ("bankAllocations", bank),
    **rate_details,
}, source_tag=True)
batch = mapping({"GODOWNNAME": "godownName", "BATCHNAME": "batchName", **quantity, **amount})
accounting = mapping(ledger_fields, rate_details)
inventory = mapping({
    "STOCKITEMNAME": "stockItemName", "ISDEEMEDPOSITIVE": "isDeemedPositive",
    "RATE": "rate", **quantity, **amount,
}, {
    "BATCHALLOCATIONS.LIST": ("batchAllocations", batch),
    "ACCOUNTINGALLOCATIONS.LIST": ("accountingAllocations", accounting),
    **rate_details,
}, source_tag=True)
voucher = mapping({
    "DATE": "date", "VOUCHERTYPENAME": "voucherType", "VOUCHERNUMBER": "voucherNumber",
    "PARTYLEDGERNAME": "partyLedgerName", "NARRATION": "narration",
}, {
    "ALLLEDGERENTRIES.LIST": ("ledgerEntries", ledger),
    "LEDGERENTRIES.LIST": ("ledgerEntries", ledger),
    "ALLINVENTORYENTRIES.LIST": ("inventoryEntries", inventory),
})


def voucher_rows(root, content_hash, warnings):
    nodes = [root]
    path = "ENVELOPE"
    for tag in ("BODY", "DATA", "COLLECTION"):
        children = []
        for node in nodes:
            for child in node:
                if child.tag == tag:
                    children.append(child)
                elif not (node is root and child.tag == "HEADER"):
                    warn_unknown(warnings, path, child.tag)
        nodes = children
        path += f"/{tag}"
    if not nodes:
        raise ImportError("unsupported_document", "Expected ENVELOPE/BODY/DATA/COLLECTION.")
    items = []
    for collection in nodes:
        for child in collection:
            if child.tag != "VOUCHER":
                warn_unknown(warnings, path, child.tag)
                continue
            index = len(items)
            voucher_warnings = []
            item = voucher(child, voucher_warnings, f"{path}/VOUCHER[{index}]")
            item["source"] = {"importId": content_hash, "contentHash": content_hash, "voucherIndex": index}
            item["attributes"] = {key: child.attrib[key] for key in ("VCHTYPE", "ACTION") if key in child.attrib}
            item["warnings"] = voucher_warnings
            warnings.extend(voucher_warnings)
            items.append(item)
    return items


def normalize_document(raw, content_hash):
    root, encoding, warnings = parse_xml(raw)
    items, errors = [], []
    details = {"importId": content_hash, "contentHash": content_hash, "status": "completed",
               "detectedEncoding": encoding, "warnings": warnings, "errors": errors}
    if root.tag == "ENVELOPE":
        details["documentType"] = "voucherExport"
        items = voucher_rows(root, content_hash, warnings)
    elif root.tag == "RESPONSE":
        details["documentType"] = "tallyResponse"
        names = ("CREATED", "ALTERED", "DELETED", "IGNORED", "ERRORS")
        values = normalize_node(root, {name: name for name in (*names, "LINEERROR")}, {}, warnings, "RESPONSE")
        counters = {name: values[name] for name in names if values[name] is not None}
        line_error = values["LINEERROR"]
        error_count = counters.get("ERRORS", "").strip()
        has_errors = bool(re.fullmatch(r"\+?[0-9]+", error_count) and error_count.lstrip("+0"))
        failed = has_errors or bool(line_error and line_error.strip())
        if failed:
            errors.append({"code": "tally_business_failure", "message": line_error or "Tally reported errors."})
        details["tallyResponse"] = {
            "businessStatus": "failed" if failed else "succeeded",
            "counters": counters, "lineError": line_error,
        }
    else:
        raise ImportError("unsupported_document", "Expected an ENVELOPE or RESPONSE root.")
    details["summary"] = {
        "vouchers": len(items),
        "ledgerEntries": sum(len(item["ledgerEntries"]) for item in items),
        "inventoryEntries": sum(len(item["inventoryEntries"]) for item in items),
        "warnings": len(warnings), "errors": len(errors),
    }
    return details, items
