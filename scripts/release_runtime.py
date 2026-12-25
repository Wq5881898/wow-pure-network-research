"""Versioned WSL runtime release, canary/stable switching, and 1-second rollback.

Guarantees Git code revision and compiled WSL binaries (Go bridge `module` +
`module.pb` and C++ `vmap_query`) stay strictly synchronized in immutable
release bundles under `/home/wowlab/wow-research/releases/<version>/`.

Subcommands:
  bootstrap   Archive existing backup as `stable` baseline + current live as `canary`.
  deploy      Build fresh immutable release from current workspace (CGO_ENABLED=0
              Go bridge + C++ vmap_query), run tests, and point channel symlink.
  switch      Atomically switch `stable` or `canary` symlink to an existing release.
  promote     Atomically point `stable` at the current `canary` release.
  rollback    Atomically restore channel symlink to previous (or named) release
              and report the matching Git revision to check out if needed.
  status      Show channels, installed releases, manifest git_rev, and sha256 check.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time

REPO_ROOT = Path(__file__).resolve().parent.parent
WSL_DISTRO = 'WoWLab'
WSL_USER = 'wowlab'
WSL_REPO = '/mnt/c/APP/opencode/project/wow pure network'
RELEASES_ROOT = '/home/wowlab/wow-research/releases'
LIVE_MODULES_DIR = '/home/wowlab/wow-research/spellcapture18-session2/modules'
BACKUP_BRIDGE_DIR = '/home/wowlab/wow-research/bridge_backup_20261214'
CANARY_BRIDGE_CFG = '/home/wowlab/wow-research/bridge-151077/config.yaml'


def _run_wsl(bash_script: str, *, check: bool = True) -> subprocess.CompletedProcess[str]:
    raw = subprocess.run(
        ['wsl.exe', '-d', WSL_DISTRO, '-u', WSL_USER, '--', 'bash', '-s'],
        input=bash_script.replace('\r\n', '\n').encode('utf-8'),
        capture_output=True,
    )
    proc = subprocess.CompletedProcess(
        raw.args, raw.returncode,
        raw.stdout.decode('utf-8', 'replace'),
        raw.stderr.decode('utf-8', 'replace'),
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f'WSL command failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}')
    return proc


def _git_info() -> dict[str, object]:
    rev = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=REPO_ROOT, text=True, capture_output=True)
    short = subprocess.run(['git', 'rev-parse', '--short', 'HEAD'], cwd=REPO_ROOT, text=True, capture_output=True)
    dirty = subprocess.run(['git', 'status', '--porcelain'], cwd=REPO_ROOT, text=True, capture_output=True)
    return {
        'git_rev': rev.stdout.strip() if rev.returncode == 0 else 'unknown',
        'git_short': short.stdout.strip() if short.returncode == 0 else 'unknown',
        'git_dirty': bool(dirty.stdout.strip()) if dirty.returncode == 0 else True,
    }


def _check_no_active_sessions() -> None:
    proc = _run_wsl(
        "ps aux | grep -E 'agent-wow|rectangle_worker|courier_route' | grep -v grep || true",
        check=True,
    )
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip() and 'screen size' not in ln]
    if lines:
        raise RuntimeError('Refusing release mutation while active WoW processes exist:\n' + '\n'.join(lines))


def _clear_docker_bridge_cache_snippet() -> str:
    return (
        'if command -v docker >/dev/null 2>&1; then\n'
        '  docker images --format "{{.Repository}}:{{.Tag}} {{.ID}}" | grep -i bridge | awk "{print \\$2}" | xargs -r docker rmi -f >/dev/null 2>&1 || true\n'
        'fi\n'
    )


def cmd_bootstrap(args: argparse.Namespace) -> None:
    _check_no_active_sessions()
    gi = _git_info()
    ts = time.strftime('%Y%m%dT%H%M%S')
    base_name = 'v20261210_baseline'
    cur_name = f"v{time.strftime('%Y%m%d')}_phase2_{gi['git_short']}"
    script = f"""set -euo pipefail
R="{RELEASES_ROOT}"
mkdir -p "$R"

make_manifest() {{
  local dir="$1" tag="$2" rev="$3" dirty="$4"
  local m_sha pb_sha v_sha
  m_sha=$(sha256sum "$dir/modules/bridge/module" | awk '{{print $1}}')
  pb_sha=$(sha256sum "$dir/modules/bridge/module.pb" | awk '{{print $1}}')
  v_sha=""
  if [ -f "$dir/vmap_query" ]; then
    v_sha=$(sha256sum "$dir/vmap_query" | awk '{{print $1}}')
  fi
  cat > "$dir/manifest.json" <<EOF
{{
  "version": "$tag",
  "created_at": "{ts}",
  "git_rev": "$rev",
  "git_dirty": $dirty,
  "sha256": {{
    "bridge_module": "$m_sha",
    "bridge_pb": "$pb_sha",
    "vmap_query": "$v_sha"
  }}
}}
EOF
}}

