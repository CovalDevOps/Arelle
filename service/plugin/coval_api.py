"""
CoVal REST API for the Arelle web server.

Replaces Arelle's stock REST routes (CntlrWebMain) with a small JSON API:

    GET  /health        Liveness and build info. No authentication.
    POST /v1/xbrl-json  Load a filing (a Vercel Blob link, or uploaded) and return its facts as xBRL-JSON (OIM),
                        with the Arelle log.

Facts are extracted as filed. The service does not validate filings: it does not run Arelle's XBRL 2.1, Dimensions
or calculation validation, nor any regulator's filing rules (ESEF, Dutch KvK). A response therefore says nothing about
whether the filing is correct or compliant; checking that is outside CoVal's responsibility, and CoVal uses the data
the valuator supplies. The log can still carry problems Arelle notices while loading (e.g. a malformed document).

The stock routes are switched off ("skip-routes") because they have no authentication, read any path or URL the
server can reach (file=...), set every query parameter as an Arelle option, and expose /rest/configure and
/rest/stopWebServer. Here, every Arelle option is set by this module; callers choose only from the parameters below.

POST /v1/xbrl-json
    Body, one of:
      - application/json: {"filing": "<Vercel Blob URL>"} (optionally "entrypoint": "<path in zip>"). The server
        downloads the filing itself, so it is not sent through the API. The URL must be https:// on a Vercel Blob
        host (*.blob.vercel-storage.com, or COVAL_API_FILING_HOSTS); a signed URL carries its own token, and no
        other credential is sent. Redirects outside those hosts are refused. The URL's query string (the signature)
        is never logged or returned. The file name at the end of the URL path decides how it is read, as for an
        upload.
      - multipart/form-data with the filing in a part named "file", or
      - the raw bytes of a zip with Content-Type application/zip (optional X-File-Name header; a .xbri or .xbr
        name marks it as a report package of that kind).
    Files: a .zip report package or archive (.xbri, .xbr, .zip), or one .xbrl, .xml, .xhtml, .html or .htm document.
    Query parameters (all optional):
      entrypoint        Path inside the zip to load (takes precedence over the JSON field). Without it, Arelle
                        finds the entry points itself (report package reports, else inline documents, else
                        instances).
      validate, disclosureSystem
                        Not supported: no validation is run. A request with either is refused with 400, so no
                        caller can take a response as validated.
    Header:
      Authorization: Bearer <token>   (the value of COVAL_API_TOKEN on the server)

    Response (application/json):
      {
        "reports": [ <xBRL-JSON document>, ... ],   one per entry point loaded (usually one)
        "structureVersion": 1,
        "structures": [ <structure>, ... ] or null,  one per report, same order; null if the two cannot be paired
        "log": [ <Arelle log entry>, ... ],          every error-level entry, then others, up to the cap
        "logEntries": <int>,                         entries Arelle logged in total
        "logTruncated": <bool>,
        "errorCount": <int>,                         log entries at level error or above (all of them)
        "complete": <bool>,                          false if any file of the filing or its taxonomy failed to
                                                     load (e.g. a taxonomy not in the image); facts may be missing
        "loadErrors": [ <log code>, ... ],           the codes behind complete=false
        "build": <contents of /app/BUILD_INFO.json, or null>
      }
    200 when at least one report was produced, 422 when nothing could be loaded (the log says why), 400/401/413/415
    for request problems (400 too when Vercel Blob refuses the link, e.g. an expired signed URL), 502 when the
    filing could not be downloaded (Blob store error or unreachable). A 200 can still carry errors: a report whose
    taxonomy could not be loaded comes back with no facts (complete=false). Check complete and errorCount.
    complete=true means every file loaded, not that the filing was validated.

    A structure is how the report's statements are laid out and add up — what xBRL-JSON leaves out, because it does not
    carry the linkbases:
      {
        "statements": [ {                           one per extended link role with presentation or calculation
          "role": <role URI>, "title": <role definition or null>,
          "presentation": [ <node>, ... ],           the lines in order and nesting, headings (abstract) included
          "calculation":  [ <node>, ... ]            the summation trees: a total above the items it adds up
        }, ... ],
        "facts": { "<prefix:Concept>": [ {           the numeric facts of every concept in any tree, once each
          "period": {"instant": "2022-07-31"} | {"start": ..., "end": ...},
          "value": "<decimal string, scaled and signed>" | null, "decimals": ..., "unit": "iso4217:GBP",
          "dimensions": { "<prefix:Axis>": "<prefix:Member>" }
        }, ... ] }
      }
      <node> = { "concept", "label", "balance" ("debit" | "credit" | null), "periodType", "abstract",
                 "order", "preferredLabel" ("total", "negated", … or the role URI), "weight" (+1 / -1, calculation
                 weight to the parent; on a presentation line only where the filing's calculations give one),
                 "children": [ <node>, ... ] }

Environment:
    COVAL_API_TOKEN             Required bearer token. The server refuses to start without it, unless
                                COVAL_API_ALLOW_NO_TOKEN=1 (local development only).
    COVAL_API_MAX_UPLOAD_MB     Largest accepted filing (uploaded or downloaded), default 100.
    COVAL_API_FILING_HOSTS      Comma-separated host suffixes a {"filing": url} may name, default
                                blob.vercel-storage.com (matches its subdomains only).
    COVAL_API_DOWNLOAD_TIMEOUT_SECONDS
                                Network timeout for downloading a filing, default 60.
    COVAL_API_MAX_LOG_ENTRIES   Most log entries returned, default 2000 (error-level entries are always kept).

Requests are processed one at a time: Arelle's controller and log buffer are shared by the whole process. Scale by
running more server processes, not threads.
"""
from __future__ import annotations

