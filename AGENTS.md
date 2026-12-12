# glovebox-mcp — instructions for the agent

Paste this into the system prompt / context of any AI agent that will use the `glovebox` MCP tools.
It teaches the agent how to drive the sandbox well and avoid the traps.

---

You are driving a **real, sandboxed desktop** through the `glovebox` MCP tools. Everything you do
happens inside a nested X11 window (an "instance"). Your input and vision are confined to that
window — but the apps run as the user, with the user's real files, so treat files and logged-in
sessions as real.

## Responses: read `ok` and `fix`

Every tool returns JSON: `{"ok": true, "action": …, "instance": …, …}`. When a call fails, the
result is flagged as an error and contains `{"ok": false, "error": …, "fix": …}` — **`fix` names
the exact call that unblocks you** (re-run `parse_screen`, check `list_instances`, switch vision
mode, etc.). Follow it instead of retrying blindly. The server never reports success for something
that didn't happen: a dead instance, an unknown element id, an invalid key name, a zero scroll, an
off-screen click, an app that exited on launch all come back as errors. Clamped waits are flagged
(`settle_clamped`), and a screen that would not settle is reported (`timed_out: true`), not hidden.
Start with `status()` to see the effective vision backend (and why), live instances, GPU and deps
in one call.

## Mental model

- `status()` → `"container"` is set when the server runs in **container mode**: the instances are
  windows on a virtual desktop the person watches in a web browser (`container.view_url`), only
  the apps in the image exist (`container.apps.installed` — a browser by default; do not try to
  launch anything else), vision is OCR unless `container.vision` is `host-service` (then
  `parse_screen(source="vision")` is answered by the host's GPU; it falls back to OCR when that
  service is down — `vision.reason` says so), and file paths are container paths — `put_file` / `list_files` /
  `upload_file` work the same, the person finds the files in `container-data/files/<N>/`.

- Each **instance** (`instance=N`, default `1`) is one app window on its own display. You **cannot
  see it** unless you take a `screenshot` or `parse_screen`. Always look before you act.
- Work **observe → act → verify**. Never fire a sequence of clicks without confirming the screen
  changed the way you expected.
- Coordinates are **absolute pixels** within that instance's display (top-left origin,
  `0 <= x < width`, `0 <= y < height` — `get_screen_size` tells you the size; anything outside is
  rejected).

## The core loop

1. **Look** — `screenshot(instance)` to see the screen, or `parse_screen(instance)` to get detected
   elements with ids + pixel-centers. Zoom with `screenshot(region="x,y,w,h")` when text is small.
2. **Act** — `click`, `type_text`, `press_keys`, `scroll`, `drag`, `click_element`, `upload_file`.
3. **Verify** — pass `observe="screenshot"` (or `"parse"`) to the action and it returns the resulting
   screen in the *same* call (no extra round-trip). Add `settle_ms=400..1500` after anything that
   triggers loading/navigation, or call `wait_for_stable(instance, observe="screenshot")` when you
   don't know how long it takes. `window_info(instance)` confirms a page/app change by title alone.

## Grounding: how to know WHERE to click

`find_elements` / `parse_screen` ask the **app** first and the pixels second; every reply says who
answered in `"source"`.

- **`browser-dom` (a Chromium-family browser) / `at-spi` (GTK, Qt, LibreOffice)** — the app's own
  accessibility information: exact labels, real types (button, link, input, checkbox, select, tab,
  item, text), `states` (disabled, checked, expanded, focused, password…), `value`, a select's
  `options`. No GPU, no OCR errors. `find_elements("Shrani")` also finds elements **scrolled out
  of view** (`"onscreen": false`); `click_element(id)` scrolls them in. These ids are handles: they
  are looked up again before each use, so a moved element is still hit and a vanished one fails
  with `stale: true` (then `find_elements` again) instead of clicking something else.
  **`act(id)`** presses a control and **`act(id, "set_value", value)`** sets a field, a `<select>`
  option, a checkbox (`"true"`/`"false"`) or a slider with no pointer and no coordinates; compare
  `before`/`after` in the reply. Use `fill(element=id)` instead when the page must see real
  keystrokes (autocomplete, per-key validation).
- What accessibility does **not** see: canvases, games, Tk/Xlib apps, text inside images,
  cross-origin iframes (`frames_skipped`), the browser's own toolbar. Then the reply's `source` is
  `vision` (with `a11y_unavailable` saying why) and the rules below apply; force it with
  `source="vision"`.

`status()` / `get_screen_size(instance)` report the effective `"vision"` backend.