# 1. Baseline immutable archive from pre-phase2 backup
if [ ! -d "$R/{base_name}" ]; then
  if [ ! -d "{BACKUP_BRIDGE_DIR}" ]; then
    echo "ERROR: backup dir {BACKUP_BRIDGE_DIR} missing" >&2
    exit 1
  fi
  mkdir -p "$R/{base_name}/modules"
  cp -a "{BACKUP_BRIDGE_DIR}" "$R/{base_name}/modules/bridge"
  make_manifest "$R/{base_name}" "{base_name}" "pre_phase2_20261210" "false"
fi

# 2. Current Phase 2 immutable archive from live module_dir + .cache/vmap_query
if [ ! -d "$R/{cur_name}" ]; then
  mkdir -p "$R/{cur_name}/modules"
  cp -a "{LIVE_MODULES_DIR}/bridge" "$R/{cur_name}/modules/bridge"
  if [ -f "{WSL_REPO}/.cache/vmap_query" ]; then
    cp -f "{WSL_REPO}/.cache/vmap_query" "$R/{cur_name}/vmap_query"
    chmod +x "$R/{cur_name}/vmap_query"
  fi
  make_manifest "$R/{cur_name}" "{cur_name}" "{gi['git_rev']}" "{str(gi['git_dirty']).lower()}"
fi

ln -sfn "$R/{base_name}" "$R/stable"
ln -sfn "$R/{cur_name}" "$R/canary"
ln -sfn "$R/{base_name}" "$R/previous"
echo "BOOTSTRAP_OK stable={base_name} canary={cur_name}"
"""
    res = _run_wsl(script)
    print(res.stdout.strip())


def cmd_deploy(args: argparse.Namespace) -> None:
    _check_no_active_sessions()
    gi = _git_info()
    ts = time.strftime('%Y%m%d_%H%M%S')
    tag = args.tag or f"v{ts}_{gi['git_short']}"
    channel = args.channel
    script = f"""set -euo pipefail
R="{RELEASES_ROOT}"
REL="$R/{tag}"
if [ -d "$REL" ]; then
  echo "ERROR: release $REL already exists" >&2
  exit 1
fi
TMP="/tmp/release_build_{tag}"
rm -rf "$TMP"
cd "{WSL_REPO}"

# 1. Offline build Go bridge (proto + unit tests)
python3 scripts/build_bridge_offline.py --output "$TMP"

# 2. Assemble immutable release bundle preserving runtime bridge helpers
cleanup_on_err() {{ rm -rf "$REL" "$TMP"; }}
trap cleanup_on_err ERR
mkdir -p "$REL/modules"
if [ -d "$R/canary/modules/bridge" ]; then
  cp -a "$R/canary/modules/bridge" "$REL/modules/bridge"
else
  cp -a "{LIVE_MODULES_DIR}/bridge" "$REL/modules/bridge"
fi
for f in actions.go face.go face_test.go stance.go stance_test.go main.go force_state.go force_state_test.go fall_test.go flight.go flight_test.go knock.go knock_test.go vertical.go vertical_test.go water_test.go module.proto module.yaml; do
  if [ -f "{WSL_REPO}/probes/AgentWowBridge/$f" ]; then
    cp -f "{WSL_REPO}/probes/AgentWowBridge/$f" "$REL/modules/bridge/$f"
  fi
done
cp -f "$TMP/module.pb" "$REL/modules/bridge/module.pb"
cp -f "$TMP/api/"*.pb.go "$REL/modules/bridge/api/"
cd "$REL/modules/bridge"
go test ./...
CGO_ENABLED=0 GOOS=linux go build -o module .
chmod +x module
trap - ERR

# 3. Compile C++ vmap_query into release bundle + sync .cache/vmap_query
cd "{WSL_REPO}"
g++ -O2 -std=c++17 -Wall -Wextra -o "$REL/vmap_query" probes/AgentWowVMap/vmap_query.cpp
chmod +x "$REL/vmap_query"

# 4. Run Python unit tests
python3 -m unittest scripts/test_agent_wow_surface.py scripts/test_agent_wow_liquid.py scripts/test_courier_route.py scripts/test_leveling_bootstrap.py

