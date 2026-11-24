"""
Krillion (Roblox) auto-player.

Reads the prompt + timer off the screen with OCR, asks Claude for obscure
(but valid) answers, types them in, and falls back to a safe answer when the
timer drops under SAFE_AT seconds.

Hotkeys (work while Roblox is focused):
  F6  calibrate PROMPT region   (hover top-left, press F6, hover bottom-right, press F6)
  F7  calibrate TIMER region    (same two-press flow)
  F8  set INPUT BOX click point (hover over the answer box, press F8)
  F4  start / pause the bot (F9 opens Roblox's developer console, so it's not used)
  F10 quit
"""

import json
import os
import unicodedata
import re
import sys
import threading
import time
import warnings
from difflib import SequenceMatcher
from pathlib import Path

warnings.filterwarnings("ignore", category=DeprecationWarning, module="mss")

import mss
import pytesseract
from PIL import Image, ImageOps, ImageStat
from pynput import keyboard, mouse

try:  # pydirectinput sends scan codes, which Roblox picks up more reliably on Windows
    import pydirectinput as kb
    kb.PAUSE = 0
except Exception:  # macOS / Linux fallback
    import pyautogui as kb
    kb.PAUSE = 0

import anthropic

if sys.platform == "win32":  # make mouse coords match real screen pixels (display scaling > 100%)
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass

# ---------------------------------------------------------------- settings
CONFIG_PATH = Path(__file__).with_name("config.json")
DEFAULTS = {
    "prompt_region": None,      # [left, top, width, height]
    "timer_region": None,
    "input_point": None,        # [x, y] - clicked before typing, optional
    "descend_max_presses": 6,   # how many times to press Enter, checking after each, to advance past the round-end screen
    "descend_check_interval": 0.5,  # seconds to wait after each Enter press before checking if the prompt moved on
    "post_descend_wait": 1.0,   # fallback pause if Enter-pressing never confirmed the round advanced
    "post_answer_wait": 6.0,    # seconds to wait after the LAST guess before moving on, instead of waiting out the full timer
    "backspace_hold_seconds": 2.0,  # how long to hold Backspace down before each guess, to clear a leftover/rejected answer
    "round_seconds": 25,        # used if the timer can't be read
    "safe_at": 10,              # switch to the safe answer below this many seconds
    "obscure_guesses": 3,       # how many obscure tries before waiting for safe time
    "gap_between_guesses": 2.0, # seconds to wait after each guess to see if it landed
    "type_interval": 0.02,      # seconds between keystrokes
    "toggle_key": "f4",         # start/pause (F9 opens Roblox's developer console)
    "model": "claude-haiku-5-5",
    "tesseract_cmd": None,      # e.g. "C:/Program Files/Tesseract-OCR/tesseract.exe"
}


def load_config():
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text()))
    return cfg


def save_config(cfg):
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2))


CFG = load_config()
if CFG["tesseract_cmd"]:
    pytesseract.pytesseract.tesseract_cmd = CFG["tesseract_cmd"]

client = anthropic.Anthropic(timeout=8.0, max_retries=1)  # reads ANTHROPIC_API_KEY
mouse_ctl = mouse.Controller()


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- screen reading
def grab(region):
    left, top, w, h = (int(round(v)) for v in region)
    with mss.mss() as sct:
        shot = sct.grab({"left": left, "top": top, "width": w, "height": h})
    img = Image.frombytes("RGB", shot.size, shot.rgb)
    img = ImageOps.grayscale(img).resize((w * 2, h * 2))
    # Roblox UI is usually light text on dark; normalise to dark-on-light for tesseract
    if ImageStat.Stat(img).mean[0] < 128:
        img = ImageOps.invert(img)
    return img.point(lambda p: 255 if p > 150 else 0)


def read_prompt():
    if not CFG["prompt_region"]:
        return ""
    text = pytesseract.image_to_string(grab(CFG["prompt_region"]), config="--psm 6")
    return re.sub(r"\s+", " ", text).strip()


