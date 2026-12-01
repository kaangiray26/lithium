"""lithium - manage Wine prefixes and launch Windows games through the
Lithium DXVK/MoltenVK stack on Apple Silicon.

This currently points straight at the dev build trees under build/ rather
than a packaged dist/ (see docs/plan.md phase 5/6) -- adjust the paths
below if you relocate things.
"""

import hashlib
import importlib.metadata
import io
import json
import os
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

app = typer.Typer(
    no_args_is_help=True,
    help="Manage Wine prefixes and launch games. Prefixes live under: prefixes/<name>",
)

prefix_app = typer.Typer(no_args_is_help=True, help="Manage Wine prefixes.")
app.add_typer(prefix_app, name="prefix")

# The installed package itself -- always correct regardless of how lithium
# got here, since it's just "the directory this file lives in". Used to
# find bundled package data (patches/) that ships with the wheel.
PACKAGE_DIR = Path(__file__).resolve().parent


def _detect_lithium_root() -> Path:
    """Where build/, external/, and prefixes/ live.

    Two cases:
    - Dev checkout (`src/lithium/__init__.py`): use the repo root, so
      everything lands next to docs/, patches/, etc. as it always has.
      Detected by the package sitting inside a directory literally named
      "src" -- true for any src-layout checkout, never true for an
      installed wheel (pip/uv install flattens straight into
      site-packages, no "src" directory survives).
    - Installed standalone (`uv tool install lithium-cli` / `pip install
      lithium-cli`, no repo around at all): use a real per-user data
      directory instead, since there's nothing to be "next to".
    """
    if PACKAGE_DIR.parent.name == "src":
        return PACKAGE_DIR.parent.parent

    override = os.environ.get("LITHIUM_DATA_DIR")
    if override:
        return Path(override)
    return Path.home() / "Library" / "Application Support" / "lithium"


LITHIUM_ROOT = _detect_lithium_root()

# Source checkouts cloned/built by `lithium build`, kept inside the project
# (not e.g. ~/external) so that cloning the repo + running `lithium build`
# reproduces the same layout on any machine. Gitignored -- these are large
# upstream trees, not Lithium's own code.
EXTERNAL_DIR = LITHIUM_ROOT / "external"

# --- Wine architecture variant -------------------------------------------
# "x86_64" (default): Wine is built as an x86_64 binary and runs entirely
# under Rosetta 2 -- works on every Apple Silicon macOS version.
# "arm64": Wine 11.23+ builds as a native ARM64 binary (requires macOS 27+);
# Rosetta then only translates the game's x86_64 PE code and DXVK, while
# Wine's unix side (loader, ntdll, wineserver, mac driver) runs natively.
# Selected via LITHIUM_WINE_ARCH.
WINE_ARCH = os.environ.get("LITHIUM_WINE_ARCH", "x86_64")
IS_ARM64_WINE = WINE_ARCH == "arm64"

if IS_ARM64_WINE:
    WINE_BUILD_DIR = LITHIUM_ROOT / "build" / "wine-arm64"
    # Wine's ARM64 macOS loader is a signed .app bundle, not a bare binary.
    WINE_APP_DIR = WINE_BUILD_DIR / "loader" / "wine.app"
    WINE_LOADER_REL = "loader/wine.app/Contents/MacOS/wine"
    HOMEBREW_PREFIX = "/opt/homebrew"
    MOLTENVK_ARCH = "arm64"
else:
    WINE_BUILD_DIR = LITHIUM_ROOT / "build" / "wine"
    # Unused in the x86_64 layout (no .app bundle); defined for a uniform type.
    WINE_APP_DIR = WINE_BUILD_DIR / "loader" / "wine.app"
    WINE_LOADER_REL = "loader/wine"
    HOMEBREW_PREFIX = "/usr/local"
    MOLTENVK_ARCH = "x86_64"

# Overridable so a `lithium package` archive's `wine/bin/{wine,wineserver}`
# (a `make install-lib` tree, different shape than the dev build tree above
# -- see `_install_wine_runtime`) can be used directly without a full
# `lithium build`.
WINE_BIN = Path(
    os.environ.get("LITHIUM_WINE_BIN", str(WINE_BUILD_DIR / WINE_LOADER_REL))
)
WINESERVER_BIN = Path(
    os.environ.get(
        "LITHIUM_WINESERVER_BIN", str(WINE_BUILD_DIR / "server" / "wineserver")
    )
)

DXVK_MESON_BUILD_DIR = LITHIUM_ROOT / "build" / "dxvk"
# Overridable to a `lithium package` archive's `dxvk/` dir, which mirrors
# this same (subdir, dllname) layout -- see DXVK_DLLS below.
DXVK_BUILD_DIR = Path(
    os.environ.get("LITHIUM_DXVK_DIR", str(DXVK_MESON_BUILD_DIR / "src"))
)
# (subdir, dllname) pairs, copied into the prefix's system32 on prefix create
DXVK_DLLS = [
    ("d3d8", "d3d8.dll"),
    ("d3d9", "d3d9.dll"),
    ("d3d10", "d3d10core.dll"),
    ("d3d11", "d3d11.dll"),
    ("dxgi", "dxgi.dll"),
]

# Separate 32-bit DXVK build (same DXVK_DLLS names, different meson cross
# file -- build-win32.txt instead of build-win64.txt), copied into the
# prefix's syswow64 on prefix create. Needed for genuinely 32-bit games
# (e.g. Batman: Arkham City's Binaries/Win32/BatmanAC.exe) running under
# Wine's WoW64 mode -- without it, WINEDLLOVERRIDES=...=n (native-only, no
# builtin fallback) makes those games hard-fail at DLL load with no DXVK
# DLL to find in syswow64 at all. See docs/plan.md Phase 4 follow-up.
DXVK32_MESON_BUILD_DIR = LITHIUM_ROOT / "build" / "dxvk32"
DXVK32_BUILD_DIR = Path(
    os.environ.get("LITHIUM_DXVK32_DIR", str(DXVK32_MESON_BUILD_DIR / "src"))
)

# Per-arch MoltenVK output: the xcodeproj always writes to Package/Release,
# so `lithium build` copies each architecture's dylib+ICD out to its own dir
# (x86_64 for the Rosetta Wine build, arm64 for the native Wine build).
MOLTENVK_DYLIB_DIR = Path(
    os.environ.get(
        "LITHIUM_MOLTENVK_DIR",
        str(LITHIUM_ROOT / "build" / "moltenvk" / MOLTENVK_ARCH),
    )
)

PREFIXES_DIR = LITHIUM_ROOT / "prefixes"
DIST_DIR = LITHIUM_ROOT / "dist"

