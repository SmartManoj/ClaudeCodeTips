"""Extract spinner tips from the Claude Code binary.

Usage: python extract_tips.py <claude-binary> [tips.json] [--debug]

Claude Code 2.1.339 and later ship their JavaScript compiled ahead of time
(a Bun "BUNAOT01" image: x86-64 machine code plus string tables), so the
binary holds no source text. For those builds this script reads the image:

1. It decodes the string-constant tables.
2. It finds the function that builds the tips array (the code that loads
   known tip ids) and reads, for each tip, the id, the cooldown and the
   number of the `content` function.
3. It follows the machine code of each `content` function and puts the text
   together from the string constants that the code joins.

Step 2 and 3 read x86-64 code, so the Linux x64 build is necessary.

Older builds embed the JavaScript bundle. For those the tips array is parsed
from the source text (a `strings` dump of the binary works too).
"""
import bisect, itertools, json, mmap, re, struct, sys

BACKSLASH = chr(92)

# ---------------------------------------------------------------------------
# Builds that embed the JavaScript source (before 2.1.339)
# ---------------------------------------------------------------------------

def scan_array_from(data, start):
    depth = 1
    i = start
    in_str = None
    esc = False
    while i < len(data) and depth > 0:
        c = data[i]
        if esc:
            esc = False
        elif in_str:
            if c == BACKSLASH:
                esc = True
            elif c == in_str:
                in_str = None
        else:
            if c in ('"', "'", '`'):
                in_str = c
            elif c == '[':
                depth += 1
            elif c == ']':
                depth -= 1
        i += 1
    return data[start:i-1]

def find_tips_array(data):
    """Find the tips array by locating a known-stable tip id and walking back
    to the enclosing `[`. Avoids relying on the minified array identifier."""
    marker = re.search(r'id:"new-user-warmup"', data)
    if not marker:
        return None
    # Walk backward from the marker to find the containing `[`
    pos = marker.start()
    depth = 0
    i = pos
    while i > 0:
        c = data[i]
        if c == ']':
            depth += 1
        elif c == '[':
            if depth == 0:
                return scan_array_from(data, i + 1)
            depth -= 1
        i -= 1
    return None

def split_objects(body):
    chunks = []
    d = 0
    buf = []
    in_s = None
    es = False
    for ch in body:
        if es:
            es = False
            buf.append(ch); continue
        if in_s:
            if ch == BACKSLASH: es = True
            elif ch == in_s: in_s = None
            buf.append(ch); continue
        if ch in ('"',"'",'`'):
            in_s = ch; buf.append(ch); continue
        if ch == '{':
            if d == 0: buf = ['{']
            else: buf.append(ch)
            d += 1
        elif ch == '}':
            d -= 1
            buf.append(ch)
            if d == 0:
                chunks.append(''.join(buf))
                buf = []
        else:
            if d > 0: buf.append(ch)
    return chunks

def decode_js_string(s):
    try:
        return bytes(s, 'utf-8').decode('unicode_escape')
    except Exception:
        return s

def extract_content(chunk):
    m = re.search(r'content\s*:\s*async[^=]*=>\s*"((?:[^"\\]|\\.)*)"', chunk)
    if m: return [decode_js_string(m.group(1))]
    m = re.search(r"content\s*:\s*async[^=]*=>\s*'((?:[^'\\]|\\.)*)'", chunk)
    if m: return [decode_js_string(m.group(1))]
    m = re.search(r'content\s*:\s*async[^=]*=>\s*`([^`]*)`', chunk)
    if m: return [decode_js_string(m.group(1))]
    m = re.search(r'content\s*:\s*async[^?]+\?\s*"((?:[^"\\]|\\.)*)"\s*:\s*"((?:[^"\\]|\\.)*)"', chunk)
    if m: return [decode_js_string(m.group(1)), decode_js_string(m.group(2))]
    cblock = chunk
    cpos = cblock.find('content:')
    if cpos >= 0:
        cblock = cblock[cpos:]
    m = re.search(r'return\s+`([^`]*)`', cblock)
    if m: return [decode_js_string(m.group(1))]
    m = re.search(r'return\s+"((?:[^"\\]|\\.)*)"', cblock)
    if m: return [decode_js_string(m.group(1))]
    m = re.search(r'\?\s*`([^`]*)`\s*:\s*`([^`]*)`', chunk)
    if m: return [decode_js_string(m.group(1)), decode_js_string(m.group(2))]
    return []

def collect_bindings(chunk):
    """Find `let X=<styler>("suggestion"|"claude",H.theme)("VAL")` style bindings.

    The styler function has varied minified names across builds ($$, qq, etc.)
    so we match any identifier (not a reserved control-flow keyword).
    """
    bindings = {}
    pattern = (
        r'(?:let|const|var)\s+([A-Za-z_$][A-Za-z_$0-9]*)\s*=\s*'
        r'[A-Za-z_$][A-Za-z_$0-9]*\(\s*"(?:suggestion|claude)"\s*,\s*[A-Za-z_$][A-Za-z_$0-9]*\.theme\s*\)'
        r'\(\s*"([^"]+)"\s*\)'
    )
    for m in re.finditer(pattern, chunk):
        bindings[m.group(1)] = m.group(2)
    return bindings

def clean_tip(s, bindings=None):
    bindings = bindings or {}
    # Resolve `${<var>}` from bindings (before other substitutions)
    def _resolve(m):
        name = m.group(1)
        return bindings.get(name, '[…]')
    s = re.sub(r'\$\{([A-Za-z_$][A-Za-z_$0-9]*)\}', _resolve, s)
    # Template-wrapped styler calls: ${<styler>("suggestion"|"claude", theme)("X")} → X
    styler_call = r'[A-Za-z_$][A-Za-z_$0-9]*\(\s*"(?:suggestion|claude)"\s*,\s*[A-Za-z_$][A-Za-z_$0-9]*\.theme\s*\)'
    s = re.sub(r'\$\{\s*' + styler_call + r'\(\s*"([^"]+)"\s*\)\s*\}', r'\1', s)
    s = re.sub(r'\$\{\s*' + styler_call + r'\(\s*`([^`]+)`\s*\)\s*\}', r'\1', s)
    # Bare styler calls: <styler>("suggestion"|"claude", theme)("X") → X
    s = re.sub(styler_call + r'\(`?([^)`]*?)`?\)', r'\1', s)
    # Link helper: ${Hp("URL","TEXT")} → TEXT
    s = re.sub(r'\$\{Hp\(\s*"[^"]*"\s*,\s*"([^"]+)"\s*\)\}', r'\1', s)
    # Variable-referenced styler: ${q("X")} or ${q('X')} or ${q(`X`)} → X
    # Handle double-quoted inner, single-quoted inner, backtick inner, and nested-quote cases.
    s = re.sub(r'''\$\{[A-Za-z_$][A-Za-z_$0-9]*\(\s*"((?:[^"\\]|\\.)*)"\s*\)\}''', r'\1', s)
    s = re.sub(r"""\$\{[A-Za-z_$][A-Za-z_$0-9]*\(\s*'((?:[^'\\]|\\.)*)'\s*\)\}""", r'\1', s)
    s = re.sub(r'\$\{[A-Za-z_$][A-Za-z_$0-9]*\(\s*`([^`]+)`\s*\)\}', r'\1', s)
    # Keyboard shortcuts: ${<PP>("chat:action","Chat","keybinding")} → keybinding
    s = re.sub(
        r'\$\{[A-Za-z_$][A-Za-z_$0-9]*\(\s*"[^"]+"\s*,\s*"[^"]*"\s*,\s*"([^"]+)"\s*\)\}',
        r'\1', s)
    # Anything else
    s = re.sub(r'\$\{[^{}]*\}', '[…]', s)
    s = s.replace(r'\\n', '\n').replace(r'\n', '\n')
    return s.strip()

