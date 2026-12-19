# SPDX-License-Identifier: Apache-2.0
# Copyright Contributors to the OpenTimelineIO project

"""Shared xmllint DTD validation helpers for the test suite.

``xmllint --dtdvalid`` validates after parsing. From libxml2 2.15 it only
prints ``Document ... does not validate`` and drops the per-element
``validity error`` lines the tests compare. Validation during parsing
(``--valid``) still reports them on every libxml2 version. So these helpers
point the document's DOCTYPE at the bundled DTD and run ``xmllint --valid``.
"""

from collections import Counter
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


_XML_DECLARATION = re.compile(rb"^(?:\xef\xbb\xbf)?\s*<\?xml[^>]*\?>")
_DOCTYPE = re.compile(rb"<!DOCTYPE\s+fcpxml\b[^>\[]*>")
_DOCTYPE_WITH_SUBSET = re.compile(rb"<!DOCTYPE\s+fcpxml\b[^>]*\[")
_VALIDITY_ERROR = "validity error :"


def xmllint_path():
    return shutil.which("xmllint")


def _with_system_doctype(document, dtd_path):
    """Return ``document`` with its DOCTYPE pointing at ``dtd_path``."""

    if _DOCTYPE_WITH_SUBSET.search(document):
        raise AssertionError("FCPXML DOCTYPE internal subsets are not supported")
    doctype = b'<!DOCTYPE fcpxml SYSTEM "' + Path(dtd_path).resolve().as_uri().encode("utf-8") + b'">'
    replaced, count = _DOCTYPE.subn(lambda _match: doctype, document, count=1)
    if count:
        return replaced
    declaration = _XML_DECLARATION.match(document)
    if declaration:
        # Stay on the declaration's line so reported line numbers are unchanged.
        return document[:declaration.end()] + doctype + document[declaration.end():]
    return doctype + document


def run_xmllint(document, dtd_path, xmllint=None):
    """Validate ``document`` (bytes, str or a path) against ``dtd_path``.

    Returns the ``subprocess.CompletedProcess`` with text output, or None
    when xmllint is not installed.
    """

    xmllint = xmllint or xmllint_path()
    if not xmllint:
        return None
    if isinstance(document, Path):
        document = document.read_bytes()
    elif isinstance(document, str):
        document = document.encode("utf-8")
    with tempfile.NamedTemporaryFile(suffix=".fcpxml", delete=False) as handle:
        handle.write(_with_system_doctype(document, dtd_path))
        temp_path = Path(handle.name)
    try:
        return subprocess.run(
            [xmllint, "--noout", "--valid", str(temp_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    finally:
        temp_path.unlink(missing_ok=True)


def validation_errors(result):
    """Count ``validity error`` messages, without file and line prefixes.

    Fails when xmllint could not load the DTD or parse the document, or exits
    non-zero without explaining why.
    """

    stderr = result.stderr or ""
    for fatal in ("Could not parse DTD", "parser error", "failed to load"):
        assert fatal not in stderr, stderr
    errors = Counter(
        line.split(_VALIDITY_ERROR, 1)[1].strip()
        for line in stderr.splitlines()
        if _VALIDITY_ERROR in line
    )
    assert not result.returncode or errors, f"xmllint failed without validity errors: {stderr}"
    return errors
