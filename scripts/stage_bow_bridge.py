"""Build a separate WoWLab bridge runtime from local generators and cached Go modules."""
import json
import argparse
import os
from pathlib import Path
import shutil
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--name', default='felwood-bow-20261210', type=lambda s: Path(s).name)
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    home = Path.home() / 'wow-research'
    runtime = home / args.name
    module = runtime / 'modules' / 'bridge'
    module.mkdir(parents=True, exist_ok=False)
    for path in (repo / 'probes' / 'AgentWowBridge').iterdir():
        if path.is_file():
            shutil.copy2(path, module / path.name)
    core = home / 'agent-wow'
    env = {**os.environ, 'PATH': str(home / 'bin') + os.pathsep + os.environ['PATH'],
           'GOPROXY': 'off', 'CGO_ENABLED': '0'}
    for argv in (
        ['go', 'mod', 'edit', f'-replace=github.com/agent-wow/agent-wow={core}'],
        ['protoc', '-I.', f'-I{core}', '--include_imports', '--descriptor_set_out=module.pb',
         '--go_out=.', '--go_opt=module=wow-research/bridge', '--go-grpc_out=.',
         '--go-grpc_opt=module=wow-research/bridge', 'module.proto'],
        ['go', 'mod', 'tidy'], ['go', 'test', './...'], ['go', 'build', '-trimpath', '-o', 'module', '.'],
    ):
        subprocess.run(argv, cwd=module, env=env, timeout=120, check=True)
    config = json.loads((home / 'spellcapture18-session2' / 'config.yaml').read_text())
    config['module_dir'] = str(runtime / 'modules')
    fd = os.open(runtime / 'config.yaml', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(config, stream)
    print(f'AGENT_WOW_BRIDGE_DIR={runtime}')


if __name__ == '__main__':
    main()
