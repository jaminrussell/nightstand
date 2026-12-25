# UI/UX and frontend specification

Status: design, ready to build. No code exists yet. Date: 2026-12-25.
Pair document: `docs/SPEC-BACKEND.md`. That file owns endpoints and JSON. This file owns screens, words, states and behaviour. Section 9 lists what the UI needs from the API.

**Reader:** one person, on her phone, who wants her next book on her Kobo Libra Colour.
**The job:** find a book, tap once, always know where it is.
**Working name:** *Nightstand*. It is one constant (`APP_NAME`) plus the manifest. "Kobo" is a Rakuten trademark, so use it for the device, not for the app.

---

## 1. Rules that settle arguments

1. **One tap sends a book.** Search row → `Send`. No format, server or shelf questions unless we truly need her.
2. **No state is a dead end.** Each state shows what is happening, or gives her a button. A spinner with no time limit is a bug.
3. **The server proves it, then the UI says it.** Never show "On your Kobo" because a file is ready. Show it only after the Kobo fetches the whole file.
4. **The Kobo is not "connected".** It calls us when it syncs, then goes quiet. We show "Last synced 2 hours ago". We never show "Online" or a green "Connected" light.
5. **Her words, not ours.** No "request", "job", "queue", "ingest", "indexer", "KEPUB" or error codes outside *Technical details*.
6. **Covers carry the colour.** The interface stays quiet paper and ink.

### Lessons from the last attempt

| What failed | What the UI now guarantees |
|---|---|
| 25 of 35 books sat in `SEARCHING` with no message | Time limits on every working state (4.3). Then `Pick a copy` or `Needs your help`, with actions |
| Audiobooks arrived in place of books | Audiobooks never appear as a normal choice. The picker says how many files it hid, and why |
| Several tools to juggle | One app: discover, send, track, set up |

---

## 2. Design system: Calm Paper & Ink

### 2.1 The one memorable thing: the ribbon

Each book that is hers has a **ribbon bookmark** hanging from the top right of its cover. Its colour and icon give the state on every screen: Discover, Search, series pages, My Kobo. Books that are not hers have no ribbon.

- Size: 18 px wide, 30 px tall on rail covers; 24 × 40 px on the detail cover. Swallowtail notch by `clip-path`. Right inset 10 px, top −3 px.
- Fill is the state colour, icon is white. The ribbon uses the light-mode fills in both themes, because it sits on a cover.
- It is never the only signal. The same state always appears as text under or beside the cover.
- When a state changes on screen, the ribbon drops in once (240 ms). This is the only decorative motion in the app.

Everything else stays plain: no gradients, no glow, no paper texture, no all-caps labels.

### 2.2 Colour

**Deep teal is the only action colour.** Amber means exactly one thing, "your turn: sync your Kobo", so do not use it as a brand accent.

| Token | Day | Evening | Use |
|---|---|---|---|
| `paper` | `#FAF7F2` | `#1B1613` | Page |
| `card` | `#FFFFFF` | `#26201B` | Drawers, inputs, hero, menus |
| `sunken` | `#F1ECE3` | `#14100E` | Skeletons, tracks, cover backing |
| `line` | `#E4DCD0` | `#3A312A` | Dividers (decorative only) |
| `control` | `#8C8278` | `#7D7168` | Input and outline-button borders (3:1 or better) |
| `ink` | `#1C1917` | `#F3EBDD` | Headings, body |
| `ink-2` | `#57504A` | `#C9BDAE` | Secondary text |
| `ink-3` | `#6F675F` | `#A3968A` | Hints, timestamps |
| `accent` | `#0F766E` | `#5EC4B6` | Buttons, links, focus, selected tab |
| `accent-press` | `#115E59` | `#7DD3C7` | Pressed, hover |
| `on-accent` | `#FFFFFF` | `#0E1F1C` | Text on accent |

State colours, as text on tint:

| State family | Day | Evening | Ribbon fill |
|---|---|---|---|
| `working` | `#115E59` on `#DCEDE9` | `#5EC4B6` on `#17332F` | `#0F766E` |
| `ready` | `#8A4B08` on `#FBEBCB` | `#E9B45F` on `#3D2C12` | `#8A4B08` |
| `onkobo` | `#3F6212` on `#E8EFD6` | `#A9C77A` on `#28321A` | `#3F6212` |
| `help` | `#9F1239` on `#FBE4E6` | `#F29BA7` on `#421C24` | `#9F1239` |
| `neutral` | `#57504A` on `#F1ECE3` | `#C9BDAE` on `#332B25` | `#57504A` |

Contrast is calculated. Every ink, accent and state pair is 4.6:1 or better on `paper`, `card` and `sunken`. Every pill is 5.7:1 or better. `control` is 3.2:1 or better.

**Theme choice:** Day (default), Evening, or Match my phone. Stored in `localStorage`, set as `data-theme` on `<html>` before first paint. Evening is a warm brown, not black. Do not dim covers.

### 2.3 Type

Two self-hosted variable fonts, Latin subset, no Google Fonts request:

- **Newsreader** (`@fontsource-variable/newsreader`): titles, headings, synopsis. Use the weight-only file (55 KB). The optical-size file is 131 KB and breaks the font budget.
- **Plus Jakarta Sans** (`@fontsource-variable/plus-jakarta-sans`): all controls, metadata, status (26 KB).

Load no italic files. In a sentence, set a book title in weight 600, not italic, and set `font-synthesis: none`.