# 5. Write manifest
M_SHA=$(sha256sum "$REL/modules/bridge/module" | awk '{{print $1}}')
PB_SHA=$(sha256sum "$REL/modules/bridge/module.pb" | awk '{{print $1}}')
V_SHA=$(sha256sum "$REL/vmap_query" | awk '{{print $1}}')
cat > "$REL/manifest.json" <<EOF
{{
  "version": "{tag}",
  "created_at": "{ts}",
  "git_rev": "{gi['git_rev']}",
  "git_dirty": {str(gi['git_dirty']).lower()},
  "sha256": {{
    "bridge_module": "$M_SHA",
    "bridge_pb": "$PB_SHA",
    "vmap_query": "$V_SHA"
  }}
}}
EOF

# 6. Atomically update channel symlink and previous pointer
if [ -L "$R/{channel}" ]; then
  OLD=$(readlink -f "$R/{channel}")
  ln -sfn "$OLD" "$R/previous"
fi
ln -sfn "$REL" "$R/{channel}"

# 7. Sync live module_dir and .cache/vmap_query if requested
if [ "{str(args.activate_live).lower()}" = "true" ]; then
  cp -f "$REL/modules/bridge/module" "{LIVE_MODULES_DIR}/bridge/module"
  cp -f "$REL/modules/bridge/module.pb" "{LIVE_MODULES_DIR}/bridge/module.pb"
  cp -f "$REL/modules/bridge/module.proto" "{LIVE_MODULES_DIR}/bridge/module.proto"
  if [ -f "$REL/modules/bridge/module.yaml" ]; then
    cp -f "$REL/modules/bridge/module.yaml" "{LIVE_MODULES_DIR}/bridge/module.yaml"
  fi
  cp -f "$REL/vmap_query" "{WSL_REPO}/.cache/vmap_query"
  {_clear_docker_bridge_cache_snippet()}
fi

rm -rf "$TMP"
echo "DEPLOY_OK version={tag} channel={channel} live={args.activate_live}"
"""
    res = _run_wsl(script)
    print(res.stdout.strip())


def cmd_switch(args: argparse.Namespace) -> None:
    _check_no_active_sessions()
    target = args.version
    channel = args.channel
    script = f"""set -euo pipefail
R="{RELEASES_ROOT}"
REL="$R/{target}"
if [ ! -d "$REL" ]; then
  echo "ERROR: release $REL not found" >&2
  exit 1
fi
if [ -L "$R/{channel}" ]; then
  OLD=$(readlink -f "$R/{channel}")
  ln -sfn "$OLD" "$R/previous"
fi
ln -sfn "$REL" "$R/{channel}"
if [ "{str(args.activate_live).lower()}" = "true" ]; then
  cp -f "$REL/modules/bridge/module" "{LIVE_MODULES_DIR}/bridge/module"
  cp -f "$REL/modules/bridge/module.pb" "{LIVE_MODULES_DIR}/bridge/module.pb"
  cp -f "$REL/modules/bridge/module.proto" "{LIVE_MODULES_DIR}/bridge/module.proto"
  if [ -f "$REL/modules/bridge/module.yaml" ]; then
    cp -f "$REL/modules/bridge/module.yaml" "{LIVE_MODULES_DIR}/bridge/module.yaml"
  fi
  if [ -f "$REL/vmap_query" ]; then
    cp -f "$REL/vmap_query" "{WSL_REPO}/.cache/vmap_query"
  fi
  {_clear_docker_bridge_cache_snippet()}
fi
cat "$REL/manifest.json"
echo "SWITCH_OK channel={channel} target={target} live={args.activate_live}"
"""
    res = _run_wsl(script)
    print(res.stdout.strip())


def cmd_rollback(args: argparse.Namespace) -> None:
    _check_no_active_sessions()
    channel = args.channel
    target_expr = f'"$R/{args.version}"' if args.version else '"$(readlink -f "$R/previous")"'
    script = f"""set -euo pipefail
R="{RELEASES_ROOT}"
TARGET={target_expr}
if [ ! -d "$TARGET" ]; then
  echo "ERROR: rollback target $TARGET not found" >&2
  exit 1
fi
CUR=""
if [ -L "$R/{channel}" ]; then
  CUR=$(readlink -f "$R/{channel}")
fi
ln -sfn "$TARGET" "$R/{channel}"
if [ -n "$CUR" ] && [ "$CUR" != "$TARGET" ]; then
  ln -sfn "$CUR" "$R/previous"
fi
cp -f "$TARGET/modules/bridge/module" "{LIVE_MODULES_DIR}/bridge/module"
cp -f "$TARGET/modules/bridge/module.pb" "{LIVE_MODULES_DIR}/bridge/module.pb"
cp -f "$TARGET/modules/bridge/module.proto" "{LIVE_MODULES_DIR}/bridge/module.proto"
if [ -f "$TARGET/vmap_query" ]; then
  cp -f "$TARGET/vmap_query" "{WSL_REPO}/.cache/vmap_query"
