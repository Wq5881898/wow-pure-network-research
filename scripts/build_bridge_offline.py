"""Generate/test/build an isolated bridge; no session, RPC, DB or live config.

Run under WoWLab Python with an unused --output directory. Uses the same pinned
generators, protoc flags and local core replace as ensure_bridge_module().
"""
import argparse
import os
from pathlib import Path
import shutil
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--core', type=Path, default=Path.home() / 'wow-research/agent-wow')
    parser.add_argument('--asq-root-test', action='store_true', help='Include the isolated, single-use Asq root probe')
    args = parser.parse_args()
    output, core = args.output.resolve(), args.core.resolve()
    if not output.parent.is_dir() or output.exists() or not (core / 'go.mod').is_file():
        parser.error('require existing output parent, unused output directory and local core go.mod')
    output.mkdir()
    source = Path(__file__).resolve().parents[1] / 'probes/AgentWowBridge'
    for path in source.iterdir():
        if path.is_file():
            shutil.copy2(path, output / path.name)
    if args.asq_root_test:
        harness = source.parents[1] / 'tools/asq_root'
        shutil.copy2(harness/'probe.go', output/'probe.go')
        shutil.copy2(harness/'coast.go', output/'coast.go')
        shutil.copy2(harness/'lift.go', output/'lift.go')
        shutil.copy2(harness/'ship.go', output/'ship.go')
        shutil.copy2(harness/'knock.go', output/'knock.go')
        shutil.copy2(harness/'knock_test.go', output/'knock_test.go')
        shutil.copy2(harness/'probe_test.go', output/'probe_test.go')
        for filename, marker, addition in (
            ('module.proto', 'service Bridge {', '  rpc AsqRootTest(AsqTestRequest) returns (StepResponse);'),
            ('module.yaml', '\nrpc:', '  asq_root_test: /research.bridge.v1.Bridge/AsqRootTest'),
            ('module.yaml', '\npackets:', '  SMSG_MOVE_SET_CAN_FLY: /research.bridge.v1.Bridge/OnPacket\n  SMSG_MOVE_UNSET_CAN_FLY: /research.bridge.v1.Bridge/OnPacket\n  SMSG_MOVE_KNOCK_BACK: /research.bridge.v1.Bridge/OnPacket'),
        ):
            path = output / filename
            text = path.read_text(encoding='utf-8')
            if text.count(marker) != 1:
                raise RuntimeError('unexpected bridge service declaration')
            path.write_text(text.replace(marker, marker+'\n'+addition), encoding='utf-8')
        with (output/'module.proto').open('a', encoding='utf-8') as stream:
            stream.write('\nmessage AsqTestRequest { string phase = 1; optional float floor_z = 2; repeated float support_xy = 3; uint64 lift_guid = 4; uint64 lift_seq = 5; uint32 progress_ms = 6; repeated float base = 7; repeated float heights = 8; repeated float passenger = 9; }\n')
    tools = output / 'tools'
    tools.mkdir()
    env = {**os.environ, 'GOPROXY': 'https://goproxy.cn,direct', 'CGO_ENABLED': '0',
           'GOBIN': str(tools), 'PATH': str(tools) + os.pathsep + os.environ['PATH']}
    commands = [
        ['go', 'install', 'google.golang.org/protobuf/cmd/protoc-gen-go@v1.36.10'],
        ['go', 'install', 'google.golang.org/grpc/cmd/protoc-gen-go-grpc@v1.5.1'],
        ['go', 'mod', 'edit', f'-replace=github.com/agent-wow/agent-wow={core}'],
        ['protoc', '-I', '.', f'-I{core}', '--include_imports', '--descriptor_set_out=module.pb',
         '--go_out=.', '--go_opt=module=wow-research/bridge', '--go-grpc_out=.',
         '--go-grpc_opt=module=wow-research/bridge', 'module.proto'],
        ['go', 'mod', 'tidy'], ['go', 'test', './...'],
        ['go', 'build', '-trimpath', '-o', 'module', '.'],
    ]
    for command in commands:
        subprocess.run(command, cwd=output, env=env, check=True, timeout=180)
    print(f'Offline bridge built: {output / "module"}')


if __name__ == '__main__':
    main()