| Token | Mobile | Desktop | Font and weight |
|---|---|---|---|
| `display` | 30/34 | 40/44 | Newsreader 500, −0.01em |
| `title` | 24/29 | 28/33 | Newsreader 500 |
| `section` | 20/26 | 22/28 | Newsreader 550 |
| `synopsis` | 17/27 | 18/29 | Newsreader 400, max 66ch |
| `body` | 16/24 | 16/24 | Jakarta 400 |
| `label` | 15/20 | 15/20 | Jakarta 600 (buttons) |
| `book-title` | 14/18 | 15/19 | Jakarta 600, 2-line clamp |
| `meta` | 13/18 | 13/18 | Jakarta 500 |

Inputs are always 16 px or more, or iOS zooms the page. Sentence case everywhere. Use tabular figures for percentages. Layout must hold at 200% text size.

### 2.4 Space, shape, depth, motion

- 4 px base. Page gutter: 20 px mobile, 32 px tablet, 40 px desktop.
- Radius: cover 4 px (books have square corners), control 10 px, card and drawer 16 px, pill full.
- Cover depth: `0 1px 2px rgb(60 42 24 / .18), 0 8px 18px -8px rgb(60 42 24 / .28)`, plus a 1 px inner edge at 8% ink so white covers do not vanish into the page. In Evening, use the inner edge only.
- Drawers get one shadow. List rows and sections get none; whitespace and `line` separate them.
- Motion: press 80 ms, drawer 220 ms `cubic-bezier(.2,.8,.2,1)`, cover-to-detail View Transition 260 ms where supported. With `prefers-reduced-motion`, use 0 ms and static skeletons.

### 2.5 Covers

- Box is always `aspect-ratio: 2/3`, so nothing shifts on load.
- Within 12% of 2:3: `object-fit: cover`. Otherwise `contain` on `sunken`, so square art is not cropped.
- Load from our server only, at 160, 320 or 640 px wide, with `srcset`/`sizes`. First hero cover: `fetchpriority="high"`. Covers below the fold: `loading="lazy"`.
- Missing or failed cover: a plain typeset cover with the title in Newsreader and the author below, on `sunken`. No invented artwork.

---

## 3. Structure and navigation

### 3.1 Tabs

| Tab | Route | Badge |
|---|---|---|
| Discover | `/` | None |
| Search | `/search` | None |
| My Kobo | `/shelf` | Amber count: ready to sync |
| Activity | `/activity` | Rose count: needs her help |

**Settings lives behind a labelled gear on Activity**, and has its own sidebar row on desktop. Reason: Activity is used weekly and Settings about once, so they do not deserve equal space. A "needs help" banner on My Kobo and Discover links to Activity.

- **Mobile (< 768 px):** bottom bar, 64 px plus `env(safe-area-inset-bottom)`. Icon and label always. Selected tab: filled icon, `accent`, weight 700. Tapping the current tab scrolls to top; on Search it focuses the field.
- **Tablet (768–1099 px):** 76 px icon rail with labels under the icons.
- **Desktop (≥ 1100 px):** 232 px sidebar, collapsible to 76 px (remembered). Kobo summary at the bottom: "Kobo Libra Colour, last synced 2 hours ago". `/` focuses search.

### 3.2 Routes

```
/                         Discover
/browse/:slug             One shelf, genre or mood as a grid
/search?q=&type=          Search (all | title | author | series)
/book/:workId             Book detail
/series/:seriesId         Series in reading order
/author/:authorId         Author page
/shelf?show=              My Kobo (all | ready | on-kobo | reading | finished)
/activity                 Activity
/settings                 Settings
/settings/kobo            Kobo setup wizard (?step=1..3)
/login                    PIN or password, only if the server asks for one
```

My Kobo is at `/shelf`, not `/kobo`, because `/kobo/<token>` belongs to the device sync API. The two must not share a path.

**Book detail is a full page, not a sheet.** Swipe-back, deep links and refresh then work for free, and the page does not fight a nested scroll. Leaving it returns her to the exact scroll position, vertical and in each rail.

**Drawers are for short tasks only:** pick a copy, upload, how to sync, remove from Kobo. Each sets `?drawer=<name>`, so Back closes it. Bottom sheet on mobile, 520 px centred dialog on desktop. Always a visible close button. No drag handle, because we do not support drag.

### 3.3 Mobile ground rules

- Touch targets are 44 × 44 px or more, with 8 px between them.
- Use `100dvh`, never `100vh`. `viewport-fit=cover` with safe-area padding.
- Rails scroll inside `overflow-x: auto; overscroll-behavior-x: contain`. The page body never scrolls sideways at 320 px or wider. Do not hide a bug with `overflow-x: hidden` on `body`.
- Nothing needs hover or a long press.

---

## 4. Book states: the core of the product

### 4.1 One vocabulary

One function, `bookState(book)`, turns API data into this table. Every pill, ribbon, button and filter uses it. No component reads raw status strings.

| UI state | From backend | Pill text | Family, icon | Helper line |
|---|---|---|---|---|
| `none` | not hers | (no pill) | | |
| `finding` | `QUEUED`, `SEARCHING` | Finding copy… | working, search | Usually takes under a minute |
| `downloading` | `DOWNLOADING` | Downloading… 42% | working, down arrow | Omit % if unknown. Never fake it |
| `preparing` | `CONVERTING` | Preparing for Kobo… | working, book | Almost there |
| `ready` | `READY_TO_SYNC` | Ready to sync | ready, sync | Tap Sync on your Kobo Libra Colour |
| `onKobo` | `SYNCED_TO_KOBO` | On your Kobo ✓ | onkobo, check | Sent today at 4:12 pm |
| `reading` | synced, 1–99% | 42% read | onkobo, open book | As of your last sync |
| `finished` | device says finished | Finished | onkobo, check | Finished 12 December |
| `pick` | `NEEDS_PICK` | Pick a copy | help, stack | We found 4 possible copies |
| `help` | `FAILED` | Needs your help | help, exclamation | One plain reason, then buttons |
| `leaving` | removal pending | Leaves at next sync | neutral, minus | Still in your library |
| `library` | in library, not on Kobo | In your library | neutral, bookmark | |

