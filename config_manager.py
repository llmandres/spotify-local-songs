import json
import os

# Keep config in a fixed per-user location; a relative path depends on the working
# directory, which changes when the exe is launched from a shortcut.
CONFIG_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "SpotifyLocalSong")
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
LEGACY_CONFIG_FILE = "config.json"

def load_config():
    for path in (CONFIG_FILE, LEGACY_CONFIG_FILE):
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
    return {"last_folder": ""}

def save_config(config_data):
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(config_data, f, indent=4)
    except Exception as e:
        print(f"Error saving config: {e}")
