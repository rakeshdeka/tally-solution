"""Application workflow for importing a Tally document."""

import hashlib
import json

from normalize import normalize_document


class ImportService:
    def __init__(self, repository):
        self.repository = repository

    def import_file(self, raw):
        content_hash = hashlib.sha256(raw).hexdigest()
        existing = self.repository.get_details(content_hash)
        if existing is not None:
            return json.loads(existing), True

        details, vouchers = normalize_document(raw, content_hash)
        # Another upload may commit while this request is normalizing.
        existing = self.repository.save(content_hash, raw, details, vouchers)
        if existing is not None:
            return json.loads(existing), True
        return details, False