"Finished" comes from the device's own reading status, not from 100%. Many readers stop before the back matter.

### 4.2 The primary button

| State | Primary | Secondary |
|---|---|---|
| `none` | **Send to Kobo** | Upload EPUB (text button) |
| `finding`, `downloading`, `preparing` | Progress button with the pill text, disabled | Cancel |
| `ready` | **Ready to sync** (opens *How to sync*) | Remove from Kobo |
| `onKobo`, `reading`, `finished` | **On your Kobo ✓** (status, not a button) | Remove from Kobo |
| `pick` | **Pick a copy** | Upload EPUB |
| `help` | **Try again** | Pick a copy, Upload EPUB |
| `leaving` | **Keep on Kobo** | |
| `library` | **Send to Kobo** (ready at once, no new search) | Choose a different file |

After the first tap, the button changes at once to "Finding copy…". That is the *only* optimistic step. If the POST fails, it reverts and says why. Double taps send one request; the server must also treat a repeat as the same request.

Before the first Kobo setup, "Send to Kobo" still works. The `ready` helper becomes "Set up your Kobo to receive this", linked to the wizard.

### 4.3 Nothing hangs

The backend owns the time limits and always moves a book to `pick` or `help`. The UI has its own watchdog as a second line of defence:

| State | Soft limit: add "Taking longer than usual" + Pick a copy + Upload EPUB | Hard limit: show as `help` |
|---|---|---|
| Finding | 45 s | 3 min |
| Downloading, no new bytes | 60 s | 10 min |
| Preparing | 45 s | 3 min |

The watchdog compares the server's `now` with `state_changed_at` or `progress_at`, so a wrong phone clock cannot trigger it.

### 4.4 Ready, but not arriving

If `last_sync_at` is later than `ready_at` and the book is still `ready`, the Kobo synced and did not fetch the file. Change the helper to: **"Your Kobo synced but hasn't downloaded this yet. Tap its cover on the Kobo, or tap Sync again."** This is a likely point of confusion, so do not skip it.

*How to sync* drawer:
1. Wake your Kobo and check that Wi-Fi is on.
2. On the Home screen, tap the sync icon (two circling arrows) at the top.
3. Your book appears in My Books.

The drawer stays live. When the fetch completes it changes to "*Fourth Wing* is on your Kobo." Check the wording and icon position against her device before release.

### 4.5 Reasons and words

The API returns a stable `reason` code. The UI owns the text.

| `reason` | Message | Actions, first is primary |
|---|---|---|
| `no_match` | We couldn't find a copy of this book. | Upload EPUB, Try again |
| `only_wrong_format` | We only found audiobooks or files that won't work on a Kobo. | Upload EPUB, See what we found |
| `source_down` | A book source isn't responding. Your other books are fine. | Try again, Upload EPUB |
| `download_failed` | The download stopped before it finished. | Try again, Pick a copy |
| `bad_file` | That file was damaged, so we didn't send it. | Pick a copy, Upload EPUB |
| `locked_file` | This file is copy-protected, so your Kobo can't open it from here. | Pick a copy, Upload EPUB |
| `prepare_failed` | We couldn't prepare this file for your Kobo. | Pick a copy, Upload EPUB |
| `timed_out` | This took too long, so we stopped. | Try again, Pick a copy |
| anything else | Something went wrong with this book. | Try again, Upload EPUB |

*Technical details* (collapsed) shows the raw code, source, time and ID, with a copy button, so a reader can share it with the server admin.

---

## 5. Screens

### 5.1 Discover

```
┌──────────────────────────────┐
│ Discover                     │
│ ┌──────────────────────────┐ │
│ │ ┌─────┐ Continue your    │ │
│ │ │cover│ series           │ │
│ │ │ #3  │ Onyx Storm       │ │
│ │ └─────┘ Book 3 of The    │ │
│ │         Empyrean         │ │
│ │ [ Send to Kobo ] Not now │ │
│ └──────────────────────────┘ │
│ (Romantasy)(Slow burn)(Cozy →│
│ Trending now         See all │
│ ▯ ▯ ▯→                       │
│ Romantasy & fantasy  See all │
│ ▯ ▯ ▯→                       │
├──────────────────────────────┤
│ Discover Search My Kobo Activ│
└──────────────────────────────┘
```

**Hero.** One card, no carousel, no auto-advance. First match wins:
1. She finished book *N* of a series and *N+1* is released and not hers → "Continue your series".
2. She is 70% or more through book *N*, same test → "Next in your series".
3. Otherwise a spotlight from Trending: cover, title, author, first two sentences of the synopsis, `See the book`.

"Not now" hides that suggestion for 30 days. If the next book is unreleased, show "Book 4 comes out 12 May 2027" on the series page, not in the hero.

**Chips.** Genres: Romantasy, Romance, Thrillers, Sci-fi, Mystery, Historical. Moods: Slow burn, Enemies to lovers, Cozy, Twisty, Found family, Short reads. Each opens `/browse/:slug`. The server lists the chips, and drops any that return fewer than 12 books. A chip must never open an empty page.