def read_timer():
    """Seconds left, or None if unreadable."""
    if not CFG["timer_region"]:
        return None
    text = pytesseract.image_to_string(
        grab(CFG["timer_region"]),
        config="--psm 7 -c tessedit_char_whitelist=0123456789:.",
    )
    m = re.findall(r"\d+", text)
    if not m:
        return None
    if ":" in text and len(m) >= 2:          # 0:09 style
        return int(m[-2]) * 60 + int(m[-1])
    val = int(m[0])
    return val if 0 <= val <= 120 else None


# ---------------------------------------------------------------- answers
ASK = """You are playing Krillion, a trivia game where every prompt has many valid
answers and rarer valid answers score more. Prompt:

"{prompt}"

Return ONLY JSON:
{{"obscure": [{n} answers that are correct, well-known enough that most people familiar
  with the topic would recognize them as right, but less obvious than the single most
  common answer - decently rare, not ultra-niche or obscure, ordered most rare first],
  "safe": "the single most common, unmistakably correct answer"}}

Rules: every answer must be genuinely valid for the prompt, and one a reasonably
knowledgeable person would readily confirm - avoid answers so obscure a typical
scorer might not recognize or accept them. Short, standard spellings, no explanations.
If the prompt text looks garbled from OCR, infer the most likely prompt."""


def get_answers(prompt):
    msg = client.messages.create(
        model=CFG["model"],
        max_tokens=1024,
        messages=[{"role": "user", "content": ASK.format(prompt=prompt, n=CFG["obscure_guesses"] + 2)}],
    )
    text_blocks = [b.text for b in msg.content if b.type == "text"]
    if not text_blocks:
        raise ValueError(f"no text in response (stop_reason={msg.stop_reason}); raise max_tokens if this recurs")
    raw = text_blocks[0]
    data = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])
    return [clean(a) for a in data.get("obscure", []) if clean(a)], clean(data.get("safe", ""))


def clean(ans):
    # lowercase + simple chars only: avoids shift-key issues with game input
    ans = unicodedata.normalize("NFKD", str(ans)).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9 '\-]", "", ans.lower()).strip()


# ---------------------------------------------------------------- typing
def clear_input_box():
    """Hold Backspace down for a few seconds to clear any leftover text - e.g. a
    previous guess the game rejected and left sitting in the box - before typing
    the next one. Holding it down is more reliable than rapid individual presses,
    which some games don't register every one of."""
    try:
        kb.keyDown("backspace")
        time.sleep(CFG["backspace_hold_seconds"])
    finally:
        kb.keyUp("backspace")


def submit(answer):
    if CFG["input_point"]:
        mouse_ctl.position = tuple(int(round(v)) for v in CFG["input_point"])
        mouse_ctl.click(mouse.Button.left)
        time.sleep(0.05)
    clear_input_box()
    for ch in answer:
        kb.press("space" if ch == " " else ch)
        time.sleep(CFG["type_interval"])
    kb.press("enter")
    log("  typed ->", answer)


def press_descend(prev_prompt):
    """Press Enter, checking the screen after each press, until the prompt
    actually changes - rather than clicking a button and guessing how long the
    transition takes. Returns the new prompt text if it saw one, else None."""
    for _ in range(CFG["descend_max_presses"]):
        kb.press("enter")
        time.sleep(CFG["descend_check_interval"])
        now = read_prompt()
        if now and len(now) >= 6 and not same_prompt(now, prev_prompt):
            log("  advanced ->", now)
            return now
    log("  descend: still on the same screen after max presses")
    return None


# ---------------------------------------------------------------- main loop
running = threading.Event()
quitting = threading.Event()


def same_prompt(a, b):
    return SequenceMatcher(None, a.lower(), b.lower()).ratio() > 0.8


