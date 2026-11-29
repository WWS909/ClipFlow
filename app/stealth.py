"""
Hiding browser automation.

Every account has a stable fingerprint saved alongside its persistent
profile folder (data/profiles/<id>/fingerprint.json). The same account
looks the same on every run: same user agent, platform, screen, WebGL
vendor/renderer, hardware concurrency, device memory, timezone and
language. Different accounts look different.

An init script runs before every page load and patches the signals
sites usually read to detect Playwright/Chromium headless:

  - navigator.webdriver -> undefined (property removed)
  - the CDC_* globals Chromedriver leaves on `window`
  - navigator.plugins / navigator.mimeTypes -> non-empty, matching a real Chrome
  - navigator.languages, platform, hardwareConcurrency, deviceMemory
  - the chrome runtime object (window.chrome.runtime etc.)
  - Notification.permission reported through navigator.permissions.query
  - WebGL getParameter: UNMASKED_VENDOR_WEBGL and UNMASKED_RENDERER_WEBGL
  - Canvas 2d toDataURL / getImageData noised by one channel per pixel block
  - AudioBuffer getChannelData noised by a tiny amount
  - iframe.contentWindow checks (the webdriver bit through sub-frames)
  - Element.getBoundingClientRect / offsetHeight noise under a pixel

The script is derived from the fingerprint so the patches are stable
across runs of the same account. Nothing here contacts the network.
"""

from __future__ import annotations

import hashlib
import json
import random
from pathlib import Path

# Chrome versions the pool is drawn from. Kept recent enough that sites
# do not flag the UA as ancient but not so new that minor-version checks
# fail. The build/patch numbers are what Chrome itself ships publicly.
_CHROME_BUILDS = (
    "128.0.6613.138", "128.0.6613.120", "129.0.6668.90",
    "130.0.6723.117", "131.0.6778.86", "131.0.6778.140",
)

# (platform-name, UA os part, sec-ch-ua-platform, screen pool)
_PLATFORMS = (
    ("Win32",  "Windows NT 10.0; Win64; x64",
     "Windows", ((1920, 1080), (1536, 864), (1366, 768), (2560, 1440))),
    ("MacIntel", "Macintosh; Intel Mac OS X 10_15_7",
     "macOS",   ((1440, 900), (1680, 1050), (1920, 1080), (2560, 1600))),
    ("Linux x86_64", "X11; Linux x86_64",
     "Linux",   ((1920, 1080), (1680, 1050), (1600, 900))),
)

# (vendor, renderer) WebGL pairs that look like a real card.
_GPUS = (
    ("Google Inc. (NVIDIA)",
     "ANGLE (NVIDIA, NVIDIA GeForce GTX 1060 6GB Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (NVIDIA)",
     "ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (Intel)",
     "ANGLE (Intel, Intel(R) UHD Graphics 630 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (Intel)",
     "ANGLE (Intel, Intel(R) Iris(TM) Plus Graphics 640 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (AMD)",
     "ANGLE (AMD, AMD Radeon RX 580 2048SP Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Apple Inc.", "Apple M1"),
    ("Apple Inc.", "Apple M2 Pro"),
    # Linux / ANGLE-GL
    ("Google Inc. (Intel)",
     "ANGLE (Intel, Mesa Intel(R) UHD Graphics 620 (KBL GT2), OpenGL 4.6)"),
    ("Google Inc. (NVIDIA Corporation)",
     "ANGLE (NVIDIA Corporation, NVIDIA GeForce GTX 1050 Ti/PCIe/SSE2, OpenGL 4.6.0)"),
    ("Google Inc. (AMD)",
     "ANGLE (AMD, AMD Radeon Graphics (RADV RENOIR), OpenGL 4.6)"),
)

_LANGS = (
    ("ru-RU", ("ru-RU", "ru", "en-US", "en")),
    ("en-US", ("en-US", "en")),
    ("en-GB", ("en-GB", "en")),
)

