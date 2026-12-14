"""Budget for rechecking a stale melee start, scoped to one field encounter."""
import math

STALE = {'dispatch_contact_stale_precheck', 'dispatch_contact_stale_postcheck'}


def stale_start(result):
    return (result.get('outcome') in STALE or
            (result.get('outcome') == 'preconditions_not_met' and
             (result.get('precondition_detail') or {}).get('reason') == 'contact_age_exceeds_500ms'))


class ContactRecheck:
    def __init__(self, seconds=3.0):
        self.seconds = seconds
        self.guid = None
        self.used = False

    def failed(self, guid, cursor, now, origin):
        if self.guid is None:
            self.guid, self.cursor, self.deadline = guid, cursor, now + self.seconds
            self.origin = tuple(origin[:3])
            self.used = False

    def clear(self):
        self.guid = None
        self.used = False

    def allow(self, guid, attackers, contact, melee_seq, now):
        if self.guid is None:
            return True
        ref = contact.get('reference_position') or ()
        if (guid != self.guid or attackers != {guid} or self.used or now > self.deadline
                or len(ref) < 3 or not math.dist(self.origin, ref[:3]) <= .15
                or contact.get('target_guid') != guid or not contact.get('fresh')
                or not 0 <= contact.get('distance', float('inf')) <= 5):
            return False
        motion = contact.get('motion_sequence')
        if not ((isinstance(motion, int) and motion > self.cursor) or
                (contact.get('recent_same_guid_melee') and isinstance(melee_seq, int) and melee_seq > self.cursor)):
            return False
        self.used = True
        return True
