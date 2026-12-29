# Copyright (C) 2026 Chokri Hammedi (blue0x1) <https://github.com/blue0x1>
"""The About page: PS4 Multiboot's dark smoke with sparks drifting up, the author's picture in a
glowing ring, the title in gold and the credits. The background and the title are pictures
(share/about); the author's GitHub picture is downloaded once (when online) and kept in ~/.cache.

At 4K a whole frame is slow on the PS4's CPU, so the page is painted once (`page`) and each frame
only puts back and draws again the small parts that move."""

import math
import os
import random
import threading
import urllib.request

from . import i18n, ui

pygame = ui.pygame

SERIF = "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf"
SERIF_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf"
AVATAR_URL = "https://github.com/blue0x1.png?size=460"
AVATAR_CACHE = os.path.expanduser("~/.cache/ps5-on-ps4/blue0x1-460.png")
PICTURES = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))), "share/about")

GOLD_TOP, GOLD_BOTTOM = (255, 236, 170), (196, 120, 40)
# The page is dark in every theme.
BRIGHT, QUIET, FAINT, GOLD = (240, 236, 230), (178, 168, 156), (136, 128, 120), (226, 184, 92)

CREDITS = [
    ("KytyPS5", "the PS5 emulator"),
    ("PS4 Linux", "the kernel"),
    ("Mesa", "the PS4 GPU drivers"),
    ("fail0verflow", "PS4 GPU patches"),
    ("pygame and SDL", "this home screen"),
    ("Inter", "the font"),
    ("DiceBear", "cartoon avatars"),
    ("Lorem Picsum", "photo avatars"),
    ("Noto Emoji", "animated avatars"),
    ("smbnetfs", "games from a PC"),
]


def _font(size, bold):
    path = SERIF_BOLD if bold else SERIF
    if not os.path.exists(path):
        path = None
    return pygame.font.Font(path, max(6, ui.px(size)))


def _spaced(text, size, bold, spacing, color):
    font = _font(size, bold)
    glyphs = [font.render(ch, True, color) for ch in text]
    gap = ui.px(size * spacing)
    width = sum(g.get_width() for g in glyphs) + gap * max(0, len(glyphs) - 1)
    out = pygame.Surface((max(1, width), font.get_height()), pygame.SRCALPHA)
    x = 0
    for g in glyphs:
        out.blit(g, (x, 0))
        x += g.get_width() + gap
    return out


def _gold(target, text, size, x, y, anchor="midtop", spacing=0.12):
    """Engraved gold letters: a gold gradient with a dark edge and shadow."""
    shape = _spaced(text, size, True, spacing, (255, 255, 255))
    w, h = shape.get_size()
    gold = pygame.Surface((w, h), pygame.SRCALPHA)
    for i in range(h):
        k = 0.5 + 0.5 * math.cos(i / max(1, h - 1) * math.pi * 1.2)
        color = tuple(int(GOLD_BOTTOM[j] + (GOLD_TOP[j] - GOLD_BOTTOM[j]) * k) for j in range(3))
        pygame.draw.line(gold, color + (255,), (0, i), (w, i))
    gold.blit(shape, (0, 0), special_flags=pygame.BLEND_RGBA_MIN)
    dark = _spaced(text, size, True, spacing, (40, 16, 4))
    rect = gold.get_rect(**{anchor: (ui.px(x), ui.px(y))})
    step = max(1, ui.px(size / 20))
    for dx, dy in ((-step, 0), (step, 0), (0, -step), (0, step), (step * 2, step * 2)):
        target.blit(dark, rect.move(dx, dy))
    target.blit(gold, rect)


LIGHTS = []


def _glow(radius, color):
    """A soft round light on black, to add to the picture."""
    if not LIGHTS:                      # In white, made once.
        small = pygame.Surface((64, 64))
        for y in range(64):
            for x in range(64):
                small.set_at((x, y), (int(255 * max(0.0, 1 - math.hypot(x - 31.5, y - 31.5) / 31.5) ** 2),) * 3)
        LIGHTS.append(small)
    light = LIGHTS[0].copy()
    light.fill(tuple(min(255, int(v)) for v in color), special_flags=pygame.BLEND_RGB_MULT)
    return pygame.transform.smoothscale(light, (radius * 2, radius * 2)).convert()