**Rails, in order:** Trending now, Romantasy & fantasy, Popular romance, Gripping thrillers, Sci-fi, New releases, Free classics. Free classics has the line "Free, and ready in seconds".

- 20 books per rail, plus `See all`.
- Card width: 124 px mobile (2.7 visible, so scrolling is obvious), 152 px desktop. Desktop adds previous and next buttons.
- Card: cover, title (2 lines), author (1 line), state text if hers. The whole card is one link. No send button on rails: covers sell, the detail page sends.
- The same book appears once in the first three rails.
- Each rail loads and fails alone. A failed rail with cached data shows the cached data. With none, it is hidden. If all fail: "Discover isn't loading right now." with `Try again` and `Go to My Kobo`.

### 5.2 Search

- Field focuses on a tab tap, not on Back. `type="search"`, `enterkeyhint="search"`, autocorrect off. Clear button.
- Debounce 250 ms, 2 characters minimum. Cancel old requests with `AbortSignal`. Keep old results at 60% opacity while new ones load. An old response must never replace a newer one.
- Chips: All, Title, Author, Series. Changing a chip keeps the text. `q` and `type` live in the URL (`replace`, so Back does not step through letters).
- In All, a strong author or series match goes on top as one row: "Sarah J. Maas, author, 16 books".
- Book row, 104 px: cover 60 × 90, title, author, "Book 2 of The Empyrean", year. On the right a `Send` button, or the state pill if hers. The row opens detail; `Send` is a separate target.
- One row per work, not per edition. An ISBN finds its book.
- Before typing: recent searches (last 8, on this phone, each removable, `Clear all`), then genre chips.
- Correction: "Showing results for **Sarah J. Maas**. Search for *sara j mass* instead."
- No results: "No books match "…". Try just the author's last name, or upload the file if you have it." with `Upload EPUB`.
- Error: "Search isn't responding." with `Try again`. Do not show this as "no results".

### 5.3 Book detail

```
┌──────────────────────────────┐
│ ‹ Back                       │
│          ┌────────┐▌         │
│          │ cover  │▌ ribbon  │
│          │180×270 │          │
│          └────────┘          │
│    A Court of Mist and Fury  │
│         Sarah J. Maas  ›     │
│ [Book 2 of 5 · A Court of… ›]│
│ [      Send to Kobo        ] │
│        Upload EPUB           │
│  ★ 4.6 (2.1M)  624 pages 2016│
│ Synopsis, five lines…  More  │
│ (Fantasy)(Romance)(Fae)      │
│ More in this series  ▯ ▯ ▯→  │
│ Choose a different file      │
└──────────────────────────────┘
```

- Mobile is centred to the button, then left-aligned. Desktop: 280 px cover and actions on the left (sticky), text on the right, max 1080 px.
- **The primary button is visible without scrolling at 390 × 844 and 375 × 667.** Once it scrolls away, a compact bar with the title and the same button sits above the tab bar.
- Author opens the author page. The series badge opens the series page. Show "of 5" only when the total is known; otherwise "Book 2 · Series name".
- Leave out missing facts. Never show "N/A", "0 pages" or an empty star row. Show the rating with its count.
- Synopsis: clean text, no raw HTML. Clamp to 5 lines, with a real `More` button (`aria-expanded`). Missing: leave the section out.
- Under the button, for a working state: a four-step line, *Finding, Downloading, Preparing, Ready*, with the current step marked. These are a true sequence, so a stepper is right here.
- `Choose a different file` opens the picker. If she already has the book: "This replaces the copy on your Kobo at the next sync. Your place in the book may change."

### 5.4 Pick a copy (drawer)

```
Pick a copy
A Court of Mist and Fury, Sarah J. Maas
┌──────────────────────────────┐
│ Best match                   │
│ A Court of Mist and Fury     │
│ EPUB, 2.4 MB, English        │
│ From Shelfmark    [Use this] │
├──────────────────────────────┤
│ ACOTAR 1–5 box set           │
│ EPUB, 11 MB, English         │
│ Looks like several books     │
│ From Prowlarr     [Use this] │
└──────────────────────────────┘
3 files hidden: audiobooks or wrong format
[ Upload EPUB ]   Search again
```

- Real candidates only, best first. "Best match" only when title, author and language all match.
- Show the file's own title and author, so she can judge it.
- Warnings in words: "Looks like several books", "In German", "Author doesn't match", "Very small file". Never show a numeric score.
- `Use this` closes the drawer and moves the book to `downloading`.
- If a candidate is gone: "That copy is no longer available." Remove the row and keep the drawer open.
- No candidates: say so, and make `Upload EPUB` primary.

### 5.5 Upload EPUB (drawer)

1. **Choose.** File button on all devices, drop zone on desktop. `accept=".epub,application/epub+zip"` (also covers `.kepub.epub`). Several files allowed. Show the limit; Cloudflare's free plan stops at 100 MB per request.
2. **Upload.** Real progress per file. Use `XMLHttpRequest`, because `fetch` has no reliable upload progress. Keep the drawer open; offer Cancel.
3. **Confirm.** "Is this the right book?" with matched cover, title, author. `Yes, send to Kobo` / `Change`. Skip this step when she started from a book page and the file matches. If it does not match, say so and let her choose.
4. **Result.** The book enters `preparing`, then `ready`.

Errors use the table in 4.5. Also: "That's a PDF. This app sends EPUB books." and "That file is over 100 MB."

### 5.6 Series

