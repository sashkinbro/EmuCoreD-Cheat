# SPDX-License-Identifier: MIT
"""Add the Wii U catalog, taken from Cemu's community graphic packs (CC0), to a built repository.

Run after build_multiplatform.py. A block holds the code change of one pack and the values that differ from the pack's
own defaults, worked out the way Cemu does when a player picks that one switch:

    [Set]      what this cheat chooses
    [Default]  every value the patch reads
    [Patch]    the patch itself, without comments

Blocks of the same patch belong together: a program merges their [Set] parts instead of patching twice.
"""
import argparse
import ast
import json
import operator
import pathlib
import re
import subprocess
from collections import Counter, OrderedDict

from build_multiplatform import GitBlobs, git_head, sha, write_json

FORMAT = 'wiiu-patch'
SOURCE = 'https://github.com/cemu-project/cemu_graphic_packs'
# Groups of the Xenoblade Chronicles X mods that change the rules of the game. The rest is looks, sound and camera.
XENOBLADE = re.compile(r'^Xenoblade Chronicles X/Mods/(Battle|BLADE|Character|Collectibles|Equipment|Experience|FrontierNav|Loot|Maximus|Physics)/')
CHEATS = re.compile(r'/Cheats/')
LEFT_OUT = {
    'Mario Kart 8/Cheats/Online Race Rating': 'only means something online',
    'Xenoblade Chronicles X/Mods/Character/Character Size': 'changes looks only',
    'Xenoblade Chronicles X/Mods/Character/Change Name': 'changes looks only',
    'Mario Kart 8/Cheats/Grand Prix Trophies': 'one block per trophy instead, see TROPHIES',
}
TROPHIES = 'Mario Kart 8/Cheats/Grand Prix Trophies'
# A switch that needs a second one to make sense: alone it would write something nobody chose.
BROKEN = re.compile(r'does nothing|broken', re.I)
NEUTRAL = re.compile(r'^(off|none|normal|vanilla|disabled|default|1x|x1)$|\(default\)|production', re.I)
VARIABLE = re.compile(r'\$\w+')
OPERATORS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
             ast.USub: operator.neg, ast.UAdd: operator.pos, ast.Mod: operator.mod, ast.Eq: operator.eq, ast.NotEq: operator.ne,
             ast.Lt: operator.lt, ast.Gt: operator.gt, ast.LtE: operator.le, ast.GtE: operator.ge}


def unquote(text):
    text = text.strip()
    return text[1:-1].strip() if len(text) > 1 and text[0] == text[-1] == '"' else text


def parse_rules(text):
    sections, credits = [], []
    for line in text.splitlines():
        line = line.strip()
        if line.lower().startswith('#credits'):
            credits.append(line.split(':', 1)[-1].strip())
        if not line or line[0] in '#;':
            continue
        if line[0] == '[' and ']' in line:
            sections.append((line[1:line.index(']')], [], OrderedDict()))
            continue
        name, equals, value = line.partition('=')
        if not equals or not sections:
            continue
        name, value = name.strip(), re.split(r'\s+[#;]', value)[0].strip()
        if name.startswith('$'):
            name, _, kind = name.partition(':')
            sections[-1][2][name.strip()] = (kind.strip(), value)
        else:
            sections[-1][1].append((name.lower(), value))
    return sections, credits


def evaluate(text, known):
    def walk(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp):
            return OPERATORS[type(node.op)](walk(node.left), walk(node.right))
        if isinstance(node, ast.UnaryOp):
            return OPERATORS[type(node.op)](walk(node.operand))
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            return int(OPERATORS[type(node.ops[0])](walk(node.left), walk(node.comparators[0])))
        raise ValueError('Unknown expression: ' + text)
    return walk(ast.parse(VARIABLE.sub(lambda m: '(' + str(known[m.group()]) + ')', text), mode='eval').body)


def values_of(variables, known=()):
    """Numbers instead of expressions, so that no value depends on the order of the others."""
    result, numbers = OrderedDict(), dict(known)
    for name, (kind, text) in variables.items():
        number = evaluate(text, numbers)
        numbers[name] = number
        result[name] = (kind, text if not VARIABLE.search(text) else repr(number))
    return result


def condition_holds(condition, values):
    if not condition:
        return True
    known = {name: evaluate(values[name][1], {}) if name in values else 0 for name in VARIABLE.findall(condition)}
    return evaluate(condition, known) != 0


