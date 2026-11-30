"""Authoritative harmless classification never overrides directed combat."""
def harmless_critter(obj, template, attackers, caught_up):
    return (caught_up and obj.get('guid') not in attackers
            and template.get('type')==8 and template.get('faction')==31
            and obj.get('reaction') not in ('hostile','aggressive')
            and not obj.get('attacking_player'))