fi
{_clear_docker_bridge_cache_snippet()}
cat "$TARGET/manifest.json"
echo "ROLLBACK_OK channel={channel} target=$(basename "$TARGET")"
"""
    res = _run_wsl(script)
    print(res.stdout.strip())


def cmd_promote(args: argparse.Namespace) -> None:
    _check_no_active_sessions()
    script = f"""set -euo pipefail
R="{RELEASES_ROOT}"
CAN=$(readlink -f "$R/canary")
if [ ! -d "$CAN" ]; then
  echo "ERROR: canary symlink not found" >&2
  exit 1
fi
if [ -L "$R/stable" ]; then
  OLD=$(readlink -f "$R/stable")
  ln -sfn "$OLD" "$R/previous"
fi
ln -sfn "$CAN" "$R/stable"
cp -f "$CAN/modules/bridge/module" "{LIVE_MODULES_DIR}/bridge/module"
cp -f "$CAN/modules/bridge/module.pb" "{LIVE_MODULES_DIR}/bridge/module.pb"
cp -f "$CAN/modules/bridge/module.proto" "{LIVE_MODULES_DIR}/bridge/module.proto"
if [ -f "$CAN/vmap_query" ]; then
  cp -f "$CAN/vmap_query" "{WSL_REPO}/.cache/vmap_query"
fi
{_clear_docker_bridge_cache_snippet()}
echo "PROMOTE_OK stable=$(basename "$CAN")"
"""
    res = _run_wsl(script)
    print(res.stdout.strip())


def cmd_status(args: argparse.Namespace) -> None:
    script = f"""set -euo pipefail
R="{RELEASES_ROOT}"
echo "=== CHANNELS ==="
for c in stable canary previous; do
  if [ -L "$R/$c" ]; then
    echo "  $c -> $(basename "$(readlink -f "$R/$c")")"
  else
    echo "  $c -> (unset)"
  fi
done
echo "=== LIVE SHA256 ==="
LIVE_M=$(sha256sum "{LIVE_MODULES_DIR}/bridge/module" | awk '{{print $1}}')
LIVE_PB=$(sha256sum "{LIVE_MODULES_DIR}/bridge/module.pb" | awk '{{print $1}}')
echo "  live.module=$LIVE_M"
echo "  live.pb=$LIVE_PB"
echo "=== RELEASES ==="
for d in "$R"/v*; do
  [ -d "$d" ] || continue
  NAME=$(basename "$d")
  REV=$(python3 -c "import json; print(json.load(open('$d/manifest.json'))['git_rev'][:12])" 2>/dev/null || echo "?")
  MSHA=$(python3 -c "import json; print(json.load(open('$d/manifest.json'))['sha256']['bridge_module'])" 2>/dev/null || echo "?")
  MATCH=""
  if [ "$MSHA" = "$LIVE_M" ]; then MATCH=" [LIVE]"; fi
  echo "  $NAME  git=$REV$MATCH"
done
"""
    res = _run_wsl(script)
    print(res.stdout.strip())


def main() -> None:
    p = argparse.ArgumentParser(description='Versioned WSL runtime release & rollback manager')
    sub = p.add_subparsers(dest='cmd', required=True)

    sub.add_parser('bootstrap', help='Archive baseline backup + current live into releases/')

    p_dep = sub.add_parser('deploy', help='Build new immutable release and point channel')
    p_dep.add_argument('--tag', default=None)
    p_dep.add_argument('--channel', default='canary', choices=('canary', 'stable'))
    p_dep.add_argument('--no-activate-live', dest='activate_live', action='store_false')
    p_dep.set_defaults(activate_live=True)

    p_sw = sub.add_parser('switch', help='Switch channel to an existing release')
    p_sw.add_argument('version')
    p_sw.add_argument('--channel', default='canary', choices=('canary', 'stable'))
    p_sw.add_argument('--no-activate-live', dest='activate_live', action='store_false')
    p_sw.set_defaults(activate_live=True)

    p_rb = sub.add_parser('rollback', help='1-second rollback to previous or named release')
    p_rb.add_argument('--version', default=None)
    p_rb.add_argument('--channel', default='canary', choices=('canary', 'stable'))

    sub.add_parser('promote', help='Promote current canary release to stable')
    sub.add_parser('status', help='Show channels, live hashes, and archived releases')

    args = p.parse_args()
    {
        'bootstrap': cmd_bootstrap,
        'deploy': cmd_deploy,
        'switch': cmd_switch,
        'rollback': cmd_rollback,
        'promote': cmd_promote,
        'status': cmd_status,
    }[args.cmd](args)


if __name__ == '__main__':
    main()
