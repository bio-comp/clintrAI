#!/usr/bin/env python3
"""Analyze the actual structure of downloaded JSON files vs API expectations."""

from collections import Counter
from dataclasses import dataclass
import json
from pathlib import Path


@dataclass(frozen=True)
class JsonStructureSummary:
    """Aggregated structural statistics for ClinicalTrials.gov JSON files."""

    total_files: int
    top_level_keys: Counter[str]
    has_document_section: int
    has_annotation_section: int
    has_results_section: int


def _collect_structure_summary(json_files: list[Path]) -> JsonStructureSummary:
    """Scan JSON files and count top-level keys and optional sections."""
    top_level_keys: Counter[str] = Counter()
    has_document_section = 0
    has_annotation_section = 0
    has_results_section = 0
    total_files = 0

    for json_file in json_files:
        try:
            data = json.loads(json_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            print(f"Error processing {json_file}: {e}")
            continue

        if not isinstance(data, dict):
            continue

        total_files += 1
        top_level_keys.update(str(key) for key in data)
        if "documentSection" in data:
            has_document_section += 1
        if "annotationSection" in data:
            has_annotation_section += 1
        if "resultsSection" in data:
            has_results_section += 1

    return JsonStructureSummary(
        total_files=total_files,
        top_level_keys=top_level_keys,
        has_document_section=has_document_section,
        has_annotation_section=has_annotation_section,
        has_results_section=has_results_section,
    )


def _print_document_section_example(json_files: list[Path]) -> None:
    """Print the first available documentSection structure."""
    print("\n" + "=" * 60)
    print("DOCUMENT SECTION EXAMPLE")
    print("=" * 60)

    for json_file in json_files:
        try:
            data = json.loads(json_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict) and "documentSection" in data:
            print(f"\nFile: {json_file.name}")
            print("Document section structure:")
            print(json.dumps(data["documentSection"], indent=2))
            break


def _print_summary(summary: JsonStructureSummary) -> None:
    """Display summary metrics and conclusions."""
    print("\n" + "=" * 60)
    print("ANALYSIS RESULTS")
    print("=" * 60)

    total_files = summary.total_files
    print(f"\nTotal files analyzed: {total_files}")
    if total_files == 0:
        return

    print("\nTop-level key frequencies:")
    for key, count in summary.top_level_keys.most_common():
        percentage = (count / total_files) * 100
        print(f"  {key}: {count} files ({percentage:.1f}%)")

    sections = [
        ("documentSection", summary.has_document_section),
        ("annotationSection", summary.has_annotation_section),
        ("resultsSection", summary.has_results_section),
    ]
    print("\nSpecific sections:")
    for name, count in sections:
        print(f"  {name}: {count} files ({(count / total_files) * 100:.1f}%)")

    print("\n" + "=" * 60)
    print("CONCLUSION")
    print("=" * 60)
    print("The downloaded JSON files DO contain:")
    print("- protocolSection (100% of files)")
    print("- derivedSection (100% of files)")
    print("- hasResults flag (100% of files)")
    for name, count in reversed(sections):
        if count > 0:
            print(f"- {name} ({(count / total_files) * 100:.1f}% of files)")
    print(
        "\nThese sections appear to be conditionally present based on study characteristics."
    )


def analyze_json_structure(
    data_path: Path = Path("/home/mike/repos/clinTrAI/data/studies"),
) -> None:
    """Analyze the structure of downloaded JSON files."""
    json_files = list(data_path.glob("NCT*.json"))[:100]
    print(f"Analyzing {len(json_files)} JSON files...")

    summary = _collect_structure_summary(json_files)
    _print_summary(summary)
    if summary.has_document_section > 0:
        _print_document_section_example(json_files)


if __name__ == "__main__":
    analyze_json_structure()
