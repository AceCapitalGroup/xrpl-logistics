"""
A small QR code encoder. Pure Python, nothing from xrpl-py, no network.

It makes the plain square symbol of ISO/IEC 18004 (QR Code Model 2) in byte
mode, at error-correction level M, in every version from 1 to 40. Level M
survives damage to about 15 percent of the symbol.

    symbol(data)    the modules, as rows of True (dark) and False (light)
    svg(modules)    the symbol as SVG text
    text(modules)   the symbol for a terminal, to look at

How a symbol is made, in the order of the functions below:

  1. data_codewords   the header, the bytes and the padding, as codewords
  2. add_correction   split into blocks, Reed-Solomon codewords for each
                      block, everything interleaved
  3. _fixed           finders, timing, alignment, version information
  4. _place           the codewords, in a zigzag from the bottom right
  5. _masked          one of eight masks laid over the data
  6. _penalty         the score that picks the mask

tests/test_roadside.py checks steps 1 to 3 against numbers published by
others, and a whole symbol against one made by another encoder.
"""
from __future__ import annotations

from typing import List, Optional, Sequence, Tuple, Union

Modules = List[List[bool]]
Grid = List[List[Optional[bool]]]       # None marks a place where data goes

MAX_VERSION = 40
QUIET = 4                       # the light border a scanner needs, in modules
# Level M, versions 1 to 40: correction codewords in each block, and how many blocks.
CORRECTION = (10, 16, 26, 18, 24, 16, 18, 22, 22, 26, 30, 22, 22, 24, 24, 28, 28, 26, 26, 26,
              26, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28)
BLOCKS = (1, 1, 1, 2, 2, 4, 4, 4, 5, 5, 5, 8, 9, 9, 10, 10, 11, 13, 14, 16,
          17, 17, 18, 20, 21, 23, 25, 26, 28, 29, 31, 33, 35, 37, 38, 40, 43, 45, 47, 49)
MASKS = (
    lambda row, col: (row + col) % 2 == 0,
    lambda row, col: row % 2 == 0,
    lambda row, col: col % 3 == 0,
    lambda row, col: (row + col) % 3 == 0,
    lambda row, col: (row // 2 + col // 3) % 2 == 0,
    lambda row, col: row * col % 2 + row * col % 3 == 0,
    lambda row, col: (row * col % 2 + row * col % 3) % 2 == 0,
    lambda row, col: ((row + col) % 2 + row * col % 3) % 2 == 0,
)
FINDER_LIKE = ("10111010000", "00001011101")


# ------------------------------------------------------------------ capacity

def alignment_spots(version: int) -> List[int]:
    """The rows, which are also the columns, where alignment patterns are centred."""
    if version == 1:
        return []
    count, last = version // 7 + 2, 4 * version + 10
    step = (version * 8 + count * 3 + 5) // (count * 4 - 4) * 2
    return [6] + [last - i * step for i in range(count - 1)][::-1]


def total_codewords(version: int) -> int:
    """Every codeword a symbol holds, data and correction together."""
    size = 17 + 4 * version
    count = len(alignment_spots(version))
    modules = size * size - 3 * 64 - 2 * (size - 16) - 31       # finders, timing, format
    if count:
        modules -= 25 * (count * count - 3) - 10 * (count - 2)  # they overlap the timing lines
    if version >= 7:
        modules -= 36                                           # version information
    return modules // 8


def capacity(version: int) -> int:
    """How many data codewords a symbol holds at level M, header included."""
    return total_codewords(version) - CORRECTION[version - 1] * BLOCKS[version - 1]


def _header_bits(version: int) -> int:
    return 12 if version < 10 else 20       # four for the mode, then the length


def max_bytes(version: int) -> int:
    """How many bytes of data fit."""
    return (capacity(version) * 8 - _header_bits(version)) // 8


# ----------------------------------------------------------------- codewords

def data_codewords(data: bytes, version: int, size: int) -> List[int]:
    """The byte-mode header, the data, the terminator and the padding: `size` codewords."""
    bits = f"0100{len(data):0{_header_bits(version) - 4}b}" + "".join(f"{b:08b}" for b in data)
    if len(bits) > size * 8:
        raise ValueError("the data does not fit")
    bits += "0" * min(4, size * 8 - len(bits))
    bits += "0" * (-len(bits) % 8)
    words = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)]
    return words + [(0xEC, 0x11)[i % 2] for i in range(size - len(words))]