# Contextual tips not stored in the tips array — they're hardcoded in the
# spinner render path and fire based on session state rather than selection.
CONTEXTUAL_TIPS = [
    {
        'id': 'clear-when-topic-switch',
        'contents': ['Use /clear to start fresh when switching topics and free up context'],
        'cooldown': None,
        'condition': 'shown after session exceeds 30 minutes',
    },
    {
        'id': 'btw-for-side-questions',
        'contents': ["Use /btw to ask a quick side question without interrupting Claude's current work"],
        'cooldown': None,
        'condition': "shown after 30 seconds if /btw hasn't been used yet",
    },
]

POST_PROCESS = {
    # ${Zq.terminal==="vscode"?"code":Zq.terminal} — IDE-family terminals
    'vscode-command-install': [('[…]', '<your editor>'), ("Install 'code' command", "Install '<your editor>' command")],
    # ${q(eYH($))} — formatted referral amount
    'guest-passes': [('earn […] of', 'earn')],
}

MANUAL_FALLBACKS = {
    'team-artifacts': '(dynamic) Summary of team artifacts available to Claude',
    'desktop-shortcut': 'Continue your session in Claude Code Desktop with /desktop',
    'remote-control': 'Control this session from the Claude mobile app · run /remote-control',
    'push-notif': 'Get pinged on your phone when long tasks finish · enable push notifications in /config',
    'frontend-design-plugin': 'Working with HTML/CSS? Install the frontend-design plugin: /plugin install frontend-design@<version>',
    'vercel-plugin': 'Working with Vercel? Install the vercel plugin: /plugin install vercel@<version>',
    'overage-credit': '<amount> in extra usage, on us · third-party apps · /extra-usage',
}

SOURCE_MARKER = b'id:"new-user-warmup"'

def source_text(mm):
    """The part of the file that holds the tips array as JavaScript source, or None."""
    pos = mm.find(SOURCE_MARKER)
    if pos == -1:
        return None
    return mm[max(0, pos - (1 << 20)): pos + (2 << 20)].decode('utf-8', errors='ignore')

def tips_from_source(data, debug=False):
    body = find_tips_array(data)
    if body is None:
        return None
    tips = []
    for ch in split_objects(body):
        id_m = re.search(r'id\s*:\s*"([^"]+)"', ch)
        cd_m = re.search(r'cooldownSessions\s*:\s*(\d+)', ch)
        contents = extract_content(ch)
        bindings = collect_bindings(ch)
        contents = [clean_tip(c, bindings) for c in contents if c and len(c.strip()) > 0]
        tid = id_m.group(1) if id_m else '?'
        if debug and any('[…]' in c for c in contents):
            print(f"\n--- UNRESOLVED: {tid} ---", file=sys.stderr)
            print(f"bindings: {bindings}", file=sys.stderr)
            print(f"raw: {ch}", file=sys.stderr)
        tips.append({
            'id': tid,
            'cooldown': int(cd_m.group(1)) if cd_m else None,
            'contents': contents,
        })
    return tips

# ---------------------------------------------------------------------------
# x86-64 instruction decoding (length, ModRM operands, immediate, written
# general registers). Checked against capstone on the 2.1.353 image.
# ---------------------------------------------------------------------------

RAX, RCX, RDX, RBX, RSP, RBP, RSI, RDI, R8, R9, R10, R11, R12, R13, R14, R15 = range(16)

_MODRM1 = set()
_IMM1 = {}
for _b in range(0, 0x40, 8):
    _MODRM1.update(range(_b, _b + 4))
    _IMM1[_b + 4] = 1
    _IMM1[_b + 5] = 'z'
_MODRM1.update([0x63, 0x69, 0x6b, 0xc0, 0xc1, 0xc6, 0xc7, 0xf6, 0xf7, 0xfe, 0xff])
_MODRM1.update(range(0x80, 0x90))
_MODRM1.update(range(0xd0, 0xd4))
_MODRM1.update(range(0xd8, 0xe0))
_IMM1.update({0x68: 'z', 0x69: 'z', 0x6a: 1, 0x6b: 1, 0x80: 1, 0x81: 'z', 0x83: 1, 0xa8: 1, 0xa9: 'z',
              0xc0: 1, 0xc1: 1, 0xc2: 2, 0xc6: 1, 0xc7: 'z', 0xc8: 3, 0xcd: 1, 0xe8: 4, 0xe9: 4, 0xeb: 1})
for _o in list(range(0x70, 0x80)) + list(range(0xb0, 0xb8)) + list(range(0xe0, 0xe8)):
    _IMM1[_o] = 1
for _o in range(0xa0, 0xa4):
    _IMM1[_o] = 8
_BAD1 = {0x06, 0x07, 0x0e, 0x16, 0x17, 0x1e, 0x1f, 0x27, 0x2f, 0x37, 0x3f, 0x60, 0x61, 0x62, 0x82, 0x9a,
         0xd4, 0xd5, 0xd6, 0xea}
_NOMODRM2 = {0x05, 0x06, 0x07, 0x08, 0x09, 0x0b, 0x30, 0x31, 0x32, 0x33, 0x34, 0x35, 0x77, 0xa0, 0xa1, 0xa2,
             0xa8, 0xa9, 0xaa} | set(range(0x80, 0x90)) | set(range(0xc8, 0xd0))
_IMM2 = {0x70: 1, 0x71: 1, 0x72: 1, 0x73: 1, 0xa4: 1, 0xac: 1, 0xba: 1, 0xc2: 1, 0xc4: 1, 0xc5: 1, 0xc6: 1}
for _o in range(0x80, 0x90):
    _IMM2[_o] = 4
# two-byte opcodes that write the ModRM `reg` register / the ModRM `rm` register
_REGDST2 = set(range(0x40, 0x50)) | {0xaf, 0xb6, 0xb7, 0xbe, 0xbf, 0xbc, 0xbd, 0xb8, 0x2c, 0x2d, 0x50, 0xd7}
_RMDST2 = set(range(0x90, 0xa0)) | {0xab, 0xb3, 0xbb, 0xb0, 0xb1, 0xc0, 0xc1, 0x7e, 0xa4, 0xa5, 0xac, 0xad}
_COMPARE1 = {0x38, 0x39, 0x3a, 0x3b, 0x3c, 0x3d, 0x84, 0x85, 0xa8, 0xa9}
VEX = 0x1000000


class Ins:
    """One decoded instruction.

    op      opcode: one byte, 0x0f00|byte, 0x0f3800|byte or 0x0f3a00|byte (VEX-coded: | VEX)
    reg     ModRM `reg` register number, or None
    rm      ModRM `rm` register number when the operand is a register, else None
    mem     (base, index, scale, displacement, rip_relative) when the operand is memory
    imm     immediate value or relative jump distance (signed), or None
    w       True with REX.W (64-bit operand)
    writes  general registers that the instruction writes
    """
    __slots__ = ('len', 'op', 'reg', 'rm', 'mem', 'imm', 'w', 'writes')


