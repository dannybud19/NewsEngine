---
version: 1
name: NewsEngine
description: A private market desk for one person. Calm like a private bank, exact like an instrument. Near-black layered surfaces, large calm headlines, mono numerals, one chart as the hero, and a single warm signal colour that means "you have not seen this".

fonts:
  sans: "Geist (variable, OFL, served locally)"      # headlines, sentences, labels, buttons
  mono: "Geist Mono (variable, OFL, served locally)" # every number, symbol, time and key

colors-dark:            # default
  canvas: "#08090a"
  surface-1: "#0f1012"   # main panels
  surface-2: "#16181b"   # selected, hover, raised
  surface-3: "#1e2125"   # chips, pressed
  hairline: "rgba(255,255,255,.07)"
  hairline-strong: "rgba(255,255,255,.14)"
  ink: "#f4f5f6"
  ink-2: "#a6abb3"
  ink-3: "#7d838c"       # never below 4.5:1 on its surface
  up: "#3ddc97"
  down: "#ff5d5d"
  signal: "#ffb547"      # unread, and nothing else
colors-light:           # follows the Mac's appearance
  canvas: "#f6f6f4"
  surface-1: "#ffffff"
  surface-2: "#f1f1ee"
  surface-3: "#e8e8e4"
  hairline: "rgba(12,10,9,.08)"
  hairline-strong: "rgba(12,10,9,.16)"
  ink: "#0c0a09"
  ink-2: "#56524e"
  ink-3: "#6f6a65"
  up: "#0b7a4b"
  down: "#c62f2f"
  signal: "#b86e00"
pill: always black, in both appearances. It is hardware.

type:                   # size/line, weight, tracking
  reason:   "28/34, 400, -0.02em, sans"      # 24/30 at 1280. The hero sentence
  price:    "44/48, 400, -0.03em, mono"      # 36/40 at 1280
  title:    "16/22, 500, -0.01em, sans"
  row:      "14/20, 400 or 500, sans"
  number:   "13/20, 450, mono, tabular"
  meta:     "12/16, 400, sans or mono"        # nothing smaller, anywhere
radius: { panel: 16, row: 12, chip: 999, pill-open: 22 }
space: [4, 8, 12, 16, 24, 32]
motion: { quick: "140ms", move: "300ms cubic-bezier(.2,.8,.2,1)", never: "bounce, pulse, loop, slide-in lists" }
---

# DESIGN.md

## The feeling

A founder glances at it between meetings and knows in two seconds. It should look expensive because
of what is missing: no boxes inside boxes, no labels that say what is already obvious, no decoration
that carries no meaning. Quiet is the normal state and has to look intended, never empty or broken.

## Where each idea comes from

| We take | From | How we use it |
|---|---|---|
| Restrained display weight, tight tracking, editorial calm. Colour as atmosphere, not decoration | ElevenLabs | The reason is one 28 px sentence at weight 400. One soft glow behind the hero |
| Depth from tone and soft light instead of lines. Fully round controls. Weights 320 to 400 at display size | Google Gemini | Panels differ by tone. Hairlines only between rows |
| Nocturnal private-bank mood, translucent pills, large quiet figures | Mercury | Price at 44 px, regular weight |
| Near-black ladder of surfaces, one accent, dense but luxurious | Linear | canvas, surface-1, 2, 3 and one signal colour |
| The chart is the screen. Line and fill carry the direction. Tabular numerals always | Robinhood | One wide chart, one line colour for the day, gradient fill to the last close |
| Light and dark are both first class. Small loaded colours for status only | Microsoft Fluent (Teams) | Follows the Mac's appearance |
| A black shape that belongs to the hardware, with curved shoulders | FocusIsland, DynamicNotchKit, MewNotch | The pill |
| Number, facts, wide chart, rows | stockbar, ticker | Order of the main panel |

Style guides read: VoltAgent/awesome-design-md and Meliwat/awesome-ios-design-md (MIT). They are third-party
analyses, not the companies' own documents. We borrow principles, never logos, names or proprietary fonts.

## Rules

1. **The reason is the hero.** Grade on a small line above it, sentence below, price beside it. A cause is
   never shown without its grade.
2. **Sans for language, mono for data.** A sentence is never set in mono. A number is never set in sans.
3. **One signal colour.** Amber means unread. Selection is tone (surface-2), focus is a 2 px ink ring.
4. **Direction has three carriers:** colour, arrow or sign, and the side of the close line. Never colour alone.
   A line has one colour for the whole day: the last price against the last close. It does not change where it
   touches the close; the dashed line shows the side. In the small charts a day under 1% is grey, without a fill.
5. **One glow.** A very soft radial light behind the hero, tinted by the day's direction, neutral when flat
   (under 1%). At most 10% opacity. It never moves.
6. **Tone before lines.** A border needs a reason. No box inside a box.
7. **Say it once.** An alert's sentence appears once in the main panel; other places point to it. A headline
   that stands in the list is not repeated above the chart.
8. **Quiet is designed.** Five calm lines, one sentence, no apology. The news panel is as high as the news of
   the day and the chart takes the rest, so no half panel stands empty.
9. **Honest states look calm too:** old prices, offline, alerts on hold. Plain words, no red banners. A number
   that can stand for hours is the number of now, or its time stands beside it.
   On a weekend the page is Friday's page: its prices, line, alerts and reasons stay together, and each says Friday.
   An alert is read only after its sentence stood on screen, so Friday's waits until Tuesday if it has to. A flat
   evening takes at most 15% of the chart, behind a visible break in the time axis.
10. **Nothing leaves the Mac.** Fonts, icons and scripts are served locally. Strict CSP.

## Do not

A permanent list of shortcuts (the keys work, and `?` in the header lists them), engine words such as "tier" or
"quieter", gradients on text, neon, glass on glass, drop shadows inside the page, emoji, all-caps labels, badges in rows,
skeleton shimmer, more than six type sizes on one screen, a second accent, candles, volume, a price tape.
