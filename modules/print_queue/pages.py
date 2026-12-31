#!/usr/bin/env python3
"""
pages: a picture, plain text or the test page, as a PDF of the right paper size. Runs only in the module's sandbox (a
throwaway user, no network): a picture is somebody else's bytes. The queue hands it over as /work/pages.py.

    pages.py image|text|test letter|legal|a4 <in> <out.pdf> [actual] [gray]

Exits 3 with a sentence on stderr for a file it can't print; the sentence reaches the AI.
"""
import sys

DPI, MARGIN = 300, 0.4   # inches; most printers can't reach the last quarter inch
PAPER = {'letter': (8.5, 11), 'legal': (8.5, 14), 'a4': (8.27, 11.69)}
TEXT_DPI = 600           # text is black dots only, so it's drawn finer
FONT = '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'
MAX_PIXELS = 120_000_000


def no(why):
    print(why, file=sys.stderr)
    sys.exit(3)


def image(path, paper, actual):
    from PIL import Image, ImageCms, ImageOps
    import io, warnings
    warnings.simplefilter('ignore')
    Image.MAX_IMAGE_PIXELS = None
    try:
        im = Image.open(path, formats=('JPEG', 'PNG', 'WEBP', 'GIF', 'BMP', 'TIFF'))
        if im.width * im.height > MAX_PIXELS:
            no(f'The picture is too big ({im.width} x {im.height}).')
        dpi = im.info.get('dpi')
        icc = im.info.get('icc_profile')
        im = ImageOps.exif_transpose(im)
        if im.mode in ('RGBA', 'LA', 'PA') or 'transparency' in im.info:
            im = im.convert('RGBA')     # see-through is paper
            back = Image.new('RGBA', im.size, 'white')
            back.alpha_composite(im)
            im = back.convert('RGB')
        elif icc and im.mode in ('RGB', 'CMYK'):
            try:
                im = ImageCms.profileToProfile(im, ImageCms.ImageCmsProfile(io.BytesIO(icc)), ImageCms.createProfile('sRGB'), outputMode='RGB')
            except (ImageCms.PyCMSError, OSError, ValueError):
                pass                    # a broken profile: the plain colors
        im = im.convert('RGB')
    except SystemExit:
        raise
    except Exception as e:
        no(f'The picture can\'t be read ({type(e).__name__}).')
    w, h = PAPER[paper]
    if im.width > im.height:            # a wide picture on paper turned sideways; the printer's step turns it back
        w, h = h, w
    room = ((w - 2 * MARGIN) * DPI, (h - 2 * MARGIN) * DPI)
    if actual:
        d = dpi[0] if dpi and 30 <= dpi[0] <= 2400 else 150
        scale = DPI / float(d)
        if im.width * scale > room[0] + 1 or im.height * scale > room[1] + 1:
            scale = min(room[0] / im.width, room[1] / im.height)
    else:
        scale = min(room[0] / im.width, room[1] / im.height)
    size = max(1, round(im.width * scale)), max(1, round(im.height * scale))
    page = Image.new('RGB', (round(w * DPI), round(h * DPI)), 'white')
    page.paste(im.resize(size, Image.LANCZOS), ((page.width - size[0]) // 2, (page.height - size[1]) // 2))
    return [page]


def wrapped(text, font, width):
    """The lines as they fit, broken at spaces, or inside a word longer than a line."""
    for line in text.split('\n'):
        line = line.rstrip()
        while line and font.getlength(line) > width:
            lo, hi = 1, len(line)
            while lo < hi:              # the most characters that fit
                mid = (lo + hi + 1) // 2
                lo, hi = (mid, hi) if font.getlength(line[:mid]) <= width else (lo, mid - 1)
            cut = line.rfind(' ', len(line) - len(line.lstrip()) + 1, lo + 1)
            cut = cut if cut > 0 else lo
            yield line[:cut].rstrip()
            line = line[cut:].lstrip()
        yield line


def text(path, paper, size=11):
    from PIL import Image, ImageDraw, ImageFont
    with open(path, encoding='utf-8') as f:
        t = f.read().replace('\r\n', '\n').replace('\r', '\n').replace('\t', '    ').replace('\ufe0f', '')
    font = ImageFont.truetype(FONT, round(size * TEXT_DPI / 72))
    blank = bytes(font.getmask('\U0010fffe'))
    lost = sorted({c for c in set(t) if not c.isspace() and c.isprintable() and bytes(font.getmask(c)) == blank})
    if lost:
        no(f'These characters can\'t be printed as text: {" ".join(lost[:10])}. Leave them out, or make a PDF.')
    t = ''.join(c for c in t if c.isprintable() or c == '\n')
    w, h = (round(x * TEXT_DPI) for x in PAPER[paper])
    edge, step = round(0.8 * TEXT_DPI), round(size * 1.45 * TEXT_DPI / 72)
    lines = list(wrapped(t.strip('\n'), font, w - 2 * edge))
    per, pages = (h - 2 * edge) // step, []
    for i in range(0, max(1, len(lines)), per):
        page = Image.new('L', (w, h), 255)
        d = ImageDraw.Draw(page)
        for n, line in enumerate(lines[i:i + per]):
            d.text((edge, edge + n * step), line, font=font, fill=0)
        pages.append(page.point(lambda v: 255 if v > 127 else 0, '1'))
    return pages


def test(path, paper):
    from PIL import Image, ImageDraw, ImageFont
    with open(path, encoding='utf-8') as f:
        name = f.read().strip()[:80]
    w, h = (round(x * DPI) for x in PAPER[paper])
    page = Image.new('RGB', (w, h), 'white')
    d = ImageDraw.Draw(page)
    big, small = ImageFont.truetype(FONT, 110), ImageFont.truetype(FONT, 46)
    m = round(MARGIN * DPI)
    d.rectangle((m, m, w - m, h - m), outline='black', width=4)     # all four sides on paper: nothing is cut off
    d.text((m + 120, m + 140), 'It prints.', font=big, fill='black')
    d.text((m + 120, m + 320), f'{name}\nPaper: {paper}. The frame should be whole on all four sides.', font=small, fill='black', spacing=24)
    for i, c in enumerate(('#00a0d8', '#d81b7a', '#f5d000', '#111111', '#d8322a', '#2a9d4a', '#2a4bd8')):
        d.rectangle((m + 120 + i * 270, 1000, m + 360 + i * 270, 1240), fill=c)
    for i in range(12):
        v = round(i * 255 / 11)
        d.rectangle((m + 120 + i * 157, 1320, m + 277 + i * 157, 1480), fill=(v, v, v))
    for i, pt in enumerate((6, 8, 10, 12)):
        d.text((m + 120, 1580 + i * 90), f'{pt} point: the quick brown fox jumps over the lazy dog', font=ImageFont.truetype(FONT, round(pt * DPI / 72)), fill='black')
    return [page]


def main(a):
    kind, paper, src, out = a[:4]
    pages = image(src, paper, 'actual' in a[4:]) if kind == 'image' else text(src, paper) if kind == 'text' else test(src, paper)
    if 'gray' in a[4:] and kind != 'text':
        pages = [p.convert('L') for p in pages]
    pages[0].save(out, 'PDF', resolution=TEXT_DPI if kind == 'text' else DPI, save_all=True, append_images=pages[1:],
                  **({} if kind == 'text' else {'quality': 93, 'subsampling': 0}))


if __name__ == '__main__':
    main(sys.argv[1:])