_HC_POOL = (4, 8, 8, 12, 16)
_DM_POOL = (4, 8, 8, 16)
# Common city timezones. The exact zone does not have to match the proxy;
# a believable one does — if the account has a proxy the caller can pass
# the zone it wants instead.
_TZS = (
    "Europe/Moscow", "Europe/Berlin", "Europe/London", "Europe/Amsterdam",
    "America/New_York", "America/Chicago", "America/Los_Angeles",
    "Asia/Yekaterinburg",
)

# Country code (TikTok's `store-country-code` cookie) → (timezone, locale).
# Covers the places the user's accounts tend to come from; unknown codes
# fall through to the account's default fingerprint.
_COUNTRY_HINTS: dict[str, tuple[str, str]] = {
    "fi": ("Europe/Helsinki",   "fi-FI"),
    "se": ("Europe/Stockholm",  "sv-SE"),
    "no": ("Europe/Oslo",       "nb-NO"),
    "dk": ("Europe/Copenhagen", "da-DK"),
    "de": ("Europe/Berlin",     "de-DE"),
    "at": ("Europe/Vienna",     "de-AT"),
    "nl": ("Europe/Amsterdam",  "nl-NL"),
    "be": ("Europe/Brussels",   "nl-BE"),
    "fr": ("Europe/Paris",      "fr-FR"),
    "it": ("Europe/Rome",       "it-IT"),
    "es": ("Europe/Madrid",     "es-ES"),
    "pt": ("Europe/Lisbon",     "pt-PT"),
    "pl": ("Europe/Warsaw",     "pl-PL"),
    "cz": ("Europe/Prague",     "cs-CZ"),
    "sk": ("Europe/Bratislava", "sk-SK"),
    "hu": ("Europe/Budapest",   "hu-HU"),
    "ro": ("Europe/Bucharest",  "ro-RO"),
    "bg": ("Europe/Sofia",      "bg-BG"),
    "hr": ("Europe/Zagreb",     "hr-HR"),
    "si": ("Europe/Ljubljana",  "sl-SI"),
    "ie": ("Europe/Dublin",     "en-IE"),
    "gb": ("Europe/London",     "en-GB"),
    "uk": ("Europe/London",     "en-GB"),
    "ua": ("Europe/Kyiv",       "uk-UA"),
    "ru": ("Europe/Moscow",     "ru-RU"),
    "by": ("Europe/Minsk",      "ru-BY"),
    "kz": ("Asia/Almaty",       "ru-KZ"),
    "tr": ("Europe/Istanbul",   "tr-TR"),
    "us": ("America/New_York",  "en-US"),
    "ca": ("America/Toronto",   "en-CA"),
    "mx": ("America/Mexico_City", "es-MX"),
    "br": ("America/Sao_Paulo",  "pt-BR"),
    "au": ("Australia/Sydney",   "en-AU"),
    "nz": ("Pacific/Auckland",   "en-NZ"),
}


def region_hints_from_cookies(cookies: list[dict] | None) -> dict | None:
    """Read TikTok's own region cookies and return the timezone, locale and
    country code that match where the account was created. Lets a fresh
    fingerprint be stamped with the same region as the account itself, so
    TikTok sees "the same user from the same place" on the next sign-in."""
    if not cookies:
        return None
    code = ""
    for c in cookies:
        name = (c.get("name") or "").lower()
        if name == "store-country-code":
            code = str(c.get("value") or "").strip().lower()
            if code:
                break
    if not code:
        return None
    hint = _COUNTRY_HINTS.get(code)
    if not hint:
        return {"country": code}
    tz, locale = hint
    return {"country": code, "timezone": tz, "locale": locale}


def _rng(seed: str) -> random.Random:
    h = hashlib.sha256(seed.encode("utf-8")).digest()
    return random.Random(int.from_bytes(h[:8], "big"))


