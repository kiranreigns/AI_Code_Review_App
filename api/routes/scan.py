import logging
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from api.auth import require_api_key
from db.models import ApiKey

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/scan", tags=["scan"])


class ScanRequest(BaseModel):
    repo_path: str = Field(min_length=1, max_length=4096, description="Directory to scan")

    @field_validator("repo_path")
    @classmethod
    def usable_path(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("repo_path must not be blank")
        if "\x00" in v:
            raise ValueError("repo_path must not contain null bytes")
        return v


class ScanResult(BaseModel):
    repo_path: str
    files_processed: int


def _resolve_allowed(repo_path: str, roots: list[Path]) -> Path:
    """
    Resolve the path and make sure it is inside an allowed root.

    The path is resolved first (symlinks and ``..`` included), so neither can be
    used to escape a root. The check happens before anything touches the
    filesystem, so a caller can't use the error codes to find out what exists
    outside the roots.
    """
    resolved = Path(repo_path).expanduser().resolve()
    if not any(resolved.is_relative_to(root) for root in roots):
        raise HTTPException(status_code=403, detail="This path is not in an allowed scan directory")
    if not resolved.exists():
        raise HTTPException(status_code=404, detail="Directory not found")
    if not resolved.is_dir():
        raise HTTPException(status_code=400, detail="repo_path must be a directory")
    return resolved


@router.post("", response_model=ScanResult)
def scan(
    payload: ScanRequest,
    request: Request,
    key: ApiKey = Depends(require_api_key),
):
    """
    Scan a directory and return how many code files were processed.

    Only directories under SCAN_ROOTS can be scanned, and with no SCAN_ROOTS
    configured the endpoint is disabled. Nothing is stored.
    """
    roots = request.app.state.scan_roots
    if not roots:
        raise HTTPException(
            status_code=403,
            detail="Scanning is disabled. Set SCAN_ROOTS to the directories that may be scanned.",
        )
    path = _resolve_allowed(payload.repo_path, roots)

    try:
        count = request.app.state.scan_function(str(path))
    except Exception:
        # The details go to the server log, not to the caller.
        logger.exception("Scan of %s failed", path)
        raise HTTPException(status_code=500, detail="Scan failed")
    return ScanResult(repo_path=str(path), files_processed=count)