import errno
import hmac
import io
import json
import logging
import os
import posixpath
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

from bottle import Bottle, HTTPResponse, request, response  # type: ignore[import-untyped]

from arelle import CntlrWebMain
from arelle.FileSource import FileNamedBytesIO
from arelle.Version import authorLabel, copyrightLabel

API_PREFIX = "/v1"
OIM_FILE_NAME = "report.json"
SINGLE_FILE_EXTENSIONS = {".xbrl", ".xml", ".xhtml", ".html", ".htm"}
REPORT_PACKAGE_EXTENSIONS = {".xbri", ".xbr"}
APP_DIR = Path(os.environ.get("ARELLE_APP_DIR", Path(__file__).resolve().parents[2]))
BUILD_INFO_FILE = APP_DIR / "BUILD_INFO.json"
ERROR_LEVELS = {"error", "critical", "exception", "fatal"}
# Validation parameters of earlier versions. Refused rather than ignored, so a caller relying on them finds out.
UNSUPPORTED_PARAMETERS = ("validate", "disclosureSystem")
# Codes meaning a file of the filing or its taxonomy did not load (as in service/arelle_cache.py FAILURE_CODES, plus
# schemaImportMissing). The facts returned may then be incomplete or missing, whatever the HTTP status.
LOAD_FAILURE_CODES = {
    "IOerror",
    "FileNotLoadable",
    "arelle:discoveryError",
    "webCache:retrievalError",
    "webCache:unsuccessfulRetrieval",
    "webCache:invalidRetrieval",
    "webCache:contentTooShortError",
    "webCache:attemptingOfflineOperation",
    "xbrl:schemaImportMissing",
    "coval:unexpectedError",
}

_lock = threading.Lock()
_inRequest = False  # True while this module's request handler is running Arelle (hooks act only then)
_allowedRoots: tuple[str, ...] = ()  # real paths uploads may read from: the taxonomy cache and Arelle's own files
_token: str | None = None
_maxUploadBytes = 100 * 1024 * 1024
# Hosts a {"filing": url} request may name: Vercel Blob (public and private stores). Suffix match on the host name.
_filingHosts: tuple[str, ...] = (".blob.vercel-storage.com",)
_downloadTimeout = 60.0
MAX_JSON_BODY_BYTES = 64 * 1024
_maxLogEntries = 2000
_buildInfo: dict[str, Any] | None = None


