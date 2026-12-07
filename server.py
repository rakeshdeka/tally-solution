"""Local HTTP API for Tally imports."""

import argparse
import json
import logging
import re
from email import policy
from email.parser import BytesHeaderParser, BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from import_service import ImportService
from normalize import ImportError as DocumentError
from repository import SQLiteImportRepository


IMPORTS = "/api/tally/imports"
DETAIL_ROUTE = re.compile(IMPORTS + r"/([0-9a-f]{64})(/vouchers)?")
MULTIPART_OVERHEAD = 64 * 1024
DEFAULT_MAX_UPLOAD = 8 * 1024 * 1024
SINGLE_PART_TYPE = re.compile(
    r'multipart/form-data;[ \t]*boundary=(?:"([-a-zA-Z0-9_]{1,70})"|([-a-zA-Z0-9_]{1,70}))',
    re.IGNORECASE,
)


def compact_json(value):
    return json.dumps(value, separators=(",", ":"))


def is_file_part(part):
    return (part.get_content_disposition() == "form-data"
            and part.get_param("name", header="content-disposition") == "file")


def single_file_body(content_type, body, limit):
    """Extract the common single-file form without decoding its payload as MIME text."""
    match = SINGLE_PART_TYPE.fullmatch(content_type)
    if not match:
        return None
    marker = b"--" + (match[1] or match[2]).encode("ascii")
    opening = marker + b"\r\n"
    closing_marker = b"\r\n" + marker + b"--\r\n"
    if not (body.startswith(opening) and body.endswith(closing_marker)):
        return None
    end = len(body) - len(closing_marker)
    # Defer any ambiguous delimiter or additional part to the general MIME parser.
    if body.find(marker, len(opening), end) != -1:
        return None
    headers_end = body.find(b"\r\n\r\n", len(opening), min(end, MULTIPART_OVERHEAD))
    if headers_end == -1:
        return None
    headers = body[len(opening):headers_end]
    if re.search(rb"(?<!\r)\n|\r(?!\n)", headers):
        return None
    part = BytesHeaderParser(policy=policy.default).parsebytes(headers + b"\r\n\r\n")
    if (part.defects or not is_file_part(part) or part.get_content_maintype() in ("multipart", "message")
            or part.get("Content-Transfer-Encoding") is not None):
        return None
    start = headers_end + 4
    if end - start > limit:
        raise RequestError(413, "upload_too_large", "The file exceeds the configured size limit.")
    return body[start:end]


class RequestError(ValueError):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


class TallyHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(15)
        super().setup()

    def log_message(self, *_):
        pass

    def send_json(self, status, payload):
        body = payload if isinstance(payload, bytes) else compact_json(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        self.send_json(code, {"error": {"code": "http_error", "message": self.responses.get(code, ("Request failed",))[0]}})

    def read_upload(self):
        content_types = self.headers.get_all("Content-Type", [])
        if len(content_types) != 1 or self.headers.get_content_type() != "multipart/form-data":
            raise RequestError(415, "unsupported_media_type", "Expected multipart/form-data.")
        if self.headers.get("Transfer-Encoding") is not None:
            raise RequestError(400, "invalid_framing", "Transfer-Encoding is unsupported.")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,19}", lengths[0]):
            raise RequestError(400, "invalid_length", "Expected one valid Content-Length header.")
        length = int(lengths[0])
        limit = self.server.max_upload
        if length > limit + MULTIPART_OVERHEAD:
            raise RequestError(413, "upload_too_large", "The multipart request exceeds the size limit.")
        content_type = content_types[0]
        if not content_type.isascii() or "\r" in content_type or "\n" in content_type:
            raise RequestError(400, "invalid_multipart", "Invalid multipart Content-Type.")
        body = self.rfile.read(length)
        if len(body) != length:
            raise RequestError(400, "incomplete_upload", "The upload ended before Content-Length.")

        raw = single_file_body(content_type, body, limit)
        if raw is not None:
            return raw
        message = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: " + content_type.encode("ascii") + b"\r\n\r\n" + body
        )
        if message.defects or not message.is_multipart():
            raise RequestError(400, "invalid_multipart", "The multipart body is malformed.")
        files = [part for part in message.iter_parts() if is_file_part(part)]
        if len(files) != 1 or files[0].is_multipart():
            raise RequestError(400, "invalid_file_field", "Expected exactly one file field.")
        if files[0].get("Content-Transfer-Encoding", "binary").lower() not in ("binary", "8bit", "7bit"):
            raise RequestError(400, "invalid_transfer_encoding", "Upload the original file bytes.")
        raw = files[0].get_payload(decode=True)
        if len(raw) > limit:
            raise RequestError(413, "upload_too_large", "The file exceeds the configured size limit.")
        return raw

    def route(self):
        try:
            path = urlsplit(self.path).path
        except ValueError:
            raise RequestError(400, "invalid_path", "Invalid request path.") from None
        if self.command == "GET" and path == "/health":
            return 200, {"status": "ok"}
        if self.command == "POST" and path == IMPORTS:
            raw = self.read_upload()
            details, duplicate = self.server.import_service.import_file(raw)
            response = {key: details[key] for key in ("importId", "documentType", "status", "summary")}
            return (200 if duplicate else 201), {**response, "duplicate": duplicate}
        match = DETAIL_ROUTE.fullmatch(path)
        if self.command == "GET" and match:
            content_hash, vouchers = match.groups()
            if vouchers:
                items = self.server.repository.list_vouchers(content_hash)
                if items is not None:
                    count = str(len(items)).encode("ascii")
                    body = b"".join((b'{"items":[', b",".join(items), b'],"count":', count, b"}"))
                    return 200, body
            else:
                details = self.server.repository.get_details(content_hash)
                if details is not None:
                    return 200, details
        raise RequestError(404, "not_found", "Resource not found.")

    def dispatch(self):
        try:
            try:
                status, payload = self.route()
            except RequestError as error:
                status, payload = error.status, {"error": {"code": error.code, "message": str(error)}}
            except DocumentError as error:
                status, payload = 422, {"error": {"code": error.code, "message": str(error)}}
            except TimeoutError:
                status, payload = 408, {"error": {"code": "request_timeout", "message": "Upload timed out."}}
            except (ConnectionError, OSError):
                return
            except Exception as error:
                logging.error("Request failed (%s)", type(error).__name__)
                status, payload = 500, {"error": {"code": "internal_error", "message": "Request could not be processed."}}
            self.send_json(status, payload)
        except (ConnectionError, OSError):
            pass

    do_GET = dispatch
    do_POST = dispatch


def create_server(host, port, database, max_upload=DEFAULT_MAX_UPLOAD):
    repository = SQLiteImportRepository(database)
    server = ThreadingHTTPServer((host, port), TallyHandler)
    server.repository = repository
    server.import_service = ImportService(repository)
    server.max_upload = max_upload
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db", default="data/tally.sqlite3")
    parser.add_argument("--max-upload-bytes", type=int, default=DEFAULT_MAX_UPLOAD)
    args = parser.parse_args()
    if args.max_upload_bytes <= 0:
        parser.error("--max-upload-bytes must be positive")
    with create_server(args.host, args.port, args.db, args.max_upload_bytes) as server:
        print(f"Tally API listening at http://{args.host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
