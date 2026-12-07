import hashlib
import http.client
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path

from server import IMPORTS, create_server


FIXTURES = Path(__file__).with_name("fixtures")


def export(contents):
    return f"<ENVELOPE><BODY><DATA><COLLECTION>{contents}</COLLECTION></DATA></BODY></ENVELOPE>".encode()


class ApiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "test.sqlite3"
        self.start_server()

    def start_server(self):
        self.server = create_server("127.0.0.1", 0, self.database, max_upload=32_768)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()

        def stop():
            self.server.shutdown()
            self.server.server_close()
            thread.join()

        self.stop_server = stop

    def tearDown(self):
        self.stop_server()

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            connection.request(method, path, body, headers or {})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def upload(self, raw, filename="tally.xml", field="file"):
        prefix = f'--test-boundary\r\nContent-Disposition: form-data; name="{field}"; filename="{filename}"\r\n\r\n'
        body = prefix.encode() + raw + b"\r\n--test-boundary--\r\n"
        return self.request("POST", IMPORTS, body, {"Content-Type": "multipart/form-data; boundary=test-boundary"})

    def fixture(self, pattern):
        return next(FIXTURES.glob(pattern)).read_bytes()

    def read_import(self, raw):
        status, uploaded = self.upload(raw)
        self.assertEqual(status, 201, uploaded)
        path = f"{IMPORTS}/{uploaded['importId']}"
        details_status, details = self.request("GET", path)
        vouchers_status, vouchers = self.request("GET", path + "/vouchers")
        self.assertEqual((details_status, vouchers_status), (200, 200))
        self.assertEqual(details["summary"], uploaded["summary"])
        self.assertEqual(details["contentHash"], hashlib.sha256(raw).hexdigest())
        return details, vouchers["items"]

    def test_health_and_missing_import(self):
        self.assertEqual(self.request("GET", "/health"), (200, {"status": "ok"}))
        self.assertEqual(self.request("GET", f"{IMPORTS}/{'0' * 64}")[0], 404)

    def test_receipt_ledger_order_sign_and_bank_allocation(self):
        details, (item,) = self.read_import(self.fixture("01*"))
        self.assertEqual(item["source"], {"importId": details["importId"],
                                         "contentHash": details["contentHash"], "voucherIndex": 0})
        self.assertEqual(item["attributes"], {"VCHTYPE": "Receipt", "ACTION": "Create"})
        first, second = item["ledgerEntries"]
        self.assertEqual([first["ledgerName"], second["ledgerName"]], ["Demo Bank", "Demo Customer"])
        self.assertEqual([first["amount"], second["amount"]], ["1250.00", "-1250.00"])
        self.assertEqual(first["bankAllocations"][0]["name"], "UTR-DEMO-001")
        self.assertEqual(first["billAllocations"], [])
        self.assertEqual(second["billAllocations"][0]["name"], "INV-DEMO-001")

    def test_ownership_with_distinct_amounts(self):
        # Give formerly identical amounts distinct values so ownership bugs fail.
        raw = self.fixture("02*").replace(b"<AMOUNT>-118.00</AMOUNT>", b"<AMOUNT>-117.01</AMOUNT>", 1)
        for old, new in ((b"100.00", b"101.02"), (b"100.00", b"102.03"), (b"100.00", b"103.04")):
            raw = raw.replace(b"<AMOUNT>" + old + b"</AMOUNT>", b"<AMOUNT>" + new + b"</AMOUNT>", 1)
        details, (item,) = self.read_import(raw)
        first, second, third = item["ledgerEntries"]
        self.assertEqual(first["sourceTag"], "LEDGERENTRIES.LIST")
        self.assertEqual(first["amount"], "-117.01")
        self.assertEqual(first["billAllocations"][0]["amount"], "-118.00")
        self.assertEqual([second["amount"], third["amount"]], ["9.00", "9.00"])
        self.assertEqual(second["rateDetails"], [{"dutyHead": "CGST", "rate": "9"}])
        (inventory,) = item["inventoryEntries"]
        self.assertEqual(inventory["sourceTag"], "ALLINVENTORYENTRIES.LIST")
        self.assertEqual((inventory["rate"], inventory["actualQty"], inventory["amount"]), ("50.00/PCS", "2 PCS", "101.02"))
        self.assertEqual(inventory["batchAllocations"][0]["amount"], "102.03")
        (accounting,) = inventory["accountingAllocations"]
        self.assertEqual(accounting["amount"], "103.04")
        self.assertEqual([row["dutyHead"] for row in accounting["rateDetails"]], ["CGST", "SGST/UTGST"])
        self.assertEqual(item["warnings"][0]["tag"], "PERSISTEDVIEW")
        self.assertEqual(details["warnings"], item["warnings"])

    def test_duplicate_keeps_exact_source_after_restart(self):
        raw = self.fixture("01*")
        self.assertEqual(raw, self.fixture("06*"))
        status, first = self.upload(raw, "first.xml")
        self.assertEqual(status, 201)
        self.stop_server()
        self.start_server()
        status, second = self.upload(raw, "renamed.xml")
        self.assertEqual((status, second["duplicate"]), (200, True))
        self.assertEqual(first["importId"], second["importId"])
        self.assertEqual(self.request("GET", f"{IMPORTS}/{first['importId']}/vouchers")[1]["count"], 1)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT raw_xml FROM imports").fetchall(), [(raw,)])
        self.assertEqual(self.upload(raw + b"\n")[0], 201)

    def test_utf16_and_bom(self):
        details, (item,) = self.read_import(self.fixture("04*"))
        self.assertEqual(details["detectedEncoding"], "UTF-16")
        self.assertEqual(details["warnings"], [{"code": "illegal_control_reference", "count": 1}])
        self.assertIn("\uFFFD", item["narration"])
        details, (item,) = self.read_import(self.fixture("07*"))
        self.assertEqual(details["detectedEncoding"], "UTF-8")
        self.assertEqual(item["voucherNumber"], "PAY-DEMO-UTF8-BOM")

    def test_business_outcome(self):
        details, items = self.read_import(self.fixture("03*"))
        self.assertEqual((details["status"], details["documentType"], items), ("completed", "tallyResponse", []))
        self.assertEqual(details["tallyResponse"]["counters"]["ERRORS"], "1")
        self.assertEqual(details["tallyResponse"]["lineError"], "Demo ledger does not exist")
        self.assertEqual(details["tallyResponse"]["businessStatus"], "failed")
        self.assertEqual(details["summary"]["errors"], 1)
        for raw, expected in (
            (b"<RESPONSE><ERRORS>1</ERRORS></RESPONSE>", "failed"),
            (b"<RESPONSE><ERRORS>0</ERRORS><LINEERROR>Rejected</LINEERROR></RESPONSE>", "failed"),
            (b"<RESPONSE><ERRORS>0</ERRORS></RESPONSE>", "succeeded"),
        ):
            details, _ = self.read_import(raw)
            self.assertEqual(details["tallyResponse"]["businessStatus"], expected)

    def test_empty_and_unknown_child(self):
        details, items = self.read_import(self.fixture("05*"))
        self.assertEqual(items, [])
        self.assertTrue(all(count == 0 for count in details["summary"].values()))
        details, items = self.read_import(export("<UDF:EXTRA><VOUCHER/></UDF:EXTRA>"))
        self.assertEqual(items, [])
        self.assertEqual(details["warnings"][0]["tag"], "UDF:EXTRA")

    def test_structured_rejections(self):
        for raw, status, code in (
            (b'<!DOCTYPE RESPONSE SYSTEM "urn:example:disabled"><RESPONSE/>', 422, "unsafe_xml"),
            (b"<RESPONSE>", 422, "invalid_xml"),
            (b"<UNSUPPORTED/>", 422, "unsupported_document"),
            (b"x" * 32_769, 413, "upload_too_large"),
        ):
            actual_status, response = self.upload(raw)
            self.assertEqual(actual_status, status)
            self.assertEqual(response["error"]["code"], code)
        self.assertEqual(self.upload(b"<RESPONSE/>", field="wrong")[0], 400)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM imports").fetchone(), (0,))

    def test_multipart_paths_preserve_bytes_and_voucher_order(self):
        raw = export("<VOUCHER><NARRATION>caf\u00e9</NARRATION></VOUCHER><VOUCHER/>") + b"\r\n"
        details, items = self.read_import(raw)
        self.assertEqual([item["source"]["voucherIndex"] for item in items], [0, 1])
        self.assertEqual(items[0]["narration"], "caf\u00e9")

        boundary = "multipart-check"
        form = (
            b"--multipart-check\r\nContent-Disposition: form-data; name=note\r\n\r\nhi\r\n"
            b"--multipart-check\r\nContent-Disposition: form-data; name=file; filename=receipt.xml\r\n\r\n"
            + raw + b"\r\n--multipart-check--\r\n"
        )
        status, repeated = self.request("POST", IMPORTS, form, {
            "Content-Type": f'multipart/form-data; boundary="{boundary}"',
        })
        self.assertEqual((status, repeated["duplicate"], repeated["importId"]), (200, True, details["importId"]))