def _jsonResponse(status: int, body: dict[str, Any]) -> HTTPResponse:
    return HTTPResponse(
        body=json.dumps(body, ensure_ascii=False),
        status=status,
        headers={"Content-Type": "application/json; charset=UTF-8", "Cache-Control": "no-store"},
    )


def _error(status: int, message: str) -> HTTPResponse:
    return _jsonResponse(status, {"error": message})


def _authorise() -> None:
    if _token is None:
        return
    header = request.get_header("Authorization") or ""
    scheme, _sep, supplied = header.partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(supplied.strip().encode(), _token.encode()):
        raise _error(401, "Missing or invalid bearer token.")


def _readUpload() -> tuple[str, bytes, str | None]:
    """Return (file name, bytes, entrypoint from a JSON body or None) of the filing."""
    length = request.content_length
    contentType = (request.content_type or "").split(";")[0].strip().lower()
    if contentType == "application/json":
        return _readFilingLink(length)
    if length is not None and length > _maxUploadBytes:
        raise _error(413, f"Upload exceeds {_maxUploadBytes // (1024 * 1024)} MB.")
    if contentType == "multipart/form-data":
        upload = request.files.get("file")
        if upload is None:
            raise _error(400, "multipart/form-data request must include the filing in a part named 'file'.")
        data = upload.file.read(_maxUploadBytes + 1)
        name = upload.raw_filename or "upload"
    elif contentType in ("application/zip", "application/x-zip", "application/x-zip-compressed"):
        data = request.body.read(_maxUploadBytes + 1)
        name = request.get_header("X-File-Name") or "upload.zip"
    else:
        raise _error(415, 'Send {"filing": "<Vercel Blob URL>"} as application/json, or the filing itself as '
                          "multipart/form-data (part 'file') or application/zip.")
    if len(data) > _maxUploadBytes:
        raise _error(413, f"Upload exceeds {_maxUploadBytes // (1024 * 1024)} MB.")
    if not data:
        raise _error(400, "The uploaded file is empty.")
    return name, data, None


def _readFilingLink(length: int | None) -> tuple[str, bytes, str | None]:
    """{"filing": url[, "entrypoint": path]}: download the filing from Vercel Blob."""
    if length is not None and length > MAX_JSON_BODY_BYTES:
        raise _error(413, "JSON body too large.")
    try:
        body = json.loads(request.body.read(MAX_JSON_BODY_BYTES + 1) or b"null")
    except ValueError:
        raise _error(400, "The request body is not valid JSON.")
    if not isinstance(body, dict) or not isinstance(body.get("filing"), str) or not body["filing"].strip():
        raise _error(400, 'The JSON body must be {"filing": "<Vercel Blob URL>"}.')
    entrypoint = body.get("entrypoint")
    if entrypoint is not None and not isinstance(entrypoint, str):
        raise _error(400, "entrypoint must be a string.")
    url = body["filing"].strip()
    name = posixpath.basename(urllib.parse.unquote(urllib.parse.urlsplit(url).path)) or "upload"
    return name, _download(url), entrypoint