def _times(a: int, b: int) -> int:
    """Multiply in the field of 256 elements that QR codes use (polynomial 0x11D)."""
    product = 0
    while b:
        if b & 1:
            product ^= a
        a = a << 1 ^ (0x11D if a & 0x80 else 0)
        b >>= 1
    return product


def correction_codewords(block: Sequence[int], count: int) -> List[int]:
    """The Reed-Solomon codewords for one block: what is left after dividing by the generator."""
    generator, root = [1], 1
    for _ in range(count):
        generator = [a ^ _times(b, root) for a, b in zip(generator + [0], [0] + generator)]
        root = _times(root, 2)
    left = [0] * count
    for word in block:
        factor = word ^ left[0]
        left = [a ^ _times(b, factor) for a, b in zip(left[1:] + [0], generator[1:])]
    return left


def add_correction(words: Sequence[int], blocks: int, count: int) -> List[int]:
    """
    Split the data into blocks, the shorter ones first, work out `count`
    correction codewords for each, and interleave: data first, correction after.
    """
    short, longer = divmod(len(words), blocks)
    parts, at = [], 0
    for i in range(blocks):
        length = short + (i >= blocks - longer)
        parts.append(list(words[at:at + length]))
        at += length
    checks = [correction_codewords(part, count) for part in parts]
    return ([part[i] for i in range(short + 1) for part in parts if i < len(part)]
            + [check[i] for i in range(count) for check in checks])


# ------------------------------------------------------------------- modules

def _bch(value: int, extra: int, polynomial: int) -> int:
    """value with `extra` check bits behind it."""
    left = value << extra
    for bit in range(left.bit_length() - 1, extra - 1, -1):
        if left >> bit & 1:
            left ^= polynomial << (bit - extra)
    return value << extra | left


def format_bits(mask: int) -> int:
    """The 15 bits that say "level M, this mask". Level M is written as 00."""
    return _bch(mask, 10, 0x537) ^ 0x5412


def version_bits(version: int) -> int:
    """The 18 bits that name the version, from version 7 up."""
    return _bch(version, 12, 0x1F25)


def _write_format(grid: Grid, mask: int) -> None:
    """Both copies of the format bits, and the one module that is always dark."""
    size, bits = len(grid), format_bits(mask)
    for i in range(15):
        dark = bool(bits >> i & 1)
        grid[i + (i > 5) if i < 8 else size - 15 + i][8] = dark
        grid[8][size - 1 - i if i < 8 else 14 - i + (i == 8)] = dark
    grid[size - 8][8] = True


def _fixed(version: int) -> Grid:
    """The symbol without its data: every module that the version alone decides."""
    size = 17 + 4 * version
    grid: Grid = [[None] * size for _ in range(size)]
    for i in range(size):
        grid[6][i] = grid[i][6] = i % 2 == 0
    for row, col in ((3, 3), (3, size - 4), (size - 4, 3)):         # finders, with light edges
        for y in range(max(0, row - 4), min(size, row + 5)):
            for x in range(max(0, col - 4), min(size, col + 5)):
                grid[y][x] = max(abs(y - row), abs(x - col)) not in (2, 4)
    spots = alignment_spots(version)
    corners = {(6, 6), (6, size - 7), (size - 7, 6)}
    for row, col in ((r, c) for r in spots for c in spots if (r, c) not in corners):
        for y in range(row - 2, row + 3):
            for x in range(col - 2, col + 3):
                grid[y][x] = max(abs(y - row), abs(x - col)) != 1
    if version >= 7:
        for i in range(18):
            dark = bool(version_bits(version) >> i & 1)
            row, col = size - 11 + i % 3, i // 3
            grid[row][col] = grid[col][row] = dark
    _write_format(grid, 0)              # holds the place. _masked() writes the real one.
    return grid


def _data_places(fixed: Grid) -> List[Tuple[int, int]]:
    """Where the data bits go, in order: up and down in pairs of columns, from the right."""
    size, places, rows = len(fixed), [], range(len(fixed))
    for number, right in enumerate([*range(size - 1, 7, -2), 5, 3, 1]):     # 6 is the timing line
        for row in rows if number % 2 else reversed(rows):
            places += [(row, col) for col in (right, right - 1) if fixed[row][col] is None]
    return places


