"""Pixel art for terminal cells."""
QUADRANTS = " ▘▝▀▖▌▞▛▗▚▐▜▄▙▟█"


def quadrants(rows):
    """Cell rows for a bitmap of `#` and `.`: each cell is 2 pixels wide and 2 tall."""
    def lit(x, y):
        return rows[y][x] == "#"

    return tuple(
        "".join(
            QUADRANTS[lit(x, y) + 2 * lit(x + 1, y) + 4 * lit(x, y + 1) + 8 * lit(x + 1, y + 1)]
            for x in range(0, len(rows[y]), 2)
        )
        for y in range(0, len(rows), 2)
    )
