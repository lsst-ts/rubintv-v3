# This file is part of rubintv-v3.
#
# Developed for the Vera C. Rubin Observatory Telescope and Site Systems.
# This product includes software developed by the LSST Project
# (https://www.lsst.org).
# See the COPYRIGHT file at the top-level directory of this distribution
# for details of code ownership.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""S3 object proxy with ETag revalidation and range support.

Streams an S3 object through to the browser. The S3 key for a (channel,
date, seq) is tried first under the bucket's naming convention
(``_convention_key``), with no LIST; if nothing is there, it is resolved
by listing the seq prefix, so an artifact stored under another filename is
still found. Only the extension of the URL's filename is used, to form
that key. The name sent in ``Content-Disposition`` is built here from
camera, channel, date and seq, so saved files say what they are.

The bucket's objects are served from the app's own origin, so a response
must never be one a browser would run as a page there. The type sent is
one of a fixed list of media types and is taken from the stored object,
never from the URL; anything else is sent as a download
(``_media_type_for``).

A response may be cached for an hour, and served stale for a day more
while the browser asks again (``_CACHE_CONTROL``); ``If-None-Match`` is
answered with a 304. It isn't ``immutable``, since even historical images
can be replaced, but a browser holding a frame doesn't see one replaced
under the same key until its copy expires. Range requests are passed
through for video scrubbing.

The handlers are async. The frame and plot handlers make their blocking
S3 calls, the reads of a streamed body included, on the location's own
threads (``ProxyThreads``): a location whose endpoint hangs can't take the
threads the rest of the app, or another location's media, needs.
Thumbnails are read on the thumbnail cache's threads, which the locations
share.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import TYPE_CHECKING, TypedDict

from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectTimeoutError,
    ReadTimeoutError,
)
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import RedirectResponse, Response, StreamingResponse
from lsst.ts.rubintv.api.deps import (
    get_app_state,
    get_camera,
    get_location,
    safe_segment,
    valid_date,
)
from lsst.ts.rubintv.config.models import Camera, Location
from lsst.ts.rubintv.data.thumbs import IMAGE_EXTS, MAX_SOURCE_BYTES, NotAnImage
from lsst.ts.rubintv.logging import get_logger
from lsst.ts.rubintv.middleware import ResponseAborted
from lsst.ts.rubintv.s3.threads import ProxyThreads
from lsst.ts.rubintv.state import AppState
from starlette.background import BackgroundTask

if TYPE_CHECKING:
    from mypy_boto3_s3.client import S3Client
    from mypy_boto3_s3.type_defs import GetObjectOutputTypeDef as GetObjectResult

log = get_logger(__name__)

router = APIRouter()

# Cache an hour, allow serving stale for a day while revalidating. Private:
# the media sits behind the login, so only the browser of the user who asked
# may keep it, never a cache shared between users.
_CACHE_CONTROL = "private, max-age=3600, stale-while-revalidate=86400"

# An extension that can go into a download's name as it is. A stored key is
# whatever was uploaded: anything else in its extension (a quote, a
# character outside Latin-1) would break the Content-Disposition header.
_PLAIN_EXT = re.compile(r"[A-Za-z0-9]+")


# The types a proxied object may be served as, by the stored key's
# extension. A browser shows each of these without running anything the
# file holds.
_MEDIA_TYPES = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
    "avif": "image/avif",
    "mp4": "video/mp4",
    "webm": "video/webm",
    "mov": "video/quicktime",
    "pdf": "application/pdf",
    "json": "application/json",
    "txt": "text/plain",
    "svg": "image/svg+xml",
}
_SERVABLE_TYPES = frozenset(_MEDIA_TYPES.values())
_SVG = "image/svg+xml"
_DOWNLOAD_ONLY = "application/octet-stream"

# An SVG is a document: opened in its own tab it runs the scripts it holds,
# with the app's origin. This policy has the browser draw it and nothing
# more. (Inside an <img> an SVG never runs scripts, and the header isn't
# consulted there.)
_INERT_DOCUMENT = "default-src 'none'; style-src 'unsafe-inline'; sandbox"


