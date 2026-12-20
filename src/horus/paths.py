from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ASSETS_DIR = PROJECT_ROOT / "assets"
FONTS_DIR = ASSETS_DIR / "fonts"
SPRITES_DIR = ASSETS_DIR / "sprites"
SHADERS_DIR = ASSETS_DIR / "shaders"
SOUNDS_DIR = ASSETS_DIR / "sounds"
BOOT_SOUNDS_DIR = SOUNDS_DIR / "hardware" / "booting"
SHELL_SOUNDS_DIR = SOUNDS_DIR / "shell"
DATA_DIR = PROJECT_ROOT / "data"
BOOT_DIR = DATA_DIR / "boot"
VFS_SEED_DIR = DATA_DIR / "vfs_seed"
HOSTS_DIR = DATA_DIR / "hosts"  # the files of the remote hosts, one folder per host
SAVES_DIR = PROJECT_ROOT / "saves"
BOOT_PROGRESS_PATH = SAVES_DIR / "boot_progress.json"
HARDWARE_SPEC_PATH = SAVES_DIR / "hardware.json"
NETWORK_SPEC_PATH = SAVES_DIR / "network.json"
HOST_SAVES_DIR = SAVES_DIR / "hosts"  # their filesystems with the player's changes
WIKI_DIR = DATA_DIR / "wiki"
ICONS_DIR = ASSETS_DIR / "icons"