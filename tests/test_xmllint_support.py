# SPDX-License-Identifier: Apache-2.0
# Copyright Contributors to the OpenTimelineIO project

"""Tests for the shared xmllint DTD validation helpers."""

from collections import Counter
from pathlib import Path
import subprocess

import pytest

from xmllint_support import _with_system_doctype, run_xmllint, validation_errors, xmllint_path


DTD = Path(__file__).parent / "sample_data" / "DTDs" / "FCPXMLv1_9.dtd"
DOCTYPE = b'<!DOCTYPE fcpxml SYSTEM "' + DTD.resolve().as_uri().encode("utf-8") + b'">'


@pytest.mark.parametrize(
    "document, expected",
    [
        (b"<fcpxml/>", DOCTYPE + b"<fcpxml/>"),
        (b'<?xml version="1.0"?>\n<fcpxml/>', b'<?xml version="1.0"?>' + DOCTYPE + b"\n<fcpxml/>"),
        (
            b'\xef\xbb\xbf<?xml version="1.0"?>\n<fcpxml/>',
            b'\xef\xbb\xbf<?xml version="1.0"?>' + DOCTYPE + b"\n<fcpxml/>",
        ),
        (b'<?xml version="1.0"?>\n<!DOCTYPE fcpxml>\n<fcpxml/>', b'<?xml version="1.0"?>\n' + DOCTYPE + b"\n<fcpxml/>"),
        (
            b'<?xml version="1.0"?>\n<!-- <!DOCTYPE fcpxml> -->\n<!DOCTYPE fcpxml>\n<fcpxml/>',
            b'<?xml version="1.0"?>\n<!-- <!DOCTYPE fcpxml> -->\n' + DOCTYPE + b"\n<fcpxml/>",
        ),
        (
            b'<?xml version="1.0"?>\n<!-- <!DOCTYPE fcpxml> -->\n<fcpxml/>',
            b'<?xml version="1.0"?>' + DOCTYPE + b"\n<!-- <!DOCTYPE fcpxml> -->\n<fcpxml/>",
        ),
        (
            b'<?xml version="1.0"?>\n<fcpxml><note>&lt;!DOCTYPE fcpxml&gt;</note></fcpxml>',
            b'<?xml version="1.0"?>' + DOCTYPE + b"\n<fcpxml><note>&lt;!DOCTYPE fcpxml&gt;</note></fcpxml>",
        ),
    ],
)
def test_doctype_points_at_dtd_without_moving_lines(document, expected):
    assert _with_system_doctype(document, DTD) == expected


def test_internal_subset_is_rejected():
    with pytest.raises(AssertionError, match="internal subsets"):
        _with_system_doctype(b'<!DOCTYPE fcpxml [<!ENTITY a "b">]><fcpxml/>', DTD)


def test_validation_errors_ignore_libxml2_2_15_context_lines():
    stderr = (
        "a.fcpxml:2: element bogus: validity error : No declaration for element bogus\n"
        '<fcpxml version="1.9"><bogus/></fcpxml>\n'
        "                              ^\n"
    )
    result = subprocess.CompletedProcess([], 3, stderr=stderr)
    assert validation_errors(result) == Counter({"No declaration for element bogus": 1})


@pytest.mark.skipif(not xmllint_path(), reason="xmllint is required for DTD validation")
def test_installed_xmllint_lists_validity_errors():
    result = run_xmllint('<?xml version="1.0"?>\n<fcpxml version="1.9"><bogus/></fcpxml>\n', DTD)
    errors = validation_errors(result)
    assert errors["No declaration for element bogus"] == 1
    assert run_xmllint('<fcpxml version="1.9"/>', DTD).returncode == 0
