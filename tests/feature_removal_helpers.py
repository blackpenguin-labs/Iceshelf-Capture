"""Synthetic inputs and journal-preserving tampering for feature cleanup tests."""

import json
from pathlib import Path

import pikepdf
from pikepdf import Array, Dictionary, Name, String

from iceshelf_capture.publication import sha256
from tests.feature_helpers import add_feature


def removal_pdf(path, *variants, count=2):
    with pikepdf.Pdf.new() as pdf:
        for _ in range(count):
            pdf.add_blank_page()
        for variant in variants:
            if variant == "struct_parents":
                pdf.pages[0].obj.StructParents = 4
                pdf.pages[0].obj.Annots = Array(
                    [Dictionary(Subtype=Name.Text, StructParent=7, StructParents=8)]
                )
            elif variant == "inherited_geometry":
                parent = pdf.pages[0].obj.Parent
                for key, value in {
                    "/CropBox": [10, 20, 550, 700],
                    "/BleedBox": [5, 10, 560, 710],
                    "/TrimBox": [20, 30, 540, 690],
                    "/ArtBox": [30, 40, 530, 680],
                    "/UserUnit": 2,
                }.items():
                    parent[key] = Array(value) if isinstance(value, list) else value
            else:
                add_feature(pdf, variant)
        pdf.save(path, fix_metadata_version=False)
    return path


def linked_pdf(path, style, *, targets=(2, 3)):
    with pikepdf.Pdf.new() as pdf:
        for _ in range(3):
            pdf.add_blank_page()
        annotations = []
        for number in targets:
            dest = Array([pdf.pages[number - 1].obj, Name.Fit])
            link = Dictionary(Subtype=Name.Link, Rect=Array([0, 0, 20, 20]))
            if style == "dest":
                link.Dest = dest
            else:
                action = Dictionary(S=Name.GoTo, D=dest)
                if style == "goto":
                    link.A = action
                elif style == "next":
                    link.A = Dictionary(S=Name.URI, URI=String("https://example.test"), Next=action)
                elif style == "next_array":
                    link.A = Dictionary(Next=Array([Dictionary(Next=Array([action]))]))
                else:
                    raise AssertionError(style)
            annotations.append(link)
        pdf.pages[0].obj.Annots = Array(annotations)
        pdf.save(path)
    return path


def shared_link_pdf(path):
    with pikepdf.Pdf.new() as pdf:
        for _ in range(3):
            pdf.add_blank_page()
        link = pdf.make_indirect(
            Dictionary(
                Subtype=Name.Link,
                Rect=Array([0, 0, 20, 20]),
                Dest=Array([pdf.pages[0].obj, Name.Fit]),
            )
        )
        for page in pdf.pages[:2]:
            page.obj.Annots = Array([link])
        pdf.save(path)
    return path


def tamper_pdf_and_journal(output, file_name, change):
    path = output / file_name
    temporary = output.parent / "tampered.pdf"
    with pikepdf.open(path) as pdf:
        change(pdf)
        pdf.save(temporary)
    data = temporary.read_bytes()
    temporary.unlink()
    path.write_bytes(data)
    journal = output / ".spcap" / "journal.jsonl"
    records = [json.loads(line) for line in journal.read_text().splitlines()]
    for record in records:
        if record.get("name") == file_name:
            record["sha256"] = sha256(data)
            if record["event"] == "staged":
                record["size_bytes"] = len(data)
    journal.write_text("".join(json.dumps(record) + "\n" for record in records))


def snapshot(output):
    return {
        str(p.relative_to(output)): p.read_bytes() for p in Path(output).rglob("*") if p.is_file()
    }
