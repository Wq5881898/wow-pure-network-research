"""Render the staged Jadefire worker diff to stdout; never edit the active tree."""

import difflib
from pathlib import Path


WORKER = 'scripts/agent_wow_rectangle_worker.py'
COMBAT_RETREATS = frozenset({
    'jadefire_peel_after_one', 'jadefire_four_attackers', 'combat_recovery_retreat',
    'incoming encounter not eligible for continued combat', 'recovery_incoming_hp_disadvantage',
})


def staged_source(source):
    def replace(old, new):
        nonlocal source
        if source.count(old) != 1:
            raise ValueError(f'Patch context changed: {old!r}')
        source = source.replace(old, new, 1)

    replace('def execute_field_leash_retreat_and_resume(\n', '''def reverse_ingress_heading(moves, here):
    """Use the last accepted approach direction, never the character's facing."""
    for move in reversed(moves):
        if math.dist(move['actual'][:3], here[:3]) > .15:
            break
        if move['phase'] not in ('approach', 'search', 'incoming_step_in', 'bow_step_in'):
            break
        dx = move['origin'][0] - move['actual'][0]
        dy = move['origin'][1] - move['actual'][1]
        length = math.hypot(dx, dy)
        if length > .15:
            return dx / length, dy / length
    return None


def retreat_direction_allows(chunk, heading, progress, origin):
    """Allow reviewed bends, but never lose forward progress along the locked axis."""
    for p in chunk:
        ref = xyz(p)
        advance = sum((ref[i] - origin[i]) * heading[i] for i in (0, 1))
        if advance < progress - .15:
            return None
        progress = max(progress, advance)
    return progress


def execute_field_leash_retreat_and_resume(
''')
    replace('    incoming_handoff_fn=None,\n    fallback_anchor_resume_fn=None,\n',
            '    incoming_handoff_fn=None,\n    retreat_heading=None,\n    fallback_anchor_resume_fn=None,\n')
    replace("    def check_safe(state, here):\n        return is_field_leash_safe(", '''    direction_origin = rec['origin']
    direction_progress = 0.0
    if retreat_heading is not None:
        rec['retreat_heading'] = list(retreat_heading)
        hamstring_before_fn = hamstring_mid_fn = needs_hamstring_chunk_fn = None
        incoming_handoff_fn = fallback_anchor_resume_fn = None
        strict_hostile_clearance = True

    def check_safe(state, here):
        return is_field_leash_safe(''')
    replace("    if esc_init and esc_init.get('points') and reason!='jadefire_peel_after_one':\n",
            "    if esc_init and esc_init.get('points') and retreat_heading is None and reason!='jadefire_peel_after_one':\n")
    replace("            if math.dist(here, anchor[:3]) <= 0.2:\n                rec['reached_anchor'] = True\n                break\n",
            "            if retreat_heading is None and math.dist(here, anchor[:3]) <= 0.2:\n                rec['reached_anchor'] = True\n                break\n")
    replace("            assert _chunk_ok(chunk, here)\n            reply = rpc_fn('bridge.follow_path', {'points': chunk, 'run': True})\n", '''            assert _chunk_ok(chunk, here)
            next_progress = direction_progress
            if retreat_heading is not None:
                next_progress = retreat_direction_allows(chunk, retreat_heading, direction_progress, direction_origin)
                if next_progress is None:
                    # Follow the admissible prefix of the already reviewed corridor;
                    # never invent a straight chord or silently switch to the old loop.
                    length = 0
                    for i in range(1, len(chunk) + 1):
                        progress = retreat_direction_allows(chunk[:i], retreat_heading, direction_progress, direction_origin)
                        if progress is None:
                            break
                        length, next_progress = i, progress
                    if not length or math.dist(xyz(chunk[length-1]), here) <= .15:
                        return finish('directional_route_blocked', blocked_at=list(here))
                    chunks = [chunk[:length], chunk[length:], *chunks[1:]]
                    chunk = chunks[0]
            if not _chunk_ok(chunk, here):
                return finish('directional_prefix_invalid', blocked_at=list(here))
            reply = rpc_fn('bridge.follow_path', {'points': chunk, 'run': True})
''')
    replace("            rec['chunks_retreated'] += 1\n            rec['distance_retreated']", "            direction_progress = next_progress\n            rec['chunks_retreated'] += 1\n            rec['distance_retreated']")
    replace("            if not suffix:\n                rec['reached_anchor'] = math.dist(actual, anchor[:3]) <= 0.25\n                break\n",
            "            if not suffix and retreat_heading is None:\n                rec['reached_anchor'] = math.dist(actual, anchor[:3]) <= 0.25\n                break\n")
    replace("        if rec['reached_anchor'] or not rec['leashed_in_field']:\n            return _fallback_to_anchor('reached_anchor_without_field_leash')\n", '''        if rec['reached_anchor'] or not rec['leashed_in_field']:
            if retreat_heading is not None:
                return finish('directional_route_exhausted', actual=list(get_pos()[:3]))
            return _fallback_to_anchor('reached_anchor_without_field_leash')
''')
    replace("    pending_three=None\n    triple=None\n", "    pending_three=None\n    triple=None\n    directional_exit_blocked=False\n")
    replace("    def retreat():\n        nonlocal escape,last_search_heading\n", "    def retreat():\n        nonlocal escape,last_search_heading\n        if directional_exit_blocked:\n            raise RuntimeError('no further reviewed forward retreat; retain owner')\n")
    replace("            jadefire_field_only=jadefire_pack is not None\n", f'''            nonlocal directional_exit_blocked
            jadefire_field_only=jadefire_pack is not None
            directional = jadefire_aggressive_pack() and stop_reason in {tuple(sorted(COMBAT_RETREATS))!r}
            heading = reverse_ingress_heading(d['moves'], list(b.submitted_position[:3])) if directional else None
            if directional:
                # Until a successful field exit, finalization must not start a
                # second retreat on a different bearing.
                directional_exit_blocked=True
                if heading is None:
                    d.setdefault('field_leash_resumes',[]).append({{'reason':stop_reason,'status':'missing_ingress_heading','cursor_before':b.cursor}})
                    return False
''')
    replace("            use_field_leash=(jadefire_field_only or field_leash_resume_enabled(P)) and not P.get('return_only')\n",
            "            use_field_leash=(directional or jadefire_field_only or field_leash_resume_enabled(P)) and not P.get('return_only')\n")
    replace('''                    hamstring_before_fn=_ham_before if combat_rot is not None else None,
                    hamstring_mid_fn=_ham_mid if combat_rot is not None else None,
                    needs_hamstring_chunk_fn=_needs_ham if combat_rot is not None else None,
                    incoming_handoff_fn=(_single_pursuer_handoff if single_pursuer_counterattack and not jadefire_field_only
                                         and stop_reason in ('unsafe hold',dry_patrol_stop) else None),
                    fallback_anchor_resume_fn=(None if strict_field_leash and not (continuous_jadefire and resume_enabled)
                                               else _run_anchor_resume),
''', '''                    hamstring_before_fn=_ham_before if combat_rot is not None and not directional else None,
                    hamstring_mid_fn=_ham_mid if combat_rot is not None and not directional else None,
                    needs_hamstring_chunk_fn=_needs_ham if combat_rot is not None and not directional else None,
                    retreat_heading=heading,
                    incoming_handoff_fn=(_single_pursuer_handoff if single_pursuer_counterattack and not jadefire_field_only
                                         and not directional and stop_reason in ('unsafe hold',dry_patrol_stop) else None),
                    fallback_anchor_resume_fn=(None if directional or (strict_field_leash and not (continuous_jadefire and resume_enabled))
                                               else _run_anchor_resume),
''')
    replace("                    strict_hostile_clearance=strict_field_leash,\n                )\n",
            "                    strict_hostile_clearance=(strict_field_leash or directional),\n                )\n")
    replace("            d['field_stop']=None\n            if rec.get('retreat_incoming'):\n", "            directional_exit_blocked=False\n            d['field_stop']=None\n            if rec.get('retreat_incoming'):\n")
    return source


if __name__ == '__main__':
    base = Path(WORKER).read_text(encoding='utf-8')
    changed = staged_source(base)
    compile(changed, WORKER, 'exec')
    print(''.join(difflib.unified_diff(base.splitlines(True), changed.splitlines(True),
                                     f'a/{WORKER}', f'b/{WORKER}')), end='')
