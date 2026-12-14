"""Material probe fingerprints, independent of poll time and sequence churn."""
import hashlib,json


def signature(candidates, risks):
    def point(value):return tuple(round(float(x)/5) for x in value[:3])
    targets=sorted((o['guid'],o.get('entry'),o.get('level'),o.get('health'),
                    point(o.get('position',[0,0,0])),o.get('position_source','unknown'))
                   for o in candidates)
    neighbors=sorted((r.get('neighbor',r.get('guid')),r.get('entry'),r.get('level'),
                      r.get('blocked'),r.get('reason'),
                      point(r.get('neighbor_model',r.get('position',[0,0,0]))))
                     for r in risks)
    # Source KIND is meaningful; a later poll/visibility sequence alone is not.
    return hashlib.sha256(json.dumps([targets,neighbors],sort_keys=True).encode()).hexdigest()


class EvidenceGate:
    def __init__(self,cooldown=180):self.records={};self.cooldown=cooldown
    def allowed(self,pool_id,fingerprint,now):
        old=self.records.get(pool_id)
        return not old or fingerprint!=old['fingerprint'] or now>=old['retry_at']
    def blocked(self,pool_id,fingerprint,now,reason):
        self.records[pool_id]={'fingerprint':fingerprint,'retry_at':now+self.cooldown,'reason':reason}