class ConditionalArgs(TypedDict, total=False):
    """Pass-through conditional/range headers forwarded to ``get_object``."""

    IfNoneMatch: str
    Range: str


@router.get(
    "/locations/{location}/cameras/{camera}/channels/{channel}/{date}/{seq}/{filename}"
)
async def proxy_object(
    request: Request,
    channel: str,
    seq: str,
    filename: str,
    date: str = Depends(valid_date),
    location: Location = Depends(get_location),
    camera: Camera = Depends(get_camera),
    state: AppState = Depends(get_app_state),
    if_none_match: str | None = Header(default=None),
    range_header: str | None = Header(default=None, alias="Range"),
) -> Response:
    # Validate the free-form path segments before they flow into S3 key/prefix
    # construction and the Content-Disposition header: reject "/", "..", quotes
    # and control chars so a crafted URL can't traverse prefixes or corrupt the
    # response header (date/location/camera are already validated by deps).
    safe_segment(channel, field="channel")
    safe_segment(seq, field="seq")
    safe_segment(filename, field="filename")
    # Configured channels only, as for thumbnails: a made-up name would
    # otherwise be used as a prefix segment itself, and reach any object
    # four levels deep under the camera and date.
    if camera.channel(channel) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"unknown channel: {channel}")

    prefix = _frame_prefix(camera, channel, date, seq)
    client: S3Client = state.s3.client_for(location.name)
    bucket = location.bucket

    conditional: ConditionalArgs = {}
    if if_none_match is not None:
        conditional["IfNoneMatch"] = if_none_match
    if range_header is not None:
        conditional["Range"] = range_header

    ext = filename.rsplit(".", 1)[-1] if "." in filename else None
    # The convention key (the common case) needs no LIST; with no extension
    # in the URL there is none to try.
    convention = (
        _convention_key(prefix, camera, channel, date, seq, ext)
        if ext is not None
        else None
    )
    threads = state.proxy_threads
    opened = await threads.run(
        location.name, _open_frame, client, bucket, prefix, convention, conditional
    )
    if isinstance(opened, Response):
        return opened  # 304 Not Modified, or 416
    if opened is None:
        log.info("proxy.miss", location=location.name, prefix=prefix)
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f"no object under prefix: {prefix}"
        )
    key, obj = opened

    # Build a stable download name so files saved by the browser identify
    # camera/channel/date/seq (e.g. allsky_stills_2026-05-28_000966.jpg).
    # The extension is the stored object's: the URL's only steers the lookup
    # above, and the object found may be of another kind. One that can't go
    # into the header as it is becomes "bin".
    out_ext = _key_ext(key) or ext or "bin"
    if not _PLAIN_EXT.fullmatch(out_ext):
        out_ext = "bin"
    download_name = f"{camera.name}_{channel}_{date}_{seq}.{out_ext}"
    return _stream_object(
        threads,
        location.name,
        client,
        bucket,
        key,
        obj,
        download_name,
        range_header is not None,
    )


