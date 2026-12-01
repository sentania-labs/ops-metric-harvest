"""Launch the window or validate an offline Operations Inventory Explorer recipe."""
import argparse
import json
from pathlib import Path
import sys

from ops_metric_harvest.oie_contract import validate_recipe
from ops_metric_harvest.version import __version__


def main(argv=None):
    parser = argparse.ArgumentParser(description='Operations Inventory Explorer')
    parser.add_argument('--version', action='version', version=__version__)
    sub = parser.add_subparsers(dest='command')
    gui = sub.add_parser('gui', help='Open Operations Inventory Explorer')
    gui.add_argument('--theme', choices=['light', 'dark'], default='light')
    gui.add_argument('--screenshot')
    recipe = sub.add_parser('recipe-check', help='Check a recipe offline')
    recipe.add_argument('path')
    args = parser.parse_args(argv)
    if args.command == 'recipe-check':
        try:
            errors = validate_recipe(json.loads(Path(args.path).read_text(encoding='utf-8')))
        except (OSError, ValueError) as exc:
            errors = [str(exc)]
        if errors:
            print('\n'.join(errors), file=sys.stderr)
            return 1
        print('Recipe valid')
        return 0
    from ops_metric_harvest.gui.app import run_gui
    return run_gui(theme=getattr(args, 'theme', 'light'), screenshot=getattr(args, 'screenshot', None))


if __name__ == '__main__':
    sys.exit(main())
