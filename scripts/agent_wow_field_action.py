"""Explicit action contract at every field caller boundary."""
from enum import Enum


class FieldAction(str, Enum):
    SELECT = 'select'
    TAKEOVER = 'takeover'
    RECOVER = 'recover'
    NEXTNODE = 'nextnode'
    STOP = 'stop'


def decode(action, target):
    if action == 'takeover':
        if not target or not target.get('guid') or target.get('health',0)<=0:
            raise ValueError('takeover missing live selected target')
        return FieldAction.TAKEOVER
    if action == 'recover': return FieldAction.RECOVER
    if action == 'reselect': return FieldAction.NEXTNODE
    raise ValueError('unknown field action: '+str(action))