class AboutArt:
    """draw(c, dt, online) paints the page. Positions are in layout units (720 high)."""
    SPARKS = 150
    FACE_Y, FACE_R = 137, 69            # The author's picture: middle and radius.
    TITLE_Y = 263

    def __init__(self, versions):
        self.versions = versions        # (system version, KytyPS5 version)
        self.avatar = None
        self.avatar_state = "none"      # none, loading, ready, failed
        self.page = None                # The page as it is now, without what moves.
        self.shown_avatar = None
        self.t = 0.0
        self.whole = True               # Draw everything in the next frame.
        self.old = []                   # Where the last frame drew something that moves.

    def _load_avatar(self, online):
        if self.avatar_state != "none":
            return
        if os.path.exists(AVATAR_CACHE):
            try:
                self.avatar = pygame.image.load(AVATAR_CACHE)
                self.avatar_state = "ready"
                return
            except (pygame.error, OSError):
                pass
        if not online:
            return
        self.avatar_state = "loading"

        def work():
            try:
                request = urllib.request.Request(AVATAR_URL, headers={"User-Agent": "ps5-on-ps4"})
                with urllib.request.urlopen(request, timeout=12) as reply:
                    data = reply.read(2_000_000)
                os.makedirs(os.path.dirname(AVATAR_CACHE), exist_ok=True)
                with open(AVATAR_CACHE + ".part", "wb") as f:
                    f.write(data)
                os.replace(AVATAR_CACHE + ".part", AVATAR_CACHE)
                self.avatar = pygame.image.load(AVATAR_CACHE)
                self.avatar_state = "ready"
            except Exception:
                self.avatar_state = "failed"

        threading.Thread(target=work, daemon=True).start()

    # The page, painted once.

    def _paint(self, c):
        """Paints the page with everything on it; returns the parts [(x, y, w, h)] from top to bottom."""
        cx, parts = ui.W / 2, []

        def words(text, size, x, y, color, bold=False):
            text = c.t.fit(text, size, ui.W - 60, bold)
            c.text(text, size, x + 0.7, y + 1.3, (0, 0, 0), bold, "midtop")
            c.text(text, size, x, y, color, bold, "midtop")

        parts.append((cx - 140, 0, 280, 205))
        r = self.FACE_R
        light = _glow(ui.px(r + 62), (200, 100, 30))
        c.s.blit(light, light.get_rect(center=(ui.px(cx), ui.px(self.FACE_Y))), special_flags=pygame.BLEND_RGB_ADD)
        c.circle((14, 10, 10), cx, self.FACE_Y, r + 8)
        c.circle(GOLD, cx, self.FACE_Y, r + 8, 2.4)
        if self.avatar is not None:
            size = ui.px(r * 2)
            face = pygame.transform.smoothscale(self.avatar.convert_alpha(), (size, size))
            face.blit(ui.circle_mask(size), (0, 0), special_flags=pygame.BLEND_RGBA_MULT)
            c.s.blit(face, face.get_rect(center=(ui.px(cx), ui.px(self.FACE_Y))))
        else:
            c.circle((70, 48, 24), cx, self.FACE_Y, r)
            c.text("B", 56, cx, self.FACE_Y, BRIGHT, True, "center")
        parts.append((cx - 200, 205, 400, 104))
        title = pygame.image.load(os.path.join(PICTURES, "title.png")).convert_alpha()
        title = pygame.transform.smoothscale(title, self.title_size)
        c.s.blit(title, title.get_rect(center=(ui.px(cx), ui.px(self.TITLE_Y))))
        for side in (-1, 1):            # The gold lines, fading outwards from a small diamond.
            for i in range(44):
                c.rect(GOLD + (int(255 * (1 - i / 44)),), cx + side * (40 + i * 5) - (5 if side < 0 else 0), 313, 5, 1.4)
            x = cx + side * 31
            c.polygon(GOLD, [(x - 4, 313.7), (x, 309.7), (x + 4, 313.7), (x, 317.7)])
        parts.append((cx - 270, 309, 540, 45))
        words("PS5 games on a PS4", 19, cx, 326, QUIET)
        parts.append((cx - 350, 360, 700, 115))
        words("Created by", 16, cx, 376, FAINT)
        words("Chokri Hammedi", 31, cx, 397, BRIGHT, True)
        words("github.com/blue0x1", 17, cx, 440, GOLD)
        parts.append((cx - 350, 484, 700, 34))
        words(i18n.upper("Thanks to"), 13, cx, 494, GOLD, True)
        column = min(220, (ui.W - 100) / 5)
        for i, (name, what) in enumerate(CREDITS):
            x, y = cx + (i % 5 - 2) * column, 524 + i // 5 * 61
            if i % 5 == 0:
                parts.append((0, y - 4, ui.W, 58))
            words(c.t.fit(name, 18, column - 12, True), 18, x, y, BRIGHT, True)
            words(c.t.fit(what, 14, column - 12), 14, x, y + 25, QUIET)
        parts.append((cx - 350, 644, 700, 24))
        words("Version {}   ·   KytyPS5 {}".format(*self.versions), 13, cx, 648, FAINT)
        return parts

    def _build(self, c):
        size = c.s.get_size()
        page = pygame.image.load(os.path.join(PICTURES, "background.png")).convert()
        page = pygame.transform.smoothscale(page, size).convert(c.s)
        self.title_size = (ui.px(1115 / 3), ui.px(353 / 3))
        full = page.copy()
        parts = self._paint(ui.Canvas(full, c.t))
        self.parts, screen = [], page.get_rect()
        if self.page is None:           # Opened: the parts appear from top to bottom.
            self.t = 0.0
            for i, part in enumerate(parts):
                rect = pygame.Rect(*(ui.px(v) for v in part)).clip(screen)
                self.parts.append((0.15 + i * 0.26, rect, page.subsurface(rect).copy(), full.subsurface(rect).copy()))
            self.page = page
        else:
            self.page = full
        self.shown_avatar = self.avatar
        self.whole = True
        # The light around the picture, brighter: faded in and out over the page.
        cx, r = ui.W / 2, self.FACE_R
        reach = ui.px(r + 62)
        self.halo = pygame.Rect(0, 0, reach * 2, reach * 2)
        self.halo.center = (ui.px(cx), ui.px(self.FACE_Y))
        self.halo.clamp_ip(screen)
        self.halo_bright = full.subsurface(self.halo).copy()
        light = _glow(reach, (150, 74, 22))
        inside = light.get_width() // 2
        pygame.draw.circle(light, (0, 0, 0), (inside, inside), ui.px(r + 8))
        middle = (ui.px(cx) - self.halo.x, ui.px(self.FACE_Y) - self.halo.y)
        self.halo_bright.blit(light, light.get_rect(center=middle), special_flags=pygame.BLEND_RGB_ADD)
        # The light that runs around the ring, and the ring's shape to cut it with.
        self.ring = pygame.Surface(self.halo.size)
        pygame.draw.circle(self.ring, (255, 255, 255), middle, ui.px(r + 8), max(2, ui.px(2.4)))
        self.ring_light = _glow(ui.px(44), (255, 235, 180))
        # The light that crosses the title, and the letters' shape to cut it with.
        shape = pygame.image.load(os.path.join(PICTURES, "title-shape.png")).convert()
        self.letters = pygame.transform.smoothscale(shape, self.title_size).convert(c.s)
        self.title = self.letters.get_rect(center=(ui.px(cx), ui.px(self.TITLE_Y)))
        w, h = ui.px(110), self.title.height
        band = pygame.Surface((64, 1))
        for x in range(64):
            k = math.sin(x / 63 * math.pi) ** 2
            band.set_at((x, 0), (int(190 * k), int(180 * k), int(150 * k)))
        band = pygame.transform.smoothscale(band, (w, 1))
        self.shine = pygame.Surface((w + h // 2, h))
        for y in range(h):              # Leaning to the right.
            self.shine.blit(band, ((h - y) // 2, y))
        self.shine = self.shine.convert(c.s)
        # Sparks: ready pictures in 3 sizes and 8 strengths.
        self.dots = []
        for radius, color in ((3.2, (255, 150, 60)), (4.4, (255, 170, 70)), (15, (90, 46, 18))):
            self.dots.append([_glow(max(2, ui.px(radius)), tuple(v * (k + 1) / 8 for v in color)) for k in range(8)])
        self.sparks = [self._spark(True) for _ in range(self.SPARKS)]

    @staticmethod
    def _spark(anywhere=False):
        big = random.random() < 0.08
        life = random.uniform(7, 16)
        return {"x": random.uniform(0, ui.W), "y": random.uniform(0, ui.H) if anywhere else ui.H + 5,
                "vx": random.uniform(-6, 6), "vy": -random.uniform(19, 65) * (0.45 if big else 1),
                "life": life, "age": random.uniform(0, life) if anywhere else 0.0,
                "phase": random.uniform(0, math.tau), "flicker": random.uniform(1.5, 4.5),
                "light": 0.45 + 0.55 * random.random(), "kind": 2 if big else random.randrange(2)}

    # Each frame.

    def _move_sparks(self, dt):
        for i, s in enumerate(self.sparks):
            s["age"] += dt
            if s["age"] >= s["life"] or s["y"] < -8:
                self.sparks[i] = s = self._spark()
            s["x"] += (s["vx"] + 9 * math.sin(s["age"] * 0.8 + s["phase"])) * dt
            s["y"] += s["vy"] * dt

    def draw(self, c, dt, online, whole=False):
        self._load_avatar(online)
        target = c.s
        if self.page is None or self.page.get_size() != target.get_size() or (
                self.avatar is not self.shown_avatar and not self.parts):
            self._build(c)
        self.t += dt
        t, page, dirty = self.t, self.page, []
        for part in list(self.parts):   # The parts still appearing.
            start, rect, before, after = part
            k = min(1.0, max(0.0, (t - start) / 0.6))
            if k <= 0:
                continue
            page.blit(before, rect)
            after.set_alpha(int(255 * k * k * (3 - 2 * k)))
            page.blit(after, rect)
            dirty.append(rect)
            if k >= 1:
                self.parts.remove(part)
        if self.whole or whole:
            target.blit(page, (0, 0))
            self.whole = False
        else:
            for rect in self.old + dirty:
                target.blit(page, rect, rect)
        moving = []
        shown = min(1.0, max(0.0, (t - 0.9) / 0.8))
        if shown > 0:
            self.halo_bright.set_alpha(int(255 * shown * (0.5 - 0.5 * math.cos((t - 0.9) * 2.1))))
            target.blit(page, self.halo, self.halo)
            target.blit(self.halo_bright, self.halo)
            moving.append(self.halo)
            angle, r = t * 1.3, ui.px(self.FACE_R + 7)
            spot = self.ring_light.get_rect(center=(int(ui.px(ui.W / 2) + r * math.cos(angle)),
                                                    int(ui.px(self.FACE_Y) + r * math.sin(angle))))
            light = self.ring_light.copy()
            light.blit(self.ring, (0, 0), spot.move(-self.halo.x, -self.halo.y), special_flags=pygame.BLEND_RGB_MULT)
            target.blit(light, spot, special_flags=pygame.BLEND_RGB_ADD)
        cross = ((t - 1.6) % 4.5) / 1.5
        if t > 1.6 and cross < 1:
            w, h = self.shine.get_size()
            x = int(-w + cross * (self.title.width + w))
            light = self.shine.copy()
            light.blit(self.letters, (0, 0), (x, 0, w, h), special_flags=pygame.BLEND_RGB_MULT)
            left, right = max(0, x), min(self.title.width, x + w)
            if right > left:
                at = pygame.Rect(self.title.x + left, self.title.y, right - left, h)
                target.blit(light, at, (left - x, 0, right - left, h), special_flags=pygame.BLEND_RGB_ADD)
                moving.append(at)
        self._move_sparks(dt)
        for s in self.sparks:
            fade = min(s["age"] / 1.2, 1.0, (s["life"] - s["age"]) / 2)
            light = fade * s["light"] * (0.65 + 0.35 * math.sin(s["age"] * s["flicker"] * 6.28))
            if light > 0.06:
                dot = self.dots[s["kind"]][min(7, int(light * 8))]
                moving.append(target.blit(dot, dot.get_rect(center=(ui.px(s["x"]), ui.px(s["y"]))),
                                          special_flags=pygame.BLEND_RGB_ADD))
        # The button hints at the bottom are drawn after this, each frame.
        moving.append(pygame.Rect(0, ui.px(ui.H - 62), target.get_width(), target.get_height() - ui.px(ui.H - 62)))
        self.old = moving
