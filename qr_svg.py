"""Minimal zero-dependency ISO/IEC 18004 QR Code SVG generator (Byte mode, Versions 1-6)."""

_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]

# (version, ec_level, ec_bits, total_data_cw, ec_per_block, blocks, remainder_bits, align_positions)
# Ordered from smallest to largest payload capacity (up to 134 UTF-8 bytes cleanly).
_SPECS = [
    (1, "M", 0b00, 16, 10, 1, 0, ()),
    (2, "M", 0b00, 28, 16, 1, 7, (6, 18)),
    (3, "M", 0b00, 44, 26, 1, 7, (6, 22)),
    (4, "M", 0b00, 64, 18, 2, 7, (6, 26)),
    (5, "M", 0b00, 86, 24, 2, 7, (6, 30)),
    (6, "M", 0b00, 108, 16, 4, 7, (6, 34)),
    (6, "L", 0b01, 136, 18, 2, 7, (6, 34)),
]

_MASK_FUNCS = (
    lambda r, c: ((r + c) % 2) == 0,
    lambda r, c: (r % 2) == 0,
    lambda r, c: (c % 3) == 0,
    lambda r, c: ((r + c) % 3) == 0,
    lambda r, c: (((r // 2) + (c // 3)) % 2) == 0,
    lambda r, c: (((r * c) % 2) + ((r * c) % 3)) == 0,
    lambda r, c: ((((r * c) % 2) + ((r * c) % 3)) % 2) == 0,
    lambda r, c: ((((r + c) % 2) + ((r * c) % 3)) % 2) == 0,
)


def _gf_mul(a, b):
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator_poly(degree):
    poly = [1]
    for i in range(degree):
        next_poly = [0] * (len(poly) + 1)
        root = _GF_EXP[i]
        for idx, coeff in enumerate(poly):
            next_poly[idx] ^= coeff
            next_poly[idx + 1] ^= _gf_mul(coeff, root)
        poly = next_poly
    return poly


def _rs_remainder(data_cw, ec_len):
    gen = _rs_generator_poly(ec_len)
    buf = list(data_cw) + [0] * ec_len
    for i in range(len(data_cw)):
        factor = buf[i]
        if factor != 0:
            for j in range(1, len(gen)):
                buf[i + j] ^= _gf_mul(gen[j], factor)
    return buf[len(data_cw):]


def _encode_data_bits(payload_bytes, spec):
    _, _, _, total_data_cw, ec_per_block, blocks, remainder_bits, _ = spec
    bits = []

    def push_bits(val, width):
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    push_bits(0b0100, 4)  # Byte mode indicator
    push_bits(len(payload_bytes), 8)
    for b in payload_bytes:
        push_bits(b, 8)

    max_data_bits = total_data_cw * 8
    terminator = min(4, max_data_bits - len(bits))
    bits.extend([0] * terminator)
    while len(bits) % 8 != 0:
        bits.append(0)

    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(bits) < max_data_bits:
        push_bits(pad_bytes[pad_idx % 2], 8)
        pad_idx += 1

    codewords = []
    for i in range(0, len(bits), 8):
        val = 0
        for b in bits[i:i + 8]:
            val = (val << 1) | b
        codewords.append(val)

    block_size = total_data_cw // blocks
    data_blocks = []
    ec_blocks = []
    for b_idx in range(blocks):
        chunk = codewords[b_idx * block_size:(b_idx + 1) * block_size]
        data_blocks.append(chunk)
        ec_blocks.append(_rs_remainder(chunk, ec_per_block))

    interleaved = []
    for i in range(block_size):
        for blk in data_blocks:
            interleaved.append(blk[i])
    for i in range(ec_per_block):
        for ec in ec_blocks:
            interleaved.append(ec[i])

    out_bits = []
    for cw in interleaved:
        for shift in range(7, -1, -1):
            out_bits.append((cw >> shift) & 1)
    out_bits.extend([0] * remainder_bits)
    return out_bits


def _format_bits(ec_bits, mask_id):
    data = ((ec_bits & 0b11) << 3) | (mask_id & 0b111)
    rem = data << 10
    for shift in range(4, -1, -1):
        if rem & (1 << (shift + 10)):
            rem ^= 0x537 << shift
    return ((data << 10) | rem) ^ 0x5412


def _place_format_bits(matrix, ec_bits, mask_id):
    size = len(matrix)
    fmt = _format_bits(ec_bits, mask_id)
    bits = [(fmt >> i) & 1 for i in range(15)]  # bits[14] is MSB, bits[0] is LSB

    # Copy 1 around top-left finder
    tl_coords = (
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
        (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    )
    for idx, (r, c) in enumerate(tl_coords):
        matrix[r][c] = bool(bits[14 - idx])

    # Copy 2 split across bottom-left (bits 14..8) and top-right (bits 7..0)
    for idx in range(7):
        matrix[size - 1 - idx][8] = bool(bits[14 - idx])
    for idx in range(8):
        matrix[8][size - 8 + idx] = bool(bits[7 - idx])


def _penalty_score(matrix):
    size = len(matrix)
    score = 0

    # Rule 1: 5+ consecutive same-color modules horizontally and vertically
    for r in range(size):
        run = 1
        for c in range(1, size):
            if matrix[r][c] == matrix[r][c - 1]:
                run += 1
            else:
                if run >= 5:
                    score += 3 + (run - 5)
                run = 1
        if run >= 5:
            score += 3 + (run - 5)

    for c in range(size):
        run = 1
        for r in range(1, size):
            if matrix[r][c] == matrix[r - 1][c]:
                run += 1
            else:
                if run >= 5:
                    score += 3 + (run - 5)
                run = 1
        if run >= 5:
            score += 3 + (run - 5)

    # Rule 2: 2x2 uniform blocks
    for r in range(size - 1):
        for c in range(size - 1):
            v = matrix[r][c]
            if v == matrix[r][c + 1] == matrix[r + 1][c] == matrix[r + 1][c + 1]:
                score += 3

    # Rule 3: 1:1:3:1:1 pattern with 4 light modules on either side
    p1 = (True, False, True, True, True, False, True, False, False, False, False)
    p2 = (False, False, False, False, True, False, True, True, True, False, True)
    for r in range(size):
        row = matrix[r]
        for c in range(size - 10):
            seg = tuple(row[c:c + 11])
            if seg == p1 or seg == p2:
                score += 40
    for c in range(size):
        for r in range(size - 10):
            seg = tuple(matrix[r + k][c] for k in range(11))
            if seg == p1 or seg == p2:
                score += 40

    # Rule 4: dark ratio deviation from 50%
    dark = sum(1 for r in range(size) for c in range(size) if matrix[r][c])
    pct = (dark * 100) // (size * size)
    score += min(abs(pct - pct % 5 - 50) // 5, abs(pct - pct % 5 + 5 - 50) // 5) * 10
    return score


def encode_qr_matrix(text):
    """Encode text into a boolean QR module matrix (True = dark module)."""
    payload = (text or "https://skill-stack-wmo8.onrender.com").encode("utf-8")
    spec = next((s for s in _SPECS if len(payload) <= s[3] - 2), None)
    if spec is None:
        spec = _SPECS[-1]
        payload = payload[: spec[3] - 2]

    version, _, ec_bits, _, _, _, _, align_positions = spec
    size = 17 + 4 * version
    base = [[False] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def set_func(r, c, dark):
        if 0 <= r < size and 0 <= c < size:
            base[r][c] = bool(dark)
            is_func[r][c] = True

    # Finder patterns + separators
    for top, left in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                dist = max(abs(dr - 3), abs(dc - 3))
                set_func(top + dr, left + dc, dist in (0, 1, 3))

    # Alignment patterns
    for ar in align_positions:
        for ac in align_positions:
            if any(is_func[ar + dr][ac + dc] for dr in range(-2, 3) for dc in range(-2, 3)):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    set_func(ar + dr, ac + dc, max(abs(dr), abs(dc)) != 1)

    # Timing patterns & dark module
    for i in range(8, size - 8):
        set_func(6, i, (i % 2) == 0)
        set_func(i, 6, (i % 2) == 0)
    set_func(4 * version + 9, 8, True)

    # Reserve format info modules
    for i in range(9):
        if i != 6:
            set_func(8, i, False)
            set_func(i, 8, False)
    for c in range(size - 8, size):
        set_func(8, c, False)
    for r in range(size - 7, size):
        set_func(r, 8, False)

    # Place interleaved data + EC bitstream in zigzag order
    bitstream = _encode_data_bits(payload, spec)
    bit_idx = 0
    right = size - 1
    upward = True
    while right > 0:
        if right == 6:
            right -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, 1):
                c = right - dc
                if not is_func[r][c] and bit_idx < len(bitstream):
                    base[r][c] = bool(bitstream[bit_idx])
                    bit_idx += 1
        right -= 2
        upward = not upward

    # Select lowest-penalty mask
    best_matrix = None
    best_score = None
    for mask_id, mask_fn in enumerate(_MASK_FUNCS):
        cand = [
            [
                (not base[r][c] if (not is_func[r][c] and mask_fn(r, c)) else base[r][c])
                for c in range(size)
            ]
            for r in range(size)
        ]
        _place_format_bits(cand, ec_bits, mask_id)
        sc = _penalty_score(cand)
        if best_score is None or sc < best_score:
            best_score = sc
            best_matrix = cand
    return best_matrix


def generate_qr_svg(text, dark_color="#11120D", light_color="#FFFBF4", margin=3):
    """Return a clean self-contained scalable SVG QR code string for text."""
    matrix = encode_qr_matrix(text)
    size = len(matrix)
    total = size + margin * 2
    rects = []
    for r in range(size):
        row = matrix[r]
        c = 0
        while c < size:
            if row[c]:
                start = c
                while c < size and row[c]:
                    c += 1
                rects.append(f"M{start + margin},{r + margin}h{c - start}v1h-{c - start}z")
            else:
                c += 1
    path_data = "".join(rects)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'width="100%" height="100%" shape-rendering="crispEdges" role="img" aria-label="Portfolio QR Code">'
        f'<rect width="{total}" height="{total}" fill="{light_color}"/>'
        f'<path d="{path_data}" fill="{dark_color}"/>'
        f"</svg>"
    )