def _place(fixed: Grid, words: Sequence[int]) -> Tuple[Modules, List[Tuple[int, int]]]:
    """The symbol with its data in place and no mask yet, and where the data is."""
    places = _data_places(fixed)
    grid = [[bool(module) for module in row] for row in fixed]
    for i, (row, col) in enumerate(places[:len(words) * 8]):        # a few places may stay light
        grid[row][col] = bool(words[i // 8] >> (7 - i % 8) & 1)
    return grid, places


def _masked(grid: Modules, places: Sequence[Tuple[int, int]], mask: int) -> Modules:
    """The symbol with one mask laid over its data, and the format bits that say which."""
    done = [list(row) for row in grid]
    for row, col in places:
        done[row][col] ^= MASKS[mask](row, col)
    _write_format(done, mask)
    return done


def _penalty(modules: Modules) -> int:
    """How hard a symbol is to scan, by the four rules of the standard. Lower is better."""
    size, score = len(modules), 0
    rows = ["".join("01"[module] for module in row) for row in modules]
    for line in rows + ["".join(column) for column in zip(*rows)]:
        run = 0
        for i in range(size):                                       # five or more alike in a row
            run = run + 1 if i and line[i] == line[i - 1] else 1
            score += 3 if run == 5 else int(run > 5)
        score += 40 * sum(line.startswith(FINDER_LIKE, i) for i in range(size - 10))
    for above, below in zip(rows, rows[1:]):                        # two by two alike
        score += 3 * sum(above[i:i + 2] == below[i:i + 2] in ("00", "11") for i in range(size - 1))
    dark = sum(row.count("1") for row in rows)
    return score + 10 * (abs(20 * dark - 10 * size * size) // (size * size))    # far from half dark


def symbol(data: Union[str, bytes], mask: Optional[int] = None) -> Modules:
    """
    The QR code for some data, as rows of True (dark) and False (light),
    without the light border. Text is encoded as UTF-8. It uses the smallest
    version that fits, and the mask with the lowest penalty unless one is
    named. ValueError if the data is too long: 2331 bytes is the most.
    """
    raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    version = next((v for v in range(1, MAX_VERSION + 1) if len(raw) <= max_bytes(v)), None)
    if version is None:
        raise ValueError(f"{len(raw)} bytes do not fit in a QR code at level M: "
                         f"{max_bytes(MAX_VERSION)} is the most")
    words = add_correction(data_codewords(raw, version, capacity(version)),
                           BLOCKS[version - 1], CORRECTION[version - 1])
    grid, places = _place(_fixed(version), words)
    choices = range(len(MASKS)) if mask is None else [mask]
    return min((_masked(grid, places, choice) for choice in choices), key=_penalty)


# -------------------------------------------------------------------- output

def svg(modules: Modules, scale: int = 4) -> str:
    """The symbol as SVG text, with its light border. `scale` is pixels for each module."""
    size, runs = len(modules) + 2 * QUIET, []
    for y, row in enumerate(modules, QUIET):
        x = 0
        while x < len(row):
            start = x
            while x < len(row) and row[x]:
                x += 1
            if x > start:                   # one bar for each run of dark modules
                runs.append(f"M{start + QUIET} {y}h{x - start}v1h-{x - start}z")
            x += 1
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" '
            f'width="{size * scale}" height="{size * scale}" shape-rendering="crispEdges">\n'
            f'<path fill="#fff" d="M0 0h{size}v{size}h-{size}z"/>\n'
            f'<path fill="#000" d="{"".join(runs)}"/>\n</svg>\n')


def text(modules: Modules) -> str:
    """
    The symbol for a terminal, two rows of modules to a line. Light modules
    are drawn and dark ones left blank, so it reads right on a dark screen.
    """
    size = len(modules) + 2 * QUIET
    border = [[False] * size for _ in range(QUIET)]
    rows = border + [[False] * QUIET + row + [False] * QUIET for row in modules] + border
    rows += [[True] * size] * (size % 2)
    return "\n".join("".join("\u2588\u2580\u2584 "[2 * up + down] for up, down in zip(*pair))
                     for pair in zip(rows[::2], rows[1::2])) + "\n"