def _isFilingHost(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    return (parts.scheme == "https" and parts.username is None
            and any(host.endswith(suffix) and host != suffix.lstrip(".") for suffix in _filingHosts))


def _redacted(url: str) -> str:
    """The URL without its query string or fragment, which carry a signed URL's token."""
    parts = urllib.parse.urlsplit(url)
    return f"{parts.scheme}://{parts.hostname or ''}{parts.path}"


class _FilingRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        if not _isFilingHost(newurl):
            raise _error(400, f"The filing URL redirects outside Vercel Blob ({_redacted(newurl)}).")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(url: str) -> bytes:
    """GET a Vercel Blob URL (a signed URL carries its own token), up to the upload size limit."""
    if not _isFilingHost(url):
        hosts = ", ".join("*" + suffix for suffix in _filingHosts)
        raise _error(400, f"filing must be an https:// Vercel Blob URL ({hosts}).")
    opener = urllib.request.build_opener(_FilingRedirects)
    request_ = urllib.request.Request(url, headers={"User-Agent": "coval-arelle-api"})
    try:
        with opener.open(request_, timeout=_downloadTimeout) as resp:
            declared = resp.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > _maxUploadBytes:
                raise _error(413, f"The filing exceeds {_maxUploadBytes // (1024 * 1024)} MB.")
            data = resp.read(_maxUploadBytes + 1)
    except urllib.error.HTTPError as exc:
        # 4xx: the link is wrong, expired or not allowed; 5xx: the store failed.
        raise _error(400 if exc.code < 500 else 502,
                     f"Downloading the filing from {_redacted(url)} returned HTTP {exc.code}.")
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise _error(502, f"Downloading the filing from {_redacted(url)} failed: {reason}")
    if len(data) > _maxUploadBytes:
        raise _error(413, f"The filing exceeds {_maxUploadBytes // (1024 * 1024)} MB.")
    if not data:
        raise _error(400, "The downloaded filing is empty.")
    return data


def _asZip(name: str, data: bytes) -> tuple[str, bytes, list[str]]:
    """Return (archive name, zip bytes, member names). A single document is wrapped in a zip of its own.

    The archive name passed to Arelle is fixed, so the caller's file name never becomes a path; only a report
    package extension (.xbri, .xbr) is kept, because report package rules depend on it.
    """
    extension = posixpath.splitext(name.replace("\\", "/"))[1].lower()
    if zipfile.is_zipfile(io.BytesIO(data)):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                members = [n for n in zf.namelist() if not n.endswith("/")]
            return "upload" + (extension if extension in REPORT_PACKAGE_EXTENSIONS else ".zip"), data, members
        except zipfile.BadZipFile as exc:
            raise _error(400, f"The uploaded zip could not be read: {exc}")
    baseName = posixpath.basename(name.replace("\\", "/")).strip() or "upload"
    if posixpath.splitext(baseName)[1].lower() not in SINGLE_FILE_EXTENSIONS:
        raise _error(415, "Upload a zip, or a single .xbrl, .xml, .xhtml, .html or .htm document.")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(baseName, data)
    return "upload.zip", buffer.getvalue(), [baseName]


def filingStart(cntlr: Any, options: Any, filesource: Any, entrypointFiles: Any, *args: Any, **kwargs: Any) -> None:
    """CntlrCmdLine.Filing.Start: switch on the upload's taxonomy package mappings (META-INF/catalog.xml).

    Arelle does this while discovering entry points, which it skips when an entry point is named; a filing whose
    extension taxonomy is only reachable through its catalog would then fail to load with entrypoint=...
    Mappings belong to this request's FileSource, so they don't carry over to later requests.
    """
    if _inRequest and filesource is not None and filesource.isArchive and filesource.isTaxonomyPackage:
        filesource.loadTaxonomyPackageMappings()


def _isAllowedLocalPath(filepath: str) -> bool:
    if not os.path.isabs(filepath):
        return True  # URLs and archive members are not local host paths
    real = os.path.realpath(filepath)
    return any(real == root or real.startswith(root + os.sep) for root in _allowedRoots)


def fileSourceFile(cntlr: Any, filepath: str, binary: bool, stripDeclaration: bool) -> None:
    """FileSource.File: during a request, refuse host files outside the taxonomy cache and Arelle's own files.

    Without this, a document in an upload can name any absolute path (schemaRef, linkbaseRef, import) and Arelle
    opens it. Files inside the upload are archive members and never reach this check.
    """
    if _inRequest and not _isAllowedLocalPath(filepath):
        raise OSError(errno.EACCES, "Local file outside the taxonomy cache is not accessible to uploads", filepath)
    return None


def fileSourceExists(cntlr: Any, filepath: str) -> bool | None:
    if _inRequest and not _isAllowedLocalPath(filepath):
        return False
    return None



STRUCTURE_VERSION = 1
_structures: list[dict[str, Any]] = []  # one per entry point loaded in the request running now, in load order
# Preferred label roles by their short names: a total line, a line shown with its sign turned round, a period's start
# or end. Anything else is given as its full role.
_LABEL_ROLE_NAMES = {
    "http://www.xbrl.org/2003/role/label": "label",
    "http://www.xbrl.org/2003/role/terseLabel": "terse",
    "http://www.xbrl.org/2003/role/verboseLabel": "verbose",
    "http://www.xbrl.org/2003/role/totalLabel": "total",
    "http://www.xbrl.org/2009/role/negatedLabel": "negated",
    "http://www.xbrl.org/2009/role/negatedTotalLabel": "negatedTotal",
    "http://www.xbrl.org/2009/role/negatedTerseLabel": "negatedTerse",
    "http://www.xbrl.org/2003/role/periodStartLabel": "periodStart",
    "http://www.xbrl.org/2003/role/periodEndLabel": "periodEnd",
}


def _qname(concept: Any) -> str:
    return str(concept.qname)


def _conceptInfo(concept: Any) -> dict[str, Any]:
    return {
        "concept": _qname(concept),
        "label": _label(concept),
        "balance": concept.balance,  # "debit", "credit" or None
        "periodType": concept.periodType,  # "instant" or "duration"
        "abstract": bool(concept.isAbstract),
    }


def _period(context: Any) -> dict[str, str | None]:
    from arelle import XmlUtil
    if context.isInstantPeriod:
        return {"instant": XmlUtil.dateunionValue(context.instantDatetime, subtractOneDay=True)}
    if context.isForeverPeriod:
        return {"forever": "forever"}
    return {
        "start": XmlUtil.dateunionValue(context.startDatetime),
        "end": XmlUtil.dateunionValue(context.endDatetime, subtractOneDay=True),
    }


def _fact(fact: Any) -> dict[str, Any] | None:
    """A numeric fact as the structure gives it; None for a text fact (a note's text block, the company's name —
    those are in the xBRL-JSON) or a fact without a context."""
    if not fact.isNumeric:
        return None
    context = fact.context
    if context is None:
        return None
    dimensions: dict[str, str] = {}
    for dimQname, dimValue in sorted(context.qnameDims.items(), key=lambda kv: str(kv[0])):
        if dimValue.isExplicit:
            dimensions[str(dimQname)] = str(dimValue.memberQname)
        else:
            typed = dimValue.typedMember
            dimensions[str(dimQname)] = (typed.stringValue if typed is not None else "")
    unit = None
    if fact.unit is not None:
        numerators, denominators = fact.unit.measures
        unit = "*".join(str(m) for m in numerators) + ("/" + "*".join(str(m) for m in denominators) if denominators else "")
    return {
        "period": _period(context),
        # The fact's value as reported: scaled and signed (ix:scale and sign applied), a plain decimal string — never
        # an exponent, never -0; null if nil.
        "value": None if fact.isNil else _decimal(fact.xValue),
        "decimals": fact.decimals,
        "unit": unit,
        "dimensions": dimensions,
    }


def _decimal(value: Any) -> str | None:
    from decimal import Decimal, InvalidOperation
    try:
        d = Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        return None
    if d == 0:
        return "0"
    text = format(d, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _label(concept: Any) -> str | None:
    # English where the filing has it, else the filing's own language (a Dutch KvK filing), else the concept's name.
    return concept.label(lang="en", fallbackToQname=False) or concept.label(fallbackToQname=True)


def _tree(relSet: Any, weightOf: Any, concept: Any, relationship: Any, seen: frozenset[Any], used: set[Any]) -> dict[str, Any]:
    used.add(concept)
    node = _conceptInfo(concept)
    if relationship is not None:
        node["order"] = relationship.order
        preferred = relationship.preferredLabel
        if preferred:
            node["preferredLabel"] = _LABEL_ROLE_NAMES.get(preferred, preferred)
        weight = weightOf(relationship)
        if weight is not None:
            node["weight"] = weight
    children = []
    if concept not in seen:  # a cycle in a broken linkbase stops here rather than recursing for ever
        for rel in relSet.fromModelObject(concept):
            if rel.toModelObject is not None:
                children.append(_tree(relSet, weightOf, rel.toModelObject, rel, seen | {concept}, used))
    node["children"] = children
    return node


def _structureOf(modelXbrl: Any) -> dict[str, Any]:
    """Each statement's lines as the filing arranges them, and how its figures add up, with the facts they carry.

    For every extended link role (a statement, or a note's table) with presentation or calculation relationships:
      - presentation: the lines in order and nesting as the filing presents them, headings (abstract concepts)
        included; each line carries the calculation weight to its presentation parent where the filing gives one;
      - calculation: the summation trees, a total above the items it adds up, each with its weight (+1 or -1).
    The facts are given once per concept, for every concept in any tree, so the trees carry concepts only.
    """
    from arelle import XbrlConst
    presentation = modelXbrl.relationshipSet(XbrlConst.parentChild)
    calculationArcroles = tuple(XbrlConst.summationItems)
    calculation = modelXbrl.relationshipSet(calculationArcroles)
    roles = sorted(set(presentation.linkRoleUris) | set(calculation.linkRoleUris))
    used: set[Any] = set()
    statements = []
    for role in roles:
        rolePresentation = modelXbrl.relationshipSet(XbrlConst.parentChild, role)
        roleCalculation = modelXbrl.relationshipSet(calculationArcroles, role)

        def weightOf(rel: Any, roleCalculation: Any = roleCalculation) -> float | None:
            # The weight the filing's calculations give this child under the same parent, in this statement.
            for calcRel in roleCalculation.fromModelObject(rel.fromModelObject):
                if calcRel.toModelObject is rel.toModelObject:
                    return calcRel.weight
            return None

        statements.append({
            "role": role,
            "title": modelXbrl.roleTypeDefinition(role) or None,
            "presentation": [_tree(rolePresentation, weightOf, root, None, frozenset(), used)
                             for root in rolePresentation.rootConcepts],
            "calculation": [_tree(roleCalculation, lambda rel: rel.weight, root, None, frozenset(), used)
                            for root in roleCalculation.rootConcepts],
        })
    facts: dict[str, list[dict[str, Any]]] = {}
    skipped = 0
    for concept in sorted(used, key=_qname):
        entries = []
        for fact in modelXbrl.factsByQname.get(concept.qname, ()):
            try:
                entry = _fact(fact)
            except Exception:  # one unreadable fact must not cost the report its structure
                skipped += 1
                continue
            if entry is not None:
                entries.append(entry)
        if entries:
            facts[_qname(concept)] = sorted(entries, key=lambda f: json.dumps(f, sort_keys=True))
    return {"statements": statements, "facts": facts, "factsSkipped": skipped}


def xbrlLoaded(cntlr: Any, options: Any, modelXbrl: Any, *args: Any, **kwargs: Any) -> None:
    """CntlrCmdLine.Xbrl.Loaded: keep the loaded report's structure for this request's reply.

    xBRL-JSON carries the facts and a reference to the taxonomy, but not the linkbases, so the relationships the
    filing states (a reserve inside equity, a filer's own line inside current liabilities) would otherwise be lost.
    A failure here is logged and leaves the report without a structure; it never fails the request.
    """
    if not _inRequest:
        return
    try:
        _structures.append(_structureOf(modelXbrl))
    except Exception as exc:  # the facts are still worth returning without the structure
        cntlr.addToLog(f"Structure not built: {exc!r}", messageCode="coval:structureError", level=logging.WARNING)
        _structures.append({"statements": [], "facts": {}, "error": repr(exc)})


def health() -> HTTPResponse:
    return _jsonResponse(200, {"status": "ok", "build": _buildInfo})


def xbrlJson() -> HTTPResponse:
    _authorise()
    unsupported = [name for name in UNSUPPORTED_PARAMETERS if name in request.query]
    if unsupported:
        raise _error(400, f"Not supported: {', '.join(unsupported)}. This service extracts facts as filed and does "
                          "not validate filings.")
    entrypoint = (request.query.get("entrypoint") or "").strip() or None

    name, data, bodyEntrypoint = _readUpload()
    if entrypoint is None and bodyEntrypoint:
        entrypoint = bodyEntrypoint.strip() or None
    archiveName, zipBytes, members = _asZip(name, data)
    if entrypoint is not None and entrypoint not in members:
        raise _error(400, "entrypoint must be the path of a file inside the uploaded zip.")
    if entrypoint is None and len(members) == 1:
        entrypoint = members[0]
    # Arelle reads the entry point as a JSON list if it starts with "[" and splits it on "|"; a member name like
    # that would name other files, so it isn't accepted.
    if entrypoint is not None and ("|" in entrypoint or entrypoint.lstrip().startswith(("[", "{"))):
        raise _error(400, "entrypoint names containing '|' or starting with '[' or '{' are not supported.")

    options = CntlrWebMain.getRuntimeOptions()
    # Startup options carry the server settings (offline, cache directory, https redirect). Everything that varies
    # per request is set here; nothing from the request is copied onto options unchecked.
    options.plugins = None  # loaded once at startup; re-processing per request would re-save plugin config
    options.entrypointFile = entrypoint
    options.validate = False  # facts only: no XBRL or filing-rule validation, whatever the startup options say
    options.disclosureSystemName = None
    options.saveLoadableOIM = OIM_FILE_NAME
    options.saveOIMinstance = None

    cntlr = CntlrWebMain.getCntlr()
    logHandler = CntlrWebMain.getLogHandler()
    global _inRequest
    with _lock:
        logHandler.clearLogBuffer()
        _structures.clear()
        responseZip = io.BytesIO()
        _inRequest = True
        try:
            cntlr.run(options, FileNamedBytesIO(archiveName, zipBytes), responseZip)
        except Exception as exc:  # Arelle reports most problems through the log; this catches the rest
            cntlr.addToLog(f"Unexpected error: {exc!r}", messageCode="coval:unexpectedError", level=logging.ERROR)
        finally:
            _inRequest = False
        log = json.loads(logHandler.getJson(clearLogBuffer=True)).get("log", [])
        structures = list(_structures)
        _structures.clear()

    reports: list[Any] = []
    responseZip.seek(0)
    if responseZip.getbuffer().nbytes:
        with zipfile.ZipFile(responseZip) as zf:
            for info in zf.infolist():  # one entry per loaded entry point; names repeat
                if info.filename == OIM_FILE_NAME:
                    reports.append(json.loads(zf.read(info)))
    # One structure per report, in the same order — only where every loaded report was also saved. If the counts
    # differ (a report loaded but its xBRL-JSON not written), which structure is whose cannot be told: none is given.
    aligned = len(structures) == len(reports)
    errors = [entry for entry in log if str(entry.get("level", "")).lower() in ERROR_LEVELS]
    loadErrors = sorted({str(entry.get("code")) for entry in log if entry.get("code") in LOAD_FAILURE_CODES})
    if len(log) > _maxLogEntries:
        # Some rule sets log thousands of warnings; keep every error, then the other entries in order, up to the cap.
        keep = max(_maxLogEntries - len(errors), 0)
        others = [entry for entry in log if str(entry.get("level", "")).lower() not in ERROR_LEVELS][:keep]
        keptIds = {id(entry) for entry in errors + others}
        returnedLog = [entry for entry in log if id(entry) in keptIds]
    else:
        returnedLog = log
    return _jsonResponse(200 if reports else 422, {
        "reports": reports,
        "structureVersion": STRUCTURE_VERSION,
        "structures": structures if aligned else None,
        "log": returnedLog,
        "logEntries": len(log),
        "logTruncated": len(returnedLog) < len(log),
        "errorCount": len(errors),
        "complete": bool(reports) and not loadErrors,
        "loadErrors": loadErrors,
        "build": _buildInfo,
    })


def _errorPage(message: str) -> Any:
    def handler(_err: Any) -> str:
        response.content_type = "application/json; charset=UTF-8"
        return json.dumps({"error": message})
    return handler


def startWebServer(app: Bottle, cntlr: Any, host: str, port: str, server: str) -> str:
    global _token, _maxUploadBytes, _maxLogEntries, _buildInfo, _allowedRoots, _filingHosts, _downloadTimeout
    _token = os.environ.get("COVAL_API_TOKEN") or None
    if _token is None and os.environ.get("COVAL_API_ALLOW_NO_TOKEN") != "1":
        print("COVAL_API_TOKEN is not set; refusing to start. "
              "Set COVAL_API_ALLOW_NO_TOKEN=1 only for local development.", file=sys.stderr)
        sys.exit(2)
    try:
        _maxUploadBytes = int(os.environ.get("COVAL_API_MAX_UPLOAD_MB", "100")) * 1024 * 1024
        _maxLogEntries = int(os.environ.get("COVAL_API_MAX_LOG_ENTRIES", "2000"))
        _downloadTimeout = float(os.environ.get("COVAL_API_DOWNLOAD_TIMEOUT_SECONDS", "60"))
    except ValueError:
        print("COVAL_API_MAX_UPLOAD_MB, COVAL_API_MAX_LOG_ENTRIES and COVAL_API_DOWNLOAD_TIMEOUT_SECONDS must be "
              "numbers.", file=sys.stderr)
        sys.exit(2)
    hosts = os.environ.get("COVAL_API_FILING_HOSTS")
    if hosts:
        _filingHosts = tuple("." + h.strip().lstrip("*.").lower() for h in hosts.split(",") if h.strip())
    import arelle
    _allowedRoots = tuple(sorted({
        # --cacheDirectory is applied to the web cache per run(), so take it from the startup options.
        os.path.realpath(CntlrWebMain.getRuntimeOptions().cacheDirectory or cntlr.webCache.cacheDir),
        os.path.realpath(os.path.dirname(arelle.__file__)),  # Arelle's own resources (configs, plugin resources)
    }))
    try:
        _buildInfo = json.loads(BUILD_INFO_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _buildInfo = None

    app.route("/health", "GET", health)
    app.route(f"{API_PREFIX}/xbrl-json", "POST", xbrlJson)
    app.error(404)(_errorPage("Not found."))
    app.error(405)(_errorPage("Method not allowed."))
    app.error(500)(_errorPage("Internal server error."))
    return "skip-routes"


__pluginInfo__ = {
    "name": "CoVal REST API",
    "version": "0.4.0",
    "description": "JSON API returning xBRL-JSON facts and statement structures for a filing given as a Vercel Blob "
                   "link or an upload; replaces the stock REST routes.",
    "license": "Apache-2",
    "author": authorLabel,
    "copyright": copyrightLabel,
    "import": ("saveLoadableOIM", "inlineXbrlDocumentSet"),
    "CntlrWebMain.StartWebServer": startWebServer,
    "CntlrCmdLine.Filing.Start": filingStart,
    "CntlrCmdLine.Xbrl.Loaded": xbrlLoaded,
    "FileSource.File": fileSourceFile,
    "FileSource.Exists": fileSourceExists,
}