def play_round(prompt):
    """Handle one prompt until it changes or time runs out."""
    started = time.time()
    answers = {}

    def fetch():
        try:
            answers["obscure"], answers["safe"] = get_answers(prompt)
            log("  obscure:", answers["obscure"], "| safe:", answers["safe"])
        except Exception as e:
            log("  answer fetch failed:", e)
            answers["obscure"], answers["safe"] = [], ""

    threading.Thread(target=fetch, daemon=True).start()

    tries, safe_sent, last_guess, answered_at = 0, False, 0.0, None
    while running.is_set() and not quitting.is_set():
        now_prompt = read_prompt()
        if now_prompt and not same_prompt(now_prompt, prompt):
            return now_prompt                       # game moved on (guess accepted / next prompt)

        t = read_timer()
        if t is None:                               # fallback: our own clock
            t = CFG["round_seconds"] - (time.time() - started)
        if t <= 0 and safe_sent:
            return None

        if "safe" not in answers:                   # still waiting on Claude
            time.sleep(0.1)
            continue

        if t < CFG["safe_at"]:
            if not safe_sent and answers["safe"]:
                log(f"  timer {t:.0f}s -> safe answer")
                submit(answers["safe"])
                safe_sent = True
                answered_at = time.time()
        elif tries < min(CFG["obscure_guesses"], len(answers["obscure"])) \
                and time.time() - last_guess >= CFG["gap_between_guesses"]:
            submit(answers["obscure"][tries])
            tries += 1
            last_guess = time.time()

        # the safe answer is our last guess for this prompt - once it's in, don't
        # sit waiting for the on-screen timer to hit zero; give it a short buffer
        # in case it still needs to register, then move on to descend.
        if answered_at and time.time() - answered_at >= CFG["post_answer_wait"]:
            return None

        time.sleep(0.15)
    return None


def bot_loop():
    last = ""
    while not quitting.is_set():
        if not running.is_set():
            time.sleep(0.2)
            continue
        if not CFG["prompt_region"]:
            log("Calibrate the prompt region first (F6).")
            running.clear()
            continue
        prompt = read_prompt()
        if len(prompt) < 6 or same_prompt(prompt, last):
            time.sleep(0.25)
            continue

        # chain rounds together directly as long as press_descend can confirm
        # each next prompt itself - only fall back to the slower outer scan
        # loop if it ever can't tell whether the screen has moved on.
        while prompt and running.is_set() and not quitting.is_set():
            log("PROMPT:", prompt)
            last = prompt
            play_round(prompt)
            prompt = press_descend(prompt)

        if not (running.is_set() and not quitting.is_set()):
            continue
        time.sleep(CFG["post_descend_wait"])  # brief pause before the outer scan picks up the next prompt


# ---------------------------------------------------------------- hotkeys / calibration
pending = {"key": None, "corner": None}


def calibrate(name):
    x, y = (int(round(v)) for v in mouse_ctl.position)
    if pending["key"] != name:
        pending.update(key=name, corner=(x, y))
        log(f"{name}: top-left set at {x},{y}. Hover bottom-right and press again.")
        return
    x0, y0 = pending["corner"]
    region = [min(x0, x), min(y0, y), abs(x - x0) or 1, abs(y - y0) or 1]
    CFG[name] = region
    save_config(CFG)
    pending.update(key=None, corner=None)
    log(f"{name} saved: {region}")
    try:
        log("  OCR test:", read_prompt() if name == "prompt_region" else read_timer())
    except Exception as e:
        log("  OCR test failed:", e)


def on_key(key):
    if key == keyboard.Key.f6:
        calibrate("prompt_region")
    elif key == keyboard.Key.f7:
        calibrate("timer_region")
    elif key == keyboard.Key.f8:
        CFG["input_point"] = [int(round(v)) for v in mouse_ctl.position]
        save_config(CFG)
        log("input_point saved:", CFG["input_point"])
    elif key == getattr(keyboard.Key, CFG["toggle_key"], keyboard.Key.f4):
        if running.is_set():
            running.clear(); log("PAUSED")
        else:
            running.set(); log("RUNNING")
    elif key == keyboard.Key.f10:
        quitting.set(); running.clear(); log("bye")
        return False


def main():
    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("Set ANTHROPIC_API_KEY first.")
    log("Krillion bot ready. F6 prompt region, F7 timer region, F8 input box, {} start/pause, F10 quit.".format(CFG["toggle_key"].upper()))
    if not CFG["input_point"]:
        log("WARNING: no input point (F8). If the answer box isn't already focused, typed letters will move your character.")
    threading.Thread(target=bot_loop, daemon=True).start()
    with keyboard.Listener(on_press=on_key) as listener:
        listener.join()


if __name__ == "__main__":
    main()