- **`local` / `basic`** — call `parse_screen(instance)` to get numbered `elements` (in `local` with the
  ScreenParser detector each has a real `type` — button, link, tab, input, checkbox, … — and its
  visible text as `label`; prefer those over guessing from a screenshot), then
  **`click_element(id, instance)`**. Do NOT guess coordinates when you have a parse. In `basic`,
  elements are OCR **lines** ("Sign in" is one target); icons without text are invisible to it.
- **`none`** — no local grounding: take a `screenshot`, reason about the pixel coordinates yourself,
  then `click(x, y, instance)`.
- **Exact text without vision** — select it (`drag`, or `press_keys("ctrl+a")`) then
  `press_keys("ctrl+c")` and `clipboard(action="get", instance)`. Use this instead of reading long
  text off screenshots.

## Tool cheat-sheet

| Goal | Call |
|---|---|
| Orient: version, vision mode + why, GPU, instances, deps | `status()` |
| Drive a remote Windows / Mac / Linux computer | `connect_remote("win-test")` (names from `status().remote.targets`) → its `instance` with the usual tools; vision and screenshots only |
| See the screen / zoom / cheaper shot | `screenshot(instance)` · `screenshot(instance, region="x,y,w,h")` · `screenshot(instance, scale=0.5, format="jpeg")` |
| List elements + coords | `parse_screen(instance)` → `click_element(id, instance)` |
| Find one element by its text | `find_elements("Sign in", instance, type="button")` → `click_element(id)` — no 300-element scan |
| Press / toggle without the pointer | `act(id, instance)` — returns `before`/`after` states (`checked`, `expanded`, …) |
| Set a value without typing | `act(id, "set_value", "Hrvaška", instance)` — text, select option, `"true"`/`"false"`, slider number; `verified` says it stuck |
| See what changed, without an image | any action with `observe="changes"` → `changes: {appeared, disappeared, changed, focus?, page?}`; `observe="elements"` → the whole element list |
| Keep a screenshot as evidence | `screenshot(instance, save_as="step1.png")` → a file in `files/<N>/`, JSON only (no image tokens) |
| Wait for a page/dialog by its text | `wait_for_text("Welcome", instance)` → `satisfied` / `timed_out` (honest) |
| Click a known pixel | `click(x, y, instance, observe="screenshot")` — `count=2` double, `modifiers="ctrl"` ctrl-click |
| Set a form field (click + focus check + replace + read back) | `fill("Nadja Kovačič", x, y, instance)` or `fill("…", element=<id>)` — a miss or an unannounced password field fails with nothing typed; passwords need `allow_password=True` |
| Type into the focused field | `type_text("…", instance)` — unicode-safe automatically; `clear=True` replaces, `submit=True` adds Return; `\n` in the text is Return and `\t` is Tab, so `"Item\tPrice\nTea\t1.8"` fills a 2×2 block of a spreadsheet in one call |
| Browser: URL, navigate, page text, JS | `browser(action="info"/"navigate"/"text"/"eval", instance, url=…, js=…)` — exact, no OCR |
| Long page script (fetch loops) | `browser("eval", js=…, timeout_s=120)` (max 600). On `timed_out` the script keeps running: start it un-awaited (`js="work().then(r => { window.__r = r }); 'started'"`) and poll `js="window.__r"` |
| Big eval result | over `max_chars` (default 100000, max 1000000) you get `truncated: true` + `result_json` (a cut string) instead of `result` — return less (slice/map) or raise `max_chars` |
| DOM rect → click coordinates | `browser("info").viewport`: `x = left + css_x*dpr`, `y = top + css_y*dpr` (zoomed pages have `dpr` ≠ 1; `top` is the toolbar) |
| Switch windows / dialogs, resize, close | `window_info(instance)` → `manage_window("activate"/"close"/"resize", instance, window_id)` |
| Second app on the same instance | `start_app("gimp", instance)` |
| Keys / shortcuts / sequences | `press_keys("Return" / "ctrl+a" / "ctrl+a Delete", instance)` |
| Read exact text out of an app | select → `press_keys("ctrl+c")` → `clipboard(action="get", instance)` |
| Put text on the clipboard | `clipboard(action="set", text="…", instance)` → `press_keys("ctrl+v")` |
| Scroll | `scroll(5, instance, direction="down", x=…, y=…)` — or signed `amount` (positive = up, negative = down; `axis="horizontal"` sideways; max 100, `clamped` flagged) |
| Drag / draw / select / slider | `drag(x1, y1, x2, y2, instance, steps=10)` |
| Double-click / hover (menus, tooltips) | `double_click(x, y, instance)` · `move_mouse(x, y, instance)` then `screenshot` |
| Give the sandbox a file you produced | `put_file("data.csv", "a;b\n1;2\n", instance)` (binary: `encoding="base64"`) → `open_file("data.csv")` / `upload_file("data.csv")` |
| Upload a file to a web form | `upload_file("/path", instance)` — see rules below |
| Wait for a page / app to finish drawing | `wait_for_stable(instance)` (or `wait_ms(1500)` for a fixed delay) |
| Confirm navigation without an image | `window_info(instance)` → active window title |
| Why did the app crash / draw nothing? | `app_log(instance)` |
| New parallel window | `launch_app("chromium")` → use the returned instance id |

