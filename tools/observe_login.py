"""Windows local credential, login verification and isolated WoWLab Asq tests."""
import argparse
import getpass
import json
from pathlib import Path
import subprocess
import sys

import pywintypes
import win32cred

ROOT = Path(__file__).resolve().parents[1]
TARGET = 'WoWLab/Realm1/observe/Asq'
ACCOUNT = 'observe'
GUID = '10'
KIND = win32cred.CRED_TYPE_GENERIC


def read_local():
    try:
        entry = win32cred.CredRead(TARGET, KIND)
    except pywintypes.error as exc:
        if exc.winerror == 1168:  # ERROR_NOT_FOUND
            return None
        raise
    if entry['UserName'] != ACCOUNT or entry['Persist'] != win32cred.CRED_PERSIST_LOCAL_MACHINE:
        raise SystemExit('Unexpected account or persistence on the Asq credential; refusing to use it.')
    blob = entry['CredentialBlob']
    return blob if isinstance(blob, str) else blob.decode('utf-16-le')


def save_local(secret):
    if not secret or '\x00' in secret or len(secret) > 16:
        raise SystemExit('Expected a nonempty WoWLab password of at most 16 characters.')
    win32cred.CredWrite(dict(Type=KIND, TargetName=TARGET, UserName=ACCOUNT,
                             CredentialBlob=secret,
                             Persist=win32cred.CRED_PERSIST_LOCAL_MACHINE), 0)
    if read_local() != secret:
        raise SystemExit('Credential readback failed.')


def verify_login(secret, root_probe=None, test='verify'):
    sys.path.insert(0, str(ROOT / 'scripts'))
    from agent_wow_db_gate import query_character_state
    db = query_character_state(GUID)
    if db['char_guid'] != GUID or db['online'] != 0:
        raise SystemExit('Asq not confirmed offline.')
    if root_probe:
        from leveling_run import MYSQL, database_settings
        import os
        host,port,user,pwd,schema = database_settings()
        sql = ("SELECT COUNT(*) FROM characters c JOIN acore_auth.account a ON a.id=c.account "
               "WHERE c.guid=10 AND c.name='Asq' AND a.username='OBSERVE' AND a.online=0 "
               "AND c.online=0 AND c.transguid=0 AND c.playerFlags=8 AND c.map=0 AND c.health=1793 "
               "AND EXISTS (SELECT 1 FROM acore_auth.account_access aa WHERE aa.id=a.id "
               "AND aa.RealmID IN (-1,1) AND aa.gmlevel>=3)")
        if test=='water-test':
            sql += ' AND c.race=1 AND c.gender=1'
        if test.startswith('knock-'):
            sql += (' AND (c.extra_flags & 17)=17 AND NOT EXISTS (SELECT 1 FROM characters nearby '
                    'WHERE nearby.online=1 AND nearby.map=0 AND ABS(nearby.position_x+9084)<120 '
                    'AND ABS(nearby.position_y+182)<120)')
        if subprocess.check_output([MYSQL,'-h',host,'-P',port,'-u',user,'-N','-B',schema,'-e',sql],
                                   env=dict(os.environ,MYSQL_PWD=pwd),timeout=10).strip()!=b'1':
            raise SystemExit('Asq GM account preflight blocked')
    result = subprocess.run(['wsl.exe', '-d', 'WoWLab', '-u', 'wowlab', '--cd',
                             '/mnt/c/APP/opencode/project/wow pure network', '--',
                             'python3', '-B', 'tools/observe_check.py'], cwd=ROOT,
                            input=(json.dumps({'db': db, 'password': secret,'root_probe':root_probe,'test':test})+'\n').encode())
    after = query_character_state(GUID)
    if result.returncode or after['online'] != 0 or after['char_guid'] != GUID:
        raise SystemExit('Login or offline verification failed. Do not automatically retry.')
    print('Asq: login verified and offline.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('setup','status','verify','remove','root-test','permit-test','vertical-test','horizontal-test','revoke-test','hover-root-test','fall-root-test','root-off-test','water-test','lift-test','lift-walk-test','lift-up-test','ship-test','ship-return-test','zep-test','zep-return-test','knock-up-test','knock-push-test','knock-se-test','knock-s-test','knock-n-test'))
    parser.add_argument('--build', help='isolated Asq test build name under .cache')
    args = parser.parse_args()
    if args.action.endswith('-test') and (not args.build or not args.build.startswith('ack-contact-') or
                                    not args.build.replace('-','').isalnum()):
        parser.error('physics tests need a local --build ack-contact-...')
    current = read_local()
    if args.action == 'status':
        print(TARGET, 'configured' if current else 'not configured')
    elif args.action == 'setup':
        if not sys.stdin.isatty():
            parser.error('Use a local interactive Windows terminal for password entry.')
        secret = getpass.getpass('observe password: ')
        if secret != getpass.getpass('Confirm password: '):
            parser.error('Passwords do not match.')
        save_local(secret)
        print('Asq: saved to Windows Credential Manager.')
    elif args.action == 'remove':
        if current is not None:
            win32cred.CredDelete(TARGET, KIND, 0)
        print('Asq: no stored credential.')
    elif not current:
        parser.error('Run setup first.')
    else:
        verify_login(current, args.build if args.action.endswith('-test') else None, args.action)


if __name__ == '__main__':
    main()
