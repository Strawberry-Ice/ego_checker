"""安装准备：由根版本文件派生包版本资源，不导入应用、GUI或VM。"""
from pathlib import Path
from datetime import datetime, timedelta, timezone
import re
import sys

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


def prepare_version(root, build_date=None):
    root = Path(root)
    source = root / 'config/version.toml'
    text = source.read_text(encoding='utf-8')
    metadata = tomllib.loads(text)
    version = metadata.get('version')
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f'{source}: version 必须是非空字符串')
    if build_date is None:
        build_date = datetime.now(timezone(timedelta(hours=8))).strftime('%Y%m%d')
    if not isinstance(build_date, str) or not re.fullmatch(r'[0-9]{8}', build_date):
        raise ValueError('build_date 必须为 YYYYMMDD 日期字符串')
    datetime.strptime(build_date, '%Y%m%d')
    if 'build_date' in metadata:
        raise ValueError(f'{source}: build_date 由构建生成，不在版本配置中人工维护')
    resource = root / 'src/ego_checker/resources/version.toml'
    resource.parent.mkdir(parents=True, exist_ok=True)
    with resource.open('w', encoding='utf-8', newline='\n') as stream:
        # Put the generated field before the source text so TOML tables in the
        # version configuration cannot capture it as a nested field.
        stream.write(f'build_date = "{build_date}"\n' + text)
    return version.strip()


if __name__ == '__main__':
    if sys.argv[1:] == ['--prepare-resources']:
        prepare_version(Path(__file__).resolve().parent)
    else:
        from setuptools import setup
        setup(version=prepare_version(Path(__file__).resolve().parent))