# Extra x86_64 Homebrew tool/lib locations Wine's build and runtime need.
# See docs memory: bison (macOS ships a too-old one), mingw-w64, and the
# x86_64 Homebrew prefix at /usr/local for runtime dylibs.
EXTRA_PATH = "/opt/homebrew/opt/bison/bin:/opt/homebrew/bin:/usr/local/bin"

# Wine can't dlopen these Homebrew dylibs via the default fallback path in
# this environment (see docs memory) -- point it at them explicitly. The
# prefix depends on the Wine architecture (x86_64 tree at /usr/local,
# native tree at /opt/homebrew).
DYLD_FALLBACK_LIBRARY_PATH_VALUE = (
    f"{HOMEBREW_PREFIX}/lib:{HOMEBREW_PREFIX}/opt/freetype/lib:"
    f"{HOMEBREW_PREFIX}/opt/gnutls/lib:{MOLTENVK_DYLIB_DIR}"
)

# Use DXVK's native DLLs instead of Wine's built-in Direct3D implementations.
WINEDLLOVERRIDES_VALUE = "d3d8,d3d9,d3d10core,d3d11,dxgi=n"

# winegstreamer (video/audio codec support) needs the actual GStreamer
# plugins findable at runtime, not just its shared libs (already covered
# by DYLD_FALLBACK_LIBRARY_PATH_VALUE above).
GST_PLUGIN_PATH_VALUE = f"{HOMEBREW_PREFIX}/lib/gstreamer-1.0"

# Pin the present interval so a game's own in-game VSync toggle can't
# trigger a live swapchain reconfiguration -- that's a confirmed trigger
# for a DXVK/MoltenVK bug (VK_ERROR_OUT_OF_DEVICE_MEMORY: Lost VkDevice,
# an unrecoverable renderer crash). See docs/context.md and
# project_lithium_dxvk_patches in memory.
DXVK_CONFIG_VALUE = "dxgi.syncInterval = 1"

# --- `lithium build` (host bootstrap: Homebrew, Wine, DXVK, MoltenVK) ---
# Each upstream repo is pinned to an exact commit/tag (not just "clone and
# use HEAD") so that cloning this repo and running `lithium build` produces
# the same result every time, not whatever upstream happened to be on the
# day you built it. See docs/plan.md Phases 0-2 and project_lithium_build_env
# / project_lithium_dxvk_patches in memory for the "why" behind each pin.
WINE_SRC = EXTERNAL_DIR / "wine"
WINE_REF = "wine-11.23"
DXVK_SRC = EXTERNAL_DIR / "dxvk"
DXVK_REF = "v3.2"  # latest stable tag as of writing; upstream now has ARM64EC support
MOLTENVK_SRC = EXTERNAL_DIR / "MoltenVK"
MOLTENVK_REF = "v1.4.2"  # latest stable tag as of writing; no v1.4.3 tag yet
# Patches ship as package data (PACKAGE_DIR, not LITHIUM_ROOT) so they're
# available whether lithium is a dev checkout or an installed wheel --
# LITHIUM_ROOT/patches only exists in the former.
DXVK_PATCH = PACKAGE_DIR / "patches" / "dxvk-apple-silicon.patch"
WINE_PATCHES = [
    PACKAGE_DIR / "patches" / "wine-mfplat-shared-video-texture.patch",
]
BISON_PATH = "/opt/homebrew/opt/bison/bin"

# MoltenVK's built output (the dylib/headers `lithium build` consumes).
# Wiped only by `lithium clean --moltenvk` -- it's the slowest piece to
# rebuild and rarely the thing that needs refreshing.
MOLTENVK_PACKAGE_DIR = MOLTENVK_SRC / "Package"


def require_wine_build() -> None:
    if not os.access(WINE_BIN, os.X_OK):
        typer.echo(
            f"error: wine binary not found at {WINE_BIN} (build it first)", err=True
        )
        raise typer.Exit(1)


def prefix_path(name: str) -> Path:
    return PREFIXES_DIR / name


def _dyld_wrapped_command(*command: str) -> list[str]:
    """Wrap a command so DYLD_FALLBACK_LIBRARY_PATH actually survives.

    macOS strips DYLD_* environment variables from a restricted (SIP)
    binary's own inherited environment the moment it's exec'd -- `arch`
    is one such binary, so passing DYLD_FALLBACK_LIBRARY_PATH via
    subprocess's `env=` alone never reaches the target when `arch` is the
    first thing exec'd (verified empirically; other vars like WINEPREFIX
    are unaffected, only DYLD_* is stripped this way). Explicitly setting
    it as a literal `/usr/bin/env VAR=val` argv entry works instead,
    since `env` constructs a fresh envp from its own argv rather than by
    inheritance, and the actual target (our own Wine binary) isn't itself
    a restricted binary. This does NOT help if the target itself is a
    restricted shell (e.g. winetricks' `#!/bin/sh`) -- shells re-trigger
    the same stripping on their own inherited environment regardless.
    """
    if IS_ARM64_WINE:
        # Native ARM64 Wine needs no Rosetta arch wrapper.
        return [
            "/usr/bin/env",
            f"DYLD_FALLBACK_LIBRARY_PATH={DYLD_FALLBACK_LIBRARY_PATH_VALUE}",
            *command,
        ]
    return [
        "arch",
        "-x86_64",
        "/usr/bin/env",
        f"DYLD_FALLBACK_LIBRARY_PATH={DYLD_FALLBACK_LIBRARY_PATH_VALUE}",
        *command,
    ]


def lithium_wine_exec(
    prefix_dir: Path,
    *args: str,
    extra_dll_overrides: str | None = None,
    winedebug: str | None = None,
) -> int:
    """Run a command against a prefix with all the env plumbing this stack needs."""
    require_wine_build()

    overrides = WINEDLLOVERRIDES_VALUE
    if extra_dll_overrides:
        overrides = f"{overrides},{extra_dll_overrides}"

    env = os.environ.copy()
    env["PATH"] = f"{EXTRA_PATH}:{env.get('PATH', '')}"
    env["WINEPREFIX"] = str(prefix_dir)
    env["GST_PLUGIN_PATH"] = GST_PLUGIN_PATH_VALUE
    env["WINEDLLOVERRIDES"] = overrides
    env["DXVK_CONFIG"] = DXVK_CONFIG_VALUE
    if winedebug:
        # Explicit --debug always wins over whatever WINEDEBUG the parent
        # shell happens to have set, rather than silently deferring to it.
        env["WINEDEBUG"] = winedebug

    proc = subprocess.run(
        _dyld_wrapped_command(str(WINE_BIN), *args), check=False, env=env
    )
    return proc.returncode


