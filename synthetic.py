"""Offline only: six artificial cities for consumer integration tests."""

import argparse
from pathlib import Path

from catalog import NAMESPACES, Catalog, Route, Stop, json_bytes, write_snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--epoch", type=int, default=1797832800)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    entries = {}
    for city in NAMESPACES:
        first = Route(f"{city}-1", "1", "테스트 노선", "가", "가")
        empty = Route(f"{city}-2", "")
        data = Catalog([first, empty], {
            first.id: [Stop("out", 1, "A", "가", 37.7, 128.1),
                       Stop("out", 2, None, ""), Stop("back", 1, "A", "가", 37.7, 128.1)],
            empty.id: [],
        })
        entries[city] = write_snapshot(args.output, city, data, args.epoch)
    with (args.output / "latest.json").open("xb") as output:
        output.write(json_bytes({"schema_version": 1, "cities": entries}))


if __name__ == "__main__":
    main()
