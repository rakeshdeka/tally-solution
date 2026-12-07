# Tally XML ingestion

This service imports Tally XML into SQLite and returns normalized vouchers as JSON.

## Setup and tests

Use Python 3.11 or later. There are no dependencies to install. From this folder, start the server with `python server.py`.

The server runs at `http://127.0.0.1:8000` and applies `schema.sql` to `data/tally.sqlite3` on startup. The default upload limit is 8 MiB. Use `--max-upload-bytes` to change it.

Run the tests in a separate terminal:

```sh
python -m unittest -v
```

## API examples

Run these commands from this folder with the server running. On Windows, use `curl.exe` in place of `curl`.

```sh
curl http://127.0.0.1:8000/health
curl -F "file=@fixtures/01_receipt_with_allocations.xml" http://127.0.0.1:8000/api/tally/imports
curl http://127.0.0.1:8000/api/tally/imports/IMPORT_ID
curl http://127.0.0.1:8000/api/tally/imports/IMPORT_ID/vouchers
```

Replace `IMPORT_ID` in the last two commands with the `importId` from the upload response.

## How imports work

Each import stores the original XML bytes. A unique SHA-256 hash prevents the same file from being imported twice, and a single SQLite transaction keeps a failed import from leaving partial data behind.

Each voucher stores its nested entries as ordered JSON arrays under their original parents. That makes it easy to read a full voucher. If we need to search allocation fields across imports, separate tables or indexes would help.

The API limits upload size, rejects DTDs, and keeps raw XML out of logs and responses. Before deploying to production, I’d add authentication, TLS, rate limits, and restricted access to stored uploads.

## How I’d handle a 500 MB export

1. **Stream the upload to storage.** I’d write the XML to private object storage and calculate its SHA-256 hash as it comes in. I’d cap concurrent uploads, apply backpressure when the service is at capacity, and set idle and total request timeouts. Once the file is safely stored, I’d queue the import for background processing and clean up abandoned or duplicate uploads.
2. **Parse one voucher at a time.** The worker would read the XML incrementally and enforce a size limit on each voucher. When a voucher closes, the worker would add the parsed voucher to a size-limited batch, then release the XML for that voucher.
3. **Save progress with each batch.** The worker would commit each batch and its last processed voucher index in the same SQLite transaction. If it failed, it could reread the stored file and skip the vouchers already committed. A unique import hash and a unique voucher index within each import would prevent duplicates on retry. The API would expose the vouchers only after the full XML document passes validation.

## AI usage disclosure

I used Codex to build the first version of the API, XML parser, SQLite schema, and tests. I then decided what needed to change. I directed the performance improvements, split the import workflow from the database code, and kept the submission focused on the assignment requirements. I ran the tests myself and checked the JSON output against the sample XML, paying particular attention to whether each amount stayed under the correct parent. I can also walk you through how the file hash prevents duplicate imports and how the SQLite transaction prevents partial writes.