def lithium_winetricks_exec(prefix_dir: Path, *verbs: str) -> int:
    """Run winetricks against a prefix, pointed at our own Wine build."""
    require_wine_build()

    env = os.environ.copy()
    env["PATH"] = f"{EXTRA_PATH}:{env.get('PATH', '')}"
    env["WINEPREFIX"] = str(prefix_dir)
    env["WINE"] = str(WINE_BIN)
    env["WINESERVER"] = str(WINESERVER_BIN)
    env["GST_PLUGIN_PATH"] = GST_PLUGIN_PATH_VALUE
    env["WINEDLLOVERRIDES"] = WINEDLLOVERRIDES_VALUE

    # Note: winetricks is a `#!/bin/sh` script, and shells re-trigger their
    # own DYLD_* stripping regardless of this wrapper -- see
    # _dyld_wrapped_command's docstring. So this won't fix DYLD propagation
    # into wine calls winetricks makes internally, but doesn't hurt either.
    proc = subprocess.run(
        _dyld_wrapped_command("winetricks", *verbs), check=False, env=env
    )
    return proc.returncode


def _log(message: str) -> None:
    typer.echo(f"==> {message}")


# Set by `build --quiet`: when True, _run swallows a child's stdout/stderr
# so only the `==>` phase markers scroll past. A failing step still dumps
# its full captured output so there's something to diagnose from.
_QUIET = False


def _run(
    command: list[str], *, cwd: Path | None = None, env: dict | None = None
) -> None:
    if _QUIET:
        proc = subprocess.run(
            command, check=False, cwd=cwd, env=env, capture_output=True, text=True
        )
        if proc.returncode != 0:
            if proc.stdout:
                typer.echo(proc.stdout, nl=False)
            if proc.stderr:
                typer.echo(proc.stderr, nl=False, err=True)
            raise typer.Exit(proc.returncode)
        return

    proc = subprocess.run(command, check=False, cwd=cwd, env=env)
    if proc.returncode != 0:
        raise typer.Exit(proc.returncode)


def _git_describe(repo_dir: Path) -> str | None:
    """Best-effort `git describe --tags` on a source checkout.

    Reports what source is checked out, not a guarantee the compiled
    binary was actually rebuilt since -- `lithium build` keeps these in
    sync, but a manually-edited checkout could drift. Returns None if the
    directory isn't a git repo at all (e.g. never built).
    """
    if not (repo_dir / ".git").exists():
        return None
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "describe", "--tags", "--always"],
        check=False,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def _dxvk_version() -> str | None:
    """Read the git-describe-derived version DXVK actually compiled with.

    Ground truth from the build artifact itself (meson generates this
    file from `git describe` at build time), not just the dxvk
    submodule's current checkout state.
    """
    version_header = DXVK_MESON_BUILD_DIR / "version.h"
    if not version_header.is_file():
        return None
    match = re.search(r'DXVK_VERSION\s+"([^"]+)"', version_header.read_text())
    return match.group(1) if match else None


def _build_sanity_checks() -> None:
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        typer.echo("error: `lithium build` targets Apple Silicon macOS only", err=True)
        raise typer.Exit(1)

    xcode_path = subprocess.run(
        ["xcode-select", "-p"], check=False, capture_output=True, text=True
    ).stdout.strip()
    if "Xcode.app" not in xcode_path:
        typer.echo(
            f"error: full Xcode must be installed and selected (found: {xcode_path or 'none'}).\n"
            "       Install Xcode from the App Store, then run:\n"
            "       sudo xcode-select -s /Applications/Xcode.app/Contents/Developer",
            err=True,
        )
        raise typer.Exit(1)

    if not shutil.which("brew", path="/opt/homebrew/bin"):
        typer.echo(
            "error: arm64 Homebrew not found at /opt/homebrew (install it first)",
            err=True,
        )
        raise typer.Exit(1)


def _brew_missing(brew_bin: str, formulas: list[str]) -> list[str]:
    """Which of `formulas` are not installed in `brew_bin`'s prefix.

    Keeps `lithium build` idempotent: re-running brew install on an
    already-satisfied prefix still re-resolves the full dependency graph
    and can trigger huge rebuilds of unrelated deps (e.g. an llvm source
    build for gstreamer) that may fail. Only install what's missing.
    """
    installed = set(
        subprocess.run(
            [brew_bin, "list", "--formula"],
            check=False,
            capture_output=True,
            text=True,
        ).stdout.split()
    )

    # Homebrew migrated sdl2 to an sdl2-compat alias (SDL3 backend): the
    # requested name never shows up in `brew list` on its own.
    def present(f: str) -> bool:
        return f in installed or f"{f}-compat" in installed

    return [f for f in formulas if not present(f)]


def _build_arm64_brew_deps() -> None:
    _log("Installing arm64 Homebrew build dependencies...")
    formulas = [
        "autoconf",
        "automake",
        "pkgconf",
        "meson",
        "ninja",
        "gettext",
        "bison",
        "mingw-w64",
        "innoextract",
        "winetricks",
    ]
    missing = _brew_missing("/opt/homebrew/bin/brew", formulas)
    if not missing:
        _log("All arm64 Homebrew build dependencies already installed, skipping.")
        return
    _run(["/opt/homebrew/bin/brew", "install", *missing])


# Runtime dylib deps are identical for both prefixes (only the Homebrew
# prefix differs: /usr/local for x86_64 Wine, /opt/homebrew for native).
RUNTIME_FORMULAS = [
    "freetype",
    "sdl2",
    "gnutls",
    "mpg123",
    "gstreamer",
    "libffi",
    "bzip2",
    "zlib",
]


def _brew_install_missing(prefix_bin: str, label: str) -> None:
    """Install only the missing RUNTIME_FORMULAS in a Homebrew prefix.

    The x86_64 prefix lives at /usr/local, whose brew must run translated.
    """
    missing = _brew_missing(prefix_bin, RUNTIME_FORMULAS)
    if not missing:
        _log(f"All {label} Homebrew runtime dependencies already installed, skipping.")
        return
    _log(f"Installing {label} Homebrew runtime dependencies: {' '.join(missing)}")
    cmd_prefix = [] if prefix_bin.startswith("/opt") else ["arch", "-x86_64"]
    _run([*cmd_prefix, prefix_bin, "install", *missing])


def _build_arm64_runtime_deps() -> None:
    """Native Homebrew runtime deps for the ARM64 Wine build (/opt/homebrew)."""
    _brew_install_missing("/opt/homebrew/bin/brew", "arm64")


