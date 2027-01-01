"""Read-only interpretation and presentation of eLxr A/B state."""
import re
from rich.console import Console
from rich.table import Table
from rich.panel import Panel
from rich.text import Text
from sima_cli.update.rootfs import ROOT_IDENTITY_SCRIPT, FALLBACK_IDENTITY_SCRIPT


# Target.run merges stderr into the output, including warnings from sudo itself. Print the
# state after a marker so the raw snapshot matches $(simaai-ab-info) in the locked rechecks.
STATE_MARKER = '--- sima-cli A/B state ---'
STATE_SCRIPT = ('state=$(simaai-ab-info) || exit\n'
                "printf '%s\\n' '" + STATE_MARKER + "' \"$state\"")


def parse_state(output):
    fields = {}
    for line in output.splitlines():
        if ':' in line:
            key, value = line.split(':', 1)
            fields[key.strip().lower()] = value.strip()
    fields['raw'] = output
    for key in ('running slot', 'active slot', 'fallback slot'):
        value = fields.get(key, '')
        match = re.match(r'([AB])\b', value, re.I)
        fields[key] = match.group(1).upper() if match else 'unknown'
    for name in ('upgrade_available', 'next-boot'):
        match = re.search(r'\b' + name + r'\s*:\s*([^,\s]+)', output, re.I)
        fields[name] = match.group(1) if match else 'unknown'
    next_boot = fields.get('next-boot slot (cb)', '')
    if next_boot.upper() in ('A', 'B'):
        fields['next-boot'] = next_boot.upper()
    for slot in ('A', 'B'):
        match = re.search(r'\b(valid|invalid|blank)\s+' + slot + r'\b', output, re.I)
        fields['validity ' + slot] = match.group(1).lower() if match else 'unknown'
    valid_slots = fields.get('slots valid', '')
    if re.fullmatch(r'[AB](?:\s*,\s*[AB])*', valid_slots):
        for slot in ('A', 'B'):
            fields['validity ' + slot] = 'valid' if slot in valid_slots else 'invalid'
        fields['control block'] = 'initialized'
    factory = re.fullmatch(r'blank/invalid\s*->\s*factory\s*\(boots slot A\)', fields.get('control block', ''), re.I)
    fields['factory'] = bool(factory)
    if factory:
        fields['next-boot'] = 'A (factory default)'
        fields['validity A'] = fields['validity B'] = 'not recorded'
    lower = output.lower()
    rolled_back = re.match(r'(yes|no)\b', fields.get('rolled back', ''), re.I)
    fields['rolled_back'] = rolled_back.group(1).lower() if rolled_back else 'unknown'
    # Current simaai-ab-info output can report both "rolled back: yes" and
    # "boot mode: normal boot".  The explicit rollback latch is authoritative;
    # boot mode only describes how this invocation started.
    fields['rollback'] = ('rollback' if fields['rolled_back'] == 'yes' else
                          'normal' if fields['rolled_back'] == 'no' else
                          'rollback' if re.search(r'\brollback\s+boot\b|rollback.*(?:yes|latched)', lower) else
                          'normal' if 'normal boot' in lower else 'unknown')
    return fields


def add_slot_identity(target, state):
    """Fill in slot identity that simaai-ab-info left out, without changing its boot-control fields."""
    if state.get('active slot') == 'unknown':
        identity = target.run(ROOT_IDENTITY_SCRIPT, check=False)
        supplemental = parse_state(identity)
        if supplemental.get('active slot') in ('A', 'B'):
            for key in ('active slot', 'fallback slot', 'active version', 'active os', 'medium'):
                if supplemental.get(key):
                    state[key] = supplemental[key]
    if state.get('active slot') in ('A', 'B') and not state.get('fallback version'):
        peer = parse_state(target.run(FALLBACK_IDENTITY_SCRIPT, check=False))
        if peer.get('fallback slot') == state.get('fallback slot'):
            for key in ('fallback version', 'fallback os'):
                if peer.get(key):
                    state[key] = peer[key]