- Title, author, "5 books, 2 on your Kobo". Straight description if there is one.
- One main button, the next book she does not have after the last one she has: **"Send book 3 to Kobo"**. If she has none: "Send book 1 to Kobo". If she has all released books: "You have every book in this series".
- Ordered list: number, cover 60 × 90, title, year, state pill or `Send`. A number column is right, because order is the information.
- Positions are strings, sorted as numbers: 1, 1.5, 2. Novellas sit in place with "Novella". Unnumbered entries go under "Also in this series".
- Unreleased: "Out 12 May 2027", no button.
- Unknown order: "We're not sure of the order", listed by year. Do not invent numbers.
- Desktop uses the same list, max 860 px.

### 5.7 Author

Name, short bio if there is one, photo only if a real one exists. Then her books by this author, each series in order, then standalone books by newest first. Hide translations and box sets behind "Show other editions".

### 5.8 My Kobo

```
┌──────────────────────────────┐
│ My Kobo        [Upload EPUB] │
│ Kobo Libra Colour            │
│ Last synced today at 4:12 pm │
│ ┌──────────────────────────┐ │
│ │ 2 books are ready        │ │
│ │ Tap Sync on your Kobo    │ │
│ │ [ How to sync ]          │ │
│ └──────────────────────────┘ │
│ (All 14)(Ready 2)(On Kobo 11)→
│ ▯42%   ▯✓   ▯sync            │
│ ▬▬──                         │
└──────────────────────────────┘
```

Device line, first match:

| Condition | Text |
|---|---|
| Never set up | "Set up your Kobo" with a button to the wizard |
| Set up, no sync yet | "Waiting for your Kobo's first sync" |
| Synced within 14 days | "Last synced today at 4:12 pm" |
| Older | "Last synced 24 days ago. Tap Sync on your Kobo to catch up." |
| Last sync failed | "Your Kobo tried to sync at 4:12 pm but it didn't finish. Tap Sync again." |

- The amber card appears only when books are ready.
- Filters: All, Ready to sync, On Kobo, Currently reading, Finished. Show counts. Sort: recently added (default), title, author, recently read.
- Grid: 3 columns at 390 px, 2 below 360 px, auto-fill from 148 px on desktop. Books in progress have a 4 px bar and "42%" under the cover.
- Each book has a visible `⋯` button (44 px): Remove from Kobo, Choose a different file, Download the file, Book details.
- **Remove from Kobo** drawer: "It leaves your Kobo at the next sync. It stays in your library, and so does your place in the book." `Remove from Kobo` / `Keep it`. Then `leaving`, with Undo. The word "delete" never appears on this screen.
- `library` books show in All under "In your library, not on your Kobo".
- Empty: "No books here yet. Find one you'd like to read." `Go to Discover`.
- Empty filter: "Nothing ready to sync." `Show all`.

### 5.9 Activity

Three groups. Hide empty ones.

1. **Needs you:** `pick` and `help`, with reason and buttons in the row.
2. **On its way:** working books with progress, then ready books.
3. **Earlier:** last 30 days, plain sentences. "*Fourth Wing* arrived on your Kobo, yesterday at 9:40 pm."

Each row opens a timeline of real events with times. Empty: "All quiet. Books you send will show up here."

### 5.10 Settings

- **Your Kobo:** model, last sync, `Set up` or `Set up again`.
- **Book sources:** one row each. Dot plus word: Working, Having trouble, Not set up. Last checked time.
  - Shelfmark: "Main book search"
  - Prowlarr and TorBox: "Backup search"
  - Free classics: "Standard Ebooks and Project Gutenberg"
  - Upload: "Always available"
  - `Check now` tests a source. Reasons sit in *Technical details*. No keys or tokens on this page.
  - If only one source is down: "Other sources are still working."
- **Appearance:** Day, Evening, Match my phone.
- **Install on your phone:** Android uses `beforeinstallprompt`. iPhone gets Share → Add to Home Screen steps. Hide it once installed.
- **Sign out**, version.

### 5.11 Kobo setup wizard

Needs a computer and a USB cable, once. On a phone, say that first: **"You'll need a computer for about five minutes."** with `Copy link to this page`. She can also continue on the phone, to read along.

1. **Plug in your Kobo.** Connect by USB and tap *Connect* on the Kobo. A drive called KOBOeReader appears.
2. **Change one line.** Windows and Mac tabs, chosen by platform:
   - Show hidden files. Windows: View → Show → Hidden items. Mac: Cmd + Shift + `.` in Finder.
   - Open `.kobo` → `Kobo` → `Kobo eReader.conf`. **Make a copy of the file first.**
   - Find the line that starts with `api_endpoint=` under `[OneStoreServices]`. Replace the whole line, even if it already holds another address.
   - Copy box with the exact line, `api_endpoint=https://…/kobo/<token>`, and `Copy line`. The token stays masked until she taps `Show`; Copy always copies the full line. Note: "This line is private to your Kobo."
3. **Eject, then tap Sync.** Live panel: "Waiting for your Kobo…". It turns to "Your Kobo is connected to Nightstand. First sync today at 4:12 pm." with `Find a book`.

Detection polls every 3 s for a sync later than the wizard's start time, as given by the server. After 3 minutes show checks: Is Wi-Fi on? Is the line under `[OneStoreServices]`? Did you eject before unplugging? The panel keeps listening. A request seen but not finished shows: "We can see your Kobo. Waiting for the sync to finish."

`Set up again` shows the same line. **`Make a new line`** is separate, and warns: "Your Kobo stops syncing until you change the file again."

---

## 6. Shared behaviour

