"""Run from the versioned package root with uv run --locked python -m tools.material_learning."""
import argparse
from contextlib import closing
from pathlib import Path

from .cycle import recommend, run
from .review import build
from .store import atomic, connect, encode, read


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--home", type=Path, required=True)
    actions = p.add_subparsers(dest="action", required=True)
    actions.add_parser("cycle")
    actions.add_parser("blind")
    legacy = actions.add_parser("legacy-shadow")
    legacy.add_argument("task_dir", type=Path)
    legacy.add_argument("--experiment", required=True)
    legacy.add_argument("--out", type=Path, required=True)
    inspect = actions.add_parser("inspect")
    inspect.add_argument("task", type=Path)
    inspect.add_argument("--experiment")
    inspect.add_argument("--release")
    inspect.add_argument("--out", type=Path, required=True)
    query = actions.add_parser("suggest")
    query.add_argument("task", type=Path)
    query.add_argument("--experiment")
    query.add_argument("--release")
    query.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    home = args.home.resolve()
    if args.action == "cycle":
        print(encode(run(home, read(home / "config.json"))))
    elif args.action == "legacy-shadow":
        from .compat import legacy
        if args.out.exists():
            p.error("output already exists")
        atomic(args.out, legacy(home, args.task_dir, args.experiment))
    elif args.action == "inspect":
        from .intake import inspect
        inspect(home, read(args.task), args.out.resolve(), args.experiment, args.release)
    elif args.action == "blind":
        with closing(connect(home / "material_learning.sqlite3", True)) as db:
            result = build(db, home)
        atomic(home / "blind-receipt.json", result)
        print(encode(result))
    else:
        if args.out.exists():
            p.error("output already exists")
        result = recommend(home, read(args.task), experiment=args.experiment, release_id=args.release)
        atomic(args.out, result)
        print(encode({"mode": result.get("mode"), "status": result.get("status"),
                      "sentences": len(result.get("sentences", []))}))


if __name__ == "__main__":
    main()