def decode(b, p):
    """Decode the instruction at b[p]. Returns None when it is not understood."""
    start = p
    try:
        opsize16 = False
        rep = 0
        c = b[p]
        while c in (0x66, 0xf2, 0xf3, 0x2e, 0x36, 0x3e, 0x26, 0x64, 0x65, 0xf0, 0x67):
            if c == 0x66:
                opsize16 = True
            elif c in (0xf2, 0xf3):
                rep = c
            p += 1
            c = b[p]
        rex = 0
        if 0x40 <= c <= 0x4f:
            rex = c
            p += 1
            c = b[p]
        ins = Ins()
        ins.reg = ins.rm = ins.mem = ins.imm = None
        ins.w = bool(rex & 8)
        vex = False
        if c in (0xc4, 0xc5):
            vex = True
            if c == 0xc5:
                rex = 0 if b[p + 1] & 0x80 else 4
                vmap = 1
                p += 2
            else:
                b1 = b[p + 1]
                rex = (0 if b1 & 0x80 else 4) | (0 if b1 & 0x40 else 2) | (0 if b1 & 0x20 else 1)
                vmap = b1 & 0x1f
                p += 3
            op = b[p]
            p += 1
            if vmap == 1:
                opid = 0x0f00 | op
                has_modrm = op != 0x77
                imm = _IMM2.get(op, 0) if op < 0x80 else 0
            elif vmap == 2:
                opid = 0x0f3800 | op
                has_modrm = True
                imm = 0
            elif vmap == 3:
                opid = 0x0f3a00 | op
                has_modrm = True
                imm = 1
            else:
                return None
        else:
            op = c
            p += 1
            if op == 0x0f:
                op = b[p]
                p += 1
                if op == 0x38:
                    op = b[p]
                    p += 1
                    opid = 0x0f3800 | op
                    has_modrm = True
                    imm = 0
                elif op == 0x3a:
                    op = b[p]
                    p += 1
                    opid = 0x0f3a00 | op
                    has_modrm = True
                    imm = 1
                else:
                    opid = 0x0f00 | op
                    has_modrm = op not in _NOMODRM2
                    imm = _IMM2.get(op, 0)
            else:
                if op in _BAD1:
                    return None
                opid = op
                has_modrm = op in _MODRM1
                imm = _IMM1.get(op, 0)
                if 0xb8 <= op <= 0xbf:
                    imm = 8 if rex & 8 else 'z'
        if has_modrm:
            m = b[p]
            p += 1
            mod = m >> 6
            ins.reg = ((m >> 3) & 7) | ((rex & 4) << 1)
            rm = m & 7
            if mod == 3:
                ins.rm = rm | ((rex & 1) << 3)
            else:
                base = index = None
                scale = 1
                disp = 0
                rip = False
                if rm == 4:
                    sib = b[p]
                    p += 1
                    scale = 1 << (sib >> 6)
                    idx = ((sib >> 3) & 7) | ((rex & 2) << 2)
                    index = None if idx == 4 else idx
                    if sib & 7 == 5 and mod == 0:
                        disp = struct.unpack_from('<i', b, p)[0]
                        p += 4
                    else:
                        base = (sib & 7) | ((rex & 1) << 3)
                elif rm == 5 and mod == 0:
                    rip = True
                    disp = struct.unpack_from('<i', b, p)[0]
                    p += 4
                else:
                    base = rm | ((rex & 1) << 3)
                if mod == 1:
                    disp = b[p] - 256 if b[p] > 127 else b[p]
                    p += 1
                elif mod == 2:
                    disp = struct.unpack_from('<i', b, p)[0]
                    p += 4
                ins.mem = (base, index, scale, disp, rip)
            if opid == 0xf6 and (ins.reg & 7) < 2:
                imm = 1
            elif opid == 0xf7 and (ins.reg & 7) < 2:
                imm = 'z'
        if imm == 'z':
            imm = 2 if opsize16 else 4
        if imm == 1:
            ins.imm = b[p] - 256 if b[p] > 127 else b[p]
        elif imm == 2:
            ins.imm = struct.unpack_from('<h', b, p)[0]
        elif imm == 4:
            ins.imm = struct.unpack_from('<i', b, p)[0]
        elif imm == 8:
            ins.imm = struct.unpack_from('<q', b, p)[0]
        elif imm:
            ins.imm = 0
        p += imm
        rm_reg = (ins.rm,) if ins.rm is not None else ()
        low = (opid & 7) | ((rex & 1) << 3)
        writes = ()
        if vex:
            if opid in (0x0f38f2, 0x0f38f5, 0x0f38f6, 0x0f38f7, 0x0f2c, 0x0f2d, 0x0f50, 0x0fd7):
                writes = (ins.reg,)
            elif opid == 0x0f7e and not rep:
                writes = rm_reg
            opid |= VEX
        elif opid < 0x100:
            if opid < 0x38:
                writes = rm_reg if opid & 7 < 2 else (ins.reg,) if opid & 7 < 4 else (RAX,)
            elif opid in (0x63, 0x69, 0x6b, 0x8a, 0x8b, 0x8d):
                writes = (ins.reg,)
            elif opid in (0x88, 0x89, 0x8f, 0xc0, 0xc1, 0xc6, 0xc7, 0xd0, 0xd1, 0xd2, 0xd3):
                writes = rm_reg
            elif opid in (0x80, 0x81, 0x83):
                writes = rm_reg if ins.reg & 7 != 7 else ()
            elif opid in (0x86, 0x87):
                writes = (ins.reg,) + rm_reg
            elif 0x58 <= opid <= 0x5f or 0xb0 <= opid <= 0xbf:
                writes = (low,)
            elif 0x90 <= opid <= 0x97:
                writes = (RAX, low) if low else ()
            elif opid == 0x98:
                writes = (RAX,)
            elif opid == 0x99:
                writes = (RDX,)
            elif opid == 0xc9:
                writes = (RBP,)
            elif opid in (0xf6, 0xf7):
                k = ins.reg & 7
                writes = rm_reg if k in (2, 3) else (RAX, RDX) if k >= 4 else ()
            elif opid in (0xfe, 0xff):
                writes = rm_reg if ins.reg & 7 < 2 else ()
        elif opid >> 8 == 0x0f:
            lo = opid & 0xff
            if lo in _REGDST2:
                writes = (ins.reg,) if lo not in (0x2c, 0x2d) or rep else ()
            elif lo in _RMDST2:
                writes = () if lo == 0x7e and rep == 0xf3 else rm_reg
                if lo in (0xb0, 0xb1):
                    writes += (RAX,)
                elif lo in (0xc0, 0xc1):
                    writes += (ins.reg,)
            elif 0xc8 <= lo <= 0xcf:
                writes = (low,)
            elif lo == 0xa2:
                writes = (RAX, RBX, RCX, RDX)
            elif lo == 0x31:
                writes = (RAX, RDX)
        elif opid in (0x0f3a14, 0x0f3a15, 0x0f3a16, 0x0f3a17):
            writes = rm_reg
        elif opid == 0x0f38f0 and ins.mem is not None:
            writes = (ins.reg,)
        ins.op = opid
        ins.len = p - start
        ins.writes = writes
        return ins
    except (IndexError, struct.error):
        return None


def is_jcc(op):
    return 0x70 <= op <= 0x7f or 0x0f80 <= op <= 0x0f8f


def is_compare(ins):
    op = ins.op
    return (op in _COMPARE1 or (op in (0x80, 0x81, 0x83) and ins.reg & 7 == 7)
            or (op in (0xf6, 0xf7) and ins.reg & 7 < 2))

# ---------------------------------------------------------------------------
# The ahead-of-time image
# ---------------------------------------------------------------------------

AOT_MAGIC = b'BUNAOT01'
# Section numbers of image format 6
SEC_FUNCTIONS, SEC_LONG_STRINGS, SEC_TEXT, SEC_STRING_CONSTANTS, SEC_STRING_HEADERS = 6, 12, 13, 15, 17


class AotError(Exception):
    pass


class AotImage:
    """The Bun ahead-of-time image in the executable: header, sections, strings, code."""

    def __init__(self, mm, base):
        self.mm = mm
        self.base = base
        self.size, self.code_off, self.code_size, self.address = struct.unpack_from('<4Q', mm, base + 0x20)
        self.format = struct.unpack_from('<I', mm, base + 0x48)[0]
        count = 28 if self.format >= 6 else 27
        self.sections = [struct.unpack_from('<II', mm, base + 0x70 + 8 * k) for k in range(count)]
        self.code_fo = base + self.code_off

    @classmethod
    def find(cls, mm):
        """The magic also occurs in the runtime's own code, so check the header fields."""
        i = mm.find(AOT_MAGIC)
        while i != -1:
            if i + 0x250 <= len(mm):
                size, code_off, code_size = struct.unpack_from('<3Q', mm, i + 0x20)
                if (size and size % 0x1000 == 0 and i + size <= len(mm) and code_off % 0x1000 == 0
                        and code_size and code_off + code_size <= size):
                    img = cls(mm, i)
                    if all(off + length <= size for off, length in img.sections):
                        return img
            i = mm.find(AOT_MAGIC, i + 1)
        return None

    def section(self, k):
        off, length = self.sections[k]
        return self.base + off, length

    def words(self, k):
        off, length = self.section(k)
        return struct.unpack_from(f'<{length // 4}I', self.mm, off)