**Loading.** Skeletons match final size exactly. Show them after 150 ms, so fast loads do not flash. With cached data, show the data and refresh quietly. Full-page spinners are not allowed.

**Toasts.** One at a time, above the tab bar, 5 s, `role="status"`. Use them to confirm: "Finding a copy of *Fourth Wing*." `Cancel`. Problems that need her never live only in a toast; they go to the book and to Activity.

**Offline.** Banner: "You're offline. Showing what we saved last time." Disable send and upload, with a reason. Do not queue sends offline; a silent queue is how the last attempt went wrong.

**Server unreachable.** Same pattern: "Can't reach Nightstand." Retry after 2, 5, 10, then 30 s.

**Signed out.** On 401, go to `/login?next=…` and return after. An iPhone home-screen app keeps its own cookies, so she signs in once more after installing. Session cookie should last 180 days or more, renewed on use.

**Accessibility (WCAG 2.2 AA).**
- Card link name: "Fourth Wing by Rebecca Yarros, on your Kobo, 42% read". Covers inside named links use `alt=""`.
- Focus: 2 px `accent` ring, 2 px offset. Drawers trap focus and return it.
- Polite live region announces state changes only, not each percent.
- Rails are labelled lists, reachable by keyboard. Route changes move focus to the `h1` and set the page title.

---

## 7. Frontend stack

Versions checked on npm, 2026-12-25. Pin exact versions in the lockfile.

| Need | Choice | Why |
|---|---|---|
| UI | React 19.3, TypeScript 7.1 strict | As briefed |
| Build | Vite 8, `@vitejs/plugin-react` 6 | Output served by FastAPI |
| Style | Tailwind CSS 4.3, `@tailwindcss/vite` | Tokens in CSS `@theme`. Needs iOS 16.4+ |
| Routes | `react-router` 8, data router | Scroll restoration, URL state |
| Server state | `@tanstack/react-query` 5 | Cache, polling, cancel |
| Data checks | `zod` 4 at the API edge | A changed API fails loudly in one place |
| Dialog, menu, tabs | `radix-ui` | Focus and ARIA done right |
| Icons | `lucide-react` | Import by name |
| PWA | `vite-plugin-pwa` 2 | Supports Vite 8 |
| Tests | Vitest 5, Testing Library, MSW 3, Playwright 1.66, `@axe-core/playwright` | |

Leave out: Redux or Zustand (server state is in Query, view state is in the URL), a motion library (CSS is enough), a carousel library (scroll snap is enough), `openapi-typescript` (v7 supports only TypeScript 5).

### 7.1 Files

```
frontend/
  index.html                 theme script, viewport-fit=cover
  vite.config.ts             dev proxy: /api → :8000
  playwright.config.ts
  public/icons/              192, 512, maskable-512, apple-touch-180
  src/
    main.tsx
    app/        router.tsx  providers.tsx  AppShell.tsx  TabBar.tsx
                Sidebar.tsx  ErrorPage.tsx  config.ts (APP_NAME)
    api/        client.ts (fetch, 401, ApiError)  schemas.ts (zod)
                adapters.ts (API → UI types)  keys.ts  queries.ts  mutations.ts
    domain/     bookState.ts  reasons.ts  watchdog.ts  nextInSeries.ts
                dates.ts      (pure functions, all unit-tested)
    components/ BookCover.tsx  Ribbon.tsx  StatusPill.tsx  BookCard.tsx
                BookRow.tsx  Rail.tsx  BookGrid.tsx  PrimaryAction.tsx
                ProgressSteps.tsx  Drawer.tsx  Chip.tsx  Button.tsx
                Toast.tsx  EmptyState.tsx  Skeleton.tsx  TechnicalDetails.tsx
    drawers/    PickCopyDrawer.tsx  UploadDrawer.tsx  HowToSyncDrawer.tsx
                RemoveDrawer.tsx
    pages/      DiscoverPage  BrowsePage  SearchPage  BookPage  SeriesPage
                AuthorPage  MyKoboPage  ActivityPage  SettingsPage
                KoboSetupPage  LoginPage          (.tsx, lazy except Discover)
    styles/     tokens.css  base.css
  tests/        e2e/  fixtures/
```

`adapters.ts` is the only file that knows backend field names. If the contract moves, that is the file to change.

### 7.2 Tokens in Tailwind v4

