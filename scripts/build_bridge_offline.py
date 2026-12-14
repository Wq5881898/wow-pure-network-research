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
    args = parser.parse_args()
    output, core = args.output.resolve(), args.core.resolve()
    if not output.parent.is_dir() or output.exists() or not (core / 'go.mod').is_file():
        parser.error('require existing output parent, unused output directory and local core go.mod')
    output.mkdir()
    source = Path(__file__).resolve().parents[1] / 'probes/AgentWowBridge'
    for path in source.iterdir():
        if path.is_file():
            shutil.copy2(path, output / path.name)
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
