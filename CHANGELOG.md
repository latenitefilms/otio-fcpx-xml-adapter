# Changelog

## Unreleased

### Dependencies

- Require OpenTimelineIO 0.18.1 or newer (was 0.17.0). CI tests the 0.18.1
  release on Python 3.11 to 3.13, and OpenTimelineIO `main` on Python 3.11 to
  3.15. OpenTimelineIO 0.18.1 does not support Python 3.14 or newer.
- Require Python 3.11 or newer. Python 3.10 reached end of life in October
  2026. CI tests Python 3.11 to 3.15.
- Require `hatchling >= 1.33.0` to build.
- Add a `dev` extra with `flake8 >= 7.5.0`, `pytest >= 9.2.0` and
  `pytest-cov >= 7.1.0`. Install it with `pip install -e ".[dev]"`.
- Update the PyPI deploy workflow to `actions/checkout@v7`,
  `actions/setup-python@v7`, `actions/upload-artifact@v7` and `build >= 1.6.1`.

### Testing

- DTD validation in the test suite now works with libxml2 2.15 and newer. From
  2.15, `xmllint --dtdvalid` no longer prints the individual `validity error`
  lines the tests compare. The tests now point the document's `DOCTYPE` at the
  bundled DTD and run `xmllint --valid`, which reports them on every libxml2
  version. The shared helper is `tests/xmllint_support.py`.
- Linux CI runs on `ubuntu-latest` again (it was pinned to `ubuntu-24.04` for
  the libxml2 2.15 change).
- CI builds the sdist and wheel on every pull request and checks that the
  wheel bundles the FCPXML DTDs.