```css
@import "tailwindcss";

:root {
  --paper:#FAF7F2; --card:#FFFFFF; --sunken:#F1ECE3; --line:#E4DCD0; --control:#8C8278;
  --ink:#1C1917; --ink-2:#57504A; --ink-3:#6F675F;
  --accent:#0F766E; --accent-press:#115E59; --on-accent:#FFFFFF;
  --working:#115E59; --working-tint:#DCEDE9;  --ready:#8A4B08; --ready-tint:#FBEBCB;
  --onkobo:#3F6212;  --onkobo-tint:#E8EFD6;   --help:#9F1239;  --help-tint:#FBE4E6;
  --neutral:#57504A; --neutral-tint:#F1ECE3;
  color-scheme: light;
}
[data-theme="evening"] {
  --paper:#1B1613; --card:#26201B; --sunken:#14100E; --line:#3A312A; --control:#7D7168;
  --ink:#F3EBDD; --ink-2:#C9BDAE; --ink-3:#A3968A;
  --accent:#5EC4B6; --accent-press:#7DD3C7; --on-accent:#0E1F1C;
  --working:#5EC4B6; --working-tint:#17332F;  --ready:#E9B45F; --ready-tint:#3D2C12;
  --onkobo:#A9C77A;  --onkobo-tint:#28321A;   --help:#F29BA7;  --help-tint:#421C24;
  --neutral:#C9BDAE; --neutral-tint:#332B25;
  color-scheme: dark;
}
@theme inline {
  --color-*: initial;                 /* no stock palette, so no stray blue */
  --color-paper:var(--paper); --color-card:var(--card); --color-sunken:var(--sunken);
  --color-line:var(--line); --color-control:var(--control);
  --color-ink:var(--ink); --color-ink-2:var(--ink-2); --color-ink-3:var(--ink-3);
  --color-accent:var(--accent); --color-accent-press:var(--accent-press);
  --color-on-accent:var(--on-accent);
  --color-working:var(--working); --color-working-tint:var(--working-tint);
  --color-ready:var(--ready);     --color-ready-tint:var(--ready-tint);
  --color-onkobo:var(--onkobo);   --color-onkobo-tint:var(--onkobo-tint);
  --color-help:var(--help);       --color-help-tint:var(--help-tint);
  --color-neutral:var(--neutral); --color-neutral-tint:var(--neutral-tint);
  --color-white:#FFFFFF; --color-transparent:transparent; --color-current:currentColor;
  --font-display:"Newsreader Variable", Georgia, serif;
  --font-sans:"Plus Jakarta Sans Variable", system-ui, sans-serif;
  --radius-cover:4px; --radius-control:10px; --radius-card:16px;
}
```

Components use semantic classes only (`bg-paper text-ink`). No hex values and no `dark:` variants in components.

### 7.3 Data layer

**Poll, do not stream.** One `useActivity()` query feeds every pill. Polling survives phone sleep, Cloudflare and app switching with no reconnect logic, and there is one user.

| Query | Fresh for | Refetch |
|---|---|---|
| Activity, with working books | 0 | 2 s while visible |
| Activity, with ready books only | 10 s | 15 s while visible |
| Activity, nothing pending | 30 s | On focus |
| Library, device | 30 s | On focus, and when activity changes state |
| Discover, browse | 1 h | Keep old data on error |
| Search | 5 min | None |
| Book, series, author | 24 h | None; state overlays from activity |
| Source health | 60 s | On Settings only |

Returning to the app always refetches activity, because she will often come back right after syncing. State from activity overrides state inside cached book data, so one book never shows two states. Mutations do not retry by themselves; the button does.

---

## 8. PWA and serving

- Manifest: `name` and `short_name` from `APP_NAME`, `id: "/"`, `start_url: "/"`, `display: "standalone"`, `background_color` and `theme_color` `#FAF7F2`. Shortcuts: Search, My Kobo. Update the `theme-color` meta tag when the theme changes.
- Icon: a book spine with a teal ribbon. `assets/icon.svg` is the default T3 "K" tile; replace it. Draw it at the visual gate (section 11).
- Service worker precaches the app shell and fonts. Covers: cache-first, 300 entries, 30 days. **It must never handle `/api`, `/kobo` or `/opds`.** Add these to `navigateFallbackDenylist`.
- Keep the last good library and discover data in IndexedDB (Query persister), 7 days. Clear it on sign-out.
- Updates: load the new version on the next cold start or tab change. Never reload during an upload or open drawer.
- FastAPI serves `frontend/dist`. Unknown paths return `index.html`, except under `/api`, `/kobo`, `/opds` and `/assets`, which return a real 404. `index.html`, the manifest and the service worker: `no-cache`. `/assets/*`: one year, `immutable`.
- If Cloudflare Access protects the site, `/kobo/*` must bypass it (the Kobo cannot log in), and the manifest link needs `crossorigin="use-credentials"`.

**Budgets** (mid-range phone, 4G): first-load JS 180 KB gzip or less, fonts 120 KB or less, LCP under 2.5 s, CLS under 0.05, INP under 200 ms.

---

## 9. What the UI needs from the API

Names here are proposals. `SPEC-BACKEND.md` decides paths and field names. The *information* is required.

```ts
type BookSummary = {
  workId: string; title: string; authors: { id: string; name: string }[];
  coverUrl: string | null; year: number | null;
  series: { id: string; name: string; position: string | null; total: number | null } | null;
  instant: boolean;                       // free classic
  mine: MyBook | null;
};
type MyBook = {
  libraryId: string; status: BackendStatus;
  bytesDone: number | null; bytesTotal: number | null;
  stateChangedAt: string; progressAt: string | null; readyAt: string | null;
  reason: string | null; candidateCount: number | null;
  wantedOnKobo: boolean;                  // the toggle
  downloadedByKoboAt: string | null;      // proof of "On your Kobo"
  reading: { percent: number; status: "unread" | "reading" | "finished"; updatedAt: string } | null;
};
type Candidate = {
  id: string; title: string; author: string | null; format: "epub" | "kepub";
  sizeBytes: number | null; language: string | null; source: string;
  bestMatch: boolean; warnings: ("box_set" | "language" | "author_mismatch" | "tiny_file")[];
};
type Device = {
  model: string | null; lastSyncAt: string | null; lastContactAt: string | null;
  lastSyncOk: boolean | null; endpointLine: string;
};
```

| Need | Notes |
|---|---|
| Discover: hero, chips, rails | Rails fail one at a time. Chips have a minimum of 12 books |
| Browse a shelf, paged | Cursor |
| Search with type | Returns `correctedQuery` and top author or series match |
| Book, series, author detail | Series: ordered, string positions, release dates, `mine` on each book |
| Send a book | Idempotent per work |
| Cancel, retry | Safe to repeat |
| List and choose candidates | Includes hidden count and why |
| Upload, optionally tied to a work | Returns the match and a `reason` on failure |
| Keep on or remove from Kobo | Never deletes the file |
| Activity | All pending books, 30 days of events, server `now` |
| Library with reading progress | |
| Device, new endpoint line | |
| Source health, check now | |
| Cover by ID and width | Same origin, long cache |

