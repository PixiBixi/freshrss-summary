"""Static files served under a content-versioned URL, so browsers can cache them for good."""

import hashlib
import os
from pathlib import Path

from fastapi.staticfiles import StaticFiles
from starlette.datastructures import QueryParams
from starlette.responses import Response
from starlette.types import Scope

IMMUTABLE_CACHE = "public, max-age=31536000, immutable"


def static_version(directory: Path) -> str:
    """Short hash of every file (path and content): changes whenever an asset does."""
    digest = hashlib.sha256()
    for path in sorted(p for p in directory.rglob("*") if p.is_file()):
        digest.update(path.relative_to(directory).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:10]


class VersionedStaticFiles(StaticFiles):
    # Only `?v=` URLs are immutable: an unversioned one must keep revalidating after a deploy.
    def file_response(
        self,
        full_path: str | os.PathLike[str],
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        if "v" in QueryParams(scope["query_string"]):
            response.headers["Cache-Control"] = IMMUTABLE_CACHE
        return response