def inspect_target(target, display=True):
    output = target.run(STATE_SCRIPT).split(STATE_MARKER + '\n', 1)[-1]
    # These queries do not change the slot, upgrade flag, or boot counter.
    extra = target.run('simaai-trootctl bootcount', check=False)
    state = parse_state(output)
    add_slot_identity(target, state)
    count = re.search(r'boot retries[^\n]*:\s*(\d+)\s*$', extra, re.I)
    state['bootcount'] = count.group(1) if count else (extra.strip() or 'unknown')
    if display:
        render_state(state)
    return state


def rollback_blocker(state):
    """Return the next required action before a signed full recovery."""
    mode = state.get('boot mode', '').lower()
    if mode == 'rollback boot':
        return 'Restart the board once before updating, then run sima-cli update --inspect.'
    running = state.get('running slot')
    other = 'B' if running == 'A' else 'A'
    if (mode != 'normal boot' or state.get('rolled_back') != 'yes'
            or running not in ('A', 'B') or state.get('active slot') != running
            or state.get('next-boot') != running or state.get('fallback slot') != other
            or state.get('validity ' + running) != 'valid'
            or state.get('validity ' + other) != 'invalid'):
        return 'Cannot verify the rollback state. Check simaai-ab-info before updating.'
    flag = state.get('upgrade_available', '').lower()
    if flag == 'yes':
        return ('The failed activation is still pending. Run sudo simaai-trootctl '
                'upgrade-flag clr on the board, then run sima-cli update --inspect.')
    if flag != 'no':
        return 'Cannot verify the upgrade flag. Check simaai-trootctl get-active-slot before updating.'
    return None


def render_state(state):
    console = Console()
    table = Table(title='eLxr system slots')
    for title in ('Slot', 'Role', 'Version', 'OS', 'Validity'):
        table.add_column(title)
    running = state.get('running slot', 'unknown')
    for slot in ('A', 'B'):
        prefix = 'active' if state.get('active slot') == slot else 'fallback' if state.get('fallback slot') == slot else None
        role = 'Running' if slot == running else 'Next boot' if slot == state.get('next-boot') else 'Fallback' if prefix == 'fallback' else 'Unknown'
        values = [slot, role, state.get(f'{prefix} version', 'unknown'), state.get(f'{prefix} os', 'unknown'), state.get('validity ' + slot, 'unknown')]
        row_style = 'green' if role == 'Running' else 'yellow' if role == 'Fallback' else None
        table.add_row(*(Text(value) for value in values), style=row_style)
    console.print(table)
    details = [
        ('Medium', state.get('medium', 'unknown')),
        ('Control block', 'factory default (uninitialized)' if state.get('factory') else state.get('control block', 'unknown')),
        ('Next boot', state.get('next-boot', 'unknown')),
        ('Upgrade pending', 'not recorded (factory mode)' if state.get('factory') else state.get('upgrade_available', 'unknown')),
        ('Boot mode', state.get('boot mode', 'unknown')),
        ('Rolled back', state.get('rolled_back', 'unknown')),
        ('Boot attempts', state.get('bootcount', 'unknown')),
    ]
    grid = Table.grid(expand=True)
    grid.add_column()
    grid.add_column(justify='right')
    for label, value in details:
        grid.add_row(label, value)
    console.print(Panel(grid, title='Boot state', width=72))
    if state.get('rollback') == 'rollback':
        blocker = rollback_blocker(state)
        retired = state.get('fallback slot')
        message = 'The board rolled back.'
        if retired in ('A', 'B') and state.get('validity ' + retired) == 'invalid':
            message += f' Slot {retired} was retired.'
        if blocker:
            message += '\n' + blocker
        message += ('\nA signed full-system update restores the retired slot. '
                    'Partial updates and slot swaps cannot restore it. '
                    'Consider reflashing only if full recovery fails.')
        console.print(Panel(Text(message), title='Rollback detected', border_style='yellow', width=72))