@router.get(
    "/locations/{location}/cameras/{camera}/channels/{channel}/{date}/{seq}"
    "/thumb/{filename}"
)
async def proxy_thumbnail(
    channel: str,
    seq: str,
    filename: str,
    date: str = Depends(valid_date),
    location: Location = Depends(get_location),
    camera: Camera = Depends(get_camera),
    state: AppState = Depends(get_app_state),
    if_none_match: str | None = Header(default=None),
) -> Response:
    """A preview-sized JPEG of the frame ``proxy_object`` serves.

    The URL is that frame's with ``thumb/`` before the filename, so the
    filename's extension finds the object the same way. Async, with its
    S3 read and resize on the thumbnail cache's own threads: a grid of
    cold previews never occupies the worker threads page data needs.
    """
    safe_segment(channel, field="channel")
    safe_segment(seq, field="seq")
    safe_segment(filename, field="filename")
    # Configured channels only: the cache keeps one thumbnail per channel,
    # so its size is bounded by the config, not by URLs a client makes up.
    if camera.channel(channel) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"unknown channel: {channel}")
    ext = filename.rsplit(".", 1)[-1] if "." in filename else ""
    if ext.lower() not in IMAGE_EXTS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no thumbnail for {filename!r}")

    prefix = _frame_prefix(camera, channel, date, seq)
    key = _convention_key(prefix, camera, channel, date, seq, ext)
    client: S3Client = state.s3.client_for(location.name)
    try:
        thumb = await state.thumbs.get(
            (location.name, camera.name, channel),
            (date, seq),
            lambda: _read_frame(client, location.bucket, prefix, key),
        )
    except NotAnImage as exc:
        # The frame is there but won't decode here, or is too large to try:
        # send the browser to it.
        log.warning(
            "thumbs.unreadable", location=location.name, key=key, error=str(exc)
        )
        return RedirectResponse(f"../{filename}", status.HTTP_307_TEMPORARY_REDIRECT)
    if thumb is None:
        log.info("thumbs.miss", location=location.name, prefix=prefix)
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f"no object under prefix: {prefix}"
        )
    headers = {"Cache-Control": _CACHE_CONTROL, "ETag": thumb.etag}
    if if_none_match == thumb.etag:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    return Response(thumb.jpeg, media_type="image/jpeg", headers=headers)


@router.get(
    "/locations/{location}/cameras/{camera}/nightly-summary/{date}"
    "/plot/{group}/{filename}"
)
async def proxy_night_report_plot(
    group: str,
    filename: str,
    date: str = Depends(valid_date),
    location: Location = Depends(get_location),
    camera: Camera = Depends(get_camera),
    state: AppState = Depends(get_app_state),
    if_none_match: str | None = Header(default=None),
    range_header: str | None = Header(default=None, alias="Range"),
) -> Response:
    # Validate the free-form segments before building the key — otherwise a
    # crafted group/filename (encoded "/", "..") could read arbitrary objects
    # under the bucket rather than just night-report plots.
    safe_segment(group, field="group")
    safe_segment(filename, field="filename")

    # Night-report plot keys are fully known (no resolution by listing): the
    # key shape is {camera}/{date}/night_report/{group}/{filename} (see the
    # key shapes in data/parser.py).
    # We GET that exact key directly.
    key = f"{camera.name}/{date}/night_report/{group}/{filename}"
    client: S3Client = state.s3.client_for(location.name)
    bucket = location.bucket

    conditional: ConditionalArgs = {}
    if if_none_match is not None:
        conditional["IfNoneMatch"] = if_none_match
    if range_header is not None:
        conditional["Range"] = range_header

    threads = state.proxy_threads
    result = await threads.run(
        location.name, _get_object, client, bucket, key, conditional
    )
    if isinstance(result, Response):
        return result  # 304 Not Modified, or 416
    if result is None:
        log.info("proxy.nr_plot.miss", location=location.name, key=key)
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no object: {key}")
    return _stream_object(
        threads,
        location.name,
        client,
        bucket,
        key,
        result,
        filename,
        range_header is not None,
    )


def _key_ext(key: str) -> str | None:
    """The extension of a key's last segment, lower-cased, if it has one."""
    name = key.rsplit("/", 1)[-1]
    return name.rsplit(".", 1)[-1].lower() if "." in name else None


def _media_type_for(obj: GetObjectResult, key: str) -> str:
    """Pick the response content type: a servable media type, or a download.

    The stored ``ContentType`` is the producer's word and wins when it names
    a servable type. Otherwise the type follows the stored key's extension:
    S3 objects are often stored as a generic ``application/octet-stream``
    (the uploader set none), which would make a browser download an image
    rather than show it. A type outside ``_SERVABLE_TYPES``, whether stored
    or implied by the extension, is never sent: ``text/html`` and the like
    would run as a page of this app. Such an object goes out as
    ``_DOWNLOAD_ONLY``, which ``_stream_object`` marks as an attachment.
    """
    stored = obj.get("ContentType", "").split(";", 1)[0].strip().lower()
    if stored in _SERVABLE_TYPES:
        return stored
    return _MEDIA_TYPES.get(_key_ext(key) or "", _DOWNLOAD_ONLY)