def _build_x86_64_brew_deps() -> None:
    if not shutil.which("brew", path="/usr/local/bin"):
        _log("Bootstrapping a second, x86_64 Homebrew prefix at /usr/local...")
        _log("(this needs your admin password interactively)")
        install_script = subprocess.run(
            [
                "curl",
                "-fsSL",
                "https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh",
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        _run(["arch", "-x86_64", "/bin/bash", "-c", install_script])

    _brew_install_missing("/usr/local/bin/brew", "x86_64")
    # Note: the keg-only bzip2 .pc shim Homebrew lacks is written per-arch
    # by _write_bzip2_pc() at Wine configure time.


def _moltenvk_package_dylib_arch() -> str | None:
    """Architecture of the currently-built Package/Release dylib, if any."""
    dylib = (
        MOLTENVK_SRC / "Package/Release/MoltenVK/dynamic/dylib/macOS/libMoltenVK.dylib"
    )
    if not dylib.is_file():
        return None
    out = subprocess.run(
        ["lipo", "-archs", str(dylib)], check=False, capture_output=True, text=True
    ).stdout.split()
    return out[0] if out else None


def _build_moltenvk_arch(arch: str) -> None:
    """Build MoltenVK for one architecture and copy it to build/moltenvk/<arch>.

    The xcodeproj always writes to Package/Release (whatever ARCHS was last
    used), so each arch's output is copied out immediately; the copy doubles
    as the per-arch up-to-date check.
    """
    out_dir = LITHIUM_ROOT / "build" / "moltenvk" / arch
    dylib_out = out_dir / "libMoltenVK.dylib"
    if dylib_out.is_file():
        _log(f"MoltenVK ({arch}) already built, skipping.")
        return

    package_dylib = (
        MOLTENVK_SRC / "Package/Release/MoltenVK/dynamic/dylib/macOS/libMoltenVK.dylib"
    )
    if _moltenvk_package_dylib_arch() != arch:
        _log(f"Building MoltenVK ({arch}; this takes a while)...")
        _run(["./fetchDependencies", "--macos", "-v"], cwd=MOLTENVK_SRC)
        _run(
            [
                "xcodebuild",
                "build",
                "-project",
                "MoltenVKPackaging.xcodeproj",
                "-scheme",
                "MoltenVK Package (macOS only)",
                "-configuration",
                "Release",
                f"ARCHS={arch}",
                "ONLY_ACTIVE_ARCH=NO",
            ],
            cwd=MOLTENVK_SRC,
        )
    else:
        _log(f"MoltenVK ({arch}) already in Package/Release, copying out.")

    out_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(package_dylib, dylib_out)
    icd = package_dylib.parent / "MoltenVK_icd.json"
    if icd.is_file():
        shutil.copy2(icd, out_dir / "MoltenVK_icd.json")


def _build_moltenvk() -> None:
    if not MOLTENVK_SRC.is_dir():
        _log("Cloning MoltenVK...")
        _run(
            [
                "git",
                "clone",
                "https://github.com/KhronosGroup/MoltenVK.git",
                str(MOLTENVK_SRC),
            ]
        )

    _run(["git", "fetch", "--tags"], cwd=MOLTENVK_SRC)
    _run(["git", "checkout", MOLTENVK_REF], cwd=MOLTENVK_SRC)

    # Only the architecture the current Wine build consumes (x86_64 for the
    # Rosetta Wine build, arm64 for the native one -- see WINE_ARCH). The
    # other arch is built on demand by running the build with the other
    # LITHIUM_WINE_ARCH.
    _build_moltenvk_arch(MOLTENVK_ARCH)


def _apply_patch(repo_dir: Path, patch_path: Path) -> None:
    """Apply a patch if not already applied (checked via a dry-run reverse-apply)."""
    already_applied = (
        subprocess.run(
            ["git", "apply", "--check", "--reverse", str(patch_path)],
            cwd=repo_dir,
            check=False,
            capture_output=True,
        ).returncode
        == 0
    )
    if not already_applied:
        _log(f"Applying {patch_path.name}...")
        _run(["git", "apply", str(patch_path)], cwd=repo_dir)
    else:
        _log(f"{patch_path.name} already applied, skipping.")


def _write_bzip2_pc(arch: str) -> Path:
    """Generate the per-arch bzip2 .pc shim Homebrew's keg-only bzip2 needs."""
    pkgconfig_dir = LITHIUM_ROOT / "build" / f"extra-pkgconfig-{arch}"
    pkgconfig_dir.mkdir(parents=True, exist_ok=True)
    prefix = "/opt/homebrew/opt/bzip2" if arch == "arm64" else "/usr/local/opt/bzip2"
    (pkgconfig_dir / "bzip2.pc").write_text(
        f"prefix={prefix}\n"
        "exec_prefix=${prefix}\n"
        "libdir=${exec_prefix}/lib\n"
        "includedir=${prefix}/include\n"
        "\n"
        "Name: bzip2\n"
        "Description: bzip2 compression library\n"
        "Version: 1.0.8\n"
        "Libs: -L${libdir} -lbz2\n"
        "Cflags: -I${includedir}\n"
    )
    return pkgconfig_dir


def _build_wine() -> None:
    if not WINE_SRC.is_dir():
        _log("Cloning WineHQ wine...")
        _run(["git", "clone", "https://gitlab.winehq.org/wine/wine.git", str(WINE_SRC)])

    _run(["git", "fetch", "--tags"], cwd=WINE_SRC)
    # Drop the previously-applied build patches so switching refs can't fail
    # on a dirty tree (we re-apply WINE_PATCHES right after the checkout).
    _run(["git", "reset", "--hard", "HEAD"], cwd=WINE_SRC)
    _run(["git", "checkout", WINE_REF], cwd=WINE_SRC)

    for patch_path in WINE_PATCHES:
        _apply_patch(WINE_SRC, patch_path)

    wine_build_dir = WINE_BUILD_DIR
    wine_build_dir.mkdir(parents=True, exist_ok=True)
    moltenvk_include = MOLTENVK_SRC / "Package/Release/MoltenVK/include"
    moltenvk_lib = MOLTENVK_DYLIB_DIR

    if IS_ARM64_WINE:
        _build_arm64_runtime_deps()

    if not (wine_build_dir / "Makefile").is_file():
        _log(
            f"Configuring Wine ({WINE_REF}, {WINE_ARCH} host, x86_64+i386 WoW64, Mac driver, GStreamer, MoltenVK)..."
        )
        env = os.environ.copy()
        env["PATH"] = (
            f"{BISON_PATH}:/opt/homebrew/bin:/usr/local/bin:{env.get('PATH', '')}"
        )
        pkgconfig_dir = _write_bzip2_pc(WINE_ARCH)
        env["PKG_CONFIG_PATH"] = (
            f"{pkgconfig_dir}:{HOMEBREW_PREFIX}/lib/pkgconfig:{HOMEBREW_PREFIX}/share/pkgconfig"
        )
        if IS_ARM64_WINE:
            # Native ARM64 build: host toolchain targets arm64 naturally.
            env["CC"] = "gcc -std=gnu23"
            # Optional: a provisioning profile granting the restricted
            # com.apple.developer.cross-architecture-support entitlement
            # (free Personal Teams cannot get one -- Apple rejects it). It's
            # copied into wine.app/Contents/embedded.provisionprofile by the
            # build. Without it the loader is killed by AMFI at launch.
            if provisioning_profile := os.environ.get("LITHIUM_PROVISIONING_PROFILE"):
                env["PROVISIONING_PROFILE"] = provisioning_profile
            # The profile validates against the signing certificate, so a
            # real identity must sign the bundle ("-" = ad-hoc won't do).
            if codesign_identity := os.environ.get("LITHIUM_CODESIGN_IDENTITY"):
                env["CODESIGN_IDENTITY"] = codesign_identity
        else:
            # -arch x86_64 (not just running under Rosetta): recent Apple
            # clang/ld versions keep targeting arm64 even when the driver
            # runs translated, so the target triple must be set explicitly.
            env["CC"] = "gcc -std=gnu23 -arch x86_64"
        env["CPPFLAGS"] = f"-I{moltenvk_include}"
        env["LDFLAGS"] = f"-L{moltenvk_lib}"
        # Wine itself is built as a native x86_64 macOS binary (see
        # project_lithium_overview in memory for why) -- configure/make must
        # run under `arch -x86_64` (Rosetta) so the compiler it resolves is
        # the x86_64 slice. Without this, the host's native arm64 gcc/ld
        # rejects the x86_64-only Homebrew dylibs outright (freetype,
        # gnutls, gstreamer, ...) as wrong-architecture, which surfaces as a
        # misleading "-lfreetype not found" / "-lgnutls not found" in
        # configure's output even though the .dylib files are right there.
        configure_cmd: list[str] = [
            *([] if IS_ARM64_WINE else ["arch", "-x86_64"]),
            str(WINE_SRC / "configure"),
            "--enable-archs=i386,x86_64",
            "--without-x",
            "--without-wayland",
        ]
        _run(configure_cmd, cwd=wine_build_dir, env=env)
    else:
        _log("Wine already configured, skipping configure step.")

    _log("Building Wine (this takes a while)...")
    env = os.environ.copy()
    env["PATH"] = f"{BISON_PATH}:/opt/homebrew/bin:/usr/local/bin:{env.get('PATH', '')}"
    _run(
        [
            *([] if IS_ARM64_WINE else ["arch", "-x86_64"]),
            "make",
            f"-j{os.cpu_count()}",
        ],
        cwd=wine_build_dir,
        env=env,
    )


def _build_dxvk_arch(cross_file: str, meson_build_dir: Path, label: str) -> None:
    if not (meson_build_dir / "build.ninja").is_file():
        _log(f"Configuring DXVK ({label}, mingw cross build)...")
        _run(
            [
                "meson",
                "setup",
                "--cross-file",
                str(DXVK_SRC / cross_file),
                "-Dbuildtype=release",
                str(meson_build_dir),
                str(DXVK_SRC),
            ]
        )
    else:
        _log(f"DXVK ({label}) already configured, skipping configure step.")

    _log(f"Building DXVK ({label})...")
    _run(["ninja", "-C", str(meson_build_dir)])


def _build_dxvk() -> None:
    if not DXVK_SRC.is_dir():
        _log("Cloning upstream DXVK...")
        _run(
            [
                "git",
                "clone",
                "https://github.com/doitsujin/dxvk.git",
                str(DXVK_SRC),
            ]
        )

    _run(["git", "fetch", "--tags"], cwd=DXVK_SRC)
    _run(["git", "reset", "--hard", "HEAD"], cwd=DXVK_SRC)
    _run(["git", "checkout", DXVK_REF], cwd=DXVK_SRC)
    # DXVK 3.x moved Vulkan-Headers, SPIRV-Headers, mingw-directx-headers,
    # libdisplay-info, and dxbc-spirv into git submodules.
    _run(["git", "submodule", "update", "--init", "--recursive"], cwd=DXVK_SRC)

    _apply_patch(DXVK_SRC, DXVK_PATCH)

    # Two separate builds from the same (patched) source tree: win64 for
    # system32 (64-bit games), win32 for syswow64 (32-bit games under
    # Wine's WoW64 mode -- see DXVK32_BUILD_DIR's comment for why this is
    # required, not optional).
    _build_dxvk_arch("build-win64.txt", DXVK_MESON_BUILD_DIR, "win64")
    _build_dxvk_arch("build-win32.txt", DXVK32_MESON_BUILD_DIR, "win32")


@app.command()
def build(
    quiet: bool = typer.Option(
        False,
        "--quiet",
        "-q",
        help="Only print the ==> phase markers, not the raw make/ninja/xcodebuild output "
        "(a failing step still dumps its full output)",
    ),
) -> None:
    """Build the Wine + DXVK + MoltenVK stack from source (one-time host bootstrap).

    Safe to re-run -- already-built pieces are skipped. Requires full Xcode
    (not just Command Line Tools) already installed and selected via
    `sudo xcode-select -s /Applications/Xcode.app/Contents/Developer`.

    Note: the very first run also bootstraps a second, x86_64 Homebrew
    prefix, which prompts for your admin password -- that prompt is hidden
    under --quiet, so run the first build without it.
    """
    global _QUIET
    _QUIET = quiet
    try:
        _build_sanity_checks()
        _build_arm64_brew_deps()
        if not IS_ARM64_WINE:
            _build_x86_64_brew_deps()
        _build_moltenvk()
        _build_wine()
        _build_dxvk()
        _log("Done. Verify with: lithium doctor")
    finally:
        _QUIET = False


@app.command()
def clean(
    moltenvk: bool = typer.Option(
        False,
        "--moltenvk",
        help="Also wipe MoltenVK's built Package/ output (slowest to rebuild)",
    ),
    force: bool = typer.Option(
        False, "--force", "-f", help="Skip the confirmation prompt"
    ),
) -> None:
    """Wipe build output so the next `lithium build` is a real from-scratch rebuild.

    Removes build/wine, build/dxvk, and build/dxvk32. Autotools' Makefile
    and meson's build.ninja both bake in absolute source paths, so an
    incremental rebuild after the source tree moves silently breaks --
    wiping forces a clean reconfigure. MoltenVK's Package/ output is left
    alone unless --moltenvk is passed.
    """
    targets = [WINE_BUILD_DIR, DXVK_MESON_BUILD_DIR, DXVK32_MESON_BUILD_DIR]
    if moltenvk:
        targets.append(MOLTENVK_PACKAGE_DIR)

    existing = [t for t in targets if t.exists()]
    if not existing:
        typer.echo("Nothing to clean.")
        return

    typer.echo("Will remove:")
    for target in existing:
        typer.echo(f"  {target}")
    if not force:
        typer.confirm("Proceed?", abort=True)

    for target in existing:
        shutil.rmtree(target)
        typer.echo(f"Removed {target}")

    typer.echo("Done. Run 'lithium build' to rebuild.")


def _install_wine_runtime(dest_dir: Path) -> Path:
    """`make install-lib` into dest_dir, producing a relocatable Wine runtime tree.

    Tarring up build/wine directly isn't viable: it's ~6GB of object files
    and its Makefile bakes in absolute source paths (fine for incremental
    rebuilds in place, broken the moment it's copied elsewhere). The
    `install-lib` target instead produces a stripped, ~1.6GB tree (bin/,
    lib/wine/, share/wine/) with none of that -- confirmed empirically by
    running the installed wine binary from a copied-elsewhere tree against
    a real prefix. `install-lib` (vs plain `install`) skips dev headers,
    static import libs, and man pages, none of which are needed at
    runtime. Configure was run without --prefix, so its default (/usr/local)
    is where DESTDIR lands the tree.
    """
    _run(
        ["arch", "-x86_64", "make", "install-lib", f"DESTDIR={dest_dir}"],
        cwd=WINE_BUILD_DIR,
    )
    return dest_dir / "usr" / "local"


def _package_manifest(version: str, arch: str) -> dict:
    return {
        "lithium_version": version,
        "arch": arch,
        "created": datetime.now(UTC).isoformat(),
        "wine_ref": _git_describe(WINE_SRC) or "unknown",
        "moltenvk_ref": _git_describe(MOLTENVK_SRC) or "unknown",
        "dxvk_version": _dxvk_version() or "unknown",
    }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@app.command()
def package() -> None:
    """Package the already-built Wine + DXVK + MoltenVK stack into a redistributable archive.

    Produces dist/lithium-<version>-macos-<arch>.tar.gz (plus a .sha256
    sidecar) from whatever `lithium build` already produced on this
    machine -- doesn't build anything itself; run `lithium build` /
    `lithium doctor` first. Upload the archive wherever you want to serve
    it from (e.g. a GitHub Release); there's no automated publish/consume
    side yet, this only produces the artifact.
    """
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        typer.echo(
            "error: `lithium package` targets Apple Silicon macOS only", err=True
        )
        raise typer.Exit(1)

    missing = []
    if not os.access(WINE_BIN, os.X_OK):
        missing.append(f"Wine binary ({WINE_BIN})")
    for sub, dll in DXVK_DLLS:
        path = DXVK_BUILD_DIR / sub / dll
        if not path.is_file():
            missing.append(f"DXVK {dll} ({path})")
        path32 = DXVK32_BUILD_DIR / sub / dll
        if not path32.is_file():
            missing.append(f"DXVK32 {dll} ({path32})")
    moltenvk_dylib = MOLTENVK_DYLIB_DIR / "libMoltenVK.dylib"
    if not moltenvk_dylib.is_file():
        missing.append(f"MoltenVK dylib ({moltenvk_dylib})")
    if missing:
        typer.echo(
            "error: build is incomplete (run 'lithium build' first). Missing:", err=True
        )
        for item in missing:
            typer.echo(f"  - {item}", err=True)
        raise typer.Exit(1)

    version = importlib.metadata.version("lithium-cli")
    arch = platform.machine()
    base_name = f"lithium-{version}-macos-{arch}"

    DIST_DIR.mkdir(parents=True, exist_ok=True)
    archive_path = DIST_DIR / f"{base_name}.tar.gz"

    with tempfile.TemporaryDirectory() as tmp:
        _log("Installing Wine runtime tree (make install-lib)...")
        wine_tree = _install_wine_runtime(Path(tmp))

        _log(f"Writing {archive_path.name}...")
        manifest_bytes = json.dumps(_package_manifest(version, arch), indent=2).encode()

        with tarfile.open(archive_path, "w:gz") as tar:
            info = tarfile.TarInfo(name=f"{base_name}/manifest.json")
            info.size = len(manifest_bytes)
            tar.addfile(info, io.BytesIO(manifest_bytes))

            tar.add(wine_tree, arcname=f"{base_name}/wine")
            for sub, dll in DXVK_DLLS:
                tar.add(
                    DXVK_BUILD_DIR / sub / dll, arcname=f"{base_name}/dxvk/{sub}/{dll}"
                )
                tar.add(
                    DXVK32_BUILD_DIR / sub / dll,
                    arcname=f"{base_name}/dxvk32/{sub}/{dll}",
                )
            tar.add(moltenvk_dylib, arcname=f"{base_name}/moltenvk/libMoltenVK.dylib")

    sha256 = _sha256_file(archive_path)
    (DIST_DIR / f"{base_name}.tar.gz.sha256").write_text(
        f"{sha256}  {base_name}.tar.gz\n"
    )

    size_mb = archive_path.stat().st_size / (1024 * 1024)
    _log(f"Done: {archive_path} ({size_mb:.0f} MB, sha256 {sha256[:12]}...)")


@app.command()
def doctor() -> None:
    """Check that the toolchain/build is in place."""
    ok = True
    console = Console()

    console.print(f"Lithium root: {LITHIUM_ROOT}")

    table = Table(box=None, pad_edge=False)
    table.add_column("Component")
    table.add_column("Status")
    table.add_column("Detail")

    def status_cell(
        is_ok: bool, ok_text: str = "OK", missing_text: str = "MISSING"
    ) -> str:
        return f"[green]{ok_text}[/green]" if is_ok else f"[red]{missing_text}[/red]"

    wine_ok = os.access(WINE_BIN, os.X_OK)
    wine_detail = (
        (_git_describe(WINE_SRC) or "unknown (external/wine not found)")
        if wine_ok
        else str(WINE_BIN)
    )
    wine_arch_detail = (
        f"{WINE_ARCH} ({'native' if IS_ARM64_WINE else 'runs under Rosetta 2'})"
    )
    if IS_ARM64_WINE:
        # Native ARM64 Wine needs macOS 27+ (custom x18 ABI, new loader).
        try:
            macos_major = int(platform.mac_ver()[0].split(".")[0])
        except ValueError:
            macos_major = 0
        if macos_major < 27:
            wine_arch_detail += (
                f" -- needs macOS 27+, found {platform.mac_ver()[0] or 'unknown'}"
            )
            ok = False
        profile = WINE_APP_DIR / "Contents" / "embedded.provisionprofile"
        if wine_ok and not profile.is_file():
            wine_arch_detail += " -- no provisioning profile; AMFI will kill the loader at launch (set LITHIUM_PROVISIONING_PROFILE + LITHIUM_CODESIGN_IDENTITY and rebuild)"
            ok = False
    table.add_row("Wine binary", status_cell(wine_ok), wine_detail)
    table.add_row("Wine arch", status_cell(True), wine_arch_detail)
    ok = ok and wine_ok
    for sub, dll in DXVK_DLLS:
        path = DXVK_BUILD_DIR / sub / dll
        dll_ok = path.is_file()
        table.add_row(f"DXVK {dll}", status_cell(dll_ok), "" if dll_ok else str(path))
        ok = ok and dll_ok
    table.add_row(
        "DXVK version", "[dim]--[/dim]", _dxvk_version() or "unknown (not built)"
    )

    for sub, dll in DXVK_DLLS:
        path32 = DXVK32_BUILD_DIR / sub / dll
        dll32_ok = path32.is_file()
        table.add_row(
            f"DXVK32 {dll}", status_cell(dll32_ok), "" if dll32_ok else str(path32)
        )
        ok = ok and dll32_ok

    moltenvk_dylib = MOLTENVK_DYLIB_DIR / "libMoltenVK.dylib"
    moltenvk_ok = moltenvk_dylib.is_file()
    moltenvk_detail = (
        (_git_describe(MOLTENVK_SRC) or "unknown (external/MoltenVK not found)")
        if moltenvk_ok
        else str(moltenvk_dylib)
    )
    table.add_row("MoltenVK dylib", status_cell(moltenvk_ok), moltenvk_detail)
    ok = ok and moltenvk_ok

    winetricks_bin = shutil.which("winetricks")
    table.add_row(
        "winetricks",
        status_cell(bool(winetricks_bin), missing_text="MISSING (optional)"),
        winetricks_bin or "`brew install winetricks` for the 'winetricks' command",
    )

    console.print(table)

    if ok:
        console.print("[bold green]Status: ready[/bold green]")
    else:
        console.print("[bold red]Status: incomplete[/bold red] -- see docs/plan.md")
        raise typer.Exit(1)


@prefix_app.command("list")
def prefix_list() -> None:
    """List existing Wine prefixes."""
    console = Console()

    if not PREFIXES_DIR.is_dir() or not any(PREFIXES_DIR.iterdir()):
        console.print("No prefixes found.")
        return

    table = Table(box=None, pad_edge=False)
    table.add_column("Prefix")
    table.add_column("Initialized")
    table.add_column("Path")

    for prefix_dir in sorted(p for p in PREFIXES_DIR.iterdir() if p.is_dir()):
        # A prefix is "initialized" once wineboot has actually run against
        # it (prefix create's first step) -- drive_c only exists after that.
        initialized = (prefix_dir / "drive_c").is_dir()
        init_cell = "[green]yes[/green]" if initialized else "[yellow]no[/yellow]"
        table.add_row(prefix_dir.name, init_cell, str(prefix_dir))

    console.print(table)


@prefix_app.command("create")
def prefix_create(
    name: str = typer.Argument(..., help="Name of the prefix to create"),
    with_: str | None = typer.Option(
        None,
        "--with",
        metavar="VERBS",
        help="Comma-separated winetricks verbs to install right after creation, "
        "e.g. --with vcrun2019,dotnet48",
    ),
) -> None:
    """Create and initialize a new Wine prefix.

    Pass --with to fold a winetricks dependency install into creation
    instead of running `lithium winetricks <name> ...` as a separate step.
    """
    require_wine_build()

    verbs = [v.strip() for v in with_.split(",") if v.strip()] if with_ else []
    if with_ and not verbs:
        typer.echo("error: --with was given but lists no verbs", err=True)
        raise typer.Exit(1)
    if verbs and not shutil.which("winetricks"):
        typer.echo(
            "error: --with needs winetricks (`brew install winetricks`)", err=True
        )
        raise typer.Exit(1)

    prefix_dir = prefix_path(name)
    if prefix_dir.exists():
        typer.echo(f"error: prefix already exists at {prefix_dir}", err=True)
        raise typer.Exit(1)

    prefix_dir.mkdir(parents=True)
    typer.echo(
        f"Creating prefix '{name}' at {prefix_dir} (first boot is slow under Rosetta, be patient)..."
    )
    # Disable mscoree during first boot only, to skip the "Wine Mono Installer"
    # nag dialog -- it's unrelated to whether the game itself needs .NET.
    returncode = lithium_wine_exec(
        prefix_dir, "wineboot", "--init", extra_dll_overrides="mscoree="
    )
    if returncode != 0:
        raise typer.Exit(returncode)

    typer.echo("Installing DXVK...")
    system32 = prefix_dir / "drive_c" / "windows" / "system32"
    system32.mkdir(parents=True, exist_ok=True)
    for sub, dll in DXVK_DLLS:
        src = DXVK_BUILD_DIR / sub / dll
        (system32 / dll).write_bytes(src.read_bytes())

    # syswow64 is where 32-bit games look under Wine's WoW64 mode -- without
    # this, WINEDLLOVERRIDES=...=n (native-only) makes any 32-bit game
    # hard-fail at DLL load with no DXVK DLL to find there at all.
    syswow64 = prefix_dir / "drive_c" / "windows" / "syswow64"
    syswow64.mkdir(parents=True, exist_ok=True)
    for sub, dll in DXVK_DLLS:
        src32 = DXVK32_BUILD_DIR / sub / dll
        (syswow64 / dll).write_bytes(src32.read_bytes())

    if verbs:
        typer.echo(f"Installing dependencies via winetricks: {' '.join(verbs)}...")
        returncode = lithium_winetricks_exec(prefix_dir, *verbs)
        if returncode != 0:
            typer.echo(
                f"error: winetricks failed (exit {returncode}); the prefix at {prefix_dir} "
                f"was still created -- retry with 'lithium winetricks {name} {' '.join(verbs)}'",
                err=True,
            )
            raise typer.Exit(returncode)

    typer.echo(f"Prefix '{name}' ready.")


@prefix_app.command("kill")
def prefix_kill(
    name: str = typer.Argument(..., help="Name of the prefix to shut down"),
) -> None:
    """Cleanly shut down a prefix's Wine session."""
    require_wine_build()

    prefix_dir = prefix_path(name)
    if not prefix_dir.is_dir():
        typer.echo(f"error: no such prefix: {name}", err=True)
        raise typer.Exit(1)

    returncode = lithium_wine_exec(prefix_dir, "wineboot", "-k")
    raise typer.Exit(returncode)


@prefix_app.command("remove")
def prefix_remove(
    name: str = typer.Argument(..., help="Name of the prefix to delete"),
    force: bool = typer.Option(
        False, "--force", "-f", help="Skip the confirmation prompt"
    ),
) -> None:
    """Delete a Wine prefix and everything in it.

    Refuses to run while the prefix still has a live wineserver -- deleting
    a prefix out from under a running session corrupts wineserver's lock
    state (the same reason `prefix kill` exists). Kill it first.
    """
    prefix_dir = prefix_path(name)
    if not prefix_dir.is_dir():
        typer.echo(f"error: no such prefix: {name}", err=True)
        raise typer.Exit(1)

    for pid in _wineserver_pids():
        if _wineserver_prefix(pid) == name:
            typer.echo(
                f"error: prefix '{name}' has a live wineserver (PID {pid}); "
                f"run 'lithium prefix kill {name}' first",
                err=True,
            )
            raise typer.Exit(1)

    if not force:
        typer.confirm(f"Delete prefix '{name}' at {prefix_dir}?", abort=True)

    shutil.rmtree(prefix_dir)
    typer.echo(f"Removed prefix '{name}'.")


def _ps_lines() -> list[str]:
    """Raw `ps -eo pid=,args=` output, one process per line, no header."""
    proc = subprocess.run(
        ["ps", "-eo", "pid=,args="], check=False, capture_output=True, text=True
    )
    return proc.stdout.splitlines()


def _wineserver_pids() -> list[int]:
    """PIDs of currently-running wineserver processes launched by Lithium."""
    pids = []
    for line in _ps_lines():
        pid_str, _, args = line.strip().partition(" ")
        if args.strip() == str(WINESERVER_BIN):
            pids.append(int(pid_str))
    return pids


def _wineserver_prefix(pid: int) -> str | None:
    """Which prefix a running wineserver PID belongs to, if any.

    wineserver keeps an open directory handle on its WINEPREFIX root for
    its entire lifetime -- confirmed empirically via `lsof -p <pid>`.
    Checked by exact-path substring match against known prefixes rather
    than parsing lsof's columnar output, since that's simpler and just as
    reliable for this purpose.
    """
    proc = subprocess.run(
        ["lsof", "-p", str(pid)], check=False, capture_output=True, text=True
    )
    if proc.returncode != 0 or not PREFIXES_DIR.is_dir():
        return None
    for prefix_dir in PREFIXES_DIR.iterdir():
        if prefix_dir.is_dir() and str(prefix_dir) in proc.stdout:
            return prefix_dir.name
    return None


def _running_exe(prefix_dir: Path) -> tuple[str, int] | None:
    """The first real Windows .exe currently running under a prefix, if any.

    Wine's own internal helper processes (winedevice.exe, rundll32.exe,
    ...) show up in `ps` under their Windows-style path (`C:\\windows\\...`),
    but the actual game .exe Wine execve()s shows up under its real Unix
    filesystem path -- confirmed empirically. So matching on "does the ps
    command start with this prefix's real path" only catches the game
    itself, not Wine's internal plumbing, which is exactly what we want.
    """
    prefix_str = str(prefix_dir) + os.sep
    for line in _ps_lines():
        pid_str, _, args = line.strip().partition(" ")
        args = args.strip()
        if args.startswith(prefix_str) and args.lower().endswith(".exe"):
            return Path(args).name, int(pid_str)
    return None


@app.command()
def ps() -> None:
    """Show which prefixes currently have a live wineserver/game process."""
    console = Console()

    if not PREFIXES_DIR.is_dir() or not any(PREFIXES_DIR.iterdir()):
        console.print("No prefixes found.")
        return

    prefix_by_wineserver = {}
    for pid in _wineserver_pids():
        name = _wineserver_prefix(pid)
        if name:
            prefix_by_wineserver[name] = pid

    table = Table(box=None, pad_edge=False)
    table.add_column("Prefix")
    table.add_column("wineserver")
    table.add_column("Running exe")

    for prefix_dir in sorted(PREFIXES_DIR.iterdir()):
        if not prefix_dir.is_dir():
            continue
        ws_pid = prefix_by_wineserver.get(prefix_dir.name)
        ws_cell = f"[green]PID {ws_pid}[/green]" if ws_pid else "[dim]-[/dim]"

        exe = _running_exe(prefix_dir)
        exe_cell = f"[green]{exe[0]} (PID {exe[1]})[/green]" if exe else "[dim]-[/dim]"

        table.add_row(prefix_dir.name, ws_cell, exe_cell)

    console.print(table)


@app.command(context_settings={"ignore_unknown_options": True})
def winetricks(
    name: str = typer.Argument(..., help="Name of the prefix to install into"),
    verbs: list[str] = typer.Argument(
        ..., help="Winetricks verbs, e.g. vcrun2019 dotnet48 corefonts"
    ),
) -> None:
    """Install common Windows dependencies (VC++ redist, .NET, etc.) via winetricks."""
    prefix_dir = prefix_path(name)
    if not prefix_dir.is_dir():
        typer.echo(
            f"error: no such prefix: {name} (run 'lithium prefix create {name}' first)",
            err=True,
        )
        raise typer.Exit(1)

    returncode = lithium_winetricks_exec(prefix_dir, *verbs)
    raise typer.Exit(returncode)


def _looks_like_host_path(exe: str) -> bool:
    """Whether `exe` is meant to be a file on the host, vs a Wine builtin.

    A bare name like `cmd`, `notepad`, or `wineboot` is resolved by Wine
    inside the prefix and never exists on the host. `C:\\...`-style Windows
    paths aren't host paths we can stat either. Anything with a POSIX path
    separator (`lithium run x prefixes/.../Game.exe`, `./setup.exe`,
    `/abs/path.exe`) is a host path and worth preflighting.
    """
    return "/" in exe


def _run_exe(name: str, exe: str, args: list[str], debug: str | None = None) -> None:
    require_wine_build()

    prefix_dir = prefix_path(name)
    if not prefix_dir.is_dir():
        typer.echo(
            f"error: no such prefix: {name} (run 'lithium prefix create {name}' first)",
            err=True,
        )
        raise typer.Exit(1)

    # Preflight the target path -- a typo otherwise fails deep inside Wine
    # with a confusing error far removed from the actual cause.
    if _looks_like_host_path(exe) and not Path(exe).is_file():
        typer.echo(f"error: no such file: {exe}", err=True)
        raise typer.Exit(1)

    returncode = lithium_wine_exec(prefix_dir, exe, *args, winedebug=debug)
    raise typer.Exit(returncode)


@app.command(context_settings={"ignore_unknown_options": True})
def run(
    name: str = typer.Argument(..., help="Name of the prefix to run in"),
    exe: str = typer.Argument(..., help="Path to the Windows executable"),
    args: list[str] | None = typer.Argument(
        None, help="Extra arguments passed to the executable"
    ),
    debug: str | None = typer.Option(
        None,
        "--debug",
        help="Set WINEDEBUG for this run, e.g. --debug=+relay or --debug=+server,+loaddll",
    ),
) -> None:
    """Run a Windows executable inside a prefix."""
    _run_exe(name, exe, args or [], debug=debug)


@app.command(context_settings={"ignore_unknown_options": True})
def install(
    name: str = typer.Argument(..., help="Name of the prefix to install into"),
    exe: str = typer.Argument(..., help="Path to the Windows installer"),
    args: list[str] | None = typer.Argument(
        None, help="Extra arguments passed to the installer"
    ),
    debug: str | None = typer.Option(
        None,
        "--debug",
        help="Set WINEDEBUG for this run, e.g. --debug=+relay or --debug=+server,+loaddll",
    ),
) -> None:
    """Run a Windows installer inside a prefix (alias for 'run')."""
    _run_exe(name, exe, args or [], debug=debug)
