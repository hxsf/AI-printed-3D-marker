#!/usr/bin/env python3
"""Add timers to a disposable checkout for the source scale benchmark."""
import argparse
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path, help="Disposable copy of the baseline Rust checkout")
    args = parser.parse_args()
    store = args.checkout / "src/store.rs"
    text = store.read_text()
    start = text.index("    pub(crate) fn archive_preview(")
    end = text.index("    pub fn preview(", start)
    function = text[start:end]
    markers = [
        ("        let snapshot = crate::snapshot::validate(input.snapshot)?;",
         "        let validation_start = std::time::Instant::now();\n"),
        ("        let mut conn = self.connection()?;",
         "        let validation = validation_start.elapsed().as_secs_f64();\n"
         "        let archive_start = std::time::Instant::now();\n"),
        ("        Ok(result)",
         '        eprintln!("CAD_SCALE_API {} {:.9} {:.9}", aid, validation,\n'
         '                  archive_start.elapsed().as_secs_f64());\n'),
    ]
    for marker, added in markers:
        if function.count(marker) != 1:
            raise ValueError(f"Expected one benchmark insertion point: {marker}")
        function = function.replace(marker, added + marker, 1)
    store.write_text(text[:start] + function + text[end:])


if __name__ == "__main__":
    main()