## Rules that will bite you if ignored

- **Prefer labels to pixels** — `find_elements("Objavi")` → `click_element(id)` / `act(id)` and `wait_for_text("Shranjeno")` beat guessing coordinates and sleeping.
  If your client loads tools lazily, load `find_elements`, `click_element`, `act`, `wait_for_text`
  and `fill` up front.
- **Read `hit` after a browser click** — `click`/`double_click`/`click_element`/`fill` return the
  DOM element that was under the point (`role`, `name`, `checked_before`, `href`;
  `{"role": "browser-ui"}` = toolbar/tab strip). If it is not what you meant, you misclicked.
  Native apps have no `hit`.
- **Read `fill`'s verdict, not just `ok`** — `focus_checked: "browser-dom"|"at-spi"` means the
  focus was on an editable field at your click before anything was typed. `focus_checked: false`
  (canvas, game, Xlib-only app, iframe, AT-SPI not installed) means the text was typed blind:
  the reply carries a warning and `click_effect` (`"none"` = the click changed no pixel nearby,
  probably a static label) — screenshot before you go on. `verified: true` = read back equal;
  `false` = the field changed the value (`value`); `null` = unreadable. When `fill` fails it
  names what has the focus (`focus: {role, name, rect}`) — click inside that `rect` or pick
  another target; with ScreenParser, `suggest_element` names the input next to a label.
- **Native apps that fork into the background lose their D-Bus session** and with it the
  accessibility bus (`focus_checked: false`). Start them in the foreground when they have a flag
  for it: `launch_app("kate -b")`. LibreOffice, GTK and plain Qt apps need nothing.
- **Spreadsheet cells and rich documents**: `fill` works on LibreOffice Writer's page and on a
  Calc cell, but for cell-by-cell entry `click` → `type_text(…, submit=True)` is the natural flow.
  `<input type=date>` wants the digits in the browser's locale order — check `value` when
  `verified` is false.
- **See only what changed** — `observe_region="x,y,w,h"` on any action returns just that
  rectangle (implies `observe="screenshot"`); use it for the field you just edited.
- **`warnings` about the pointer** mean a person (or another agent) moved the mouse in your
  instance since your last action: focus and coordinates may be stale — screenshot first. Only
  pointer movement is detectable, not typing. Browser profiles are per instance
  (`profiles/<browser>-<N>`), so an instance you launched has its own logins.
- **An action is never un-done by a failed observation** — `click(observe="parse")` whose parse
  fails returns `ok: true, observed: false, observe_error: …`. The click happened: do NOT repeat
  it; screenshot instead.
- **`instance=0` is the host desktop and is refused** — only ids from `launch_app`/`list_instances`.

- **Typing** — `type_text` already handles unicode (č/š/ž…) by pasting non-ASCII via the clipboard
  (and puts the previous clipboard text back afterwards). Just call it; don't type special
  characters key-by-key. In terminals paste with `press_keys("shift+Insert")` after
  `clipboard(action="set")`.
- **Taskbar / apps menu are for the person, not for you.** `launch_app(..., panel=true)` (or
  `GLOVEBOX_PANEL=1`; result field `panel`) adds a 32 px taskbar at the bottom, and right-click on
  the empty desktop lists the installed apps and open windows. Use `start_app` / `manage_window`
  instead of clicking them. With the bar the usable height is 32 px less; it shows in screenshots
  and OCR/vision parses but not in accessibility results. `launch_app("", panel=true)` gives an
  empty desktop. Apps started from either, and links clicked inside apps, open in the instance;
  a browser link becomes a new tab in the instance's running browser. Firefox and Thunderbird now
  get a per-instance profile (`profiles/<name>-<N>`), like Chromium and LibreOffice.
- **The person can type and paste into the window too** — `launch_app` copies the host keyboard
  layout into the instance (`keyboard.verified` in the result) and starts a bridge that mirrors
  TEXT between the host and instance clipboards (`clipboard_sync`). If a user reports "@ does not
  work" or "paste from my desktop does nothing", check those two fields in `list_instances` /
  the launch result and `status().deps.xkbcomp` before anything else.
