# macthumb

Let an AI agent see and use your iPhone from your Mac.

macthumb is an MCP server for a real iPhone, plugged in over USB or on the same Wi-Fi as your Mac. Your agent gets a screenshot it can read, the screen's accessibility labels, and a small set of actions. No Xcode, no WebDriverAgent, no jailbreak.

It is a thin layer on top of [agent-iphone](https://github.com/minpeter/agent-iphone), which does the device work over Apple's CoreDevice services.

## What you need

- A Mac with Apple silicon and [uv](https://docs.astral.sh/uv/)
- An iPhone on iOS 27 or later with Developer Mode on, unlocked and trusted, connected by USB or [paired for Wi-Fi](#over-wi-fi-experimental)

Check the phone first:

```sh
uvx agent-iphone doctor
```

## Over Wi-Fi (experimental)

Not yet tried on a real phone. Pair once, and macthumb also finds the phone when it is not plugged in:

```sh
uvx --from git+https://github.com/jidohyun/macthumb macthumb pair
```

With the phone on USB this pairs right away. Without USB (iOS 27 or later) it shows a 6-digit code: on the iPhone open Settings > Developer > Paired Macs, tap your Mac under "Other Devices" and enter the code. Both must be on the same Wi-Fi. macthumb then uses USB whenever the phone is plugged in and Wi-Fi otherwise, and looks the phone up over Bonjour each time, so a new IP address is fine.

If the phone is unplugged or leaves the Wi-Fi, every tool fails at once with `DEVICE_DISCONNECTED`, including a call that was already running, and the mirror window says so. Plug it back in (or come back to the Wi-Fi) and macthumb reconnects by itself.

## Tools

| Tool | What it does |
| --- | --- |
| `screenshot` | The current screen as a JPEG, sized in screen points |
| `ui_tree` | Labels and roles of the elements on screen (any language) |
| `open_app` | Opens an app by bundle id, e.g. `com.apple.mobilenotes` |
| `home` | Goes to the home screen |
| `tap` | Taps at `(x, y)` in points, read straight off the screenshot |
| `type_text` | Types into the focused field. Korean and other non-Latin text work, because the text is pasted through the iPhone pasteboard. That replaces whatever you had copied on the phone. |

## Guard rails

- `open_app` refuses banking, payment, wallet, authenticator and password apps. Add your own with `--block <bundle id prefix>`.
- `tap` and `type_text` read the screen first and refuse when it shows an account, sign-in or passcode screen (for example "Sign-In & Security" or "로그인 및 보안"), or when the screen cannot be read at all.
- Nothing is saved: screenshots go to a temporary folder and are deleted after each call.

## The mirror window

While the MCP server runs, macthumb also opens a small window in your Dock, shaped like the phone the way Xcode's Simulator is. It shows the phone screen as the agent sees it, a circle where it taps, a bubble with what it types, and a short banner saying what it is doing now. The bar on top holds the window buttons, the agent's state, Pause and a screenshot button that saves the phone screen to your Desktop. Drag the bar to move the window; resizing keeps the phone's proportions. You never have to type anything: the agent starts it, and it closes when the session ends. Press **Pause** (or close the window) to stop the agent, and its next tap, typing, app launch or home press is refused until you press **Resume**. The Dock icon dot is orange while the agent acts, gray while it waits, and red while paused. The window is a native Swift app built from this package the first time it is needed (about 35 seconds on an Apple silicon Mac mini, using the `swift` from the Xcode Command Line Tools, which `git` already requires), and it only talks to the server over a local Unix socket. If it cannot start, macthumb keeps working without it.

## Bluetooth input

```sh
macthumb mcp --input bt
```

With `--input bt`, taps, typing and the home button reach the phone over Bluetooth instead: the mirror window presents your Mac to the iPhone as a Bluetooth keyboard with a pointer, the way a Magic Keyboard pairs. The screen still comes over USB.

- The phone must be plugged in by USB when macthumb starts. macthumb reads the phone's Bluetooth address from it, so it never talks to another device, and turns on AssistiveTouch, which shows the pointer. It turns AssistiveTouch back off when it stops if it was off before and the phone is still plugged in; if it was unplugged or macthumb was killed, turn it off in Settings > Accessibility > Touch.
- Pair once: on the iPhone open Settings > Bluetooth and tap your Mac under Other Devices. The window says so while it waits. macOS asks once whether macthumb may use Bluetooth.
- Typing works for Hangul (2-set) and US keyboard characters. macthumb switches the phone's keyboard between Korean and English with Ctrl+Space as the text needs, which assumes the phone has exactly two hardware keyboard languages, Korean and English. macthumb does not know which one the phone starts in, so the first text with letters needs `keyboard` (`ko` or `en`).
- You can use the phone from the window too: click on the screen to tap, and type while the window is in front. Caps lock (한/영) switches the phone's keyboard language. Pause stops only the agent, not you.
- Bluetooth input runs inside the mirror window, so in this mode macthumb needs the window (and the Xcode Command Line Tools to build it); without it the tools answer `WINDOW_NOT_RUNNING`.
- The window is signed with a certificate macthumb makes for itself in its own keychain (`~/Library/Caches/macthumb/signing`), so updates do not ask for Bluetooth again.

This relies on private macOS Bluetooth interfaces and was tried on macOS 27 with iOS 27. If a macOS update changes them, the link does not open and the tools answer `BLUETOOTH_NOT_CONNECTED`.

With Bluetooth input the foreground app's bundle id is not known (there is no way to ask the phone which app is in front), so the agent acts only inside an app it opened with `open_app`, which checks the app before opening it. Agent input starts locked and locks again after `home`, after any tap or key you send from the window, after an agent tap that failed or was cancelled, when Bluetooth drops or the window closes, and when the phone switches between USB and Wi-Fi: until the next `open_app`, the agent's taps and typing are refused with `BLOCKED_NAVIGATION`. You can still use any screen yourself from the window. Inside the app, a fresh screenshot is read as text right before each tap or typing (never the accessibility tree, which moves focus): the action is refused on account, sign-in and passcode screens, on screens that read as the home screen, a search screen or a prompt to open another app, and while a blocked app's name (installed apps whose bundle id is blocked, plus names and words like bank, pay, wallet, Authy or Bitwarden) appears anywhere on screen, a notification banner included. Typed text with `://` is refused. Right after each agent tap, and after typing that ends a line with Return, the screen is read again; if it now reads as one of those screens (including the AssistiveTouch menu) or shows a blocked name, macthumb presses home and locks. A link, a banner or a share sheet that opens some other app is caught only when that app's screen matches one of these.

What is left: text read off a screen can be misread or shortened, and a banner can appear and be tapped between two reads. Banking, payment and authenticator apps keep their own sign-in, Face ID or passcode, which macthumb also refuses to act on. `ui_tree` returns the screen's text rather than accessibility labels in this mode.

## Use it from Claude Code

```sh
claude mcp add macthumb -- uvx --from git+https://github.com/jidohyun/macthumb macthumb mcp
```

## Use it from OmO

Add this to `mcpServers` in `~/.omo/agent/mcp.json` and start a new session:

```json
{
  "mcpServers": {
    "macthumb": {
      "type": "stdio",
      "command": "uvx",
      "args": ["--from", "git+https://github.com/jidohyun/macthumb", "macthumb", "mcp"]
    }
  }
}
```

## Develop

```sh
uv sync --group dev
uv run pytest
```

## License

GPL-3.0. See [LICENSE](LICENSE).

macthumb depends on agent-iphone by minpeter, which is MIT-licensed. Its notice is in [NOTICE](NOTICE).