class Strings:
    """The string constants, by the index that the code uses.

    Index < `packed`: one word, (offset in Text << 7) | length, 8-bit characters.
    Index >= `packed`: flags << 24 | number. Flag 0x10 = has text, 0x01 = 16-bit
    characters, 0x08 = `number` is an entry of LongStrings, else of StringHeaders.
    """

    def __init__(self, img):
        self.img = img
        self.mm = img.mm
        self.text_o, self.text_s = img.section(SEC_TEXT)
        self.words = img.words(SEC_STRING_CONSTANTS)
        self.long_words = img.words(SEC_LONG_STRINGS)
        self.hdr_o, hdr_s = img.section(SEC_STRING_HEADERS)
        self.fixed = img.address != 0          # image linked at a fixed address: full string headers
        self.hdr_n = hdr_s // (24 if self.fixed else 8)
        self.text_va = img.address + img.sections[SEC_TEXT][0]
        self.packed = self._packed_count()
        self.count = self.packed
        limit = len(self.words) - self.packed  # the section ends with one hash word for each packed constant
        while self.count < limit and self._is_string_word(self.words[self.count]):
            self.count += 1
        self._packed_index = None

    def _is_string_word(self, w):
        flags, num = w >> 24, w & 0xffffff
        return bool(flags & 0x10) and num < (len(self.long_words) if flags & 0x08 else self.hdr_n)

    def _packed_count(self):
        run = 0
        for i, w in enumerate(self.words):
            if self._is_string_word(w):
                run += 1
                if run == 64:
                    return i - 63
            else:
                run = 0
        raise AotError('the string-constant table has an unknown layout')

    def _text(self, off, length, wide=False):
        size = length * 2 if wide else length
        if off < 0 or off + size > self.text_s:
            return None
        b = self.mm[self.text_o + off: self.text_o + off + size]
        return b.decode('utf-16-le', 'replace') if wide else b.decode('latin-1')

    def get(self, i):
        if not 0 <= i < self.count:
            return None
        w = self.words[i]
        if i < self.packed:
            return self._text(w >> 7, w & 0x7f)
        flags, num = w >> 24, w & 0xffffff
        wide = bool(flags & 0x01)
        if flags & 0x08:
            w0 = self.long_words[num]
            if w0 & 0xff:
                return self._text(w0 >> 8, w0 & 0xff, wide)
            if num + 2 >= len(self.long_words):
                return None
            return self._text(self.long_words[num + 1], self.long_words[num + 2], wide)
        if self.fixed:
            _refs, length, chars, _hash, _pad = struct.unpack_from('<IIQII', self.mm, self.hdr_o + num * 24)
            return self._text(chars - self.text_va, length, wide)
        packed, _hash = struct.unpack_from('<II', self.mm, self.hdr_o + num * 8)
        return self._text(packed >> 8, packed & 0xff, wide) if packed & 0xff else None

    def find(self, texts):
        """-> {text: [constant indexes with that text]}"""
        out = {t: [] for t in texts}
        if self._packed_index is None:
            self._packed_index = {w: i for i, w in enumerate(self.words[:self.packed])}
        end = self.text_o + self.text_s
        for t in texts:
            b = t.encode('latin-1', 'ignore')
            if not b or len(b) > 0x7f:
                continue
            pos = self.mm.find(b, self.text_o, end)
            while pos != -1:
                i = self._packed_index.get(((pos - self.text_o) << 7) | len(b))
                if i is not None:
                    out[t].append(i)
                pos = self.mm.find(b, pos + 1, end)
        for i in range(self.packed, self.count):
            s = self.get(i)
            if s in out:
                out[s].append(i)
        return out

    def has_text(self, text):
        return self.mm.find(text.encode('utf-8'), self.text_o, self.text_o + self.text_s) != -1


CONCAT_HEAD = bytes.fromhex('4c8b500841f6c201')        # mov r10, [rax+8]; test r10b, 1
CONCAT_RDX = bytes.fromhex('4c8b4a08')                 # mov r9, [rdx+8]
CONCAT_RCX = re.compile(rb'[\x48\x4c]\x8b[\x41\x49\x51\x59\x71\x79]\x08')    # mov reg, [rcx+8]
ARRAY_OF_2 = bytes.fromhex('49bb0200000003000000')     # movabs r11, {length 2, capacity 3}


