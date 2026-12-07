"""Parse YAML and JSON files and name every file that fails (docs check, issue #35).

Syntax only: duplicate keys and schema conformance (issue forms, workflows) are not checked.
Run through scripts/check-docs.sh, which provides the pinned PyYAML.
"""

import json
import sys
from pathlib import Path

import yaml


def syntax_error(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8")
        if path.suffix == ".json":
            json.loads(text)
        else:
            list(yaml.safe_load_all(text))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, yaml.YAMLError) as error:
        return f"{path}: {error}"
    return None


def main(paths: list[str]) -> int:
    errors = [error for error in map(syntax_error, map(Path, paths)) if error]
    for error in errors:
        print(error, file=sys.stderr)
    print(f"syntax: {len(paths)} YAML/JSON files, {len(errors)} errors")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
