"""A small QR code encoder (ISO/IEC 18004, byte mode, versions 1-10), Python standard library only:
enough for a web address on the screen, for phones to scan.

  modules = qr.encode("https://192.168.1.105:8443/")   # rows of booleans, True = dark; no quiet zone

The method follows Project Nayuki's QR Code generator (MIT licence): Reed-Solomon error correction
over GF(256), function patterns, zigzag data placement and the mask with the lowest penalty.
"""

# error-correction level -> (format bits, codewords per block by version, blocks by version)
_ECC = {
    "L": (1, (None, 7, 10, 15, 20, 26, 18, 20, 24, 30, 18), (None, 1, 1, 1, 1, 1, 2, 2, 2, 2, 4)),
    "M": (0, (None, 10, 16, 26, 18, 24, 16, 18, 22, 22, 26), (None, 1, 1, 1, 2, 2, 4, 4, 4, 5, 5)),
    "Q": (3, (None, 13, 22, 18, 26, 18, 24, 18, 22, 20, 24), (None, 1, 1, 2, 2, 4, 4, 6, 6, 8, 8)),
    "H": (2, (None, 17, 28, 22, 16, 22, 28, 26, 26, 24, 28), (None, 1, 1, 2, 4, 4, 4, 5, 6, 8, 8)),
}
MAX_VERSION = 10


def _bit(x, i):
    return (x >> i) & 1 != 0


def _raw_codewords(ver):
    n = (16 * ver + 128) * ver + 64
    if ver >= 2:
        align = ver // 7 + 2
        n -= (25 * align - 10) * align - 55
        if ver >= 7:
            n -= 36
    return n // 8


def _data_codewords(ver, ecl):
    _, per_block, blocks = _ECC[ecl]
    return _raw_codewords(ver) - per_block[ver] * blocks[ver]


# ------------------------------------------------------------------ Reed-Solomon over GF(2^8)
def _mul(x, y):
    z = 0
    for i in reversed(range(8)):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z


def _rs_divisor(degree):
    result = [0] * (degree - 1) + [1]
    root = 1
    for _ in range(degree):
        for j in range(degree):
            result[j] = _mul(result[j], root)
            if j + 1 < degree:
                result[j] ^= result[j + 1]
        root = _mul(root, 0x02)
    return result


def _rs_remainder(data, divisor):
    result = [0] * len(divisor)
    for b in data:
        factor = b ^ result.pop(0)
        result.append(0)
        for i, coef in enumerate(divisor):
            result[i] ^= _mul(coef, factor)
    return result