def _stream_object(
    threads: ProxyThreads,
    location: str,
    client: S3Client,
    bucket: str,
    key: str,
    obj: GetObjectResult,
    download_name: str,
    is_range: bool,
) -> StreamingResponse:
    """Stream a fetched S3 object to the browser with caching headers.

    The body is read, and closed, on the location's ``threads``.
    ``download_name`` is offered via ``Content-Disposition`` so saved files
    have a meaningful name. The type comes from ``_media_type_for``, and
    ``nosniff`` holds the browser to it: a file that isn't what its type
    says fails to show, where a guess at its contents could make a page of
    it. The status is 206 only when S3 actually honoured
    the range (it returned a ``ContentRange``); a request that carried a Range
    header S3 ignored — e.g. a syntactically-odd range on a full-body reply —
    must be a plain 200, not a 206 with no ``Content-Range`` (which is
    protocol-invalid and breaks range-aware clients).

    ``Content-Length`` is S3's own count for what it is sending (the range's,
    for a 206), so the server and the browser both know how long the body
    must be: a stream that stops short can't be finished as if it were whole
    (the server refuses to end it and closes the connection), whatever sits
    between the handler and the socket. A text type that
    ``CompressionMiddleware`` gzips as it streams goes out chunked instead,
    its length not known in advance; there ``_iter_body`` raising is what
    leaves the response unfinished.
    """
    media_type = _media_type_for(obj, key)
    disposition = "attachment" if media_type == _DOWNLOAD_ONLY else "inline"
    headers = {
        "Cache-Control": _CACHE_CONTROL,
        "ETag": obj.get("ETag", ""),
        "Accept-Ranges": "bytes",
        "Content-Length": str(obj["ContentLength"]),
        "Content-Disposition": f'{disposition}; filename="{download_name}"',
        "X-Content-Type-Options": "nosniff",
    }
    if media_type == _SVG:
        headers["Content-Security-Policy"] = _INERT_DOCUMENT
    served_partial = "ContentRange" in obj
    if served_partial:
        headers["Content-Range"] = obj["ContentRange"]
    status_code = (
        status.HTTP_206_PARTIAL_CONTENT
        if is_range and served_partial
        else status.HTTP_200_OK
    )
    body = obj["Body"]
    return StreamingResponse(
        threads.iterate(location, _iter_body(client, bucket, key, obj)),
        status_code=status_code,
        media_type=media_type,
        headers=headers,
        # Explicitly release the S3 streaming body when the response
        # finishes — including when the browser aborts (video scrub / tab
        # close, the common case for movies). Without this the connection
        # stays checked out of the per-location client pool (shared with
        # interactive metadata fetches) until GC finalises it, so heavy
        # scrubbing can transiently exhaust it. (_iter_body also closes it,
        # and any resumed body, however its iteration ends.)
        background=BackgroundTask(threads.run, location, body.close),
    )


# How many times a stream whose S3 read breaks mid-body is resumed from where
# it stopped before giving up.
_MAX_RESUMES = 2

# How much of a body is read from S3 and sent at a time. Each chunk costs a
# hop to a worker thread and a send, so botocore's default of 1 KiB made a
# 50 MiB movie some 51,000 of each: about 4 s to stream in-process, against
# 0.1 s at this size.
_CHUNK_BYTES = 64 * 1024


