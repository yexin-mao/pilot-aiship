import os
import re
import secrets
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

import simplejson

from .models import SourceBlock


AUDIT_ID_HEADER = "X-Freight-Audit-Id"
_AUDIT_ID = re.compile(r"[A-Za-z0-9_-]{43}")


class AuditWriteError(RuntimeError):
    pass


def find_audit(directory: Path, audit_id: str) -> Path | None:
    if not _AUDIT_ID.fullmatch(audit_id) or directory.is_symlink():
        return None
    path = directory / f"{audit_id}.json"
    return path if not path.is_symlink() and path.is_file() else None


@dataclass
class AuditRun:
    directory: Path
    filename: str
    mode: str
    audit_id: str = field(default_factory=lambda: secrets.token_urlsafe(32), init=False)
    saved: bool = field(default=False, init=False)

    def save(
        self, sources: list[SourceBlock], results: list[dict] | None,
        *, error: str | None = None, failure_stage: str | None = None,
    ) -> None:
        record = {
            "audit_id": self.audit_id,
            "filename": self.filename,
            "mode": self.mode,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "status": "failed" if error else "completed",
            "source_blocks": [source.model_dump() for source in sources],
            "results": results,
        }
        if error:
            record["error"] = error
            record["failure_stage"] = failure_stage

        temporary = None
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.directory.is_symlink():
                raise OSError("Audit directory must be a real directory")
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.directory, delete=False) as output:
                temporary = Path(output.name)
                simplejson.dump(record, output, ensure_ascii=False, use_decimal=True, indent=2)
                output.write("\n")
            os.replace(temporary, self.directory / f"{self.audit_id}.json")
        except OSError as exc:
            raise AuditWriteError("无法保存原文留存记录，请检查本地留存目录是否可写。") from exc
        finally:
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)
        self.saved = True