class Pack:
    def __init__(self, folder, rules, patch):
        sections, self.credits = parse_rules(rules)
        definition = dict(sections[0][1])
        assert sections[0][0] == 'Definition', folder
        self.folder, self.path = folder, unquote(definition['path'])
        self.name = self.path.split('/')[-1]  # some packs were copied from another one and still carry its name
        self.titles = [t.strip().upper() for t in definition['titleids'].split(',')]
        assert all(re.fullmatch('[0-9A-F]{16}', t) for t in self.titles), folder
        made_by = re.search(r'(?:made )?by ([^.|]+(?:\.[^\s|][^.|]*)*)', unquote(definition.get('description', '')), re.I)
        self.author = '; '.join(self.credits) or (made_by[1].strip() if made_by else None)
        self.base = OrderedDict()
        for kind, _, variables in sections[1:]:
            if kind == 'Default':
                self.base.update(values_of(variables))
        numbers = {name: evaluate(text, {}) for name, (_, text) in self.base.items()}
        self.presets = OrderedDict()
        for kind, options, variables in sections[1:]:
            if kind == 'Preset':
                options = dict(options)
                self.presets.setdefault(unquote(options.get('category', '')), []).append(
                    (unquote(options.get('name', '')), options.get('condition', ''), values_of(variables, numbers), options.get('default') == '1'))
        self.patch = patch
        self.read = {name for line in patch.splitlines() for name in VARIABLE.findall(line)}

    def standard(self, category):
        presets = self.presets[category]
        return next((p for p in presets if p[3]), presets[0])

    def resolve(self, chosen):
        """The values Cemu would use: visible presets first, then the pack's defaults, then hidden presets."""
        picked = {category: chosen.get(category) or self.standard(category) for category in self.presets}
        values = OrderedDict(self.base)
        for _ in range(3):  # a switch may show another one
            values = OrderedDict(self.base)
            state = OrderedDict(self.base)
            for _, _, variables, _ in picked.values():
                state.update(variables)
            for name, condition, variables, _ in picked.values():
                if condition_holds(condition, state):
                    values.update(variables)
            for name, condition, variables, _ in picked.values():
                for key, value in variables.items():
                    values.setdefault(key, value)
        return values

    def showing(self, condition):
        """The switches that make a dependent one count."""
        if not condition:
            return {}
        for category, presets in self.presets.items():
            for preset in presets:
                if not preset[1] and condition_holds(condition, OrderedDict(self.base, **preset[2])) and any(
                        name in condition for name in preset[2]):
                    return {category: preset}
        return None

    def block(self, title, chosen, defaults, always=False):
        values = self.resolve(chosen)
        changed = [(n, v) for n, v in values.items() if n in self.read and defaults.get(n) != v]
        if chosen and not changed and not always:
            return None
        line = lambda item: item[0] + (':' + item[1][0] if item[1][0] else '') + ' = ' + item[1][1]
        lines = (['[Set]'] + [line(item) for item in changed] if changed else [])
        used = [(n, v) for n, v in defaults.items() if n in self.read]
        lines += (['[Default]'] + [line(item) for item in used] if used else []) + ['[Patch]'] + self.patch.splitlines()
        return title, lines

    def blocks(self):
        defaults = self.resolve({})
        if self.path == TROPHIES:
            everything = {'Cheat Type': next(p for p in self.presets['Cheat Type'] if 'EVERYTHING' in p[0])}
            stars = {'Stars': next(p for p in self.presets['Stars'] if p[0].startswith('3'))}
            return [self.block('All Grand Prix trophies: ' + p[0], {**everything, **stars, 'Trophy': p}, defaults, True)
                    for p in self.presets['Trophy']], None
        if not self.presets:
            return [self.block(self.name, {}, defaults)], None
        several = len(self.presets) > 1
        if several and not all(NEUTRAL.search(self.standard(c)[0]) or self.showing(self.standard(c)[1]) or
                               self.standard(c)[0].startswith('Enabled (Default)') or not self.standard(c)[0] for c in self.presets):
            return [], 'its switches only make sense together'
        result = []
        for category, presets in self.presets.items():
            if BROKEN.search(category):
                continue
            for preset in presets:
                if (several and preset is self.standard(category)) or NEUTRAL.search(preset[0]) or BROKEN.search(preset[0]) or preset[0] == 'Custom':
                    continue
                shown = self.showing(preset[1])
                if shown is None:
                    continue
                label = category if several and category else self.name
                name = preset[0] or 'changed'
                title = label if re.fullmatch('on|enabled', name, re.I) else label.rstrip(':') + ': ' + name
                block = self.block(title, {**shown, category: preset}, defaults, not several)
                if block:
                    result.append(block)
        return result, None


