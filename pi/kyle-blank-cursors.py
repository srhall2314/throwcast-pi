#!/usr/bin/env python3
"""Writes a cursor theme whose every cursor is one transparent pixel, so the kiosk shows no pointer.
Usage: make-blank-cursors.py <theme dir>   (writes <dir>/cursors/* and <dir>/index.theme)"""
import os, struct, sys

NAMES = ('left_ptr default top_left_arrow pointer hand1 hand2 text xterm ibeam vertical-text watch wait progress '
         'left_ptr_watch crosshair cross cell grab grabbing openhand closedhand fleur move all-scroll not-allowed '
         'no-drop forbidden help question_arrow context-menu alias copy dnd-none dnd-move dnd-copy dnd-link '
         'col-resize row-resize sb_h_double_arrow sb_v_double_arrow n-resize s-resize e-resize w-resize ne-resize '
         'nw-resize se-resize sw-resize ew-resize ns-resize nesw-resize nwse-resize top_side bottom_side left_side '
         'right_side top_left_corner top_right_corner bottom_left_corner bottom_right_corner zoom-in zoom-out').split()


def blank(sizes=(16, 24, 32, 48, 64)):
    """An Xcursor file: one 1x1 fully transparent image per nominal size."""
    ntoc = len(sizes)
    header = struct.pack('<4sIII', b'Xcur', 16, 0x10000, ntoc)
    pos = 16 + ntoc * 12
    toc, chunks = b'', b''
    for s in sizes:
        chunk = struct.pack('<IIIIIIIII', 36, 0xfffd0002, s, 1, 1, 1, 0, 0, 0) + struct.pack('<I', 0)
        toc += struct.pack('<III', 0xfffd0002, s, pos)
        chunks += chunk
        pos += len(chunk)
    return header + toc + chunks


def main(root):
    d = os.path.join(root, 'cursors')
    os.makedirs(d, exist_ok=True)
    data = blank()
    for n in NAMES:
        with open(os.path.join(d, n), 'wb') as f:
            f.write(data)
    with open(os.path.join(root, 'index.theme'), 'w') as f:
        f.write('[Icon Theme]\nName=kyle-blank\nComment=No visible pointer (Kyle screen)\n')


if __name__ == '__main__':
    main(sys.argv[1])