def _iter_body(
    client: S3Client, bucket: str, key: str, obj: GetObjectResult
) -> Iterator[bytes]:
    """Stream an object's body, resuming from where it stopped if S3 drops.

    Once the first chunk is out the status and headers are sent, so a broken
    upstream read (a dropped connection, a read timeout, a short body) can't
    become an error response. Instead the rest is fetched with a Range from
    the current offset, pinned to the same ETag (IfMatch) so a replaced
    object is never spliced in. A break that can't be resumed is logged and
    raises ``ResponseAborted``: the response is left unfinished and the
    connection closed, so the client sees a failed transfer, never a short
    body passed off as the whole file. Every body is closed however the
    stream ends, releasing its pooled connection.
    """
    first, last = _span(obj)
    etag = obj.get("ETag")
    body = obj["Body"]
    sent = 0
    resumes = 0
    try:
        while True:
            try:
                for chunk in body.iter_chunks(_CHUNK_BYTES):
                    sent += len(chunk)
                    yield chunk
                return
            except BotoCoreError as exc:
                body.close()
                offset = first + sent
                if offset > last:
                    return  # every byte was already sent
                if resumes >= _MAX_RESUMES or not etag:
                    log.warning(
                        "proxy.stream.broken", key=key, sent=sent, error=str(exc)
                    )
                    raise ResponseAborted(key) from exc
                resumes += 1
                log.info("proxy.stream.resume", key=key, offset=offset, error=str(exc))
                try:
                    body = client.get_object(
                        Bucket=bucket,
                        Key=key,
                        Range=f"bytes={offset}-{last}",
                        IfMatch=etag,
                    )["Body"]
                except (BotoCoreError, ClientError) as resume_exc:
                    # Includes 412: the object changed since the stream began.
                    log.warning(
                        "proxy.stream.broken",
                        key=key,
                        sent=sent,
                        error=str(resume_exc),
                    )
                    raise ResponseAborted(key) from resume_exc
    finally:
        body.close()


def _span(obj: GetObjectResult) -> tuple[int, int]:
    """The first and last byte offsets of the object a GET returned.

    A range GET's ``ContentRange`` reads ``bytes <first>-<last>/<total>``; a
    full GET spans the whole ``ContentLength``.
    """
    if content_range := obj.get("ContentRange"):
        first, last = content_range.split(" ", 1)[1].split("/", 1)[0].split("-")
        return int(first), int(last)
    return 0, obj.get("ContentLength", 0) - 1


def _get_object(
    client: S3Client, bucket: str, key: str, conditional: ConditionalArgs
) -> GetObjectResult | Response | None:
    """Fetch an object, mapping S3 outcomes to the proxy's control flow.

    Returns the object on success, ``None`` if the key is absent (caller may
    fall back to listing), or a 304 ``Response`` when the client's
    ``If-None-Match`` matched. An unsatisfiable Range maps to 416 (so a player
    scrubbing past EOF gets a clamp signal, not a 502). Any other failure
    is logged and becomes a 502 or 504 (see ``_s3_failed``).
    """
    try:
        return client.get_object(Bucket=bucket, Key=key, **conditional)
    except client.exceptions.NoSuchKey:
        return None
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code == "304":
            return Response(status_code=status.HTTP_304_NOT_MODIFIED)
        if code in ("NoSuchKey", "404"):
            return None
        if code in ("InvalidRange", "416"):
            # Range past EOF (e.g. the object was replaced by a shorter file):
            # a proper 416 lets the client re-request, unlike an opaque 502.
            return Response(status_code=status.HTTP_416_RANGE_NOT_SATISFIABLE)
        raise _s3_failed(exc, "get_object", bucket, key) from exc
    except BotoCoreError as exc:
        raise _s3_failed(exc, "get_object", bucket, key) from exc


def _s3_failed(
    exc: BotoCoreError | ClientError, call: str, bucket: str, key: str
) -> HTTPException:
    """Log an S3 call that failed, and return the error to answer with.

    504 when S3 didn't connect or answer in time, else 502: the fault is
    upstream either way, and without this the exception would reach no
    handler and be a 500 with a traceback, once for every image on a page
    while an endpoint is down. ``error`` is S3's own code where it gave one
    (``SlowDown``, ``AccessDenied``), else the exception's type.
    """
    timed_out = isinstance(exc, ConnectTimeoutError | ReadTimeoutError)
    answer = (
        status.HTTP_504_GATEWAY_TIMEOUT if timed_out else status.HTTP_502_BAD_GATEWAY
    )
    error = type(exc).__name__
    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {}).get("Code") or error
    log.warning(
        "proxy.s3.failed",
        call=call,
        bucket=bucket,
        key=key,
        error=error,
        detail=str(exc),
        status=answer,
    )
    return HTTPException(answer, "S3 timed out" if timed_out else "upstream S3 error")