class Code:
    """The machine code of the image: function table and helper-routine classification."""

    def __init__(self, img):
        self.mm = img.mm
        self.base = img.code_fo
        self.size = img.code_size
        # 8-byte records: code offset, flags. The record number is the function number.
        self.fn_off = img.words(SEC_FUNCTIONS)[0::2]
        self.entries = sorted(set(self.fn_off))
        # The runtime's helper routines come first; the compiled JavaScript functions follow.
        self.js_start = self.entries[0]
        for i in range(len(self.entries) - 16):
            if self.entries[i + 16] - self.entries[i] < 0x10000:
                self.js_start = self.entries[i]
                break
        self._info = {}
        self._ins = {}

    def bytes(self, a, n):
        a = max(a, 0)
        return self.mm[self.base + a: self.base + min(a + n, self.size)]

    def ins(self, pc):
        ins = self._ins.get(pc)
        if ins is None and 0 <= pc < self.size:
            ins = self._ins[pc] = decode(self.mm, self.base + pc)
        return ins

    def next_entry(self, off):
        k = bisect.bisect_right(self.entries, off)
        return self.entries[k] if k < len(self.entries) else self.size

    def fn_range(self, off):
        k = bisect.bisect_right(self.entries, off) - 1
        return self.entries[max(k, 0)], self.next_entry(off)

    def analyze(self, t):
        """Classify a call target.

        ('js',)                               a compiled JavaScript function
        ('const', loads, stores, tail, n)     turns constant indexes in registers into strings:
                                              loads (index reg, result reg), stores (index reg,
                                              base reg, offset); then jumps to `tail`, or joins
                                              n strings itself (tail 'inline'), or returns (None)
        ('concat', n)                         joins the strings in rax, rdx (and rcx) into rax
        ('array',)                            makes the array [rsi, rdx] in rax
        ('closure', index reg, result reg)    makes a function object from a function number
        ('thunk', written regs, keeps rax)    any other runtime helper
        """
        info = self._info.get(t)
        if info is None:
            info = self._info[t] = self._analyze(t, 0)
        return info

    def _analyze(self, t, depth):
        if not 0 <= t < self.size:
            return ('thunk', frozenset(), False)
        if t >= self.js_start:
            return ('js',)
        head = self.bytes(t, 0x180)
        if head[:8] == CONCAT_HEAD and CONCAT_RDX in head[:64]:
            return ('concat', 3 if CONCAT_RCX.search(head) else 2)
        if ARRAY_OF_2 in head[:64]:
            return ('array',)
        seq = []
        p = 0
        while len(seq) < 28:
            ins = decode(head, p)
            if ins is None:
                break
            seq.append((p, ins))
            p += ins.len
            if ins.op in (0xc3, 0xe9, 0xeb, 0xe8) or (ins.op == 0xff and ins.reg & 7 in (2, 3, 4, 5)):
                break
        # closure maker: mov r10, [r13+x]; mov DST, [r10+0x18]; ...; mov r10, [r10 + IDX*8]
        if len(seq) > 2:
            a, b = seq[0][1], seq[1][1]
            if (a.op == 0x8b and a.reg == R10 and a.mem and a.mem[0] == R13 and a.mem[1] is None
                    and b.op == 0x8b and b.mem and b.mem[0] == R10 and b.mem[1] is None):
                for _, c in seq[2:9]:
                    if c.op == 0x8b and c.reg == R10 and c.mem and c.mem[0] == R10 and c.mem[2] == 8 \
                            and c.mem[1] is not None:
                        return ('closure', c.mem[1], b.reg)
        loads, stores, writes = [], [], set()
        alias, table, cell = {}, {}, {}        # register -> the register that came in with the index
        held = end = None
        other = 0
        joins = third = False
        for p, ins in seq:
            op, mem = ins.op, ins.mem
            if op in (0x89, 0x8b) and mem is None and not cell and not loads:
                dst, src = (ins.rm, ins.reg) if op == 0x89 else (ins.reg, ins.rm)
                alias[dst] = alias.get(src, src)               # mov COPY, IDX
                writes.add(dst)
                other += 1
            elif op == 0x8d and mem and mem[0] == R13 and mem[1] is not None and mem[2] == 4 and not mem[3]:
                table[ins.reg] = alias.get(mem[1], mem[1])     # lea T, [r13 + IDX*4]
            elif op == 0x8b and mem and mem[0] == R13 and mem[1] is not None and mem[2] == 4:
                cell[ins.reg] = alias.get(mem[1], mem[1])      # mov C, [r13 + IDX*4 + table]
            elif op == 0x8b and mem and mem[1] is None and mem[0] in table:
                cell[ins.reg] = table[mem[0]]                  # mov C, [T + table]
            elif op == 0x8d and mem and mem[0] == R14 and mem[1] in cell and mem[2] == 8:
                idx = cell.pop(mem[1])                         # lea DST, [r14 + C*8]
                if ins.reg == R11:
                    held = idx                                 # kept in the scratch register: a store follows
                else:
                    loads.append((idx, ins.reg))
            elif op == 0x89 and mem and ins.reg == R11 and held is not None and mem[0] is not None \
                    and mem[1] is None:
                stores.append((held, mem[0], mem[3]))          # mov [BASE + offset], r11
                held = None
            elif op == 0xc3:
                end = 'ret'
            elif op in (0xe9, 0xeb):
                end = t + p + ins.len + ins.imm
            elif op == 0xe8 or (op == 0xff and ins.reg & 7 in (2, 3, 4, 5)):
                end = 'other'
            elif is_jcc(op) or is_compare(ins):
                pass
            else:
                other += 1
                writes.update(ins.writes)
                if op == 0x8b and mem and mem[1] is None and mem[3] == 8:
                    joins = joins or mem[0] in (RAX, RDX)      # reads a string's contents
                    third = third or mem[0] == RCX
        if loads or stores:
            n = 3 if third or RCX in [dst for _, dst in loads] else 2
            if isinstance(end, int):
                tail = end
            elif other and joins:
                tail = 'inline'
            else:
                tail = None
            return ('const', tuple(loads), tuple(stores), tail, n)
        if isinstance(end, int) and other == 0 and depth < 3:
            return self._analyze(end, depth + 1)               # a type check, then a jump
        return ('thunk', frozenset(writes), end == 'ret' and RAX not in writes)

    def events(self, a, b):
        """Find `mov reg32, imm32` + `call helper` pairs between code offsets a and b, where the
        helper takes a constant index or a function number in that register.
        -> [(position of the mov, 'const' | 'closure', imm, return address, helper)]"""
        a = max(a, 0)
        buf = self.bytes(a, b - a)
        out = []
        c = buf.find(b'\xe8')
        while c != -1 and c + 5 <= len(buf):
            target = a + c + 5 + struct.unpack_from('<i', buf, c + 1)[0]
            info = self.analyze(target)
            reg = None
            if info[0] == 'closure':
                reg = info[1]
            elif info[0] == 'const':
                reg = (info[1] or info[2])[0][0]
            if reg is not None:
                for gap in range(11):
                    m = c - gap - 5
                    if m < 0:
                        break
                    if 0xb8 <= buf[m] <= 0xbf:
                        r = buf[m] - 0xb8
                        if r == reg or (m and buf[m - 1] == 0x41 and r + 8 == reg):
                            out.append((a + m, info[0], struct.unpack_from('<I', buf, m + 1)[0], a + c + 5,
                                        target))
                            break
            c = buf.find(b'\xe8', c + 1)
        return out

# ---------------------------------------------------------------------------
# Following the code
#
# A value is None (not known) or a tuple:
#   ('imm', n)            a 32-bit immediate (a constant index or function number)
#   ('s', text, pc)       a string constant, and the code offset that loaded it
#   ('cat', parts)        strings joined
#   ('arr', items)        an array
#   ('obj', ((off, v),))  an object with string properties
#   ('fn', n)             a function object
#   ('call', target, (rdi, rsi, rdx, rcx), pc)   the result of a JavaScript function
#   ('pool', code offset) a value from the constant pool
#   ('r13', offset)       a value at [r13 + offset]: a runtime constant or a module variable
#   ('raw', bits)         a small immediate value: 2 = null, 0xa = undefined, 6/7 = false/true
# ---------------------------------------------------------------------------

CALLER_SAVED = (RAX, RCX, RDX, RSI, RDI, R8, R9, R10, R11)
# Runtime constants (r13-relative), as seen in 2.1.353
INT_SLOTS = {0x60: 0, 0x68: 2, -0x70: 1}       # the integers 0, 2 and 1
EMPTY_STRING_SLOT = -8                         # ""
SMALL_STRINGS_SLOT = 0x58                      # table of the one-character strings, 8 bytes each


def unknowns(v):
    """How many parts of a value are not known text."""
    if v is None:
        return 1
    if v[0] in ('cat', 'arr'):
        return sum(unknowns(p) for p in v[1])
    if v[0] == 'obj':
        return sum(unknowns(p) for _, p in v[1])
    return 0 if v[0] in ('s', 'r13') else 1


