from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]


def main():
    # -*- coding: utf-8 -*-
    import re
    import argparse
    parser = argparse.ArgumentParser(description='显示报告正文文本')
    parser.add_argument('report', type=Path)
    p = parser.parse_args().report
    html = open(p, encoding="utf-8").read()
    # 只取 body 内、script 之前的部分
    body = html.split("<body>")[1].split("<script")[0]
    text = re.sub(r"<[^>]+>", " ", body)
    text = re.sub(r"[ \t]+", " ", text)
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    print("\n".join(lines))


if __name__ == '__main__':
    main()