def _open_frame(
    client: S3Client,
    bucket: str,
    prefix: str,
    convention: str | None,
    conditional: ConditionalArgs,
) -> tuple[str, GetObjectResult] | Response | None:
    """Open a frame: at its ``convention`` key, else the one listed.

    Blocking (up to a GET, a LIST and a GET), so it runs on the location's
    threads. Returns the key found and its object; a 304 or 416
    ``Response`` from the GET of either key; or ``None`` when nothing is
    listed under ``prefix``.

    Raises:
        HTTPException: 404 if the listed key is gone by the time it is
            fetched; 502 or 504 on any other S3 failure.
    """
    if convention is not None:
        result = _get_object(client, bucket, convention, conditional)
        if isinstance(result, Response):
            return result
        if result is not None:
            return convention, result
    # Convention miss (or no extension supplied): resolve by listing.
    key = _resolve_key(client, bucket, prefix)
    if key is None:
        return None
    result = _get_object(client, bucket, key, conditional)
    if isinstance(result, Response):
        return result
    if result is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no object: {key}")
    return key, result


def _resolve_key(client: S3Client, bucket: str, prefix: str) -> str | None:
    """Return the single object key under ``prefix``, or ``None`` if absent.

    The seq directory should contain exactly one artifact; if S3 returns
    more (legacy data), the first is used.
    """
    try:
        resp = client.list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=1)
    except (BotoCoreError, ClientError) as exc:
        raise _s3_failed(exc, "list_objects_v2", bucket, prefix) from exc
    contents = resp.get("Contents") or []
    if not contents:
        return None
    return contents[0]["Key"]


def _frame_prefix(camera: Camera, channel: str, date: str, seq: str) -> str:
    """The seq directory holding a channel frame.

    Channels may override the path segment used in S3 keys
    (``Channel.prefix``): the URL uses the channel *name*, but the bucket
    may store under a different prefix.
    """
    ch = camera.channel(channel)
    segment = ch.prefix if ch is not None and ch.prefix else channel
    return f"{camera.name}/{date}/{segment}/{seq}/"


def _convention_key(
    prefix: str, camera: Camera, channel: str, date: str, seq: str, ext: str
) -> str:
    """The key a frame has under the bucket's naming convention.

    The seq directory holds a single file named for the artifact it
    identifies::

        {camera}/{date}/{segment}/{seq}/{camera}_{channel}_{date}_{seq}.{ext}
        e.g. lsstcam/2026-05-28/witness_detector/000759/
                 lsstcam_witness_detector_2026-05-28_000759.jpg

    The filename stem uses the channel *name* (not the prefix segment), so
    the key can be built from the URL's extension and fetched without a
    LIST. Listing ``prefix`` stays as the fallback for an object that
    doesn't follow the convention (legacy data, unexpected filename).
    """
    return f"{prefix}{camera.name}_{channel}_{date}_{seq}.{ext}"


def _read_frame(client: S3Client, bucket: str, prefix: str, key: str) -> bytes | None:
    """A whole frame: at ``key``, else the one listed under ``prefix``.

    ``None`` when neither is there. Unconditional GETs, so ``_get_object``
    can't answer with a 304 or 416 here. A read that fails is a 502 or 504,
    like the GET (see ``_s3_failed``).

    Raises:
        NotAnImage: The object is over ``MAX_SOURCE_BYTES``. It is for a
            thumbnail that the whole frame is read into memory, and no
            frame is that large: the body is left unread.
    """
    obj = _get_object(client, bucket, key, {})
    if obj is None:
        listed = _resolve_key(client, bucket, prefix)
        if listed is not None:
            key = listed
            obj = _get_object(client, bucket, key, {})
    if obj is None:
        return None
    assert not isinstance(obj, Response)
    body = obj["Body"]
    try:
        size = obj.get("ContentLength", 0)
        if size > MAX_SOURCE_BYTES:
            raise NotAnImage(f"{size} bytes: over the {MAX_SOURCE_BYTES} limit")
        return body.read()
    except BotoCoreError as exc:
        raise _s3_failed(exc, "read", bucket, key) from exc
    finally:
        body.close()