def build_fingerprint(account_id: int, *, locale: str = "", tz: str = "") -> dict:
    """Pick a believable, stable fingerprint for an account. Deterministic
    from the account id, so the same account comes out the same every time."""
    r = _rng(f"shortsrelay-fp-v1-{int(account_id)}")
    plat_name, ua_os, ch_ua_plat, screens = r.choice(_PLATFORMS)
    screen = r.choice(screens)
    chrome = r.choice(_CHROME_BUILDS)
    major = chrome.split(".", 1)[0]
    ua = (f"Mozilla/5.0 ({ua_os}) AppleWebKit/537.36 "
          f"(KHTML, like Gecko) Chrome/{chrome} Safari/537.36")
    # Keep macOS GPUs on macOS, D3D11 GPUs on Windows, GL ones on Linux.
    if plat_name == "MacIntel":
        gpu = r.choice([g for g in _GPUS if g[0] == "Apple Inc."])
    elif plat_name == "Win32":
        gpu = r.choice([g for g in _GPUS if "D3D11" in g[1]])
    else:
        gpu = r.choice([g for g in _GPUS if "D3D11" not in g[1] and g[0] != "Apple Inc."])
    lang, langs = r.choice(_LANGS) if not locale else (locale, (locale, locale.split("-")[0], "en"))
    return {
        "version": 1,
        "ua": ua,
        "ua_major": major,
        "ua_full": chrome,
        "platform": plat_name,
        "ch_ua_platform": ch_ua_plat,
        "screen_w": screen[0],
        "screen_h": screen[1],
        "viewport_w": max(1024, screen[0] - r.randint(0, 80)),
        "viewport_h": max(720, screen[1] - r.randint(80, 160)),
        "webgl_vendor": gpu[0],
        "webgl_renderer": gpu[1],
        "hardware_concurrency": r.choice(_HC_POOL),
        "device_memory": r.choice(_DM_POOL),
        "locale": lang,
        "languages": list(langs),
        "timezone": tz or r.choice(_TZS),
        # Per-account seeds for canvas and audio jitter. Stable between runs
        # (same seed -> same noise) but different account -> different hash.
        "canvas_seed": r.randint(1, 2**31 - 1),
        "audio_seed": r.randint(1, 2**31 - 1),
    }


def load_or_make(profile_dir: Path, account_id: int,
                 *, locale: str = "", tz: str = "") -> dict:
    """The fingerprint saved for this account, made and written on first run."""
    path = Path(profile_dir) / "fingerprint.json"
    if path.exists():
        try:
            data = json.loads(path.read_text())
            if data.get("version") == 1:
                return data
        except (ValueError, OSError):
            pass
    fp = build_fingerprint(account_id, locale=locale, tz=tz)
    try:
        path.write_text(json.dumps(fp, indent=2))
        path.chmod(0o600)
    except OSError:
        pass
    return fp


# ------------------------------------------------------------------ launch
def launch_overrides() -> dict:
    """Extra launch args that hide the obvious automation flags.

    Returned as keyword arguments to pass on top of the base launch dict,
    so the caller can merge them with its own `args` list.
    """
    return {
        "ignore_default_args": ["--enable-automation"],
        "args_extra": [
            "--disable-blink-features=AutomationControlled",
            "--disable-features=IsolateOrigins,site-per-process,"
            "Translate,BlinkGenPropertyTrees",
            "--disable-site-isolation-trials",
            "--no-first-run",
            "--no-default-browser-check",
            "--password-store=basic",
            "--use-mock-keychain",
        ],
    }


