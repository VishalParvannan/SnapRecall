# SnapRecall

Find screenshots by describing what you remember — words that appeared on screen ("database connection refused") or what it looked like ("a dark screen with a red button"). Search runs entirely on your computer. Sign in with a local account to keep your library between sessions, or continue as a guest for a temporary library. An optional cloud account can back up screenshots and bring them to another device.

## Setup

Tested with Python 3.14 on Windows 11. Runs on CPU; a GPU is used automatically if PyTorch can see one, but is never required.

```bash
python -m venv .venv
.venv\Scripts\activate                 # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt        # app + tests (small)
pip install -r requirements-web.txt    # the web app (FastAPI + uvicorn); pywebview is optional there
pip install torch --index-url https://download.pytorch.org/whl/cpu
pip install -r requirements-models.txt # text recognition + visual search + matching text by meaning
```

Without the model packages the app still runs and searches filenames, and says that text recognition / visual search are unavailable.

### Model downloads (first run only)

| Feature | Model | Approx. download |
|---|---|---|
| Text recognition | EasyOCR, English detector + recognizer | ~100 MB |
| Visual search | OpenCLIP `ViT-B-32` / `laion2b_s34b_b79k` | ~600 MB |
| Text meaning | sentence-transformers `all-MiniLM-L6-v2` (Hugging Face) | ~90 MB |

Models download automatically the first time the app starts (EasyOCR to `~/.EasyOCR`, OpenCLIP to the Hugging Face cache). After that, indexing and search work offline.

**Startup.** Loading the models takes about 25 seconds each time the app starts, even when they're already downloaded (mostly importing PyTorch and building the models). So nobody waits for it: loading starts in the background as soon as the sign-in screen opens, and the library is usable right away. Until visual search is ready, the header shows *Visual search starting…* and searches use text and filenames. The page refreshes by itself once visual search is ready, and indexing waits for the models if needed. After sign-in on the test laptop, the library appeared in about 3 seconds (12 seconds when the models loaded inside the app process), and visual search was ready about 20 seconds later. Each model runs in its own helper process ([model_worker.py](model_worker.py)), so loading doesn't slow down the app. Together they use about 1.2 GB of memory, and they exit when the app stops. The Python packages themselves (PyTorch especially) are a few hundred MB more.

Indexing speed depends heavily on the CPU and on free memory. On the laptop used for testing (Intel i7-13620H, CPU only, 16 GB RAM) a 1280x800 screenshot took about 6.5 seconds when the laptop was otherwise idle: about 5.5 s text recognition (most of it finding where the text is), 0.9 s region embeddings, 0.1 s the whole-image embedding. With many other programs open, so that Windows was swapping memory to disk and the CPU ran at about half speed, the same work took 22-28 seconds. Closing other programs helps more than any setting. Faster CPUs or a GPU are much quicker. `SNAPRECALL_REGIONS=0` saves about 0.9 seconds per screenshot (small details are found less often).

Two things make indexing faster without changing results: text detection runs with its BatchNorm layers folded into the convolutions and a channels-last memory layout (about 1.24x faster detection, identical text boxes on the test screenshots), and the visual model works on a screenshot while text recognition reads it. Measured together by alternating old and new code on 12 screenshots: about 12% faster per screenshot, with identical recognized text. Searching again with the same words (after changing a filter, the sort order, or the folder) reuses the query's vectors instead of running the model again. The library's search data is read from disk once and then kept in memory (about 35 KB per screenshot, so roughly 175 MB for 5,000) until you sign out; after that only screenshots that changed are read again.

## Launch

```bash
python snaprecall.py            # a desktop window if pywebview is installed, otherwise your browser
python snaprecall.py --browser  # always your default browser
python snaprecall.py --no-open  # only run the server, and print its address
```

