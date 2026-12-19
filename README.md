# OpenTimelineIO FCPXML Adapter

This is a **fork** of the official OpenTimelineIO FCPXML Adapter.

The `FCPXML` adapter is part of OpenTimelineIO's contributor adapter plugins.

It provides reading and writing of Final Cut Pro formatted XML files.

Supported inputs and outputs:

- `.fcpxml` files
- `.fcpxmld` packages (using `Info.fcpxml` as the document entry point)

For more information on the FCPXML format please check the links in the [reference](#fcpx-xml-references) section.

---

## Commercial Solution

If you're looking for a rock-solid commercial solution for FCPXML, have a look at [FCPXMLKit](https://fcp.cafe/latenite/#fcpxmlkit).

---

## Maintainer

This OpenTimelineIO FCPXML Adapter **fork** is maintained by [Chris Hocking](https://github.com/latenitefilms) at [LateNite](https://fcp.cafe/latenite/).

Chris runs [FCP Cafe](https://fcp.cafe) - the ultimate nerd community for Final Cut Pro editors and developers.

---

## Technical Support

You can get technical support for this adapter on the [FCP Cafe Discord](https://ltnt.tv/discord).

---

## Adapter Feature Matrix

The following features of OTIO are supported by the `FCPXML` adapter:

| Feature                      | Support | Notes                                                                                                              |
|------------------------------|:-------:|--------------------------------------------------------------------------------------------------------------------|
| Single Track of Clips        | ✔       |                                                                                                                    |
| Multiple Video Tracks        | ✔       | Includes secondary lanes and anchored storylines.                                                                  |
| Audio Tracks & Clips         | ✔       |                                                                                                                    |
| Gap/Filler                   | ✔       |                                                                                                                    |
| Markers                      | ✔       |                                                                                                                    |
| Nesting                      | ✔       | `ref-clip` and `sync-clip` are supported.                                                                          |
| Transitions                  | ✔       | Version-aware read/write across legacy and modern FCPXML variants.                                                 |
| Titles / Generators          | ✔       | Title text blocks and style defs are preserved on roundtrip.                                                       |
| Audio/Video Effects          | ◐       | Common `filter-*` and `adjust-*` elements roundtrip; unsupported mappings are preserved as metadata when possible. |
| Linear Speed Effects         | ✔       | Linear time maps and freeze frames are supported.                                                                  |
| Fancy Speed Effects          | ✖       | Complex retime curves without a direct OTIO equivalent are not fully modeled.                                      |
| Multicam (`mc-clip`)         | ◐       | Roundtrips through OTIO metadata because OTIO does not have a native multicam schema.                              |
| Auditions                    | ◐       | Roundtrips through OTIO metadata because OTIO does not have a native audition schema.                              |
| Color Decision List          | ✖       |                                                                                                                    |
| Image Sequence Reference     | ✖       |                                                                                                                    |

---

## Supported FCPXML Versions

The adapter currently supports reading and writing FCPXML `v1.0` through `v1.14`.

It supports both standard `.fcpxml` documents and `.fcpxmld` packages.

When reading a package, the adapter loads `Info.fcpxml`.

When writing to a `.fcpxmld` path, the adapter creates the package directory and writes the FCPXML to `Info.fcpxml`.

The writer is version-aware and adjusts output for differences such as:

- Root/library/project structure
- Project-scoped versus document-scoped resources
- Legacy `asset` source serialization versus `media-rep`
- Legacy filter and transition resource handling

---

## Example Usage

### Convert FCPXML to Final Cut Pro 7 XML

Whilst DaVinci Resolve can read both Final Cut Pro 7 XML and FCPXML, for the purposes of demonstration, we can use OpenTimelineIO to convert a FCPXML to a Final Cut Pro 7 XML:

1. Read a `.fcpxml` or `.fcpxmld` package with this adapter
2. Write the resulting OTIO object out using an OTIO `fcp_xml` adapter

If your OTIO environment includes an `fcp_xml` adapter, you can do this from the command line with:

```bash
otioconvert \
    -i "/path/to/input.fcpxml" \
    -I fcpxml \
    -o "/path/to/output.xml" \
    -O fcp_xml
```

For a `.fcpxmld` package, point the input at the package directory:

```bash
otioconvert \
    -i "/path/to/Library.fcpxmld" \
    -I fcpxml \
    -o "/path/to/output.xml" \
    -O fcp_xml
```

You can do the same thing in Python:

```python
import opentimelineio as otio

timeline = otio.adapters.read_from_file(
    "/path/to/input.fcpxml",
    adapter_name="fcpxml",
)

otio.adapters.write_to_file(
    timeline,
    "/path/to/output.xml",
    adapter_name="fcp_xml",
)
```

This repository provides the `fcpxml` adapter. Writing Final Cut Pro 7 XML requires an OTIO environment that also has an `fcp_xml` adapter installed.

To see which adapters are available in your current OTIO installation, run:

```bash
python3 -c "import opentimelineio as otio; print(sorted(otio.adapters.available_adapter_names()))"
```

---

## Frequently Asked Questions

### How can I validate a FCPXML document?

macOS has a built in XML lint tool - allowing you to validate a `FCPXML` document against its `DTD` file.

A DTD (Document Type Definition) file is used in XML to define the structure and the legal elements and attributes of an XML document.

It's a set of markup declarations that provide a rulebook for a specific type of XML document, describing what the document contains and how those elements and attributes are organised.

You can download all the `FCPXML` `DTD` files on the [CommandPost Repository](https://github.com/CommandPost/CommandPost/tree/develop/src/extensions/cp/apple/fcpxml/dtd).

You can then use this Terminal Command to validate things:

```
xmllint --dtdvalid "/path/to/FCPXMLv1_9.dtd" "/path/to/your/file.fcpxml"
```

You can just drag in a file from Finder into Terminal, and Terminal will write out the file's path.

Simply type `xmllint --dtdvalid`, then drag in the `DTD` file from Finder, and then your `FCPXML` file.

With libxml2 2.15 and newer (for example Homebrew's `libxml2`), `xmllint --dtdvalid` only prints `Document ... does not validate` and no longer lists the individual errors. To see them, point the file's `DOCTYPE` at the DTD, then validate while parsing. Most `FCPXML` files already have a `<!DOCTYPE fcpxml>` line, so replace it; otherwise add the line straight after the `<?xml ...?>` line:

```
<!DOCTYPE fcpxml SYSTEM "file:///path/to/FCPXMLv1_9.dtd">
```

```
xmllint --noout --valid "/path/to/your/file.fcpxml"
```

This is what the test suite does (see `tests/xmllint_support.py`).

---

### Why does FCPXML use Rational Numbers?

Final Cut Pro expresses time values as a rational number of seconds with a 64-bit numerator and a 32-bit denominator.

Frame rates for NTSC-compatible media, for example, use a frame duration of `1001/30000s` (`29.97fps`) or `1001/60000s` (`59.94fps`).

If a time value is equal to a whole number of seconds, Final Cut Pro may reduce the fraction into whole seconds (for example, `5s`).

So... Why?

Because one of Apple's core frameworks/technologies, [Core Media](https://developer.apple.com/documentation/coremedia) also represents time as a rational value, with a time value as the numerator and timescale as the denominator.

The structure can represent a specific numeric time in the media timeline, and can also represent nonnumeric values like invalid and indefinite times or positive and negative infinity.

---

### Where to learn about FCPXML?

You can read [Demystifying Final Cut Pro XMLs by Philip Hodgetts and Gregory Clarke](https://fcp.cafe/developer-case-studies/fcpxml/) on FCP Cafe, which gives a fantastic introduction to FCPXML.

---

### What other FCPXML Tools Exist?

If you're looking for a rock-solid commercial solution for FCPXML, have a look at [FCPXMLKit](https://fcp.cafe/latenite/#fcpxmlkit).

Alternatively...

#### SwiftFCPXML

Created by [Steffan Andrews](https://github.com/orchetect), SwiftFCPXML is a Swift library for efficiently parsing and extracting timeline events from FCPXML (Final Cut Pro XML) files, with limited authoring support. It focuses on two main areas: reading and authoring FCPXML using a fast, lightweight data model that wraps the XML objects, and reasoning on FCPXML data to extract information such as timeline events and markers. The library is currently macOS-only, a limitation of Apple's XMLDocument API, and is under active development, with substantial (though not complete) coverage of the FCPXML DTD.

You can learn more about [SwiftFCPXML](https://github.com/orchetect/swift-fcpxml).

#### SwiftSecuencia

SwiftSecuencia provides a type-safe, Swift-native API for creating and exporting media timelines. Build timelines programmatically and export to professional formats for Final Cut Pro, audio production, and more.

You can learn more about [SwiftSecuencia](https://github.com/intrusive-memory/SwiftSecuencia).

#### OpenFCPXMLKit

OpenFCPXMLKit is a modern Swift 6 framework for working with Final Cut Pro's FCPXML, offering full concurrency support, SwiftTimecode integration, and [XLKit](https://github.com/TheAcharya/XLKit) integration for Excel/PDF reporting. It provides a type-safe API for parsing, creating, and manipulating FCPXML using async/await, and targets macOS 26+ and iOS 26+. The project is currently experimental, developed using AI agents, and covers most core FCPXML attributes with room for future expansion.

You can learn more about [OpenFCPXMLKit](https://github.com/TheAcharya/OpenFCPXMLKit).

---

### What's our preferred FCPXML Editor?

I'm a massive fan of [BBEdit 14](https://www.barebones.com/products/bbedit/).

It has a 30 day free trial, and is also available on the Mac App Store.

---

## Requirements

- Python 3.11 or newer (CI tests 3.11 to 3.15)
- OpenTimelineIO 0.18.1 or newer (CI tests 0.18.1 and `main`). OpenTimelineIO 0.18.1 supports Python 3.11 to 3.13. On Python 3.14 and 3.15, use OpenTimelineIO `main` until its next release.
- Optional: `xmllint` from libxml2 for DTD validation in the tests (any version, including 2.15 and newer)

---

## Testing

Install the adapter with its development tools, then run flake8 and the test suite:

```bash
# Python 3.14 and 3.15 only: OpenTimelineIO 0.18.1 does not support them yet,
# so install OpenTimelineIO main first (building it needs CMake and a C++ compiler).
python3 -m pip install "git+https://github.com/AcademySoftwareFoundation/OpenTimelineIO.git"

python3 -m pip install -e ".[dev]"
python3 -m flake8
python3 -m pytest -q
```

The suite includes:

- Version-specific fixture coverage across supported FCPXML releases
- DTD validation with `xmllint` when it is available
- A real-world sample corpus roundtrip over `tests/sample_data`
- `.fcpxmld` package read/write coverage using `Info.fcpxml`

The sample corpus test reads each sample, writes it back using the original `FCPXML` version, re-reads the result, and asserts that the roundtrip does not introduce new DTD validation errors relative to the source file.

---

## FCPXML Documentation

- [FCPXML on FCP Cafe](https://fcp.cafe/developers/fcpxml/)
- [Apple Developer Documentation](https://developer.apple.com/documentation/professional-video-applications/fcpxml-reference)

---

## License

OpenTimelineIO and the `FCPXML` adapter are open source software.

Please see the [LICENSE](LICENSE.md) for details.

Nothing in the license file or this project grants any right to use Pixar or any other contributor’s trade names, trademarks, service marks, or product names.

---

# Contributions

If you want to contribute to the project, please read the [Contributing website](https://opentimelineio.readthedocs.io/en/latest/tutorials/contributing.html).

Please also read up on [testing your code](https://github.com/OpenTimelineIO/otio-plugin-template#testing-your-plugin-during-development) in the **Getting Started** section of the OpenTimelineIO plugin template repository.

---

## OpenTimelineIO

For more information, please visit the [OpenTimelineIO website](https://opentimeline.io) or join our [Discussion Forum](https://lists.aswf.io/g/otio-discussion).
