"""Small Reed-Solomon code over GF(256) (primitive polynomial 0x11d, roots alpha^0..alpha^(n-1)).

Own implementation (a few dozen lines) so the forensic mark needs no extra dependency. Used only
for the 13-byte payload of the invisible watermark: 7 data bytes + 6 parity bytes, which corrects
up to 3 wrong bytes. The decoder re-checks the syndromes after correcting, so a wrong correction
is never returned as a success.
"""
_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


class RSDecodeError(Exception):
    pass


def _mul(a: int, b: int) -> int:
    return 0 if a == 0 or b == 0 else _EXP[_LOG[a] + _LOG[b]]


def _div(a: int, b: int) -> int:
    if b == 0:
        raise ZeroDivisionError
    return 0 if a == 0 else _EXP[(_LOG[a] - _LOG[b]) % 255]


def _generator(nsym: int) -> list[int]:
    gen = [1]
    for i in range(nsym):
        nxt = [0] * (len(gen) + 1)
        for j, coef in enumerate(gen):
            nxt[j] ^= coef
            nxt[j + 1] ^= _mul(coef, _EXP[i])
        gen = nxt
    return gen


def encode(data: bytes, nsym: int) -> bytes:
    """data followed by nsym parity bytes."""
    if len(data) + nsym > 255:
        raise ValueError("codeword too long")
    gen = _generator(nsym)
    out = list(data) + [0] * nsym
    for i in range(len(data)):
        coef = out[i]
        if coef:
            for j in range(1, len(gen)):
                out[i + j] ^= _mul(gen[j], coef)
    return bytes(data) + bytes(out[len(data):])


def _syndromes(code: list[int], nsym: int) -> list[int]:
    out = []
    for j in range(nsym):
        acc = 0
        for byte in code:  # Horner, highest power first
            acc = _mul(acc, _EXP[j]) ^ byte
        out.append(acc)
    return out


def _berlekamp_massey(synd: list[int]) -> list[int]:
    locator, prev = [1], [1]
    length, shift, prev_d = 0, 1, 1
    for n in range(len(synd)):
        d = synd[n]
        for i in range(1, length + 1):
            d ^= _mul(locator[i], synd[n - i])
        if d == 0:
            shift += 1
            continue
        update = [0] * shift + [_mul(_div(d, prev_d), c) for c in prev]
        new = [a ^ b for a, b in zip(locator + [0] * (len(update) - len(locator)),
                                      update + [0] * (len(locator) - len(update)))]
        if 2 * length <= n:
            prev, prev_d = locator, d
            length = n + 1 - length
            shift = 1
        else:
            shift += 1
        locator = new
    while len(locator) > 1 and locator[-1] == 0:
        locator.pop()
    return locator


def _solve(matrix: list[list[int]], rhs: list[int]) -> list[int]:
    n = len(rhs)
    rows = [matrix[i][:] + [rhs[i]] for i in range(n)]
    for col in range(n):
        pivot = next((r for r in range(col, n) if rows[r][col]), None)
        if pivot is None:
            raise RSDecodeError("singular")
        rows[col], rows[pivot] = rows[pivot], rows[col]
        inv = _div(1, rows[col][col])
        rows[col] = [_mul(inv, v) for v in rows[col]]
        for r in range(n):
            if r != col and rows[r][col]:
                f = rows[r][col]
                rows[r] = [a ^ _mul(f, b) for a, b in zip(rows[r], rows[col])]
    return [rows[i][n] for i in range(n)]


def decode(code: bytes, nsym: int, max_errors: int | None = None) -> tuple[bytes, int]:
    """(data, number of corrected bytes). Raises RSDecodeError when the word cannot be corrected
    or needs more than `max_errors` corrections (default: the code's limit nsym // 2)."""
    limit = nsym // 2 if max_errors is None else min(max_errors, nsym // 2)
    word = list(code)
    n = len(word)
    synd = _syndromes(word, nsym)
    if not any(synd):
        return bytes(word[: n - nsym]), 0
    locator = _berlekamp_massey(synd)
    count = len(locator) - 1
    if count == 0 or count > limit:
        raise RSDecodeError("too many errors")
    positions = []
    for i in range(n):
        x_inv = _EXP[(255 - (n - 1 - i)) % 255]  # alpha^-(n-1-i)
        acc, power = 0, 1
        for coef in locator:
            acc ^= _mul(coef, power)
            power = _mul(power, x_inv)
        if acc == 0:
            positions.append(i)
    if len(positions) != count:
        raise RSDecodeError("locator has no matching roots")
    xs = [_EXP[(n - 1 - i) % 255] for i in positions]
    matrix = [[_EXP[(j * _LOG[x]) % 255] for x in xs] for j in range(count)]
    values = _solve(matrix, synd[:count])
    for pos, val in zip(positions, values):
        word[pos] ^= val
    if any(_syndromes(word, nsym)):
        raise RSDecodeError("correction did not verify")
    return bytes(word[: n - nsym]), count