class Machine:
    def __init__(self, img, strings, code):
        self.img = img
        self.strings = strings
        self.code = code
        self._results = {}
        self._globals = {}
        self._consts = {}

    def const(self, v, pc):
        if v is not None and v[0] == 'imm':
            s = self.strings.get(v[1])
            if s is not None:
                return ('s', s, pc)
        return None

    def global_value(self, disp):
        """The value of the module variable at [r13 + disp], when the program has one place
        that sets it and that place makes a string (`const NAME = "..."`), else None."""
        if disp in self._globals:
            return self._globals[disp]
        self._globals[disp] = None
        code = self.code
        stores = []
        if not -0x80 <= disp < 0x80:
            needle = struct.pack('<i', disp)
            pos = code.mm.find(needle, code.base + 3, code.base + code.size)
            while pos != -1 and len(stores) < 2:
                ins = decode(code.mm, pos - 3)             # REX, opcode, ModRM, then the displacement
                if ins is not None and ins.op in (0x88, 0x89, 0xc6, 0xc7) and ins.mem and ins.mem[0] == R13 \
                        and ins.mem[1] is None and ins.mem[3] == disp:
                    stores.append((pos - 3 - code.base, ins))
                pos = code.mm.find(needle, pos + 1, code.base + code.size)
        if len(stores) == 1 and stores[0][1].op == 0x89:
            off, ins = stores[0]
            # Start at a known instruction boundary a short distance before the store.
            sync = [ev[0] for ev in code.events(off - 96, off)]
            if sync:
                values = [v for v in self.explore(min(sync), min(sync), off + 1, stop=off, reg=ins.reg)
                          if v is not None and v[0] in ('s', 'cat')]
                if values:
                    self._globals[disp] = min(values, key=unknowns)
        return self._globals[disp]

    def number(self, v):
        """The integer that a pool or runtime constant holds, or None."""
        if v is None:
            return None
        if v[0] == 'r13':
            return INT_SLOTS.get(v[1])
        if v[0] == 'pool' and 0 <= v[1] <= self.code.size - 8:
            q = struct.unpack_from('<Q', self.code.mm, self.code.base + v[1])[0]
            if q >> 48 == 0xfffe:                              # a boxed 32-bit integer
                n = q & 0xffffffff
                return n - (1 << 32) if n >> 31 else n
        return None

    def concat(self, regs, n):
        regs[RAX] = ('cat', (regs[RAX], regs[RDX]) + ((regs[RCX],) if n == 3 else ()))
        for r in (RDI, R8, R9, R10, R11):
            regs[r] = None

    @staticmethod
    def set_prop(regs, slots, base, off, v):
        """Note `object.property = v` for the object that register `base` points to."""
        old = regs[base]
        if old is not None and old[0] != 'obj':
            return
        props = dict(old[1]) if old is not None else {}
        props[off] = v
        new = ('obj', tuple(sorted(props.items(), key=lambda kv: kv[0])))
        if old is not None:                                    # other copies of the same pointer
            for r in range(16):
                if regs[r] == old:
                    regs[r] = new
            for k, held in slots.items():
                if held == old:
                    slots[k] = new
        regs[base] = new

    def call(self, regs, t, stores=None, pc=0, slots=None):
        info = self.code.analyze(t)
        kind = info[0]
        if kind == 'const':
            _, loads, st, tail, n = info
            for idx, dst in loads:
                regs[dst] = self.const(regs[idx], pc)
            for idx, base, off in st:
                v = self.const(regs[idx], pc)
                if stores is not None:
                    stores.append((base, off, v))
                self.set_prop(regs, slots or {}, base, off, v)
            regs[R11] = None
            if tail == 'inline':
                self.concat(regs, n)
            elif tail is not None:
                self.call(regs, tail, stores, pc, slots)
        elif kind == 'concat':
            self.concat(regs, info[1])
        elif kind == 'array':
            regs[RAX] = ('arr', (regs[RSI], regs[RDX]))
        elif kind == 'closure':
            v = regs[info[1]]
            regs[info[2]] = ('fn', v[1]) if v is not None and v[0] == 'imm' else None
            regs[R10] = regs[R12] = None
        elif kind == 'thunk':
            for r in info[1]:
                regs[r] = None
            if not info[2]:
                regs[RAX] = None
        else:
            regs[RAX] = ('call', t, (regs[RDI], regs[RSI], regs[RDX], regs[RCX]), pc)
            for r in CALLER_SAVED[1:]:
                regs[r] = None

    def step(self, regs, slots, ins, pc, stores=None):
        """Apply one instruction that is not a jump or a return."""
        op, mem = ins.op, ins.mem
        if 0xb8 <= op <= 0xbf:
            regs[ins.writes[0]] = None if ins.w else ('imm', ins.imm & 0xffffffff)
        elif op == 0x8b:
            if mem is None:
                regs[ins.reg] = regs[ins.rm]
            elif mem[4]:
                regs[ins.reg] = ('pool', pc + ins.len + mem[3])
            elif mem[1] is None and mem[0] in (RSP, RBP):
                regs[ins.reg] = slots.get((mem[0], mem[3]))
            elif mem[1] is None and mem[0] == R13:
                regs[ins.reg] = ('r13', mem[3])
            else:
                table = regs[mem[0]] if mem[0] is not None and mem[1] is None else None
                if table == ('r13', SMALL_STRINGS_SLOT) and mem[3] % 8 == 0 and 0 <= mem[3] < 0x800:
                    regs[ins.reg] = ('s', chr(mem[3] // 8), pc)
                else:
                    regs[ins.reg] = None
        elif op == 0x8d and mem and mem[0] == R14 and mem[1] is None and mem[3] in (2, 6, 7, 0xa):
            regs[ins.reg] = ('raw', mem[3])                    # lea reg, [r14 + small value]
        elif op == 0x89 or op == 0xc7:
            v = regs[ins.reg] if op == 0x89 else ('raw', ins.imm)
            if mem is None:
                regs[ins.rm] = v if op == 0x89 else None
            elif mem[1] is None and mem[0] in (RSP, RBP):
                slots[(mem[0], mem[3])] = v if op == 0x89 else None
            elif mem[1] is None and mem[0] not in (None, R13, R14):
                if stores is not None:
                    stores.append((mem[0], mem[3], v))
                held = regs[mem[0]]
                if 0x10 <= mem[3] < 0x80 and (held is not None or v is not None and v[0] in ('s', 'cat', 'call', 'arr')):
                    self.set_prop(regs, slots, mem[0], mem[3], v)
        elif op == 0x87 and mem is None:
            regs[ins.reg], regs[ins.rm] = regs[ins.rm], regs[ins.reg]
        elif 0x90 < op <= 0x97 or (op == 0x90 and ins.writes):
            r = ins.writes[1]
            regs[RAX], regs[r] = regs[r], regs[RAX]
        elif op == 0xe8:
            self.call(regs, pc + ins.len + ins.imm, stores, pc, slots)
        elif op == 0xff and ins.reg & 7 in (2, 3):
            for r in CALLER_SAVED:
                regs[r] = None
        else:
            for r in ins.writes:
                regs[r] = None

    def consts_in(self, entry, depth=0):
        """-> the string constants that the function at `entry` loads (also after a tail call)."""
        if entry in self._consts:
            return self._consts[entry]
        out = self._consts[entry] = set()
        code = self.code
        lo, hi = entry, min(code.next_entry(entry), entry + 0x2000)
        seen = set()
        work = [entry]
        while work and len(seen) < 4000:
            pc = work.pop()
            imm = None
            while lo <= pc < hi and pc not in seen:
                seen.add(pc)
                ins = code.ins(pc)
                if ins is None:
                    break
                op = ins.op
                nxt = pc + ins.len
                if op in (0xe8, 0xe9, 0xeb):
                    t = nxt + ins.imm
                    if op != 0xe8 and lo <= t < hi:
                        pc = t
                        continue
                    info = code.analyze(t)
                    if info[0] == 'const' and imm is not None and self.strings.get(imm) is not None:
                        out.add(self.strings.get(imm))
                    elif info[0] == 'js' and op != 0xe8 and depth < 2:
                        out |= self.consts_in(t, depth + 1)
                    if op != 0xe8:
                        break
                elif is_jcc(op):
                    if lo <= nxt + ins.imm < hi:
                        work.append(nxt + ins.imm)
                elif op in (0xc3, 0xc2, 0xf4, 0xcc, 0x0f0b) or (op == 0xff and ins.reg & 7 in (4, 5)):
                    break
                elif 0xb8 <= op <= 0xbf and not ins.w:
                    imm = ins.imm & 0xffffffff
                pc = nxt
        return out

    def body_of(self, entry):
        """An async function starts with a small wrapper that calls the real body."""
        pc = entry
        for _ in range(12):
            ins = self.code.ins(pc)
            if ins is None or ins.op in (0xc3, 0xe9, 0xeb) or is_jcc(ins.op):
                break
            pc += ins.len
            if ins.op == 0xe8:
                t = pc + ins.imm
                return t if pc <= t < pc + 160 else entry
        return entry

    def results(self, entry):
        """-> the values that the function at code offset `entry` can return."""
        if entry not in self._results:
            self._results[entry] = []                          # recursion guard
            self._results[entry] = self.explore(entry, entry, min(self.code.next_entry(entry), entry + 0x4000))
        return self._results[entry]

    def explore(self, entry, lo, hi, stop=None, reg=RAX, max_paths=96, max_steps=40000):
        """Follow every path from `entry` through the code between `lo` and `hi`.
        -> the values of rax at each return; or, with `stop`, the values of `reg` on arrival there."""
        code = self.code
        out = []
        seen = set()
        work = [(entry, [None] * 16, {})]
        steps = 0
        while work and len(out) < max_paths and steps < max_steps:
            pc, regs, slots = work.pop()
            key = (pc, tuple(regs), tuple(sorted(slots.items())))
            if key in seen:
                continue
            seen.add(key)
            stack_check = False
            for _ in range(2500):
                if pc == stop:
                    out.append(regs[reg])
                    break
                if not lo <= pc < hi:
                    break
                ins = code.ins(pc)
                if ins is None:
                    break
                steps += 1
                op = ins.op
                nxt = pc + ins.len
                if op in (0xc3, 0xc2):
                    if stop is None:
                        out.append(regs[RAX])
                    break
                if op in (0xe9, 0xeb):
                    t = nxt + ins.imm
                    if lo <= t < hi:
                        pc = t
                        continue
                    if stop is None:
                        if code.analyze(t)[0] != 'thunk':      # a tail call
                            self.call(regs, t, None, pc, slots)
                        out.append(regs[RAX])                  # else: a return helper
                    break
                if is_jcc(op):
                    t = nxt + ins.imm
                    if not stack_check and lo <= t < hi:       # the stack-overflow path never returns
                        work.append((t, regs[:], dict(slots)))
                    stack_check = False
                    pc = nxt
                    continue
                if op in (0xf4, 0xcc, 0x0f0b) or (op == 0xff and ins.reg & 7 in (4, 5)):
                    break
                stack_check = op == 0x3b and ins.reg == RSP and ins.mem is not None and ins.mem[0] == R13
                self.step(regs, slots, ins, pc)
                pc = nxt
        return out

# ---------------------------------------------------------------------------
# From values to text
# ---------------------------------------------------------------------------

UNKNOWN = '[…]'
KEY_OPEN, KEY_CLOSE = '\x01', '\x02'
ACTION = re.compile(r'[a-z][A-Za-z]*:[A-Za-z]+')
# Default keys of the keybinding actions that tips name (see /keybindings).
KEY_DISPLAY = {
    'chat:submit': 'enter',
    'chat:cycleMode': 'shift+tab',
    'chat:imagePaste': 'ctrl+v',
}
# The shortcut hint function joins key and description with one of these string constants.
HINT_WORDS = {'to', 'to ', ' to '}
# The names that the app shows for keys (its key display function, 2.1.353).
KEY_NAMES = {'escape': 'esc', 'up': '↑', 'down': '↓', 'left': '←', 'right': '→'}


def key_name(text):
    """'shift+up' -> 'shift+↑' """
    if not re.fullmatch(r'[a-z0-9]+(?:[+ ][a-z0-9]+)*', text):
        return text
    return re.sub(r'[a-z0-9]+', lambda m: KEY_NAMES.get(m.group(), m.group()), text)


def product(lists, sep, limit=24):
    return [sep.join(c) for c in itertools.islice(itertools.product(*lists), limit)]


class Renderer:
    """Turns the values that a `content` function returns into text.

    The helper functions that the tips call are recognized by their arguments:
      style(text, color, theme, 'foreground')   -> text
      link(url, label)                          -> label
      withDocsLink(tip id, text)                -> text
      shortcutHint(key, 'do something')         -> "key to do something" (its code holds "to")
      shortcutHint('chat:action', ...)          -> the key for that action
      join([a, b])                              -> "a · b"
    """

    def __init__(self, machine, tip_id):
        self.machine = machine
        self.tip_id = tip_id

    def texts(self, v, depth=0):
        if v is None:
            return [UNKNOWN]
        kind = v[0]
        if kind == 's':
            return [v[1]]
        if kind == 'r13':
            if v[1] == EMPTY_STRING_SLOT:
                return ['']
            value = self.machine.global_value(v[1]) if depth < 4 else None
            return [UNKNOWN] if value is None else self.texts(value, depth + 1)
        if kind == 'cat':
            return product([self.texts(p, depth) for p in v[1]], '')
        if kind == 'arr':
            return product([self.texts(p, depth) for p in v[1]], ' · ')
        if kind == 'obj':
            return self.key_object(v, depth)
        if kind == 'call':
            return self.call_texts(v, depth)
        return [UNKNOWN]

    def key_object(self, v, depth):
        """{key: 'escape', <how>: 'twice'} -> "esc twice" """
        props = [p for _, p in v[1]]
        twice = [p for p in props if p is not None and p[0] == 's' and p[1] == 'twice']
        rest = [p for p in props if p not in twice]
        if len(twice) == 1 and len(rest) < 2:
            return [f'{k} twice' for k in self.keys(rest[0] if rest else None, depth)]
        return [UNKNOWN]

    def keys(self, v, depth):
        if v is not None and v[0] == 'arr':
            return product([self.keys(p, depth) for p in v[1]], '/')
        if v is not None and v[0] == 's':
            return [KEY_OPEN + v[1] + KEY_CLOSE] if ACTION.fullmatch(v[1]) else [key_name(v[1])]
        return self.texts(v, depth)

    def call_texts(self, v, depth):
        target, args = v[1], v[2]
        text = [a[1] if a is not None and a[0] == 's' else None for a in args]
        a0, a1 = args[0], args[1]
        if any(t in ('foreground', 'background') for t in text[1:]):
            return self.texts(a0, depth)
        if text[0] and text[0].startswith(('https://', 'http://')):
            return self.texts(a1, depth) if a1 is not None else [text[0]]
        if text[0] == self.tip_id and a1 is not None:
            return self.texts(a1, depth)
        if text[1] and (HINT_WORDS & self.machine.consts_in(target) or ' ' in text[1] and text[1][0].islower()):
            return [f'{k} to {text[1]}' for k in self.keys(a0, depth)]
        if text[0] and ACTION.fullmatch(text[0]):
            return [KEY_OPEN + text[0] + KEY_CLOSE]
        if a0 is not None and a0[0] == 'arr':
            return self.texts(a0, depth)
        if depth < 2 and not any(known(a) for a in args):
            machine = self.machine
            out = []
            for r in machine.results(machine.body_of(target)):
                for t in self.texts(r, depth + 1):
                    if t not in out:
                        out.append(t)
            out = [t for t in out if t.replace(UNKNOWN, '').strip()]
            if out:
                return out[:8]
        return [UNKNOWN]


def known(v):
    """True for a value that holds text."""
    if v is None:
        return False
    if v[0] == 'obj':
        return any(known(p) for _, p in v[1])
    return v[0] in ('s', 'cat', 'arr')


def static_part(text):
    return re.sub(KEY_OPEN + '[^' + KEY_CLOSE + ']*' + KEY_CLOSE, '', text).replace(UNKNOWN, '')


def has_gap(text):
    return UNKNOWN in text or KEY_OPEN in text


def finish(texts):
    """Clean up the variants of one tip."""
    gap = re.escape(UNKNOWN)
    key = KEY_OPEN + '([^' + KEY_CLOSE + ']*)' + KEY_CLOSE
    seen = []
    for t in texts:
        if t[:1].isspace():
            continue                                           # the first part is an empty string
        t = re.sub(key, lambda m: key_name(KEY_DISPLAY[m.group(1)]) if m.group(1) in KEY_DISPLAY else m.group(), t)
        t = re.sub(r'(?:' + gap + r'\s*)+' + gap, UNKNOWN, t).strip()
        if t not in seen and len(re.findall(r'[A-Za-z]', static_part(t))) >= 8:
            seen.append(t)
    out = []
    for i, t in enumerate(seen):
        if has_gap(t):
            # A variant with a gap adds nothing when a different variant fills that gap.
            parts = re.split(gap + '|' + key.replace('(', '').replace(')', ''), t)
            shape = re.compile('.+?'.join(re.escape(p) for p in parts), re.S)
            if any(shape.fullmatch(o) and (j < i or not has_gap(o) or static_part(o) != static_part(t))
                   for j, o in enumerate(seen) if j != i):
                continue
            t = re.sub(key, r'[\1]', t)                        # an action with no known default key
        if t not in out:
            out.append(t)
    return out[:8]

# ---------------------------------------------------------------------------
# The tips array
# ---------------------------------------------------------------------------

# Tip ids that have been in the list for a long time. The function that loads most of them
# builds the tips array.
MARKER_IDS = ['new-user-warmup', 'plan-mode-for-complex-tasks', 'git-worktrees', 'memory-command',
              'theme-command', 'status-line', 'prompt-queue', 'shift-tab', 'double-esc',
              'custom-commands', 'rename-conversation', 'permissions']
TIP_ID = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*')


def tips_from_image(img, debug=False):
    strings = Strings(img)
    code = Code(img)
    machine = Machine(img, strings, code)
    log = (lambda *a: print(*a, file=sys.stderr)) if debug else (lambda *a: None)
    log(f'image at {img.base:#x}, format {img.format}, {strings.count} string constants, '
        f'{len(code.fn_off)} functions, JavaScript code from {code.js_start:#x}')

    # 1. The function that builds the tips array: it loads the marker ids.
    votes = {}
    marker_index = set()
    for indexes in strings.find(MARKER_IDS).values():
        for index in indexes:
            marker_index.add(index)
            needle = struct.pack('<I', index)
            pos = code.mm.find(needle, code.base, code.base + code.size)
            while pos != -1:
                off = pos - code.base
                for ev in code.events(off - 2, off + 20):
                    if ev[1] == 'const' and ev[2] == index:
                        votes.setdefault(code.fn_range(ev[0]), []).append(ev[0])
                pos = code.mm.find(needle, pos + 1, code.base + code.size)
    if not votes:
        raise AotError('no code loads a known tip id (is this the Linux x64 build?)')
    (start, end), sites = max(votes.items(), key=lambda kv: len(set(kv[1])))
    start, end = max(start, min(sites) - 0x20000), min(end, max(sites) + 0x20000)
    log(f'tips array code: {start:#x}..{end:#x}, {len(set(sites))} marker loads')

    # 2. One record for each tip: [content function][isRelevant function] ... [id]
    events = code.events(start, end)
    records = []
    pending = []
    for ev in events:
        if ev[1] == 'closure':
            pending.append(ev)
            continue
        if len(pending) >= 2:
            records.append({'pos': pending[-2][0], 'content': pending[-2][2], 'id_pos': ev[0], 'id_index': ev[2],
                            'id': strings.get(ev[2]), 'after': ev[3]})
        pending = []
    marked = [k for k, r in enumerate(records) if r['id_index'] in marker_index]
    if not marked:
        raise AotError('the tips array has an unknown layout')

    def follows(a, b):
        return (TIP_ID.fullmatch(b['id'] or '') and a['content'] < b['content'] < a['content'] + 64
                and b['pos'] - a['after'] < 0x800)
    lo = hi = marked[len(marked) // 2]
    while lo > 0 and TIP_ID.fullmatch(records[lo - 1]['id'] or '') and follows(records[lo - 1], records[lo]):
        lo -= 1
    while hi + 1 < len(records) and follows(records[hi], records[hi + 1]):
        hi += 1
    run = records[lo:hi + 1]
    log(f'{len(records)} records, tips = records {lo}..{hi}')

    # 3. Cooldowns: walk the code of the run and note what is stored into each tip object.
    sync = sorted({ev[0] for ev in events if run[0]['pos'] <= ev[0] <= run[-1]['id_pos']})
    sync.append(run[-1]['after'] + 0x100)
    regs = [None] * 16
    slots = {}
    stores = []
    for a, b in zip(sync, sync[1:]):
        pc = a
        while pc < b:
            ins = code.ins(pc)
            if ins is None:
                break
            before = len(stores)
            if not (is_jcc(ins.op) or ins.op in (0xc3, 0xc2, 0xe9, 0xeb)):
                machine.step(regs, slots, ins, pc, stores)
            stores[before:] = [(pc,) + s for s in stores[before:]]
            pc += ins.len
        if pc != b and b != sync[-1]:
            regs = [None] * 16                                 # lost the instruction boundary
    starts = [r['id_pos'] for r in run]
    per_tip = [[] for _ in run]
    for pc, _base, off, v in stores:
        k = bisect.bisect_right(starts, pc) - 1
        if k >= 0 and (k + 1 == len(run) or pc < run[k + 1]['pos']):
            per_tip[k].append((off, v))
    count = {}
    for found in per_tip:
        for off in {off for off, v in found if v is not None and v[0] == 'pool' and machine.number(v) is not None}:
            count[off] = count.get(off, 0) + 1
    cooldown_off = max(sorted(count), key=lambda off: count[off]) if count else None
    if cooldown_off is not None and count[cooldown_off] * 2 < len(run):
        cooldown_off = None
    log(f'cooldown field offset: {cooldown_off}')

    # 4. Text
    tips = []
    for r, found in zip(run, per_tip):
        cooldown = None
        for off, v in found:
            if off == cooldown_off and cooldown is None:
                cooldown = machine.number(v)
        contents = []
        values = []
        if r['content'] < len(code.fn_off):
            values = machine.results(machine.body_of(code.fn_off[r['content']]))
            renderer = Renderer(machine, r['id'])
            for v in values:
                contents.extend(renderer.texts(v))
        contents = finish(contents)
        log(f"{r['id']}: function {r['content']}, cooldown {cooldown}, {len(values)} paths -> {contents}")
        tips.append({'id': r['id'], 'cooldown': cooldown, 'contents': contents})
    return tips, strings


def main():
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    debug = '--debug' in sys.argv or '--debug-unresolved' in sys.argv
    if not args:
        print(__doc__); sys.exit(1)
    binary_path = args[0]
    out_path = args[1] if len(args) > 1 else 'tips.json'

    with open(binary_path, 'rb') as f:
        mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
    tips = strings = None
    data = source_text(mm)
    if data is not None:
        tips = tips_from_source(data, debug)
    if tips is None:
        img = AotImage.find(mm)
        if img is None:
            print("ERROR: could not locate tips array (no 'new-user-warmup' source marker and no "
                  "ahead-of-time image in the file).", file=sys.stderr)
            sys.exit(2)
        try:
            tips, strings = tips_from_image(img, debug)
        except AotError as e:
            print(f"ERROR: could not read the tips from the ahead-of-time image (format {img.format}): {e}",
                  file=sys.stderr)
            sys.exit(2)
    with_text = sum(1 for t in tips if t['contents'])
    if len(tips) < 10 or with_text * 2 < len(tips):
        print(f"ERROR: {len(tips)} tips found, {with_text} with text; the layout of the tips code has changed.",
              file=sys.stderr)
        sys.exit(2)

    for tip in tips:
        tid = tip['id']
        if not tip['contents'] and tid in MANUAL_FALLBACKS:
            tip['contents'] = [MANUAL_FALLBACKS[tid]]
        for find, replace in POST_PROCESS.get(tid, []):
            tip['contents'] = [c.replace(find, replace) for c in tip['contents']]

    # Append contextual tips if their trigger strings are still present in the binary
    def has_text(text):
        return strings.has_text(text) if strings is not None else mm.find(text.encode('utf-8')) != -1
    for ctx in CONTEXTUAL_TIPS:
        if any(has_text(c) for c in ctx['contents']):
            tips.append(ctx)

    with open(out_path, 'w', encoding='utf-8', newline='\n') as f:
        json.dump(tips, f, indent=2, ensure_ascii=False)
        f.write('\n')

    missing = [t['id'] for t in tips if not t['contents']]
    print(f"Extracted {len(tips)} tips to {out_path}")
    if missing:
        print(f"  {len(missing)} without static content: {missing}")

if __name__ == '__main__':
    main()