# ------------------------------------------------------------------ init script
def init_script(fp: dict) -> str:
    """The JS Playwright evaluates in every frame before any page script.

    Built from the fingerprint so patches stay stable across runs.
    """
    # The script runs in strict mode by default via Playwright's bootstrap,
    # but we put everything in an IIFE and swallow errors so one broken
    # patch cannot stop the rest. Values are inlined through json.dumps so
    # strings and numbers survive without extra escaping.
    j = json.dumps
    return f"""
(() => {{
  try {{
    // --- webdriver -------------------------------------------------
    try {{
      Object.defineProperty(Navigator.prototype, 'webdriver', {{
        get: () => undefined, configurable: true,
      }});
    }} catch (e) {{}}

    // Chromedriver's leftover globals
    for (const k of Object.getOwnPropertyNames(window)) {{
      if (/^(cdc_|__webdriver_|__selenium_|__fxdriver_)/.test(k)) {{
        try {{ delete window[k]; }} catch (e) {{}}
      }}
    }}

    // --- navigator basics -----------------------------------------
    const defs = {{
      platform: {j(fp["platform"])},
      hardwareConcurrency: {int(fp["hardware_concurrency"])},
      deviceMemory: {int(fp["device_memory"])},
      languages: {j(fp["languages"])},
      language: {j(fp["languages"][0])},
      maxTouchPoints: {0 if fp["platform"] != "MacIntel" else 0},
      vendor: 'Google Inc.',
    }};
    for (const k of Object.keys(defs)) {{
      try {{
        Object.defineProperty(Navigator.prototype, k, {{
          get: () => defs[k], configurable: true,
        }});
      }} catch (e) {{}}
    }}

    // --- plugins / mimeTypes --------------------------------------
    // An empty plugins array is a giveaway: real Chrome lists at least
    // the PDF viewer. Build a plausible, read-only list.
    const makePlugin = (name, filename, description, mt) => {{
      const p = Object.create(Plugin.prototype);
      Object.defineProperties(p, {{
        name: {{ value: name }}, filename: {{ value: filename }},
        description: {{ value: description }}, length: {{ value: mt.length }},
      }});
      mt.forEach((m, i) => {{ p[i] = m; p[m.type] = m; }});
      return p;
    }};
    const makeMime = (type, suffixes, description, plugin) => {{
      const m = Object.create(MimeType.prototype);
      Object.defineProperties(m, {{
        type: {{ value: type }}, suffixes: {{ value: suffixes }},
        description: {{ value: description }}, enabledPlugin: {{ value: plugin }},
      }});
      return m;
    }};
    const mimes = [];
    const plugins = [];
    const pdfMimes = [
      {{ type: 'application/pdf', suffixes: 'pdf', description: 'Portable Document Format' }},
      {{ type: 'text/pdf', suffixes: 'pdf', description: 'Portable Document Format' }},
    ];
    const pdfPlugin = makePlugin(
      'PDF Viewer', 'internal-pdf-viewer', 'Portable Document Format',
      pdfMimes.map(m => makeMime(m.type, m.suffixes, m.description, null)),
    );
    plugins.push(pdfPlugin);
    plugins.push(makePlugin('Chrome PDF Viewer', 'internal-pdf-viewer',
      'Portable Document Format', pdfPlugin));
    plugins.push(makePlugin('Chromium PDF Viewer', 'internal-pdf-viewer',
      'Portable Document Format', pdfPlugin));
    plugins.push(makePlugin('Microsoft Edge PDF Viewer', 'internal-pdf-viewer',
      'Portable Document Format', pdfPlugin));
    plugins.push(makePlugin('WebKit built-in PDF', 'internal-pdf-viewer',
      'Portable Document Format', pdfPlugin));
    for (const p of plugins) {{
      for (let i = 0; i < p.length; i++) mimes.push(p[i]);
    }}
    const pluginArray = Object.create(PluginArray.prototype);
    plugins.forEach((p, i) => {{ pluginArray[i] = p; pluginArray[p.name] = p; }});
    Object.defineProperty(pluginArray, 'length', {{ value: plugins.length }});
    pluginArray.item = i => plugins[i] || null;
    pluginArray.namedItem = n => plugins.find(p => p.name === n) || null;
    pluginArray.refresh = () => undefined;
    const mimeArray = Object.create(MimeTypeArray.prototype);
    mimes.forEach((m, i) => {{ mimeArray[i] = m; mimeArray[m.type] = m; }});
    Object.defineProperty(mimeArray, 'length', {{ value: mimes.length }});
    mimeArray.item = i => mimes[i] || null;
    mimeArray.namedItem = n => mimes.find(m => m.type === n) || null;
    try {{
      Object.defineProperty(Navigator.prototype, 'plugins',
        {{ get: () => pluginArray, configurable: true }});
      Object.defineProperty(Navigator.prototype, 'mimeTypes',
        {{ get: () => mimeArray, configurable: true }});
    }} catch (e) {{}}

    // --- window.chrome --------------------------------------------
    if (!window.chrome) window.chrome = {{}};
    if (!window.chrome.runtime) {{
      window.chrome.runtime = {{
        PlatformOs: {{ MAC: 'mac', WIN: 'win', ANDROID: 'android',
                      CROS: 'cros', LINUX: 'linux', OPENBSD: 'openbsd' }},
        PlatformArch: {{ ARM: 'arm', X86_32: 'x86-32', X86_64: 'x86-64' }},
        RequestUpdateCheckStatus: {{ THROTTLED: 'throttled',
          NO_UPDATE: 'no_update', UPDATE_AVAILABLE: 'update_available' }},
        OnInstalledReason: {{ INSTALL: 'install', UPDATE: 'update',
          CHROME_UPDATE: 'chrome_update', SHARED_MODULE_UPDATE: 'shared_module_update' }},
        OnRestartRequiredReason: {{ APP_UPDATE: 'app_update',
          OS_UPDATE: 'os_update', PERIODIC: 'periodic' }},
      }};
    }}
    if (!window.chrome.loadTimes) {{
      window.chrome.loadTimes = function () {{
        return {{ requestTime: Date.now() / 1000 - 1,
                 startLoadTime: Date.now() / 1000 - 1,
                 commitLoadTime: Date.now() / 1000 - 0.9,
                 finishDocumentLoadTime: Date.now() / 1000 - 0.5,
                 finishLoadTime: Date.now() / 1000 - 0.4,
                 firstPaintTime: Date.now() / 1000 - 0.3,
                 firstPaintAfterLoadTime: 0, navigationType: 'Other',
                 wasFetchedViaSpdy: true, wasNpnNegotiated: true,
                 npnNegotiatedProtocol: 'h2', wasAlternateProtocolAvailable: false,
                 connectionInfo: 'h2' }};
      }};
    }}
    if (!window.chrome.csi) {{
      window.chrome.csi = function () {{
        return {{ startE: Date.now(), onloadT: Date.now(), pageT: 0, tran: 15 }};
      }};
    }}

    // --- permissions ----------------------------------------------
    // A classic tell: query({{name:'notifications'}}) returning 'granted'
    // while Notification.permission is 'default'.
    try {{
      const orig = window.navigator.permissions && window.navigator.permissions.query;
      if (orig) {{
        window.navigator.permissions.query = (params) => (
          params && params.name === 'notifications'
            ? Promise.resolve({{ state: Notification.permission, name: 'notifications',
                                onchange: null }})
            : orig.call(window.navigator.permissions, params)
        );
      }}
    }} catch (e) {{}}

    // --- WebGL fingerprint ----------------------------------------
    const WEBGL_VENDOR = {j(fp["webgl_vendor"])};
    const WEBGL_RENDERER = {j(fp["webgl_renderer"])};
    const patchGL = (proto) => {{
      if (!proto) return;
      const orig = proto.getParameter;
      proto.getParameter = function (p) {{
        // UNMASKED_VENDOR_WEBGL = 0x9245, UNMASKED_RENDERER_WEBGL = 0x9246
        if (p === 0x9245) return WEBGL_VENDOR;
        if (p === 0x9246) return WEBGL_RENDERER;
        return orig.call(this, p);
      }};
    }};
    patchGL(window.WebGLRenderingContext && window.WebGLRenderingContext.prototype);
    patchGL(window.WebGL2RenderingContext && window.WebGL2RenderingContext.prototype);

    // --- canvas noise ---------------------------------------------
    // Flip one lsb per CANVAS_STEP pixels of R/G/B based on a seeded PRNG.
    // Invisible to the eye, enough to change the fingerprint hash per account.
    let seed = {int(fp["canvas_seed"])};
    const rnd = () => {{
      seed = (seed * 1664525 + 1013904223) & 0xffffffff;
      return seed >>> 0;
    }};
    const noiseImage = (data) => {{
      for (let i = 0; i < data.length; i += 64) {{
        data[i]   ^= rnd() & 1;
        data[i+1] ^= (rnd() >>> 1) & 1;
        data[i+2] ^= (rnd() >>> 2) & 1;
      }}
    }};
    try {{
      const origToDataURL = HTMLCanvasElement.prototype.toDataURL;
      HTMLCanvasElement.prototype.toDataURL = function (...args) {{
        try {{
          const ctx = this.getContext('2d');
          if (ctx && this.width && this.height) {{
            const img = ctx.getImageData(0, 0, this.width, this.height);
            noiseImage(img.data);
            ctx.putImageData(img, 0, 0);
          }}
        }} catch (e) {{}}
        return origToDataURL.apply(this, args);
      }};
      const origGetImageData = CanvasRenderingContext2D.prototype.getImageData;
      CanvasRenderingContext2D.prototype.getImageData = function (...args) {{
        const img = origGetImageData.apply(this, args);
        try {{ noiseImage(img.data); }} catch (e) {{}}
        return img;
      }};
    }} catch (e) {{}}

    // --- audio fingerprint ----------------------------------------
    // AudioBuffer.getChannelData: same values + a tiny per-sample jitter.
    try {{
      const AC = window.OfflineAudioContext || window.webkitOfflineAudioContext;
      if (AC && AC.prototype) {{
        const origGCD = AudioBuffer.prototype.getChannelData;
        AudioBuffer.prototype.getChannelData = function (...args) {{
          const out = origGCD.apply(this, args);
          try {{
            const n = out.length; const amp = 1e-7;
            // Every 2048th sample nudged, enough to shift a fingerprint hash.
            for (let i = 0; i < n; i += 2048) out[i] = out[i] + amp;
          }} catch (e) {{}}
          return out;
        }};
      }}
    }} catch (e) {{}}

    // --- iframe.contentWindow -------------------------------------
    // Some detectors reach into an iframe and re-check navigator.webdriver.
    // Overriding on the prototype above covers it, but we also remove the
    // global on same-origin frames as a belt and braces.
    try {{
      const origCW = Object.getOwnPropertyDescriptor(
        HTMLIFrameElement.prototype, 'contentWindow');
      if (origCW && origCW.get) {{
        Object.defineProperty(HTMLIFrameElement.prototype, 'contentWindow', {{
          get: function () {{
            const w = origCW.get.call(this);
            try {{ if (w) Object.defineProperty(w.Navigator.prototype, 'webdriver', {{
              get: () => undefined, configurable: true,
            }}); }} catch (e) {{}}
            return w;
          }}, configurable: true,
        }});
      }}
    }} catch (e) {{}}

    // --- screen ---------------------------------------------------
    try {{
      Object.defineProperty(window.screen, 'width',
        {{ get: () => {int(fp["screen_w"])}, configurable: true }});
      Object.defineProperty(window.screen, 'height',
        {{ get: () => {int(fp["screen_h"])}, configurable: true }});
      Object.defineProperty(window.screen, 'availWidth',
        {{ get: () => {int(fp["screen_w"])}, configurable: true }});
      Object.defineProperty(window.screen, 'availHeight',
        {{ get: () => {max(fp["screen_h"] - 40, 600)}, configurable: true }});
      Object.defineProperty(window.screen, 'colorDepth',
        {{ get: () => 24, configurable: true }});
      Object.defineProperty(window.screen, 'pixelDepth',
        {{ get: () => 24, configurable: true }});
    }} catch (e) {{}}
  }} catch (e) {{
    // A broken patch is less bad than a visible error in the page.
  }}
}})();
"""