# ------------------------------------------------------------------ the symbol
class _Symbol:
    def __init__(self, ver, ecl):
        self.ver, self.ecl = ver, ecl
        self.size = ver * 4 + 17
        self.dark = [[False] * self.size for _ in range(self.size)]
        self.func = [[False] * self.size for _ in range(self.size)]

    def set_func(self, x, y, dark):
        self.dark[y][x] = dark
        self.func[y][x] = True

    def draw_function_patterns(self):
        n = self.size
        for i in range(n):                                   # timing patterns
            self.set_func(6, i, i % 2 == 0)
            self.set_func(i, 6, i % 2 == 0)
        for cx, cy in ((3, 3), (n - 4, 3), (3, n - 4)):      # finder patterns and separators
            for dy in range(-4, 5):
                for dx in range(-4, 5):
                    x, y = cx + dx, cy + dy
                    if 0 <= x < n and 0 <= y < n:
                        self.set_func(x, y, max(abs(dx), abs(dy)) not in (2, 4))
        pos = self.alignment_positions()
        last = len(pos) - 1
        for i, ay in enumerate(pos):                          # alignment patterns
            for j, ax in enumerate(pos):
                if (i, j) in ((0, 0), (0, last), (last, 0)):
                    continue                                  # the finder patterns are there
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        self.set_func(ax + dx, ay + dy, max(abs(dx), abs(dy)) != 1)
        self.draw_format(0)                                   # reserve the format areas
        if self.ver >= 7:
            rem = self.ver
            for _ in range(12):
                rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
            bits = self.ver << 12 | rem
            for i in range(18):
                a, b = n - 11 + i % 3, i // 3
                self.set_func(a, b, _bit(bits, i))
                self.set_func(b, a, _bit(bits, i))

    def alignment_positions(self):
        if self.ver == 1:
            return []
        count = self.ver // 7 + 2
        step = (self.ver * 4 + count * 2 + 1) // (count * 2 - 2) * 2
        return [6] + [self.size - 7 - i * step for i in range(count - 1)][::-1]

    def draw_format(self, mask):
        data = _ECC[self.ecl][0] << 3 | mask
        rem = data
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        bits = (data << 10 | rem) ^ 0x5412
        n = self.size
        for i in range(6):
            self.set_func(8, i, _bit(bits, i))
        self.set_func(8, 7, _bit(bits, 6))
        self.set_func(8, 8, _bit(bits, 7))
        self.set_func(7, 8, _bit(bits, 8))
        for i in range(9, 15):
            self.set_func(14 - i, 8, _bit(bits, i))
        for i in range(8):
            self.set_func(n - 1 - i, 8, _bit(bits, i))
        for i in range(8, 15):
            self.set_func(8, n - 15 + i, _bit(bits, i))
        self.set_func(8, n - 8, True)                         # the dark module

    def draw_codewords(self, data):
        n, i, right = self.size, 0, self.size - 1
        while right >= 1:
            if right == 6:
                right = 5
            for vert in range(n):
                for j in range(2):
                    x = right - j
                    y = n - 1 - vert if ((right + 1) & 2) == 0 else vert
                    if not self.func[y][x] and i < len(data) * 8:
                        self.dark[y][x] = _bit(data[i >> 3], 7 - (i & 7))
                        i += 1
            right -= 2

    def apply_mask(self, mask):
        f = (lambda x, y: (x + y) % 2 == 0, lambda x, y: y % 2 == 0, lambda x, y: x % 3 == 0,
             lambda x, y: (x + y) % 3 == 0, lambda x, y: (x // 3 + y // 2) % 2 == 0,
             lambda x, y: x * y % 2 + x * y % 3 == 0, lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
             lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0)[mask]
        for y in range(self.size):
            for x in range(self.size):
                if not self.func[y][x] and f(x, y):
                    self.dark[y][x] = not self.dark[y][x]

    def penalty(self):
        """The standard's mask penalty (rules 1, 2 and 4, and rule 3's finder-like runs)."""
        n, d, score = self.size, self.dark, 0
        lines = d + [[d[y][x] for y in range(n)] for x in range(n)]
        finder = ([True, False, True, True, True, False, True, False, False, False, False],
                  [False, False, False, False, True, False, True, True, True, False, True])
        for line in lines:
            run, prev = 0, None
            for v in line:
                if v == prev:
                    run += 1
                else:
                    if run >= 5:
                        score += run - 2
                    run, prev = 1, v
            if run >= 5:
                score += run - 2
            for i in range(n - 10):
                if line[i:i + 11] in finder:
                    score += 40
        for y in range(n - 1):
            for x in range(n - 1):
                if d[y][x] == d[y][x + 1] == d[y + 1][x] == d[y + 1][x + 1]:
                    score += 3
        dark = sum(map(sum, d))
        total = n * n
        score += ((abs(dark * 20 - total * 10) + total - 1) // total - 1) * 10      # balance of dark and light
        return score


def encode(text, ecl="M"):
    """The QR code for text (UTF-8, byte mode) as rows of booleans (True = dark), without the
    quiet zone (leave 4 light modules around it). Raises ValueError if it doesn't fit version 10."""
    data = text.encode("utf-8")
    for ver in range(1, MAX_VERSION + 1):
        cap = _data_codewords(ver, ecl)
        count_bits = 8 if ver <= 9 else 16
        if 4 + count_bits + len(data) * 8 <= cap * 8:
            break
    else:
        raise ValueError(f"too long for a version {MAX_VERSION} QR code: {len(data)} bytes")
    bits = [0, 1, 0, 0] + [_bit(len(data), i) for i in reversed(range(count_bits))]
    for b in data:
        bits += [_bit(b, i) for i in reversed(range(8))]
    bits += [0] * min(4, cap * 8 - len(bits))
    bits += [0] * (-len(bits) % 8)
    codewords = [int("".join("1" if b else "0" for b in bits[i:i + 8]), 2) for i in range(0, len(bits), 8)]
    pad = 0xEC
    while len(codewords) < cap:
        codewords.append(pad)
        pad ^= 0xEC ^ 0x11

    # error correction, in blocks, interleaved
    _, per_block, blocks_by_ver = _ECC[ecl]
    nblocks, ecc_len, raw = blocks_by_ver[ver], per_block[ver], _raw_codewords(ver)
    nshort, short_len = nblocks - raw % nblocks, raw // nblocks
    divisor = _rs_divisor(ecc_len)
    blocks, k = [], 0
    for i in range(nblocks):
        dat = codewords[k:k + short_len - ecc_len + (0 if i < nshort else 1)]
        k += len(dat)
        ecc = _rs_remainder(dat, divisor)
        if i < nshort:
            dat = dat + [0]
        blocks.append(dat + ecc)
    stream = [blk[i] for i in range(len(blocks[0])) for j, blk in enumerate(blocks)
              if i != short_len - ecc_len or j >= nshort]

    sym = _Symbol(ver, ecl)
    sym.draw_function_patterns()
    sym.draw_codewords(stream)
    best, best_score = 0, None
    for mask in range(8):
        sym.apply_mask(mask)
        sym.draw_format(mask)
        score = sym.penalty()
        if best_score is None or score < best_score:
            best, best_score = mask, score
        sym.apply_mask(mask)          # undo
    sym.apply_mask(best)
    sym.draw_format(best)
    return sym.dark


def to_text(modules):
    """The code as text (two rows per line, for a terminal): handy to scan over SSH."""
    border = 2
    n = len(modules)
    get = lambda x, y: 0 <= x < n and 0 <= y < n and modules[y][x]   # noqa: E731
    out = []
    for y in range(-border, n + border, 2):
        out.append("".join(" ▀▄█"[(not get(x, y)) * 1 + (not get(x, y + 1)) * 2]
                           for x in range(-border, n + border)))
    return "\n".join(out)
