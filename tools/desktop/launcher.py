"""Create a Linux desktop launcher without starting or building the application."""
import argparse
import os
from pathlib import Path
import sys


def _escape(value):
    return value.replace('\\', '\\\\').replace('\n', '\\n').replace('\r', '\\r').replace('\t', '\\t')


def _quote_argument(value):
    value = str(value).replace('%', '%%')
    for character in ('\\', '"', '`', '$'):
        value = value.replace(character, '\\' + character)
    return _escape('"' + value + '"')


def write_desktop_entry(destination, command, icon):
    command = [Path(argument).absolute() for argument in command]
    icon = Path(icon).absolute()
    if not command or not os.access(command[0], os.X_OK) or not command[0].is_file():
        raise ValueError('Launcher executable is missing or is not executable')
    if '=' in str(command[0]):
        raise ValueError('Desktop Exec executable path cannot contain =')
    for path in [*command, icon]:
        if not path.is_file() or any(character in str(path) for character in '\x00\n\r'):
            raise ValueError(f'Invalid launcher resource: {path}')
    destination = Path(destination)
    contents = (
        '[Desktop Entry]\nType=Application\nName=数采分析工具\n'
        'Exec=' + ' '.join(_quote_argument(argument) for argument in command) + '\n'
        'Icon=' + _escape(str(icon)) + '\n'
        'Terminal=false\nStartupNotify=true\nStartupWMClass=EGOChecker\nCategories=Utility;\n'
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open('w', encoding='utf-8', newline='\n') as stream:
        stream.write(contents)
    destination.chmod(0o755)
    return destination


def main(root=None):
    parser = argparse.ArgumentParser(description=__doc__)
    destination = parser.add_mutually_exclusive_group(required=True)
    destination.add_argument('--output', type=Path, help='Write a launcher at this path')
    destination.add_argument('--install', action='store_true', help='Register the launcher for this user')
    parser.add_argument('--source', action='store_true', help='Launch source using the existing .venv')
    args = parser.parse_args()
    if not sys.platform.startswith('linux'):
        parser.error('Desktop launchers are only supported on Linux')
    root = (Path(root) if root is not None else
            (Path(__file__).resolve().parents[2] if args.source else Path(__file__).resolve().parent))
    command = [root / '.venv/bin/python', root / 'main.py'] if args.source else [root / 'EGOChecker']
    data_home = Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local/share')
    if args.install and not data_home.is_absolute():
        parser.error('XDG_DATA_HOME must be an absolute path')
    output = args.output if args.output is not None else data_home / 'applications/EGOChecker.desktop'
    try:
        print(write_desktop_entry(output, command, (root / 'src/ego_checker/resources/app_icon.png') if args.source else (root / 'app_icon.png')))
    except (ValueError, OSError) as error:
        parser.exit(1, f'Error: {error}\n')


if __name__ == '__main__':
    main()