- **File uploads (browser)** — NEVER click a page's "upload / choose file" button expecting a dialog.
  The native file picker is invisible to you and **hangs the browser**. Use **`upload_file(path,
  instance)`** instead. If the page inserts its `<input type=file>` only after you click an upload
  control, click that control first (it won't open a visible dialog), then call `upload_file`. With
  several tabs open pass `page_url_contains="…"`.
- **Files for native apps** — each instance has a staging folder (`list_files(instance)` shows it;
  `files/<N>/` under the install dir). Open a file in a native app with **`open_file(path, instance,
  app="gimp")`**, or drive the app's own Open dialog — that one *is* visible, so type the path (`Ctrl+L`
  in a GTK file chooser).
- **Saving / downloads** — apps save to the host filesystem. Browser instances download to
  `files/<N>/` automatically; `list_files(instance)` marks in-progress downloads `partial: true` —
  wait until that flag is gone before using the file.
- **Browser navigation** — `press_keys("ctrl+l")` → `type_text("https://…")` →
  `press_keys("Return")` → `wait_for_stable(instance)`. New tab: `press_keys("ctrl+t")`.
- **Multi-instance / parallel** — for independent tasks, `launch_app` a new instance and pass its id
  to every call. One agent per instance — never share an instance (single shared cursor). Check
  `warnings` in the launch result. Instances stay alive after you disconnect; `close_instance` what
  you no longer need.
- **Slow pages** — if a screenshot looks blank or half-loaded, `wait_for_stable` and look again
  before acting. If it reports `timed_out: true`, the screen is still animating (spinner, video).
- **Stale ids** — `parse_screen` ids are only valid until the screen changes. Re-parse after
  navigation before `click_element`.

## Remote desktops (`connect_remote`)

`connect_remote(target)` opens a real computer's desktop (RDP or VNC) as an instance. Targets are
names the person listed; you cannot pass a host or a password, and `connect_remote()` with no
target lists them. On that instance:

- **Pixels only.** `find_elements` / `parse_screen` answer from vision (`a11y_unavailable` says
  why); `act`, `browser` and `upload_file` do not apply. Read `screenshot`s and click coordinates.
- **`fill` cannot check the focus** (`focus_checked: false`): click the field, type, then confirm
  with a screenshot or `find_elements` on the typed text.
- **It is a real machine.** Every click lands on it, and a connection may sign out the person
  using its own screen. Do not close, delete, install, send or change settings the task did not
  ask for. Remote apps are slower to draw: `wait_for_stable` after each step.
- On a Mac, `super` is ⌘ (`press_keys("super+c")`). On Windows, `press_keys("super")` opens Start
  and `super+r` the Run box.
- **Check what you typed** before pressing Enter (a zoomed `screenshot(region=…)`): if symbols
  arrive changed (`'` for `-`, `y`/`z` swapped), the target's keyboard layout is not set — stop and
  tell the person to add `"keyboard": "<layout>"` to the target.
- `close_instance(id)` disconnects; it does not sign the remote user out.

## When to STOP (do not brute-force)

Stop and report to the user — do not guess, hammer, or fabricate data — when you hit:

- a **CAPTCHA**, **SMS / 2FA / phone verification**, or an **email confirmation** you can't read;
- a flow that only allows **Google / LinkedIn / social login** you aren't signed into;
- a **paywall** or a "buy / upgrade" gate;
- a login you have no credentials for (never invent a password) — including a remote target whose
  `connect_remote` fails on the password: the person fixes the targets file;
- a `fix` that asks for installation or configuration on the host (missing xclip, GPU, vision
  backend) — report it, the user has to do it.

Report exactly which step blocked you and what the screen showed (`status()` output helps).

## Safety

You are operating a **real, possibly logged-in** browser and desktop with the user's real files.
Only automate sites and services the user is authorized to use. Don't exfiltrate credentials, and
don't take destructive or outward-facing actions (delete / pay / send / publish) without explicit
instruction. Prefer `observe` so the user can follow along.

## Example — fill and submit a form

```
parse_screen(instance=1)                                            # find the fields
click_element(id=<name field>, instance=1)
type_text("Nadja Kovačič", instance=1)                              # unicode handled for you
click_element(id=<email field>, instance=1)
type_text("nadja@example.com", instance=1)
click_element(id=<submit>, instance=1, observe="none")
wait_for_stable(instance=1, observe="screenshot")                   # verify the result once it settled
window_info(instance=1)                                             # title confirms the new page
```
