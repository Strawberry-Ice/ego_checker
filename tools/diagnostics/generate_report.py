"""对显式数据路径生成诊断报告。"""
from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
import argparse
from pathlib import Path
from ego_checker.app.analyzer import run_analysis
from ego_checker.app.cli import configure_windows_output
from ego_checker.reporting.outputs import generate_html, unique_path, REPORT_NAME
from ego_checker.reporting.boundaries import collect_boundary_rows
from ego_checker.runtime.run_log import AnalysisRunLog


def main():
    configure_windows_output()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--input-mode', choices=('single', 'multi'), default='single')
    args = parser.parse_args()
    params = {'input_mode': args.input_mode}
    with AnalysisRunLog() as run_log:
        run_log.configuration(args.root, args.root, params)
        results, error = run_analysis(args.root, params, log=run_log.write)
        if error:
            run_log.write(f'[分析异常] {error}')
            parser.exit(1, error + '\n')
        with run_log.stage('跨段边界测试'):
            boundary_rows = collect_boundary_rows(results, args.root, params,
                progress=lambda detail, completed, count: run_log.write(
                    f'[阶段进度] 跨段边界测试：{detail}（{completed}/{count}）'))
        with run_log.stage('生成合并 HTML 报告'):
            report = generate_html(results, unique_path(args.root / REPORT_NAME), args.root, params,
                                   boundary_rows=boundary_rows)
        run_log.write(f'HTML 报告: {report}')
        run_log.outcome = 'COMPLETED'
        print(report)


if __name__ == '__main__':
    main()