This is the web app: a small server that listens on `127.0.0.1` only ([web/app.py](web/app.py)) and an interface that needs no build step and loads nothing from the internet ([web/static](web/static)). `pip install pywebview` makes it open in its own window instead of a browser tab (that mode hasn't been tested; the browser has). The earlier Streamlit interface still works (`streamlit run app.py`) and is kept until the web app does everything it does; the web app doesn't have the cloud backup panel yet.

The app opens on a sign-in screen (see [Signing in](#signing-in)). Then add screenshots in either of two ways:

**Add screenshots…** opens a window where you can pick folders, individual screenshots, or both at once (hold Ctrl or Shift to pick several, or use **Add this whole folder** for the folder you're in). Double-click a folder to open it; the left side has shortcuts to Screenshots, Pictures, Desktop, Downloads and your drives, and you can type a path in the location bar.

- A chosen **folder** is indexed with every PNG and JPEG in it and its subfolders.
- Chosen **screenshots** are added to **Individual screenshots**, which works like a folder in the sidebar. Choosing more later adds to it, and **Re-index these screenshots** picks up edited files and drops deleted ones. If a whole folder or drive is unavailable, its screenshots are kept until it comes back.

This is SnapRecall's own window rather than the system file window, because the system window can pick folders or files but not both together.

The files are indexed where they are; nothing is copied or moved. Previously indexed folders and screenshots are remembered and reopen without re-indexing. To try it quickly, choose `samples/demo`.

The app is meant to be run and used on the same computer: the folder chooser and **Open original** open on the computer running the app. If the folder window doesn't appear, check behind the app window. In the web app you can also choose **Or paste a folder path…**.

### Background indexing

In the web app, indexing runs on a background worker ([index_jobs.py](index_jobs.py)) instead of inside the page:

- A panel above the results shows progress (*12 of 64 · name.png*) and a **Cancel** button. You can keep searching while it runs, and finished screenshots appear in the grid every few seconds.
- It keeps going if you close or reload the page, and the panel reappears when you come back.
- One run happens at a time; others wait in line and can be cancelled before they start. A run waits for the models to finish loading first, because screenshots indexed without them would be stored with no text or visual data.
- **Cancel** stops before the next screenshot. Everything already processed is kept, and the folder isn't recorded as fully scanned, so no missing-file clean-up happens; run it again (or **Re-index**) to continue where it left off.
- Removing a folder while it is being indexed, or deleting the account, stops the run first (after the current screenshot). Other folders waiting in the same run stop too; re-index them to continue.
- When it ends, a summary says how many screenshots were added or updated and lists any that couldn't be read.
- **Settings → Refresh analysis of indexed screenshots** re-checks only the screenshots already in your library: ones that changed (every file is hashed, so this also finds edits that kept a file's size and modified time), failed before, or were analysed before labels, region embeddings, or a newer model existed. It reuses every result that is still valid (text recognition isn't redone unless its model changed), adds nothing, removes nothing, and doesn't record a scan. Use it after an update; use **Re-index** to also pick up new screenshots in a folder. Files that no longer exist keep their old record.

### Automatic indexing of new screenshots

In the web app, SnapRecall checks your indexed folders about every 5 seconds ([watcher.py](watcher.py)) and adds new or changed screenshots by itself, usually within 10 seconds plus the time to index them. **Add new screenshots automatically** in the sidebar turns this on or off for your library (on by default, and remembered); the line below it says what is being watched and whether anything needs attention.

- It only works while SnapRecall is running and you're signed in (closing the tab is fine for accounts, not for guests).
- A check lists file names, sizes, and dates; it doesn't open files. Large or slow folders are checked less often. A file has to stay the same for two checks before it is indexed, so half-written files are left alone.
- It only adds and updates. Screenshots whose files were deleted stay in the library until you re-index, and an unreachable folder (an unplugged drive, say) keeps its screenshots.
- It doesn't restart a run you cancelled: those screenshots are counted under the switch until you re-index, turn the switch off and on, or restart SnapRecall. A folder whose first run never finished isn't watched until you re-index it.
- Individually chosen screenshots aren't watched.

The Streamlit interface doesn't watch folders. It still indexes inside the page, so closing its tab stops the run (progress so far is kept).

## Signing in

The first screen offers three choices:

- **Create account / Sign in:** a local account on this computer (username and password, no email). Each account has its own library — folders, recognized text, thumbnails, visual-search data — kept between sessions in `SNAPRECALL_HOME/users/<id>/`. Accounts can't see each other's libraries in the app.
- **Continue as guest:** a temporary library in `SNAPRECALL_HOME/guests/`. Its data is deleted when the session ends: **End guest session** in the sidebar, about a minute after the tab is closed or refreshed (Streamlit has no exact "tab closed" event, so a short grace period lets a dropped connection reconnect), or when the app is stopped. If the app is killed without a chance to clean up, leftover guest data is deleted the next time it starts. In the web app, a guest library is deleted once its window has been silent for about three and a half minutes (an open page checks in every second, or about once a minute when the browser slows down a hidden tab); that clean-up runs the next time the app handles a request, when the app exits, or at the next start.
- **Delete this account** (Settings) removes the account and its library after asking for the password.

Only SnapRecall's own data is deleted — **your screenshot files are never deleted**, for guests or accounts. Passwords are stored as salted scrypt hashes in `SNAPRECALL_HOME/accounts.db` (N=2^17, r=8, p=1, the OWASP minimum for scrypt; signing in takes about a second because of this). Each hash records its parameters, and hashes made by earlier versions (N=2^14) are replaced with current ones the next time that account signs in. A forgotten password can't be recovered. In both interfaces, a username is blocked for 5 minutes after 5 wrong passwords (kept in memory, so restarting the app resets it). The library data itself is not encrypted, so anyone with access to your Windows user files can read it. Local accounts are separate from the optional cloud backup account below. If you used SnapRecall before accounts existed, the first account you create can take over that library.

## Browsing and filtering

- **Folders:** pick one folder in the sidebar, or **All folders** to browse and search every indexed folder at once. A screenshot inside overlapping folders is listed once.
- **Duplicates:** identical copies of a screenshot (the same file saved in two folders, say) appear once in the grid and in search results, with the oldest file standing for them and a "+1 copy" note on its card; the count line says how many were hidden, and the detail view lists where the other copies are. Only exact copies are grouped (same content hash), so a re-saved or resized version still counts as a different screenshot, and screenshots indexed before content hashes existed aren't grouped until re-indexed. Deleting one copy from SnapRecall leaves the others in the library.
- **Dates:** the menu next to the search bar limits results to *Today*, *Past 7 days*, *Past 30 days*, *This year*, or a custom range. Dates are each file's last-modified date, which for screenshots is usually when they were taken.
- **Sort:** the menu next to the date filter orders results by best match, date modified, name (numbers in order, so "img2" comes before "img10"), size, or file type.
- **Detail view:** click a card (thumbnail or name) for a larger preview, its folder, size, and date, and actions to copy, open, rename, or remove it. **From** and **Might show** are the likely source app and objects or scenes, guessed automatically (see [Generated labels](#how-search-works)); they may be wrong.
- **Rename:** renames the file on disk (keeping its extension), never overwrites another file, and keeps its search data.
- **Strong and less likely matches (web app):** strong matches come first, and everything weaker is under **Less likely**. Sorting applies within each group. If nothing is a strong match, the closest screenshots are shown together with a note saying so.
- **Load more (web app):** the grid shows 60 screenshots at a time; **Load more** adds the next 60, for browsing and for search results.
- **Text excerpts:** when a search matches text inside a screenshot, the result card shows a snippet of that text with the matching words highlighted.
- **Similar screenshots:** the detail view lists up to 8 screenshots that look most like the selected one, from the same folder (or all folders). This uses the visual-search data that's already stored, so it needs visual search to be available. Screenshots count as similar above a cosine similarity of 0.5. On the sample set, unrelated pairs have a median of about 0.42, so that keeps roughly the closest 30%. It's a heuristic.

## Copy image

In the web app, click the copy button next to a screenshot's name in the results, or select a screenshot and click **Copy image**. Then paste it anywhere with Ctrl+V (⌘V on a Mac): chat apps, documents, image editors.

- The copy is the **original image at full resolution**, not the thumbnail. JPEGs are copied as PNG (lossless conversion of the decoded pixels); PNG transparency is kept. The original file is only read.
- Copying happens **in your browser**, using the browser's Clipboard API, so the image lands on the clipboard of the device you're browsing from, even if SnapRecall runs elsewhere.
- Browsers only allow this on `localhost` or `https://` pages, and only right after a click. The button says "Copied" only after the browser confirms it; otherwise it explains what went wrong (unsupported browser, permission denied, file missing or unreadable).
- **Tested:** Microsoft Edge on Windows 11. After clicking, the Windows clipboard contained the exact original pixels (verified for an opaque PNG and a semi-transparent PNG), offered as both `PNG` and a standard bitmap. A separate .NET application pasted it at full size. Chrome uses the same engine and should behave the same; Firefox (127+) and Safari support the API but haven't been tested yet.
- Some Windows apps read only the bitmap format and show transparent areas as black; apps that accept PNG keep transparency.
- Images whose PNG would be larger than 40 MB can't be copied from the browser; use **Open original** instead.
- The Streamlit interface has the copy button in the detail view only, because it would have to embed every full-size image in the results page. The web app fetches the image when you click.

## Accounts and backup (optional)

Everything above works without a cloud account. Signing in to one (under **Cloud backup** in the sidebar, for local accounts only, not guests) adds:

- **Backup:** turn on **Back up this folder** (Cloud backup in the sidebar). New and changed screenshots are uploaded after each re-index, or with **Back up now**.
- **Download on another device:** sign in there and click **Download my screenshots**. They're saved to `~/Pictures/SnapRecall Backup` (`SNAPRECALL_DOWNLOAD_DIR`), then indexed locally. Existing files are never overwritten.
- **Delete controls:** *Delete backed-up screenshots* removes every uploaded file from your account; *Delete account* removes the account and everything in it. Neither touches screenshots on your computer. *Sign out* removes the saved sign-in from this computer.

**What is uploaded.** Only for folders where backup is on: each screenshot's original file (exact bytes), its file name, and its modified time. **Never uploaded:** folder paths, recognized text, visual-search data, thumbnails. Every device builds its own search index from the files it has, so a downloaded screenshot is searchable after the download finishes indexing.

### Running the sync server

Accounts need a SnapRecall sync server. You host it yourself; there is no public SnapRecall service.

```bash
pip install -r requirements-server.txt
uvicorn sync_server.server:app --port 8765    # run from the repository root; data in ./server_data (SNAPRECALL_SERVER_DATA)
```

The app connects to `http://127.0.0.1:8765` by default; set `SNAPRECALL_SYNC_URL` to use another server. The app refuses plain `http://` for anything but localhost, so a server on another machine must be behind HTTPS (for example a reverse proxy such as Caddy or nginx with a certificate).

**Security, as implemented:**
- Passwords are stored as salted scrypt hashes (N=2^17, r=8, p=1; older N=2^14 hashes are upgraded at the next sign-in). A wrong email takes as long to reject as a wrong password, so response times don't reveal which accounts exist. Sessions are random tokens, stored on the server only as SHA-256 hashes, and expire after 30 days.
- Every file request is limited to the signed-in account's own files. Uploads are checked against their SHA-256 and must be valid PNG/JPEG, 50 MB max.
- After 5 failed sign-ins for an email, sign-in is blocked for 15 minutes. This is tracked in memory, so restarting the server resets it.
- On your computer, the sign-in token is saved in your local account's folder (`SNAPRECALL_HOME/users/<id>/account.json`). Anyone who can read your user files could use it until you sign out.
- **Not provided:** encryption of files on the server's disk, password reset, email verification, or an independent security review. Treat the server like any machine that holds copies of your screenshots.

## Configuration

All settings are environment variables (see [config.py](config.py)):

| Variable | Default | Meaning |
|---|---|---|
| `SNAPRECALL_HOME` | `~/.snaprecall` | Where accounts and libraries live |
| `SNAPRECALL_OCR` | `1` | `0` turns text recognition off |
| `SNAPRECALL_OCR_LANGS` | `en` | EasyOCR languages, e.g. `en,de` |
| `SNAPRECALL_VISUAL` | `1` | `0` turns visual search off |
| `SNAPRECALL_VERIFY_CONTENT` | `0` | `1` hashes every file on each re-index, not only files whose size or modified time changed, so edits that kept both are found (slower for large libraries; **Refresh analysis** always does this) |
| `SNAPRECALL_REGIONS` | `1` | `0` skips analysing regions of each screenshot (indexing is about 3 s per image faster on CPU, but small details like avatars and logos are found less often) |
| `SNAPRECALL_CLIP_MODEL` / `SNAPRECALL_CLIP_PRETRAINED` | `ViT-B-32` / `laion2b_s34b_b79k` | OpenCLIP model |
| `SNAPRECALL_VISUAL_THRESHOLD` | `0.29` | Similarity counted as a strong visual match |
| `SNAPRECALL_TEXT_MEANING` | `1` | `0` turns off matching recognized text by meaning (it also needs text recognition) |
| `SNAPRECALL_TEXT_MODEL` | `sentence-transformers/all-MiniLM-L6-v2` | Model that compares the meaning of a query with recognized text |
| `SNAPRECALL_MEANING_THRESHOLD` | `0.25` | Similarity from which recognized text counts as related to the query |
| `SNAPRECALL_SYNC_URL` | `http://127.0.0.1:8765` | Optional account server |
| `SNAPRECALL_DOWNLOAD_DIR` | `~/Pictures/SnapRecall Backup` | Where downloaded screenshots are saved |

Each stored result records which model produced it. Changing a model setting makes the next re-index reprocess the affected screenshots.

## Privacy and storage

- Screenshots and recognized text are processed locally. Without an account, the only network access is the one-time model download. With an account, screenshots are uploaded only from folders where you turned backup on (see [Accounts and backup](#accounts-and-backup-optional)). Streamlit's usage statistics are turned off in `.streamlit/config.toml`. The web app's server only answers requests addressed to `127.0.0.1`/`localhost`, requires a custom header on every request that changes something (so a web page on another site can't trigger actions), keeps its session cookie `SameSite=Strict`, serves its page with a Content-Security-Policy, only serves image files that are in the signed-in library, and blocks sign-in for a username after 5 wrong passwords in 5 minutes. These are protections for a local app, not the result of a security audit.
- Originals are only read, never modified or deleted. The one exception is **Rename** in the detail view, which renames the file when you ask (its contents are unchanged).
- Only folders and screenshots you choose are indexed.
- Everything is kept in `SNAPRECALL_HOME` (default `~/.snaprecall`): `accounts.db` (usernames and password hashes), one folder per account under `users/` and per guest session under `guests/`, each with a SQLite index (`index.db`) and thumbnails, and `cache/label_prompts_*.npz`, the visual model's vectors for the label descriptions in [labels.py](labels.py) (no screenshot data). Delete that folder to remove all accounts and indexed data. "Remove folder from index" in Settings forgets one folder.
- Screenshot contents are not written to logs. Sample images in `samples/` are synthetic, generated by `generate_samples.py`.

## How search works

**Indexing.** Everything runs locally with pretrained models; nothing is trained. For each PNG/JPEG under the folder, SnapRecall:

1. reads the file once, records its SHA-256 as the image's identity (independent of its path), and turns it upright using its EXIF orientation, if any;
2. saves its size, modification time, and a thumbnail;
3. recognizes text with EasyOCR, storing the text and the recognizer's confidence (shown in the detail view as "clear", "mostly clear", or "hard to read");
4. stores a normalized image embedding (OpenCLIP), plus embeddings for up to 16 square regions at two scales. The model squeezes each image into 224 × 224 px and center-crops wide ones, so without regions small details such as a profile picture or logo are lost;
5. generates labels (next section) from the text and embedding.

Text recognition, embeddings, region embeddings, and labels each record the model and settings that produced them, and are redone separately when those change. On re-index, files are classified as new, changed, unchanged, or missing; only new and changed files are processed, plus files that previously failed or whose results are out of date. Size and modified time are the quick check. When they differ but the size is the same, the file's SHA-256 is compared with the stored one, so a file that was only touched, copied back, or synced keeps all its results and just gets its new date. A new file whose content is already indexed under another path (a copy) reuses that screenshot's text and visual data instead of being analysed again. Edits that keep both size and modified time are only found by hashing every file: **Refresh analysis** always does, and `SNAPRECALL_VERIFY_CONTENT=1` makes every re-index do it. If redoing a step fails, the earlier successful result is kept (the screenshot stays searchable and is retried next time). An unchanged file that can't be opened right now (for example, locked by another program) keeps its earlier results too. Each image is saved as soon as it is processed, so an interrupted run keeps its progress.

**Generated labels** ([labels.py](labels.py)). These are uncertain guesses, shown in the detail view as **From** and **Might show** with a "may be wrong" note:

- *Source app* (Discord, Slack, PowerShell, Excel, … about 40 apps). An app is named only with evidence: the screenshot *looks* like it (the visual model compares the image with descriptions of each app and with generic alternatives such as "a website" or "a photo"), and/or the recognized text contains interface wording specific to it (such as "Message @alex"). Merely mentioning an app's name is weak evidence. The source stays unknown unless the best app reaches 0.5 confidence and clearly beats the runner-up. The filename and the app that was open are never used as evidence.
- *Tags* for concrete objects and scenes (fire, sunset, dog, ticket, stop sign, …), from the whole screenshot, kept only at ≥ 0.6 probability against "this is just text/an interface/shapes" alternatives. Tags never name people.

Labels reuse the stored text and embedding, so changing the label settings relabels a library in seconds per hundred screenshots, without re-running text recognition.

If any directory or file can't be read, the scan is marked incomplete and **no records are removed** — an unreadable folder is not treated as proof that files are gone. Folders may overlap (a folder and its subfolder can both be indexed); each folder keeps its own list of images.

**Ranking.** See the docstring in [search.py](search.py) for details.

1. *Text score* — candidates come from SQLite full-text search (FTS5, [text_index.py](text_index.py)) over filenames, recognized text, and generated labels. Each query word scores 1 for a whole word or its stem ("tomatoes" finds "tomato"), 0.6 for the start of a longer word ("conn" finds "connection") or, in Chinese, Japanese, and Thai, a match inside a run of text, 0.4 for a listed synonym ("flame" finds "fire"; a small supplement), and 0.6 × confidence for a label (the likely source app, its aliases such as "twitter" for X, or a tag). The text score is the average over query words; equal scores are ordered by FTS5's bm25 relevance. Matching ignores case and accents, and common filler words ("the", "with") are ignored. The full-text index is built in memory from the screenshots being searched and rebuilt only when they change.
2. *Visual score* — cosine similarity between the query's text embedding and each screenshot's image embedding, taking the best of the whole screenshot and its regions. The query is embedded both as written and as "a screenshot of …", averaged.
3. *Meaning score* (combined search only) — a sentence-similarity model compares the query with the meaning of each screenshot's whole recognized text, so a screenshot whose text says "Departures", "Gates", and "Baggage" is found for "plane" although no word matches. Only screenshots at or above `SNAPRECALL_MEANING_THRESHOLD` count. Without the text meaning model, the visual model's own text encoder gives a smaller, noisier version of this signal.
4. *Combined* — the scores are on different scales, so their **ranks** are merged with reciprocal rank fusion, each term scaled by its strength: `score = text / (60 + text_rank) + (visual / best_visual)² / (60 + visual_rank) + (meaning / best_meaning)² / (60 + meaning_rank)`. A screenshot only gains from a signal that actually found it, so an image that looks vaguely like many things (a plain line drawing, say) is no longer ranked highly just because nothing else matched. These suggestions are not treated as strong matches by themselves. The first search after starting the app also embeds every screenshot's recognized text; the vectors are cached in memory for later searches. The similarity threshold is experimental and should be evaluated on real screenshots.
5. A result is a strong match only if at least half the query is found in its filename or recognized text, or its visual score reaches the threshold. Labels, synonyms, and related meanings never make a result strong on their own. If nothing is strong, the app says there are no strong matches and shows the closest ones. Results are suggestions, not guarantees.

## Evaluation

```bash
python generate_samples.py   # (re)creates samples/demo and samples/eval
python evaluate.py           # indexes samples/eval in a temp dir and reports hit rates
```

`samples/eval` has 64 synthetic screenshots (text screens, shape/color scenes, a campfire, mock-ups of Discord, PowerShell, and Excel windows, and distractors) with neutral filenames. `queries.json` has 28 labelled queries: exact text (6), approximate wording (6), visual descriptions (6), synonyms (2: "flames" and "a blaze", words that appear in no image), visually ambiguous scenes (2: the campfire and the sunset are both orange, yellow, and dark), source apps (3), and no relevant image (3). `apps.json` lists the true source app of the three mock-ups.

`evaluate.py` reports top-1 / top-5 hit rates for text, visual, and combined search; how often no-match queries are correctly flagged as weak; indexing time per screenshot; search latency; index storage; and how often the detected source app is right, wrong, missing, or claimed for a screenshot with no particular app.

Results on `samples/eval` (EasyOCR 1.7.2 English, OpenCLIP 3.3 `ViT-B-32`/`laion2b_s34b_b79k`, PyTorch 2.15 CPU on an Intel i7-13620H laptop, November 2026). Hit rates are over the **25** queries that have a relevant screenshot; the other 3 count under "no-match flagged weak". The two runs differ in whether matching text by meaning was on (it needs `sentence-transformers`):

| Mode | Top-1, meaning off (Nov 21) | Top-5, meaning off | Top-1, meaning on (earlier run) | Top-5, meaning on | No-match flagged weak |
|---|---|---|---|---|---|
| Text (incl. labels) | 80% | 84% | 80% | 84% | 3/3 |
| Visual | 96% | 100% | 96% | 100% | 3/3 |
| **Combined** | **100%** | **100%** | **96%** | **100%** | 3/3 |

| Query type | Text | Visual | Combined top-1, meaning off | Combined top-1, meaning on |
|---|---|---|---|---|
| Exact text | 5/6 | 5/6 | 6/6 | 6/6 |
| Approximate wording | 6/6 | 6/6 | 6/6 | 6/6 |
| Visual description | 3/6 | 6/6 | 6/6 | 6/6 |
| Synonym | 2/2 | 2/2 | 2/2 | 1/2 |
| Visually ambiguous | 1/2 | 2/2 | 2/2 | 2/2 |
| Source app | 3/3 | 3/3 | 3/3 | 3/3 |

- **Source app:** 3 of 3 mock-ups right (Discord from its interface text; Excel and PowerShell from both look and text), none wrong, and none claimed for the 61 screenshots with no particular app.
- **Cost (Nov 21 run, before the speed-ups described under [Setup](#setup)):** indexing 3.7 s per screenshot (these synthetic screenshots are mostly small), search 103 ms on average and 109 ms at the 95th percentile (not counting the first search, which builds the text index), and 31 KB of index and thumbnail storage per screenshot.

"Text" includes generated labels, which is how it answers half the visual descriptions (the "sunset" and "stop sign" tags, for example). **These numbers are in-sample:** the thresholds and weights below were tuned on this same set, and its images and queries were written together, so it flatters the app. The held-out check below is a fairer estimate.

### Held-out check

To see how the tuned settings hold up on screenshots they weren't tuned on, a separate set of **36 screenshots** was rendered from HTML in headless Microsoft Edge (pull requests, a chat app, terminals, code editors in light and dark themes, bar/pie/line charts, emails, a flight booking, a calendar, a spreadsheet, a login page, a 404 page, a recipe, an article, a shop page, a map, a music player, a social post, a bank statement, settings toggles, a kanban board, a video call, and pictures with no text such as a sunset, a night sky, a landscape, a chess board, and a QR-code-like grid), including near-duplicates meant to confuse (a second terminal, a second bar chart, a second Amazon email). **33 queries** with known answers were written before any search was run: exact text (7), approximate wording (7), visual descriptions (12), meaning without shared words (4), and no relevant screenshot (3). Meaning matching was off. This set isn't in the repository.

| Mode | Top-1 | Top-5 | No-match flagged weak |
|---|---|---|---|
| Text (incl. labels) | 63% (19/30) | 70% (21/30) | 3/3 |
| Visual | 83% (25/30) | 93% (28/30) | 2/3 |
| **Combined** | **87% (26/30)** | **97% (29/30)** | 2/3 |

Every exact-text and approximate-wording query was found first. The misses show where ranking is weakest:
- "video call with participants": 27th (the tiles of coloured initials don't look like a call to the visual model).
- "dark code editor": 2nd, behind a black terminal window.
- "login screen": 2nd, behind a kanban card that says "Refactor login"; one matching word counted as a strong match.
- "money sent to me by a friend": 2nd, behind an Amazon email.
- "pizza delivery receipt" (no right answer) wasn't flagged as uncertain because the word "delivery" appears in an email.

Indexing took 6.5–6.7 s per 1280×800 screenshot on an idle laptop (see [Setup](#setup) for the breakdown).

Tuning decisions that came from this evaluation, all on small data, so treat them as starting points:
- Scaling the text term in the fusion by its score (unscaled, stray partial matches like "red" in "refused" pushed visual-description queries to 1/6 top-1).
- The 0.29 visual threshold (relevant visual matches scored ≥ 0.295, unrelated ones up to ≈ 0.28).
- Scaling the visual term by its strength. Region embeddings alone made combined top-1 *worse* (83% on the first 20 queries), because plain rank fusion let one-word text hits ("screen", "blue") beat clear visual winners. Exponents 2, 4 and 8 all fixed it; the smallest (2) is used.
- Tags from the whole image only, at ≥ 0.6, without the "flag", "meme", "logo", "chart", "calendar" and "rain" tags, which fired on plain text and shape screens.
- Accepting OCR's common misreading of "\" as "I" or "|" in the PowerShell prompt (the PowerShell mock-up was missed before).
- The Discord description ("a Discord chat message with a round profile picture") was chosen using **one** real screenshot, which is not in the repository: with it, the screenshot was recognized as Discord (0.65), "discord" ranked it 1st instead of 2nd, and "kawhi leonard" (the person in its small profile picture) ranked it 1st.

### Evaluating on your own screenshots

The synthetic set can't show how well SnapRecall works on real screenshots. To measure that on your own:

1. Put 50–100 representative screenshots in a folder, for example `samples/private/` (ignored by Git) or anywhere outside the repository. Only use screenshots you're comfortable evaluating, and get consent for anything that shows other people's content.
2. Write `queries.json` in that folder: `[{"query": "...", "kind": "exact", "relevant": ["file.png"]}, ...]`. Include vague descriptions, visual queries, synonyms, app names, and some queries with no relevant screenshot (`"relevant": []`).
3. Optionally write `apps.json`, `{"file.png": "Discord", ...}`, for screenshots whose source app you know (names as in `labels.py`).
4. Run `python evaluate.py --folder samples/private`.

The index is built in a temporary folder, so your own index is untouched. The report prints filenames and app names, never screenshot text. Add `--index-dir DIR` to keep the index and run again with a different setting (for example `SNAPRECALL_TEXT_MEANING=0`) without indexing twice.

One example, run on 17 unique real screenshots (document drawings, a game, a breadboard, Discord and a travel cartoon) with 23 labelled queries (20 with an answer, 3 without): combined top-1 went from 85% to 95% and top-5 from 90% to 100% when matching text by meaning was switched on (synonym queries 1/4 → 3/4 top-1); text-only was 50% and visual-only 85%, and all 3 no-match queries were flagged as weak. The queries were written by the same person who found the weak spot the meaning signal fixes, so treat this as indicative, not as an independent result.

## Tests

```bash
pytest
```

218 tests, all passing on Windows 11 with Python 3.14 (December 2026), in about a minute. Tests use small deterministic fake models ([tests/fakes.py](tests/fakes.py)), so they need no downloads or GPU. They cover indexing, individually chosen screenshots (adding more, changes, deletions, unavailable drives, overlap with folders, choosing a removed screenshot again), the file picker, change detection (touched files, same-size edits, edits that keep size and time, reusing results for identical copies), overlapping folders, unreadable folders, files vanishing mid-scan, interrupted runs, retries, keeping earlier results when reprocessing fails, EXIF orientation, content hashes, model and label changes, index upgrades, persistence, ordering, ranking, full-text matching (stems, accents, scripts without spaces), synonyms, label evidence rules (unknown by default, filenames ignored, ambiguous wording), Unicode text, empty input, copy image (full resolution, transparency, errors, originals untouched), local accounts (password hashing and its cost, upgrading older hashes at sign-in, wrong passwords, sign-in throttling in the Streamlit interface, account deletion, moving a pre-accounts library, guest-library cleanup after the grace period and after the app exits), cloud accounts (sign-in, upgrading older password hashes, isolation between accounts, upload checks, backup/download, deletion), background indexing jobs (progress, cancelling while running, waiting for models, queueing, keeping progress when stopped, never removing missing files after a cancelled scan), identical-copy grouping, matching text by meaning, and the web backend (local-only checks, the custom-header requirement, sign-in and throttling, guest clean-up, indexing, search, detail, rename and delete, folder management, cancelling, one visitor can't see or cancel another's jobs or read files outside the library). The sync and web tests need `fastapi`, the faster text detector's test needs PyTorch, and the Streamlit sign-in tests need `streamlit`; each is skipped without its package. The fake models can't measure accuracy or speed; that's what `evaluate.py` is for.

## Project layout

| File | Responsibility |
|---|---|
| `config.py` | Settings: index location, models, thresholds |
| `storage.py` | SQLite: images, folders, folder membership |
| `indexer.py` | Discovery, change detection, thumbnails, OCR/embedding calls |
| `models.py` | EasyOCR, OpenCLIP, and sentence-transformers adapters, background loading in helper processes |
| `model_worker.py` | Helper process that runs one model for the app |
| `labels.py` | Generated labels: likely source app and tags |
| `text_index.py` | Full-text search (SQLite FTS5) and synonyms |
| `search.py` | Text, visual, and combined ranking |
| `accounts.py` | Local accounts, sign-in throttling, and temporary guest libraries |
| `passwords.py` | Password hashing (salted scrypt with stored parameters), shared with the sync server |
| `snaprecall.py` | Starts the web app (desktop window with pywebview, otherwise your browser) |
| `web/app.py` | The web backend: sign-in, library, background indexing, search, detail, copy image (FastAPI) |
| `web/static/` | The web interface: `index.html`, `style.css`, `app.js` (no build step) |
| `index_jobs.py` | Background indexing: queue, progress, cancel |
| `watcher.py` | Finds new and changed screenshots in indexed folders and queues them |
| `app.py`, `ui/` | Streamlit interface (sign-in screen in `ui/login.py`), kept until the web app matches it |
| `folder_picker.py`, `picker_dialog.py`, `windows_picker.py` | The "Add screenshots" window (folders and files together; Explorer-style on Windows, Tk elsewhere) |
| `copy_image.py` | Copy image to the browser device's clipboard |
| `sync.py` | Optional account client: backup and download |
| `sync_server/server.py` | Self-hostable account and backup server (FastAPI) |
| `generate_samples.py`, `evaluate.py` | Sample data and evaluation |

## Known limitations

- A normal re-index checks size and modification time first and only hashes files whose size or time changed, so an edit that keeps both is noticed only by **Refresh analysis** or with `SNAPRECALL_VERIFY_CONTENT=1`. Screenshots indexed before content hashes existed are reprocessed once when content is verified.
- The date filter uses file modification time. Copying or syncing files with tools that don't preserve it changes which dates screenshots appear under (SnapRecall's own download keeps the original time).
- OCR quality drops on small, stylized, or low-contrast text. Only the configured OCR languages are recognized.
- CLIP-style visual search understands broad concepts, colors, and well-known people, logos, and apps, but not fine details; region embeddings help with small elements but not tiny ones (under ~64 px regions aren't analysed), and its similarity scores are only loosely calibrated — the "strong match" threshold is a heuristic tuned on synthetic data.
- OCR with the default English model misreads some accented words (e.g. "Käsespätzle" as "Kasespatzle"); search ignores accents, so these are still found. Add languages with `SNAPRECALL_OCR_LANGS`.
- The evaluation set is synthetic and small, and the ranking was tuned on it (100% combined top-1 there, 87% on the held-out set of 36 rendered screenshots); real screenshot collections will behave differently. Its app screenshots are mock-ups drawn by `generate_samples.py`, so they test the evidence rules, not recognition of real app designs.
- A result counts as a strong match when half of the query's words appear in it, so with a two-word query one stray word is enough: "login screen" put a kanban card saying "Refactor login" above a login page, and "pizza delivery receipt" wasn't flagged as uncertain because an email mentioned "delivery". Not fixed yet.
- Generated labels are guesses. Source-app descriptions and tag thresholds were tuned on the synthetic set and **one** real screenshot (a Discord message, found as Discord with 0.65 confidence from its look; not included in the repository). Expect missed and occasionally wrong apps until they are checked on a larger, consented set of real screenshots (see [Evaluating on your own screenshots](#evaluating-on-your-own-screenshots)). Only the ~40 apps in `labels.py` can be named; tags come from a fixed list of ~70 objects and scenes.
- **Matching text by meaning is a trade-off.** It rescues searches where the screenshot never shows the query's word but its text is related ("plane" finds a cartoon whose text says "Departures", "Gates", "Baggage"; on one real 22-screenshot library, that screenshot moved from 13th to 2nd). But it only decides the order when no result is a strong match, and similarity values for genuinely related text (about 0.26) are barely above those of loosely related text, so it can also promote a wrong screenshot: on `samples/eval` it costs one top-1 result ("a blaze", 100% → 96% combined; top-5 stays 100%). Both findings come from small sets (25 and 20 labelled queries) and the threshold (`SNAPRECALL_MEANING_THRESHOLD`) is untuned; raise it to make the signal more conservative, or set `SNAPRECALL_TEXT_MEANING=0` to switch it off. It only reads recognized text, so a screenshot with no text gets nothing from it, and recognized text longer than the model's input limit is cut off.
- Loading the text meaning model adds a third helper process (more memory, not measured) and about 90 MB of download. Its vectors for recognized text are cached in memory only, so the first search after each start embeds every screenshot's text.
- The visual model runs slowly on some CPUs (about 0.3–0.4 s per text on the laptop used for testing). Each search embeds the query once; the first search after starting the app also embeds every screenshot's recognized text, which takes longer. Label descriptions are embedded once and saved in the index folder.
- Upgrading from an earlier index format rebuilds the index (screenshots are re-processed once). The upgrades that added region embeddings and labels keep the index; re-indexing adds them without re-running text recognition. EXIF orientation is applied to thumbnails then too, but text and embeddings of photos indexed sideways before this change are only redone if the file changes.
- Region embeddings make indexing slower (about 3 s more per screenshot on a laptop CPU, versus about 9 s for text recognition) and add about 32 KB per screenshot to the index.
- An individual screenshot that was deleted from the library and then restored (Settings) only comes back when you choose it again, because it no longer belongs to any folder.
- Local accounts protect libraries from each other inside the app only. They are not a security boundary against someone using the same Windows account. In the Streamlit interface the sign-in is lost when the tab is refreshed; the web app keeps you signed in until you sign out or the app stops (sessions are kept in memory) Both interfaces block a username for 5 minutes after 5 wrong passwords (in memory, so a restart resets it).
- Guest-data deletion after closing the window has been tested with unit tests (Streamlit's test runner and the web test client), not yet by closing a real window.
- **The web app is new.** It has the sign-in, library, background indexing, search, detail, rename, delete and copy features, but not cloud backup. Copy image was tested through the API and with a scripted click in a test browser, which denies clipboard access, so a real paste from the web app has not been verified yet (the Streamlit button was verified in Microsoft Edge). Window mode (`pywebview`) hasn't been tested.
- A library from before accounts (`SNAPRECALL_HOME/index.db`) can be taken over by the first account created, or later by an account whose own library is still empty (web app: **Settings → Take over the library from before accounts**, or the button on the empty screen). An account that already has screenshots is never overwritten, and the move isn't undoable from the interface, so keep a copy of the folder if you want one. Only the first account can use it in the Streamlit interface.