**Hard requirements on the backend:**
1. Every working state has a server time limit that ends in `NEEDS_PICK` or `FAILED` with a `reason`.
2. `SYNCED_TO_KOBO` is set only after the Kobo fetches the complete file.
3. Every activity response includes server `now`. All times are ISO 8601 UTC.
4. "In my library, not on Kobo" and "removal pending" can be told apart.

---

## 10. Test plan

### 10.1 Unit and component (Vitest)

- `bookState`: each backend status × reading × wanted flag gives one row of table 4.1. An unknown status gives `help`, never a blank.
- `watchdog`: soft and hard limits, wrong phone clock.
- `nextInSeries`: gaps, novellas, unreleased books, unknown order, series complete.
- `reasons`: each code has text and at least one action.
- `PrimaryAction`: each row of table 4.2. Double tap sends one POST.
- `BookCover`: missing, failed and square art.

### 10.2 Playwright projects

| Project | Engine | Viewport |
|---|---|---|
| `mobile-safari` | WebKit, touch | 390 × 844 |
| `mobile-chrome` | Chromium, touch | 390 × 844 |
| `desktop` | Chromium | 1440 × 900 |

**Tier A, UI states.** API answers come from fixtures by `page.route`. Fast, covers every state.
**Tier B, full stack.** The real FastAPI app with a temporary database, fixture book sources and the backend's simulated Kobo client. No request leaves the machine.

Run projects in parallel workers. Tier B gives each worker its own port and database.

| # | Flow | Tier | Pass when |
|---|---|---|---|
| 1 | Send from Search | B | Finding → Downloading → Preparing → Ready. Simulated Kobo syncs. Then "On your Kobo ✓" |
| 2 | **Nothing hangs** | A | Server stays on `SEARCHING`. At 45 s choices appear; at 3 min "Needs your help". Use `page.clock` |
| 3 | No early claim | B | File is ready, no Kobo fetch: "On your Kobo" appears nowhere |
| 4 | Pick a copy | A | Choose the second copy, POST has its ID, Back closes the drawer |
| 5 | Copy vanished | A | Row goes, drawer stays, Upload still offered |
| 6 | Upload | B | Real EPUB reaches Ready. PDF, damaged and locked files give their own messages |
| 7 | Synced, not downloaded | A | Helper text from 4.4 |
| 8 | Series | A | 1, 1.5, 2, 3 in order. Button sends the correct next book |
| 9 | Hero | A | Finished book 2 shows book 3. "Not now" survives reload |
| 10 | Search race | A | Slow old answer never replaces the new one. Error is not "no results" |
| 11 | Discover part-failure | A | One failed rail, the others render |
| 12 | Remove and undo | B | "Leaves at next sync", still in library, gone from Kobo after sync |
| 13 | Progress | B | Kobo sends 42%, My Kobo shows 42% under Currently reading |
| 14 | Setup wizard | B | Copied line is exact. Panel changes on first simulated sync |
| 15 | Offline | A | Banner, saved library, send disabled |
| 16 | Scroll memory | A | Rail and page positions return after Back |
| 17 | Deep links | A | Refresh works on each route. Unknown `/api` path gives 404, not the app |

**On each page, in each project:** no sideways overflow (`scrollWidth <= clientWidth`, also at 320 px), zero serious or critical axe findings in Day and Evening, targets 44 px or larger on mobile, no console errors, primary button in view on detail.

**Screenshots:** Discover, Search, each detail state, series, My Kobo, pick a copy and wizard, in both themes at both sizes. Fix the clock, fonts and cover files. A person looks at them before the baseline is accepted.

### 10.3 By hand, before "done"

Playwright's WebKit is not Safari on an iPhone, and a simulated Kobo is not her Kobo.

- [ ] Her phone: install to home screen, sign in, safe areas, keyboard, file picker finds an EPUB in Files.
- [ ] Her Kobo Libra Colour: wizard steps match the screens, sync delivers a book, status turns to On your Kobo, progress comes back.
- [ ] She sends a book with no help.

---

## 11. Build order

1. **Visual gate.** Tokens, fonts, `BookCover`, `Ribbon`, `StatusPill`, then static Discover, detail and My Kobo with real covers, Day and Evening, at 390 and 1440. Confirm the look before more screens are built.
2. **Core loop.** `bookState`, API edge, search, detail, send, activity, My Kobo, how to sync. Flows 1–3 pass.
3. **Never stuck.** Pick a copy, upload, reasons, watchdog. Flows 4–7.
4. **Setup.** Wizard, device state, sources. Flow 14.
5. **Discovery.** Hero, rails, chips, browse, series, author. Flows 8, 9, 11.
6. **Finish.** PWA, offline, desktop polish, accessibility, screenshots, checks by hand.

Steps 2 to 4 come before discovery on purpose. A beautiful shop that loses her books is the last attempt again.

**Not in version 1:** reading in the browser, audiobooks, several readers, reviews, custom shelves, sending a whole series at once, push notifications. Push is the best next step; on iPhone it needs the installed app.

## 12. Open decisions

| Decision | Default if nobody objects |
|---|---|
| App name | Nightstand |
| Sign-in | One household PIN, long session |
| Her phone (iPhone or Android) | Support both; test first on the one she owns |