def bare(text):
    """The patch without comments and empty lines."""
    lines = []
    for line in text.replace('\r\n', '\n').split('\n'):
        if '"' not in line:
            line = re.split('[;#]', line)[0]
        if line.strip():
            lines.append(line.rstrip().replace('\t', ' '))
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--packs', type=pathlib.Path, required=True, help='checkout of cemu_graphic_packs')
    parser.add_argument('--root', type=pathlib.Path, default=pathlib.Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    pin = git_head(args.packs)
    blobs = GitBlobs(args.packs, pin)
    files = subprocess.check_output(['git', '-C', str(args.packs), 'ls-tree', '-r', '--name-only', '-z', 'HEAD']).decode().split('\0')
    manifest = json.loads((args.root / 'platforms.json').read_text(encoding='utf-8'))
    generated = manifest['generatedAt']
    games, left_out = OrderedDict(), []
    for rules in sorted(f for f in files if f.endswith('/rules.txt')):
        folder = rules[:-len('/rules.txt')]
        patches = sorted(f for f in files if f.startswith(folder + '/patch_') and f.endswith('.asm'))
        raw = blobs.read(rules)
        path = re.search(r'(?m)^\s*path\s*=\s*"?([^"\r\n]*)', raw.decode('utf-8-sig', errors='replace'))
        if not path or not patches or not (CHEATS.search(path[1]) or XENOBLADE.search(path[1])):
            continue
        if path[1] in LEFT_OUT and path[1] != TROPHIES:
            left_out.append({'pack': path[1], 'reason': LEFT_OUT[path[1]]})
            continue
        sources = {f: blobs.read(f) for f in patches}
        pack = Pack(folder, raw.decode('utf-8-sig'), '\n'.join(bare(s.decode('utf-8-sig')) for s in sources.values()))
        assert 'moduleMatches' in pack.patch, folder
        missing = pack.read - set(pack.resolve({}))
        assert not missing, (folder, missing)
        blocks, reason = pack.blocks()
        if reason or not blocks:
            left_out.append({'pack': pack.path, 'reason': reason or 'nothing but defaults'})
            continue
        game = games.setdefault((pack.path.split('/')[0], tuple(sorted(pack.titles))), {'blocks': [], 'sources': []})
        game['sources'] += [{'path': f, 'sha256': sha(s)} for f, s in [(rules, raw), *sources.items()]]
        for title, lines in blocks:
            game['blocks'].append({'id': str(len(game['blocks'])), 'title': title, 'format': FORMAT, 'lines': lines,
                                   'enabled': False, 'guestTested': False,
                                   'sourceUrl': f'{SOURCE}/tree/{pin}/{folder}'.replace(' ', '%20'),
                                   **({'author': pack.author} if pack.author else {})})
    entries = []
    folder = args.root / 'platforms/wiiu/packs'
    for old in folder.glob('cemu-*.json'):
        old.unlink()
    for (title, titles), game in games.items():
        identities = [{'titleId': t, 'revision': None, 'revisionScope': 'unspecified-upstream'} for t in titles]
        pack_id = 'cemu-' + sha((title + '|' + ','.join(titles)).encode())[:20]
        info = write_json(folder / (pack_id + '.json'), {
            'schemaVersion': 2, 'id': pack_id, 'platform': 'wiiu', 'title': title, 'sourceUrl': f'{SOURCE}/tree/{pin}',
            'sourceName': 'Cemu community graphic packs', 'license': 'CC0-1.0', 'authors': ['Cemu graphic pack contributors'],
            'blocks': game['blocks'], 'identities': identities, 'mappingStatus': 'exact-source-identity', 'autoEnable': False,
            'guestTested': False, 'sourceRevision': pin, 'sources': game['sources'],
            'modificationNotice': 'One block per switch of the original packs, comments removed. Each patch names the versions of the game it is for.'})
        entries.append({'id': pack_id, 'title': title, 'path': f'platforms/wiiu/packs/{pack_id}.json', 'sha256': info['sha256'],
                        'sizeBytes': info['sizeBytes'], 'blockCount': len(game['blocks']), 'formats': [FORMAT],
                        'identities': identities, 'mappingStatus': 'exact-source-identity'})
    entries.sort(key=lambda entry: (entry['title'].casefold(), entry['id']))
    stats = {'files': len(entries), 'blocks': sum(e['blockCount'] for e in entries), 'mappedFiles': len(entries),
             'manualOnlyFiles': 0, 'formats': dict(Counter(f for e in entries for f in e['formats']))}
    index = args.root / 'platforms/wiiu/index.json'
    info = write_json(index, {'schemaVersion': 2, 'platform': 'wiiu', 'generatedAt': generated, 'stats': stats, 'entries': entries})
    manifest['platforms'] = [p for p in manifest['platforms'] if p['id'] != 'wiiu'] + [
        {'id': 'wiiu', 'path': 'platforms/wiiu/index.json', 'sha256': info['sha256'], 'sizeBytes': info['sizeBytes'], **stats}]
    write_json(args.root / 'platforms.json', manifest)
    pins = json.loads((args.root / 'sources-v2.json').read_text(encoding='utf-8'))
    pins['cemu'] = {'revision': pin, 'url': SOURCE, 'license': 'CC0-1.0', 'licensePath': 'LICENSES/CC0-1.0.txt'}
    write_json(args.root / 'sources-v2.json', pins)
    write_json(args.root / 'reports/wiiu.json', {'revision': pin, 'stats': stats, 'leftOut': left_out})
    print(json.dumps({'stats': stats, 'leftOut': left_out}, ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
