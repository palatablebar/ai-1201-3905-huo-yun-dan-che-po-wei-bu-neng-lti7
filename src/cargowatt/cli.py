import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

from .flow import Desk
from .http_api import Server, parse
from .model import Conflict, ContractError


HERE = Path(__file__).resolve().parents[2]
SAMPLES = HERE / 'sample_data'
AT = 12000


def read(source):
    raw = sys.stdin.buffer.read(2*1024*1024+1) if source == '-' else Path(source).read_bytes()
    if len(raw) > 2*1024*1024:
        raise ContractError('PAYLOAD_TOO_LARGE')
    return parse(raw)


def demonstration(sample_root, degraded=False):
    with tempfile.TemporaryDirectory(prefix='cargowatt-') as directory:
        desk = Desk(directory)
        clean = desk.catalog.promote(read(sample_root/'register.json'))
        request = read(sample_root/'request.json')
        initial = desk.find(request)
        report = {'publication': clean, 'decision': initial}
        detail = read(sample_root/'operator_checks.json')
        for mode in ('accept', 'deny'):
            extra = request.get('facets',{}) | detail[mode]
            report[f'operator_{mode}'] = desk.find(request | {'facets':extra, 'request_id':f'shift-{mode}'})
        if degraded:
            event = desk.catalog.promote(read(sample_root/'late_changes.json'))
            request = {**request, 'request_id': 'shift-check', 'at': AT+800}
            report.update(update=event, decision=desk.find(request), previous=initial,
                          activity=desk.activity())
        return report


def parser():
    root = argparse.ArgumentParser(description='货运单车泊位补能 · 附容量信号来源的可停靠充电位建议')
    root.add_argument('--state', default=os.environ.get('SERVICE_STATE', 'state'), help='目录中保存 SQLite 状态')
    sub = root.add_subparsers(dest='operation', required=True)
    for op, brief in {
        'find-charge': '按请求运行检索或推荐',
        'publish': '导入增量并比较当前激活代际',
        'rollback': '激活历史版本',
        'hold': '冻结或解除冻结',
        'outcome': '记录后续结果',
        'quota': '车队配额余额与改派/降档/拒单裁决',
        'allocate': '配额分配裁决（quota 的别名入口）',
        **{},
    }.items():
        command = sub.add_parser(op, help=brief)
        command.add_argument('payload', help='JSON 文件或 -（从标准输入读取）')
    sub.add_parser('status', help='查看当前激活代际')
    sub.add_parser('activity', help='查看版本切换和决定汇总')
    trial = sub.add_parser('demo', help='在临时库重放样本')
    trial.add_argument('--degraded', action='store_true')
    trial.add_argument('--samples', type=Path, default=SAMPLES)
    run = sub.add_parser('serve', help='启动 JSON 服务')
    run.add_argument('--host', default='127.0.0.1')
    run.add_argument('--port', type=int, default=8000)
    return root


def main(argv=None):
    options = parser().parse_args(argv)
    try:
        if options.operation == 'serve':
            with Server((options.host, options.port), options.state) as server:
                print(f'Listening at {server.server_address[0]}:{server.server_address[1]}', flush=True)
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
            return 0
        if options.operation == 'demo':
            result = demonstration(options.samples, options.degraded)
        else:
            desk = Desk(options.state)
            calls = {'find-charge': desk.find, 'publish': desk.catalog.promote,
                     'rollback': desk.catalog.restore, 'hold': desk.catalog.hold,
                     'outcome': desk.receipts.record_outcome, 'citation': desk.citation,
                     'quota': desk.quota, 'allocate': desk.quota}
            if options.operation in calls:
                result = calls[options.operation](read(options.payload))
            else:
                result = desk.status() if options.operation == 'status' else desk.activity()
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return 0
    except (OSError, ValueError) as error:
        print(json.dumps({'error': str(error)}, ensure_ascii=False), file=sys.stderr)
        return 3 if isinstance(error, Conflict) else 2
