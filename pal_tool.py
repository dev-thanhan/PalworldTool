#!/usr/bin/env python3
"""Palworld save tool.

- Xem danh sách nhân vật (ID tài khoản -> tên nhân vật)
- Hoán đổi nhân vật giữa 2 tài khoản (đổi chéo PlayerUId trong Level.sav và Players/*.sav)
- Khôi phục bản sao lưu
- Xuất / nhập bản đồ đã khám phá (LocalData.sav, nằm trên máy từng người chơi)
- Cài / gỡ mod PalMapSync (UE4SS): cả đội cùng được mở điểm dịch chuyển và nhận EXP khi đang chơi

Chạy không tham số để mở menu. Dòng lệnh:
  pal_tool.py list
  pal_tool.py swap <ID|tên> <ID|tên> [--yes]
  pal_tool.py restore
  pal_tool.py export-map [--out-dir <thư mục>]
  pal_tool.py import-map <file> [--yes]
  pal_tool.py mod-status | mod-install | mod-uninstall [--remove-ue4ss]  [--game-dir <thư mục game>]
Tuỳ chọn: --world <thư mục world>  --backup-dir <thư mục sao lưu>
"""
import argparse
import datetime
import glob
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import zlib

SAVE_ROOT = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Pal", "Saved", "SaveGames")
DEFAULT_BACKUP_DIR = os.path.join(os.path.expanduser("~"), "PalworldBackup")
# Thư mục chứa file cấu hình: cạnh file .exe khi đóng gói (PyInstaller), cạnh file .py khi chạy thường.
APP_DIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))


# ---------------------------------------------------------------- nén / giải nén

def decompress_sav(b):
    off = 12 if b[8:11] == b"CNK" else 0
    ulen, clen = struct.unpack_from("<II", b, off)
    magic, stype = b[off + 8:off + 11], b[off + 11]
    data = b[off + 12:]
    if magic == b"PlM":
        import ooz
        raw = ooz.decompress(data[:clen], ulen)
    elif magic == b"PlZ":
        raw = zlib.decompress(data)
        if stype == 0x32:
            raw = zlib.decompress(raw)
    else:
        raise ValueError(f"Định dạng save không hỗ trợ: {magic!r}")
    if len(raw) != ulen:
        raise ValueError("Kích thước sau giải nén không khớp")
    return raw


def compress_sav(raw):
    """Ghi theo định dạng PlZ 0x32 (zlib 2 lớp); game đọc được và tự lưu lại theo định dạng của nó."""
    inner = zlib.compress(raw)
    out = struct.pack("<II", len(raw), len(inner)) + b"PlZ" + bytes([0x32]) + zlib.compress(inner)
    if decompress_sav(out) != raw:
        raise RuntimeError("Kiểm tra nén lại thất bại")
    return out


def load(path):
    with open(path, "rb") as f:
        return decompress_sav(f.read())


# ---------------------------------------------------------------- ID và tên

def guid(hex32):
    return struct.pack("<4I", *[int(hex32[i:i + 8], 16) for i in range(0, 32, 8)])


def is_safe_id(hex32):
    """ID an toàn để thay byte: 4 byte đầu phải đủ 'ngẫu nhiên' (không phải host 000...0001 hay ID nhỏ)."""
    return sum(1 for c in guid(hex32)[:4] if c) >= 3


def read_fstring(buf, pos):
    n = struct.unpack_from("<i", buf, pos)[0]
    pos += 4
    if n > 0:
        return buf[pos:pos + n - 1].decode("latin-1")
    if n < 0:
        return buf[pos:pos - 2 * n - 2].decode("utf-16-le")
    return ""


def find_name(raw, g):
    """Tên nhân vật người chơi: NickName ngay sau khoá PlayerUId, có IsPlayer và không có CharacterID (của Pal)."""
    for m in re.finditer(re.escape(g), raw):
        s = m.start()
        w = raw[s:s + 1500]
        i = w.find(b"NickName\x00")
        if i == -1 or i > 700 or b"IsPlayer" not in w or b"CharacterID" in w:
            continue
        p = s + i + len(b"NickName\x00") + 4 + len(b"StrProperty\x00")
        for off in range(40):
            try:
                name = read_fstring(raw, p + off)
            except (struct.error, UnicodeDecodeError):
                continue
            if 0 < len(name) < 64 and name.isprintable():
                return name
    return None


def player_ids(world):
    ids = []
    folder = os.path.join(world, "Players")
    if not os.path.isdir(folder):
        return ids
    for f in sorted(os.listdir(folder)):
        stem, ext = os.path.splitext(f)
        if ext.lower() == ".sav" and re.fullmatch(r"[0-9A-Fa-f]{32}", stem):
            ids.append(stem.upper())
    return ids


def get_players(world, raw=None):
    raw = raw if raw is not None else load(os.path.join(world, "Level.sav"))
    out = []
    for h in player_ids(world):
        g = guid(h)
        out.append({"id": h, "name": find_name(raw, g), "refs": raw.count(g)})
    return out


def _scan_strings(blob, start=0):
    """Mọi FString in được trong một khối byte: [(vị trí, chuỗi)]."""
    out, k = [], start
    while k < len(blob) - 4:
        n = struct.unpack_from("<i", blob, k)[0]
        try:
            if 1 < n < 130 and blob[k + 3 + n] == 0:
                s = blob[k + 4:k + 3 + n].decode("utf-8")
                if s.isprintable():
                    out.append((k, s))
                    k += 4 + n
                    continue
            if -130 < n < -1 and blob[k + 2 - 2 * n:k + 4 - 2 * n] == b"\0\0":
                s = blob[k + 4:k + 2 - 2 * n].decode("utf-16-le")
                if s.isprintable():
                    out.append((k, s))
                    k += 4 - 2 * n
                    continue
        except (UnicodeDecodeError, IndexError):
            pass
        k += 1
    return out


def get_guilds(world, raw=None):
    """Guild trong Level.sav: [{id, name, members: [{id, name}]}].
    Đọc theo mẫu dữ liệu (bộ đọc chuẩn không hỗ trợ bản game này): ID guild = 16 byte đầu khối RawData,
    tên guild = chuỗi đầu tiên không phải mã hex, thành viên = các ID người chơi có trong khối."""
    raw = raw if raw is not None else load(os.path.join(world, "Level.sav"))
    players = {p["id"]: p["name"] for p in get_players(world, raw)}
    guilds = []
    for m in re.finditer(re.escape(b"EPalGroupType::Guild\x00"), raw):
        j = raw.find(b"RawData\x00", m.end(), m.end() + 200)
        if j == -1:
            continue
        p = j + len(b"RawData\x00") + 4 + len(b"ArrayProperty\x00") + 8 + 4 + len(b"ByteProperty\x00") + 1
        n = struct.unpack_from("<I", raw, p)[0]
        blob = raw[p + 4:p + 4 + n]
        if len(blob) < 16:
            continue
        gid = "".join(f"{x:08X}" for x in struct.unpack_from("<4I", blob, 0))
        names = [s for _, s in _scan_strings(blob, 16) if not re.fullmatch(r"[0-9A-Fa-f]{32}", s)]
        members = [{"id": pid, "name": pname} for pid, pname in players.items()
                   if is_safe_id(pid) and guid(pid) in blob]
        if "0" * 31 + "1" in players and players["0" * 31 + "1"] in names:
            members.insert(0, {"id": "0" * 31 + "1", "name": players["0" * 31 + "1"]})
        guilds.append({"id": gid, "name": names[0] if names else None, "members": members})
    return guilds


def print_players(players):
    print()
    print(f"  {'#':>2}  {'ID tài khoản':<34} {'Tên nhân vật':<22} Dữ liệu")
    print("  " + "-" * 72)
    for i, p in enumerate(players, 1):
        name = repr(p["name"]) if p["name"] and p["name"] != p["name"].strip() else (p["name"] or "?")
        if is_safe_id(p["id"]):
            info = f"{p['refs']} tham chiếu"
        else:
            info = "host / không hoán đổi được" if p["id"] == "0" * 31 + "1" else "không hoán đổi được"
        print(f"  {i:>2}  {p['id']:<34} {name:<22} {info}")
    print()


# ---------------------------------------------------------------- an toàn

def game_running():
    try:
        out = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True, text=True,
                             errors="replace").stdout
    except FileNotFoundError:
        return []
    return sorted({line.split(",")[0].strip('"') for line in out.splitlines()
                   if line.lower().startswith('"palworld') or line.lower().startswith('"palserver')})


def ensure_game_closed():
    procs = [] if os.environ.get("PALTOOL_TEST_SKIP_GAME_CHECK") == "1" else game_running()
    if procs:
        print("!! Game đang chạy (" + ", ".join(procs) + "). Hãy thoát game hẳn rồi thử lại.")
        return False
    return True


def world_parts(world):
    """(thư mục SteamID, thư mục world). Cùng một world có thể có ở nhiều tài khoản Steam."""
    w = os.path.normpath(world)
    return os.path.basename(os.path.dirname(w)), os.path.basename(w)


def make_backup(world, backup_dir):
    steam, name = world_parts(world)
    base = os.path.join(backup_dir, f"{steam}_{name}_{datetime.datetime.now():%Y%m%d_%H%M%S}")
    dst, i = base, 1
    while os.path.exists(dst):
        i += 1
        dst = f"{base}_{i}"
    shutil.copytree(world, dst)
    n_src = sum(len(f) for _, _, f in os.walk(world))
    n_dst = sum(len(f) for _, _, f in os.walk(dst))
    if n_src != n_dst:
        raise RuntimeError("Sao lưu không đủ file, dừng lại")
    print(f"Đã sao lưu {n_dst} file vào: {dst}")
    return dst


def write_atomic(path, data):
    tmp = path + ".paltool.tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


# ---------------------------------------------------------------- hoán đổi

def swap_bytes(raw, pairs):
    for i, (a, b) in enumerate(pairs):
        ga, gb = guid(a), guid(b)
        tmp = bytes([0xFF, 0xFE, 0xFD, i]) + b"PALTOOLSWAP!"
        if tmp in raw:
            raise RuntimeError("Dấu tạm bị trùng dữ liệu, dừng lại")
        ca, cb, n = raw.count(ga), raw.count(gb), len(raw)
        raw = raw.replace(ga, tmp).replace(gb, ga).replace(tmp, gb)
        if raw.count(ga) != cb or raw.count(gb) != ca or len(raw) != n:
            raise RuntimeError("Kiểm tra sau hoán đổi thất bại")
    return raw


def do_swap(world, pairs, backup_dir):
    flat = [x for p in pairs for x in p]
    if len(set(flat)) != len(flat):
        raise ValueError("Mỗi người chơi chỉ được xuất hiện trong một cặp")
    for h in flat:
        if not is_safe_id(h):
            raise ValueError(f"Không hỗ trợ hoán đổi ID {h}: ID này (ví dụ host ...0001) quá giống dữ liệu "
                             "thường gặp trong save, thay thế byte sẽ làm hỏng save.")
    if not ensure_game_closed():
        return False
    level_path = os.path.join(world, "Level.sav")
    raw = load(level_path)
    before = {p["id"]: p["name"] for p in get_players(world, raw)}

    # Tính toàn bộ kết quả trong bộ nhớ trước, rồi mới ghi.
    outputs = {level_path: compress_sav(swap_bytes(raw, pairs))}
    for a, b in pairs:
        for src, dst in ((a, b), (b, a)):
            praw = load(os.path.join(world, "Players", src + ".sav"))
            outputs[os.path.join(world, "Players", dst + ".sav")] = compress_sav(swap_bytes(praw, pairs))

    make_backup(world, backup_dir)
    for path, data in outputs.items():
        write_atomic(path, data)

    after = get_players(world)
    print("\nKết quả:")
    for p in after:
        mark = "  <- đã đổi" if p["id"] in flat else ""
        print(f"  {p['id']}  {before.get(p['id'])!s:<20} -> {p['name']}{mark}")
    ok = all(next(q["name"] for q in after if q["id"] == b) == before[a] and
             next(q["name"] for q in after if q["id"] == a) == before[b] for a, b in pairs)
    print("\nHoàn tất, đã kiểm tra tên khớp." if ok else "\n!! Tên sau khi đổi không như mong đợi, hãy kiểm tra hoặc khôi phục bản sao lưu.")
    return ok


def resolve(players, key):
    key = key.strip()
    if key.isdigit() and 1 <= int(key) <= len(players):
        return players[int(key) - 1]["id"]
    hits = [p["id"] for p in players if p["id"].startswith(key.upper())] if len(key) >= 4 else []
    hits = hits or [p["id"] for p in players if p["name"] == key]
    hits = hits or [p["id"] for p in players if p["name"] and p["name"].strip().lower() == key.lower()]
    if len(hits) != 1:
        raise ValueError(f"Không xác định được người chơi '{key}' ({len(hits)} kết quả)")
    return hits[0]


# ---------------------------------------------------------------- khôi phục

def list_backups(world, backup_dir):
    steam, name = world_parts(world)
    found = glob.glob(os.path.join(backup_dir, glob.escape(f"{steam}_{name}_") + "*"))
    # Bản sao lưu kiểu cũ (chỉ có tên world, không có SteamID) đều là của world host:
    # chỉ cho dùng với world có Level.sav, để không chép nhầm sang thư mục của tài khoản khác.
    if has_level(world):
        found += [b for b in glob.glob(os.path.join(backup_dir, glob.escape(name + "_") + "*"))
                  if os.path.isfile(os.path.join(b, "Level.sav"))]
    return sorted(set(found), key=os.path.getctime, reverse=True)


def do_restore(world, src, backup_dir):
    if not ensure_game_closed():
        return False
    if not any(os.path.isfile(os.path.join(src, f)) for f in ("Level.sav", "LocalData.sav")):
        raise ValueError("Bản sao lưu không có Level.sav hay LocalData.sav")
    make_backup(world, backup_dir)  # giữ lại trạng thái hiện tại phòng khi cần
    for entry in os.listdir(world):
        p = os.path.join(world, entry)
        shutil.rmtree(p) if os.path.isdir(p) else os.remove(p)
    shutil.copytree(src, world, dirs_exist_ok=True)
    print(f"Đã khôi phục từ: {src}")
    if has_level(world):
        print_players(get_players(world))
    return True


# ---------------------------------------------------------------- bản đồ (LocalData.sav)
# Sương mù bản đồ (vùng đã khám phá) nằm trong LocalData.sav trên máy của TỪNG người chơi,
# không nằm trong save của host, nên phải chép file này giữa các máy.

def check_localdata(path):
    if not os.path.isfile(path):
        raise ValueError(f"Không tìm thấy file: {path}")
    if b"MaskTextureData" not in load(path):
        raise ValueError("File này không phải LocalData.sav có dữ liệu bản đồ")


def desktop_dir():
    for d in (os.path.join(os.path.expanduser("~"), "Desktop"),
              os.path.join(os.path.expanduser("~"), "OneDrive", "Desktop")):
        if os.path.isdir(d):
            return d
    return os.path.expanduser("~")


def export_map(world, dest_dir=None):
    if not ensure_game_closed():
        return None
    src = os.path.join(world, "LocalData.sav")
    check_localdata(src)
    dest_dir = dest_dir or desktop_dir()
    dst = os.path.join(dest_dir, f"BanDo_{os.path.basename(os.path.normpath(world))}_"
                                 f"{datetime.datetime.now():%Y%m%d_%H%M%S}.sav")
    shutil.copy2(src, dst)
    print(f"Đã xuất bản đồ ra: {dst}\nGửi file này cho người nhận, họ chọn mục 'Nhập bản đồ' trong tool.")
    return dst


def import_map(world, src, backup_dir):
    src = src.strip().strip('"')
    if not ensure_game_closed():
        return False
    check_localdata(src)
    make_backup(world, backup_dir)
    with open(src, "rb") as f:
        write_atomic(os.path.join(world, "LocalData.sav"), f.read())
    print("Đã nhập bản đồ. Vào game để kiểm tra; nếu sai, dùng mục 'Khôi phục bản sao lưu'.")
    return True


# ---------------------------------------------------------------- mod PalMapSync (UE4SS)
# Mod Lua chạy trong game của HOST (hoặc dedicated server): khi một người mở điểm dịch chuyển,
# cả đội cùng được mở điểm đó và nhận EXP tương ứng. Cần UE4SS bản dành cho Palworld.

UE4SS_TAG = "palworld-4.0.0"
UE4SS_URL = f"https://github.com/Okaetsu/RE-UE4SS/releases/download/{UE4SS_TAG}/UE4SS-Palworld.zip"
UE4SS_SHA256 = "442b24c696413a4309c8ab3320f3e4b783144ab326e241e021c790b94d4ce53d"
MOD_NAME = "PalMapSync"
UE4SS_RECORD = "paltool_ue4ss.json"  # danh sách file UE4SS do tool cài (để gỡ đúng những file đó)
MOD_SRC = os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), "mod", MOD_NAME)
GAME_EXES = {"Palworld": ("Palworld-Win64-Shipping.exe",),
             "PalServer": ("PalServer-Win64-Shipping-Cmd.exe", "PalServer-Win64-Shipping.exe",
                           "PalServer-Win64-Test-Cmd.exe")}
MOD_DEFAULTS = {"share_exp": True, "exp_multiplier": 1.0, "catch_up": True}


def steam_libraries():
    roots = []
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            roots.append(os.path.normpath(winreg.QueryValueEx(k, "SteamPath")[0]))
    except (ImportError, OSError):
        pass
    roots.append(r"C:\Program Files (x86)\Steam")
    libs = []
    for r in roots:
        libs.append(r)
        try:
            with open(os.path.join(r, "steamapps", "libraryfolders.vdf"), encoding="utf-8") as f:
                libs += [m.replace("\\\\", "\\") for m in re.findall(r'"path"\s+"([^"]+)"', f.read())]
        except OSError:
            pass
    out = []
    for lib in libs:
        lib = os.path.normcase(os.path.normpath(lib))
        if lib not in out:
            out.append(lib)
    return out


def win64_of(game_root):
    """Thư mục Pal/Binaries/Win64 nếu game_root là thư mục cài Palworld hoặc PalServer."""
    w = os.path.join(game_root, "Pal", "Binaries", "Win64")
    for exes in GAME_EXES.values():
        if any(os.path.isfile(os.path.join(w, e)) for e in exes):
            return w
    return None


def find_game_installs():
    found = []
    extra = load_settings().get("game_dirs", [])
    cands = [os.path.join(lib, "steamapps", "common", app) for lib in steam_libraries() for app in GAME_EXES]
    for root in extra + cands:
        w = win64_of(root)
        if w and os.path.normcase(w) not in [os.path.normcase(x) for x in found]:
            found.append(w)
    return found


def game_root_of(win64):
    return os.path.dirname(os.path.dirname(os.path.dirname(win64)))


def ue4ss_layout(win64):
    """(kiểu, thư mục gốc UE4SS). kiểu: official (bộ nạp mod của game) / manual / legacy / None."""
    official = os.path.join(game_root_of(win64), "Mods", "NativeMods", "UE4SS")
    if os.path.isfile(os.path.join(official, "UE4SS.dll")):
        return "official", official
    manual = os.path.join(win64, "ue4ss")
    if os.path.isfile(os.path.join(manual, "UE4SS.dll")):
        return "manual", manual
    if os.path.isfile(os.path.join(win64, "UE4SS.dll")):
        return "legacy", win64
    return None, manual


def mod_version(path):
    try:
        with open(path, encoding="utf-8") as f:
            m = re.search(r'local VERSION = "([^"]+)"', f.read())
        return m.group(1) if m else "?"
    except OSError:
        return None


def mod_status(win64):
    kind, base = ue4ss_layout(win64)
    mod_dir = os.path.join(base, "Mods", MOD_NAME)
    rec = os.path.join(base, UE4SS_RECORD)
    return {"kind": kind, "base": base, "mod_dir": mod_dir,
            "mod_version": mod_version(os.path.join(mod_dir, "Scripts", "main.lua")),
            "ue4ss_by_tool": os.path.isfile(rec), "record": rec,
            "server": not os.path.isfile(os.path.join(win64, GAME_EXES["Palworld"][0]))}


def mod_config():
    return {**MOD_DEFAULTS, **load_settings().get("mod_config", {})}


def write_mod_config(mod_dir, cfg):
    def lua(v):
        return ("true" if v else "false") if isinstance(v, bool) else repr(v)
    with open(os.path.join(MOD_SRC, "Scripts", "config.lua"), encoding="utf-8") as f:
        text = f.read()
    for k, v in cfg.items():
        text = re.sub(rf"(\n\s*{k}\s*=\s*)[^,\n]+", lambda m: m.group(1) + lua(v), text)
    write_atomic(os.path.join(mod_dir, "Scripts", "config.lua"), text.encode("utf-8"))


def set_mods_txt(base, enabled):
    """Bật/tắt dòng 'PalMapSync : 1' trong Mods/mods.txt (enabled=None: xoá dòng)."""
    path = os.path.join(base, "Mods", "mods.txt")
    try:
        with open(path, encoding="utf-8-sig") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        if enabled is None:
            return
        lines = []
    lines = [ln for ln in lines if not re.match(rf"\s*{MOD_NAME}\s*:", ln)]
    if enabled is not None:
        entry = f"{MOD_NAME} : {1 if enabled else 0}"
        idx = next((i for i, ln in enumerate(lines) if ln.strip().lower().startswith("; built-in keybinds")),
                   len(lines))
        lines.insert(idx, entry)
    write_atomic(path, ("\n".join(lines) + "\n").encode("utf-8"))


def download_ue4ss():
    import hashlib
    import urllib.request
    print(f"Đang tải UE4SS ({UE4SS_TAG}) từ GitHub...")
    req = urllib.request.Request(UE4SS_URL, headers={"User-Agent": "PalTool"})
    with urllib.request.urlopen(req, timeout=120) as r:
        data = r.read()
    if hashlib.sha256(data).hexdigest() != UE4SS_SHA256:
        raise RuntimeError("File UE4SS tải về không đúng bản đã kiểm tra (sai mã SHA-256), huỷ cài.")
    return data


def install_ue4ss(win64, data):
    import io
    import zipfile
    created = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            name = info.filename.replace("\\", "/")
            if info.is_dir() or ".." in name.split("/") or name.startswith("/") or ":" in name:
                continue
            if name != "dwmapi.dll" and not name.startswith("ue4ss/"):
                continue
            dst = os.path.join(win64, *name.split("/"))
            if os.path.exists(dst):
                continue  # không ghi đè file người dùng đã có
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with z.open(info) as src, open(dst, "wb") as out:
                shutil.copyfileobj(src, out)
            created.append(os.path.relpath(dst, win64))
    rec = {"tag": UE4SS_TAG, "installed": datetime.datetime.now().isoformat(timespec="seconds"),
           "files": created}
    write_atomic(os.path.join(win64, "ue4ss", UE4SS_RECORD),
                 json.dumps(rec, ensure_ascii=False, indent=2).encode("utf-8"))
    print(f"Đã cài UE4SS ({len(created)} file) vào {win64}")


def install_mod(win64, cfg=None):
    if not ensure_game_closed():
        return False
    st = mod_status(win64)
    if st["kind"] is None:
        install_ue4ss(win64, download_ue4ss())
        st = mod_status(win64)
    elif st["kind"] == "official":
        print("Dùng UE4SS của bộ nạp mod chính thức trong game (Mods/NativeMods/UE4SS).")
    mod_dir = st["mod_dir"]
    os.makedirs(os.path.join(mod_dir, "Scripts"), exist_ok=True)
    with open(os.path.join(MOD_SRC, "Scripts", "main.lua"), "rb") as f:
        write_atomic(os.path.join(mod_dir, "Scripts", "main.lua"), f.read())
    write_mod_config(mod_dir, cfg or mod_config())
    write_atomic(os.path.join(mod_dir, "enabled.txt"), b"")
    set_mods_txt(st["base"], True)
    print(f"Đã cài mod {MOD_NAME} {mod_version(os.path.join(mod_dir, 'Scripts', 'main.lua'))} vào:\n  {mod_dir}")
    print("Chỉ máy HOST (người tạo phòng) hoặc máy chạy server cần cài. Mở game là mod tự chạy.")
    return True


def _remove_empty_dirs(top):
    for d, _, _ in sorted(os.walk(top), key=lambda t: -len(t[0])):
        try:
            os.rmdir(d)
        except OSError:
            pass


def uninstall_ue4ss(win64, st):
    with open(st["record"], encoding="utf-8") as f:
        rec = json.load(f)
    base = os.path.join(win64, "ue4ss")
    n = 0
    for rel in rec.get("files", []):
        p = os.path.normpath(os.path.join(win64, rel))
        if os.path.commonpath([p, win64]) != os.path.normpath(win64):
            continue
        if os.path.isfile(p):
            os.remove(p)
            n += 1
    for extra in ("UE4SS.log", UE4SS_RECORD):
        p = os.path.join(base, extra)
        if os.path.isfile(p):
            os.remove(p)
    _remove_empty_dirs(base)
    print(f"Đã gỡ UE4SS ({n} file do tool cài).")
    if os.path.isdir(base):
        print(f"Còn lại file không do tool cài trong {base} (mod khác của bạn?), tool để nguyên.")


def uninstall_mod(win64, remove_ue4ss=None):
    if not ensure_game_closed():
        return False
    st = mod_status(win64)
    if os.path.isfile(os.path.join(st["mod_dir"], DIAG_NAME)):
        try:
            upload_mod_diag([win64], quiet=True)
        except RuntimeError as e:
            print(f"(Chưa gửi được nhật ký mod trước khi gỡ: {e})")
    if os.path.isdir(st["mod_dir"]):
        shutil.rmtree(st["mod_dir"])
        print(f"Đã gỡ mod {MOD_NAME}.")
    else:
        print(f"Mod {MOD_NAME} chưa được cài.")
    if st["kind"]:
        set_mods_txt(st["base"], None)
    if st["ue4ss_by_tool"] and st["kind"] == "manual":
        others = [d for d in os.listdir(os.path.join(st["base"], "Mods"))
                  if os.path.isdir(os.path.join(st["base"], "Mods", d))]
        if remove_ue4ss is None:
            print("UE4SS do tool cài. Gỡ UE4SS thì mọi mod Lua khác (nếu có) cũng ngừng chạy.")
            remove_ue4ss = input("Gỡ luôn UE4SS? (y/n): ").strip().lower() == "y"
        if remove_ue4ss:
            uninstall_ue4ss(win64, st)
        else:
            print(f"Giữ UE4SS ({len(others)} thư mục mod).")
    return True


# ---- nhật ký chẩn đoán của mod (diag.jsonl) -> bảng mod_events trên dữ liệu chung
# Mod ghi lại những điều chưa xác minh (cách đọc/ghi nào chạy, EXP có lên cấp, điểm có bị mất...).
# Bảng mod_events chỉ cho thêm, không ai đọc được bằng khoá công khai.

DIAG_NAME = "diag.jsonl"
KIND_RE = re.compile(r"^[a-z_]{2,30}$")
UID_RE = re.compile(r"^[0-9A-Za-z_-]{6,80}$")


def game_build(win64):
    root = game_root_of(win64)
    steamapps = os.path.dirname(os.path.dirname(root))
    for f in glob.glob(os.path.join(steamapps, "appmanifest_*.acf")):
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        m = re.search(r'"installdir"\s+"([^"]+)"', text)
        if m and m.group(1).lower() == os.path.basename(root).lower():
            b = re.search(r'"buildid"\s+"(\d+)"', text)
            return b.group(1) if b else None
    return None


def cloud_insert(table, rows):
    """Thêm nhiều dòng; dòng đã có (trùng event_uid, do lần gửi trước bị ngắt giữa chừng) thì bỏ qua."""
    try:
        cloud_request("POST", f"/{table}", rows, prefer="return=minimal")
        return len(rows)
    except RuntimeError as e:
        if "(409)" not in str(e):
            raise
    n = 0
    for r in rows:
        try:
            cloud_request("POST", f"/{table}", [r], prefer="return=minimal")
            n += 1
        except RuntimeError as e:
            if "(409)" not in str(e):
                raise
    return n


def diag_row(r, build, me):
    data = r.get("d") if isinstance(r.get("d"), dict) else {}
    data = {**data, "tick": r.get("tick")}
    text = json.dumps(data, ensure_ascii=False)
    if len(text.encode("utf-8")) > 7900:
        data = {"truncated": True, "size": len(text), "tick": r.get("tick")}
    try:
        t = datetime.datetime.fromtimestamp(int(r["t"]), datetime.timezone.utc).isoformat()
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        t = None
    row = {"event_uid": str(r.get("id", "")), "event_time": t, "session": str(r.get("s", ""))[:40],
           "mod_version": str(r.get("v", ""))[:20], "game_build": build, "kind": str(r.get("k", "")),
           "data": data, "uploader_steam": me if me and STEAM_RE.fullmatch(me) else None}
    if not UID_RE.fullmatch(row["event_uid"]) or not KIND_RE.fullmatch(row["kind"]):
        return None
    return row


def upload_mod_diag(games=None, note=None, quiet=False):
    """Gửi phần diag.jsonl chưa gửi của mọi bản game có cài mod. Trả về số sự kiện đã gửi."""
    settings = load_settings()
    sent = settings.setdefault("mod_diag_sent", {})
    me = my_steam_id()
    total = 0
    for win64 in games if games is not None else find_game_installs():
        st = mod_status(win64)
        path = os.path.join(st["mod_dir"], DIAG_NAME)
        if not os.path.isfile(path):
            continue
        key = os.path.normcase(path)
        size = os.path.getsize(path)
        off = sent.get(key, 0)
        if size < off:  # file bị xoá / cài lại mod
            off = 0
        if size == off:
            continue
        with open(path, "rb") as f:
            f.seek(off)
            chunk = f.read()
        end = chunk.rfind(b"\n") + 1  # bỏ dòng cuối nếu game đang ghi dở
        if end == 0:
            continue
        build = game_build(win64)
        rows = []
        for line in chunk[:end].splitlines():
            try:
                row = diag_row(json.loads(line.decode("utf-8", "replace")), build, me)
            except ValueError:
                row = None
            if row:
                rows.append(row)
        for i in range(0, len(rows), 200):
            total += cloud_insert("mod_events", rows[i:i + 200])
        sent[key] = off + end
        save_settings(settings)
    if note:
        cloud_insert("mod_events", [{
            "event_uid": "note-" + os.urandom(8).hex(), "kind": "note",
            "event_time": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "uploader_steam": me if me and STEAM_RE.fullmatch(me) else None,
            "data": {"text": note[:2000]}}])
        total += 1
    if not quiet:
        print(f"Đã gửi {total} sự kiện nhật ký mod lên dữ liệu chung." if total
              else "Không có nhật ký mod mới để gửi.")
    return total


def mod_log_lines(win64, n=30):
    st = mod_status(win64)
    try:
        with open(os.path.join(st["base"], "UE4SS.log"), encoding="utf-8", errors="replace") as f:
            lines = [ln.rstrip() for ln in f if "[PalMapSync]" in ln]
    except OSError:
        return None
    return lines[-n:]


def print_mod_status(win64):
    st = mod_status(win64)
    cfg = mod_config()
    kinds = {None: "chưa có", "official": "có (bộ nạp mod chính thức của game)",
             "manual": "có" + (f" (tool cài)" if st["ue4ss_by_tool"] else " (đã có sẵn, không do tool cài)"),
             "legacy": "có (kiểu cài cũ)"}
    print(f"Game:  {game_root_of(win64)}" + ("  [server]" if st["server"] else ""))
    print(f"UE4SS: {kinds[st['kind']]}")
    if st["mod_version"]:
        print(f"Mod:   đã cài {MOD_NAME} {st['mod_version']}")
    else:
        print("Mod:   chưa cài")
    print(f"Cài đặt: chia EXP {'BẬT' if cfg['share_exp'] else 'TẮT'}, hệ số {cfg['exp_multiplier']}, "
          f"bù điểm cho người vào sau {'BẬT' if cfg['catch_up'] else 'TẮT'}")


def choose_game_dir():
    games = find_game_installs()
    for i, g in enumerate(games, 1):
        print(f"  {i}. {game_root_of(g)}")
    print(f"  {len(games) + 1}. Nhập đường dẫn thư mục game khác")
    k = choose(len(games) + 1)
    if k is None:
        return None
    if k < len(games):
        return games[k]
    root = input("Đường dẫn thư mục game (thư mục chứa Palworld.exe hoặc PalServer.exe): ").strip().strip('"')
    w = win64_of(root)
    if not w:
        print("!! Không thấy game trong thư mục này.")
        return None
    s = load_settings()
    s["game_dirs"] = list(dict.fromkeys(s.get("game_dirs", []) + [root]))
    save_settings(s)
    return w


def edit_mod_config():
    cfg = mod_config()
    cfg["share_exp"] = input(f"Chia EXP cho cả đội? (y/n, hiện {'y' if cfg['share_exp'] else 'n'}): "
                             ).strip().lower() not in ("n", "no")
    if cfg["share_exp"]:
        v = input(f"Hệ số EXP (1 = bằng người mở, 0.5 = một nửa; Enter giữ {cfg['exp_multiplier']}): ").strip()
        try:
            if v:
                cfg["exp_multiplier"] = max(0.0, min(10.0, float(v.replace(",", "."))))
        except ValueError:
            print("Giá trị không hợp lệ, giữ nguyên.")
    cfg["catch_up"] = input(f"Bù điểm cả đội đã mở cho người vào sau? (y/n, hiện {'y' if cfg['catch_up'] else 'n'}): "
                            ).strip().lower() not in ("n", "no")
    s = load_settings()
    s["mod_config"] = cfg
    save_settings(s)
    return cfg


def mod_menu():
    games = find_game_installs()
    win64 = games[0] if len(games) == 1 else (choose_game_dir() if games else None)
    if not win64:
        print("Không tìm thấy thư mục cài Palworld.")
        win64 = choose_game_dir()
        if not win64:
            return
    while True:
        print(f"\n--- Mod đồng bộ điểm dịch chuyển ({MOD_NAME}) ---")
        print("Khi một người mở điểm dịch chuyển, cả đội cùng được mở và nhận EXP. Boss vẫn riêng.")
        print_mod_status(win64)
        print("  1. Cài / cập nhật mod")
        print("  2. Gỡ mod")
        print("  3. Đổi cài đặt (chia EXP, hệ số, bù điểm)")
        print("  4. Xem nhật ký mod (để kiểm tra mod có chạy không)")
        print("  5. Chọn thư mục game khác")
        print("  6. Gửi nhật ký chẩn đoán lên dữ liệu chung (kèm ghi chú nếu muốn)")
        print("  0. Quay lại")
        c = input("Chọn: ").strip()
        try:
            if c == "1":
                install_mod(win64)
            elif c == "2":
                uninstall_mod(win64)
            elif c == "3":
                cfg = edit_mod_config()
                st = mod_status(win64)
                if st["mod_version"] and ensure_game_closed():
                    write_mod_config(st["mod_dir"], cfg)
                    print("Đã lưu, có hiệu lực từ lần mở game sau.")
                else:
                    print("Đã lưu, sẽ dùng khi cài mod.")
            elif c == "4":
                lines = mod_log_lines(win64)
                if lines is None:
                    print("Chưa có nhật ký (chưa mở game sau khi cài, hoặc UE4SS chưa chạy).")
                elif not lines:
                    print("UE4SS có chạy nhưng chưa thấy dòng nào của mod.")
                else:
                    print("\n".join(lines))
            elif c == "5":
                win64 = choose_game_dir() or win64
            elif c == "6":
                print("Ghi chú giúp sửa mod, ví dụ: 'bạn bè thấy điểm mới ngay / phải vào lại mới thấy /")
                print("không thấy', 'có lên cấp không'. Enter để bỏ qua.")
                note = input("Ghi chú: ").strip()
                upload_mod_diag([win64], note=note or None)
            elif c == "0" or c == "":
                return
        except (OSError, ValueError, RuntimeError) as e:
            print(f"!! Lỗi: {e}")


# ---------------------------------------------------------------- chọn world / menu

def choose(n, prompt="Số (Enter để huỷ): "):
    """Hỏi một số trong 1..n; trả về chỉ số 0..n-1, hoặc None nếu bỏ trống."""
    while True:
        k = input(prompt).strip()
        if not k:
            return None
        if k.isdigit() and 1 <= int(k) <= n:
            return int(k) - 1
        print(f"Hãy nhập số từ 1 đến {n}.")


def has_level(world):
    return os.path.isfile(os.path.join(world, "Level.sav"))


def _prop_value(raw, key, type_name):
    """Đọc StrProperty/IntProperty đơn giản: tên, kiểu, kích thước int64, 1 byte, rồi giá trị."""
    i = raw.find(key.encode() + b"\x00")
    if i == -1:
        return None
    p = i + len(key) + 1
    if read_fstring(raw, p) != type_name:
        return None
    p += 4 + len(type_name) + 1 + 8 + 1
    return read_fstring(raw, p) if type_name == "StrProperty" else struct.unpack_from("<i", raw, p)[0]


def world_info(w):
    """Tên thế giới, host, cấp host, ngày trong game (từ LevelMeta.sav); None nếu không có."""
    p = os.path.join(w, "LevelMeta.sav")
    if not os.path.isfile(p):
        return None
    try:
        raw = load(p)
        return {"name": _prop_value(raw, "WorldName", "StrProperty"),
                "host": _prop_value(raw, "HostPlayerName", "StrProperty"),
                "level": _prop_value(raw, "HostPlayerLevel", "IntProperty"),
                "day": _prop_value(raw, "InGameDay", "IntProperty")}
    except (ValueError, struct.error, UnicodeDecodeError, zlib.error):
        return None


# ---------------------------------------------------------------- dữ liệu chung (Supabase)
# Ai có tool đều đọc / thêm / sửa được (không xoá được). Khoá dưới đây là khoá công khai (publishable).
CLOUD_URL = "https://egzsliczpqtpkhutiaaa.supabase.co/rest/v1"
CLOUD_KEY = "sb_publishable_nVRs8Q5iLCZD-T5lQy0Jzg_FiXmWnRY"
STEAM_RE = re.compile(r"7656119\d{10}")
_cloud = {"loaded": False, "worlds": {}, "steam": {}, "members": [], "guilds": {}, "error": None}


def cloud_request(method, path, body=None, prefer=None):
    import urllib.error
    import urllib.request
    headers = {"apikey": CLOUD_KEY, "Content-Type": "application/json"}
    if prefer:
        headers["Prefer"] = prefer
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(CLOUD_URL + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            out = r.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Dữ liệu chung từ chối ({e.code}): {e.read().decode('utf-8', 'replace')[:300]}")
    except OSError as e:
        raise RuntimeError(f"Không kết nối được dữ liệu chung: {e}")
    return json.loads(out) if out else None


def cloud(refresh=False):
    """Tải dữ liệu chung (một lần mỗi phiên). Mất mạng thì trả về rỗng, tool vẫn chạy bình thường."""
    if _cloud["loaded"] and not refresh:
        return _cloud
    try:
        _cloud["worlds"] = {r["world_id"]: r for r in cloud_request("GET", "/worlds?select=*")}
        _cloud["steam"] = {r["steam_id"]: r for r in cloud_request("GET", "/steam_accounts?select=*")}
        _cloud["members"] = cloud_request("GET", "/world_members?select=*")
        _cloud["guilds"] = {r["guild_id"]: r for r in cloud_request("GET", "/guilds?select=*")}
        _cloud["error"] = None
    except RuntimeError as e:
        if not _cloud["error"]:
            print(f"(Không tải được dữ liệu chung, dùng dữ liệu trên máy: {e})")
        _cloud["error"] = str(e)
    _cloud["loaded"] = True
    return _cloud


def cloud_upsert(table, conflict, rows):
    """Thêm hoặc cập nhật; chỉ ghi các cột có trong từng dòng (không xoá dữ liệu người khác đã điền)."""
    groups = {}
    for r in rows:
        groups.setdefault(tuple(sorted(r)), []).append(r)
    for batch in groups.values():
        cloud_request("POST", f"/{table}?on_conflict={conflict}", batch,
                      prefer="resolution=merge-duplicates,return=minimal")


# CityHash64 (Google CityHash v1.1) viết bằng Python thuần, để không cần cài thư viện cityhash
# (thư viện đó phải biên dịch C++ trên các bản Python chưa có bản dựng sẵn).
_M64 = 0xFFFFFFFFFFFFFFFF
_K0, _K1, _K2 = 0xC3A5C85C97CB3127, 0xB492B66FBE98F273, 0x9AE16A3B2F90404F


def _f64(s, i):
    return int.from_bytes(s[i:i + 8], "little")


def _f32(s, i):
    return int.from_bytes(s[i:i + 4], "little")


def _rot(v, n):
    return v if n == 0 else ((v >> n) | (v << (64 - n))) & _M64


def _smix(v):
    return v ^ (v >> 47)


def _bswap(v):
    return int.from_bytes(v.to_bytes(8, "little"), "big")


def _h16(u, v, mul=0x9DDFEA08EB382D69):
    a = ((u ^ v) * mul) & _M64
    a ^= a >> 47
    b = ((v ^ a) * mul) & _M64
    b ^= b >> 47
    return (b * mul) & _M64


def _weak32(s, i, a, b):
    w, x, y, z = _f64(s, i), _f64(s, i + 8), _f64(s, i + 16), _f64(s, i + 24)
    a = (a + w) & _M64
    b = _rot((b + a + z) & _M64, 21)
    c = a
    a = (a + x + y) & _M64
    b = (b + _rot(a, 44)) & _M64
    return (a + z) & _M64, (b + c) & _M64


def city_hash64(s):
    n = len(s)
    if n <= 16:
        if n >= 8:
            mul = (_K2 + n * 2) & _M64
            a = (_f64(s, 0) + _K2) & _M64
            b = _f64(s, n - 8)
            c = (_rot(b, 37) * mul + a) & _M64
            d = ((_rot(a, 25) + b) * mul) & _M64
            return _h16(c, d, mul)
        if n >= 4:
            mul = (_K2 + n * 2) & _M64
            return _h16((n + (_f32(s, 0) << 3)) & _M64, _f32(s, n - 4), mul)
        if n > 0:
            y = (s[0] + (s[n >> 1] << 8)) & 0xFFFFFFFF
            z = (n + (s[n - 1] << 2)) & 0xFFFFFFFF
            return (_smix(((y * _K2) ^ (z * _K0)) & _M64) * _K2) & _M64
        return _K2
    if n <= 32:
        mul = (_K2 + n * 2) & _M64
        a = (_f64(s, 0) * _K1) & _M64
        b = _f64(s, 8)
        c = (_f64(s, n - 8) * mul) & _M64
        d = (_f64(s, n - 16) * _K2) & _M64
        return _h16((_rot((a + b) & _M64, 43) + _rot(c, 30) + d) & _M64,
                    (a + _rot((b + _K2) & _M64, 18) + c) & _M64, mul)
    if n <= 64:
        mul = (_K2 + n * 2) & _M64
        a = (_f64(s, 0) * _K2) & _M64
        b = _f64(s, 8)
        c = _f64(s, n - 24)
        d = _f64(s, n - 32)
        e = (_f64(s, 16) * _K2) & _M64
        f = (_f64(s, 24) * 9) & _M64
        g = _f64(s, n - 8)
        h = (_f64(s, n - 16) * mul) & _M64
        u = (_rot((a + g) & _M64, 43) + (_rot(b, 30) + c) * 9) & _M64
        v = (((a + g) & _M64) ^ d) + f + 1 & _M64
        w = (_bswap(((u + v) * mul) & _M64) + h) & _M64
        x = (_rot((e + f) & _M64, 42) + c) & _M64
        y = ((_bswap(((v + w) * mul) & _M64) + g) * mul) & _M64
        z = (e + f + c) & _M64
        a = (_bswap(((x + z) * mul + y) & _M64) + b) & _M64
        b = (_smix(((z + a) * mul + d + h) & _M64) * mul) & _M64
        return (b + x) & _M64
    x = _f64(s, n - 40)
    y = (_f64(s, n - 16) + _f64(s, n - 56)) & _M64
    z = _h16((_f64(s, n - 48) + n) & _M64, _f64(s, n - 24))
    v = _weak32(s, n - 64, n, z)
    w = _weak32(s, n - 32, (y + _K1) & _M64, x)
    x = (x * _K1 + _f64(s, 0)) & _M64
    remaining, i = (n - 1) & ~63, 0
    while True:
        x = (_rot((x + y + v[0] + _f64(s, i + 8)) & _M64, 37) * _K1) & _M64
        y = (_rot((y + v[1] + _f64(s, i + 48)) & _M64, 42) * _K1) & _M64
        x ^= w[1]
        y = (y + v[0] + _f64(s, i + 40)) & _M64
        z = (_rot((z + w[0]) & _M64, 33) * _K1) & _M64
        v = _weak32(s, i, (v[1] * _K1) & _M64, (x + w[0]) & _M64)
        w = _weak32(s, i + 32, (z + w[1]) & _M64, (y + _f64(s, i + 16)) & _M64)
        z, x = x, z
        i += 64
        remaining -= 64
        if remaining == 0:
            break
    return _h16((_h16(v[0], w[0]) + _smix(y) * _K1 + z) & _M64, (_h16(v[1], w[1]) + x) & _M64)


def steam_to_uid(steam_id):
    """ID người chơi Palworld (8 ký tự đầu) tính từ SteamID64."""
    h = city_hash64(str(steam_id).encode("utf-16-le"))
    return f"{(h + (h >> 32) * 23) & 0xFFFFFFFF:08X}"


def local_steam_ids():
    return sorted(d for d in os.listdir(SAVE_ROOT)
                  if STEAM_RE.fullmatch(d) and os.path.isdir(os.path.join(SAVE_ROOT, d))) \
        if os.path.isdir(SAVE_ROOT) else []


def my_steam_id():
    """Tài khoản Steam của người đang dùng máy này (ghi vào cột updated_by).
    Ưu tiên tài khoản Steam đang đăng nhập; không thì tài khoản có save được chơi gần nhất
    (thư mục chép từ máy khác giữ thời gian sửa cũ nên không bị nhận nhầm)."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam\ActiveProcess") as k:
            account = winreg.QueryValueEx(k, "ActiveUser")[0]
        if account:
            return str(76561197960265728 + int(account))
    except (ImportError, OSError, ValueError):
        pass
    best, best_t = None, -1
    for sid in local_steam_ids():
        for f in glob.glob(os.path.join(SAVE_ROOT, sid, "*", "*.sav")):
            t = os.path.getmtime(f)
            if t > best_t:
                best, best_t = sid, t
    return best


def steam_label(steam_id):
    nick = (cloud()["steam"].get(steam_id) or {}).get("nickname")
    return f"{steam_id} ({nick})" if nick else steam_id


SETTINGS_FILE = os.path.join(APP_DIR, "settings.json")


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            s = json.load(f)
        return s if isinstance(s, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        return {}


def save_settings(s):
    tmp = SETTINGS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=2)
    os.replace(tmp, SETTINGS_FILE)


def world_fingerprint(w):
    """Thời gian sửa + kích thước các file save: đổi nghĩa là world có thay đổi cần gửi lại."""
    fp = []
    for f in ("Level.sav", "LevelMeta.sav", "LocalData.sav"):
        p = os.path.join(w, f)
        if os.path.isfile(p):
            st = os.stat(p)
            fp.append(f"{f}:{int(st.st_mtime)}:{st.st_size}")
    return "|".join(fp)


def auto_sync(ask=True):
    """Tự động gửi phần đã thay đổi lên dữ liệu chung. Lần đầu trên mỗi máy sẽ hỏi người dùng một lần."""
    s = load_settings()
    if s.get("auto_sync") is None:
        if not ask:
            return
        print("\nTool có thể TỰ ĐỘNG gửi lên dữ liệu chung: các SteamID trên máy này, tên thế giới, guild,")
        print("ai ở thế giới nào, tên nhân vật và nhật ký chẩn đoán của mod (nếu có cài). Không bao giờ gửi file save.")
        s["auto_sync"] = input("Bật tự động đồng bộ? (Y/n): ").strip().lower() != "n"
        save_settings(s)
        print("Đã " + ("bật" if s["auto_sync"] else "tắt") + " tự động đồng bộ (đổi lại ở mục 13).")
    if not s["auto_sync"] or cloud()["error"]:
        return
    try:
        cloud_sync(changed_only=True)
    except RuntimeError as e:
        print(f"(Tự động đồng bộ thất bại, sẽ thử lại lần sau: {e})")
    try:
        upload_mod_diag(quiet=True)
    except (RuntimeError, OSError) as e:
        print(f"(Gửi nhật ký mod thất bại, sẽ thử lại lần sau: {e})")


def cloud_sync(changed_only=False):
    """Gửi những gì máy này biết (SteamID, thế giới, guild, ai ở đâu, tên nhân vật) rồi tải lại.
    changed_only: chỉ gửi các world có thay đổi kể từ lần đồng bộ trước (dùng cho tự động đồng bộ)."""
    settings = load_settings()
    synced = settings.get("synced", {}) if changed_only else {}
    me = my_steam_id()
    by = {"updated_by": me} if me else {}
    known = dict(cloud()["steam"])
    steam_rows = {}
    for sid in local_steam_ids():
        row = {"steam_id": sid, **by}
        uid = steam_to_uid(sid)
        if uid:
            row["player_uid"] = uid
        steam_rows[sid] = row
        known.setdefault(sid, row)
    uid_to_steam = {r["player_uid"]: s for s, r in known.items() if r.get("player_uid")}
    # Có thêm SteamID mới trong dữ liệu chung -> đọc lại save host để gắn tên nhân vật cho người đó.
    steam_changed = sorted(uid_to_steam) != settings.get("steam_known")

    world_rows, member_rows, guild_rows = {}, {}, {}
    done, failed = {}, set()
    for w in find_worlds():
        steam, wid = world_parts(w)
        wid = wid.upper()
        if not re.fullmatch(r"[0-9A-F]{32}", wid):
            continue  # thư mục đã bị đổi tên (vd. "game vui phet 11"): game không dùng, bỏ qua
        key, fp = f"{steam}/{wid}", world_fingerprint(w)
        if synced.get(key) == fp and not (steam_changed and has_level(w)):
            continue
        done[key] = fp
        row = world_rows.setdefault(wid, {"world_id": wid, **by})
        info = world_info(w)
        if info and info["name"]:
            for k_db, k in (("world_name", "name"), ("host_name", "host"),
                            ("host_level", "level"), ("in_game_day", "day")):
                if info[k] is not None:
                    row[k_db] = info[k]
        if STEAM_RE.fullmatch(steam):
            m = member_rows.setdefault((wid, steam), {"world_id": wid, "steam_id": steam, **by})
            m["last_seen"] = datetime.datetime.fromtimestamp(world_mtime(w), datetime.timezone.utc).isoformat()
        if has_level(w) and STEAM_RE.fullmatch(steam):
            try:
                raw = load(os.path.join(w, "Level.sav"))
                players = get_players(w, raw)
                guilds = get_guilds(w, raw)
            except Exception as e:  # save hỏng / đang được game ghi: bỏ qua lần này, lần sau gửi lại
                print(f"  (bỏ qua nhân vật/guild của {wid}: {e})")
                players, guilds = [], []
                failed.add(key)
            member_guild = {}
            for g in guilds:
                guild_rows[g["id"]] = {"guild_id": g["id"], "world_id": wid, "member_count": len(g["members"]),
                                       **({"guild_name": g["name"][:64]} if g["name"] else {}), **by}
                for gm in g["members"]:
                    member_guild[gm["id"]] = g["id"]
            for p in players:
                if not p["name"]:
                    continue
                owner = steam if p["id"] == "0" * 31 + "1" else \
                    (uid_to_steam.get(p["id"][:8]) if p["id"][8:] == "0" * 24 else None)
                if owner:
                    m = member_rows.setdefault((wid, owner), {"world_id": wid, "steam_id": owner, **by})
                    m["character_name"] = p["name"].strip()
                    if p["id"] in member_guild:
                        m["guild_id"] = member_guild[p["id"]]

    # Người chơi chỉ thấy trong save host (chưa có SteamID trên máy này) đã có sẵn trong dữ liệu chung.
    missing = {s for (_, s) in member_rows} - set(steam_rows) - set(cloud()["steam"])
    for s in missing:
        steam_rows[s] = {"steam_id": s, **by}
    if changed_only:
        # Chỉ gửi SteamID chưa có (hoặc thiếu ID game) trong dữ liệu chung.
        steam_rows = {s: r for s, r in steam_rows.items()
                      if s not in cloud()["steam"] or (r.get("player_uid") and not cloud()["steam"][s].get("player_uid"))}
    if not (steam_rows or world_rows):
        return 0
    cloud_upsert("steam_accounts", "steam_id", list(steam_rows.values()))
    cloud_upsert("worlds", "world_id", list(world_rows.values()))
    cloud_upsert("guilds", "guild_id", list(guild_rows.values()))
    cloud_upsert("world_members", "world_id,steam_id", list(member_rows.values()))
    cloud(refresh=True)
    # Ghi nhớ đã gửi gì để lần tự động sau chỉ gửi phần thay đổi.
    settings = load_settings()
    settings.setdefault("synced", {}).update({k: v for k, v in done.items() if k not in failed})
    settings["steam_known"] = sorted(r["player_uid"] for r in cloud()["steam"].values() if r.get("player_uid"))
    save_settings(settings)
    print(f"{'(Tự động) ' if changed_only else ''}Đã đồng bộ: {len(steam_rows)} SteamID, {len(world_rows)} thế giới, "
          f"{len(guild_rows)} guild, {len(member_rows)} lượt có mặt.")
    return len(world_rows)


def guild_label(guild_id):
    g = cloud()["guilds"].get(guild_id) or {}
    return g.get("custom_name") or g.get("guild_name") or guild_id[:8]


def guild_menu(world):
    """Xem guild (team) của thế giới đang chọn và đặt tên chung cho một guild."""
    c = cloud(refresh=True)
    wid = world_parts(world)[1].upper()
    local = get_guilds(world) if has_level(world) else []
    remote = {gid: g for gid, g in c["guilds"].items() if g["world_id"] == wid}
    rows = []
    for g in local:
        r = remote.get(g["id"], {})
        rows.append({"id": g["id"], "name": g["name"], "custom": r.get("custom_name"),
                     "members": [m["name"] or m["id"][:8] for m in g["members"]]})
    for gid, r in remote.items():
        if gid not in {x["id"] for x in rows}:
            names = [m.get("character_name") or m["steam_id"] for m in c["members"] if m.get("guild_id") == gid]
            rows.append({"id": gid, "name": r.get("guild_name"), "custom": r.get("custom_name"), "members": names})
    if not rows:
        print("Chưa có dữ liệu guild cho thế giới này. Host của thế giới cần chạy mục 9 (đồng bộ) trước.")
        return
    print(f"\n  {'#':>2}  {'ID guild':<34} {'Tên trong game':<20} {'Tên chung (tool)':<20} Thành viên")
    print("  " + "-" * 100)
    for i, r in enumerate(rows, 1):
        print(f"  {i:>2}  {r['id']:<34} {r['name'] or '?':<20} {r['custom'] or '':<20} "
              f"{len(r['members'])}: {', '.join(x.strip() for x in r['members'])}")
    print()
    if c["error"]:
        print("(Không có mạng: chỉ xem được, không đặt tên được.)")
        return
    k = choose(len(rows), "Chọn guild để đặt tên (Enter để bỏ qua): ")
    if k is None:
        return
    r = rows[k]
    name = input(f"Tên chung cho guild {r['id'][:8]} (Enter để giữ nguyên, '-' để xoá): ").strip()
    if not name:
        return
    me = my_steam_id()
    by = {"updated_by": me} if me else {}
    cloud_upsert("worlds", "world_id", [{"world_id": wid, **by}])
    cloud_upsert("guilds", "guild_id", [{"guild_id": r["id"], "world_id": wid,
                                         "custom_name": None if name == "-" else name[:64], **by}])
    cloud(refresh=True)
    print(f"Đã lưu: guild {r['id'][:8]} -> {guild_label(r['id'])}")


def print_cloud_overview():
    c = cloud(refresh=True)
    if c["error"]:
        return
    worlds = c["worlds"]
    print(f"\n  {'#':>2}  {'SteamID':<18} {'ID game':<9} {'Biệt danh':<20} Thế giới (tên nhân vật)")
    print("  " + "-" * 96)
    accounts = sorted(c["steam"].values(), key=lambda r: (r.get("nickname") is None, r["steam_id"]))
    for i, a in enumerate(accounts, 1):
        ms = [m for m in c["members"] if m["steam_id"] == a["steam_id"]]
        places = []
        for m in sorted(ms, key=lambda m: m.get("last_seen") or "", reverse=True):
            wr = worlds.get(m["world_id"], {})
            wname = wr.get("custom_name") or wr.get("world_name") or m["world_id"][:8]
            detail = [m.get("character_name"), f"guild {guild_label(m['guild_id'])}" if m.get("guild_id") else None]
            detail = ", ".join(x for x in detail if x)
            places.append(wname + (f" ({detail})" if detail else ""))
        print(f"  {i:>2}  {a['steam_id']:<18} {a.get('player_uid') or '?':<9} {a.get('nickname') or '':<20} "
              + (", ".join(places) or "-"))
    print()
    return accounts


def set_steam_nickname():
    accounts = print_cloud_overview()
    if not accounts:
        return
    k = choose(len(accounts), "Chọn SteamID (Enter để huỷ): ")
    if k is None:
        return
    a = accounts[k]
    name = input(f"Biệt danh cho {a['steam_id']} (Enter để giữ nguyên, '-' để xoá): ").strip()
    if not name:
        return
    me = my_steam_id()
    body = {"nickname": None if name == "-" else name[:64], **({"updated_by": me} if me else {})}
    cloud_request("PATCH", f"/steam_accounts?steam_id=eq.{a['steam_id']}", body, prefer="return=minimal")
    cloud(refresh=True)
    print(f"Đã lưu: {steam_label(a['steam_id'])}")


# Tên tự đặt dự phòng khi không có mạng: lưu trong file của tool (không ghi vào save game).
NAMES_FILE = os.path.join(APP_DIR, "world_names.json")


def load_names():
    try:
        with open(NAMES_FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except (ValueError, OSError):
        print(f"!! Không đọc được {NAMES_FILE}, bỏ qua tên tự đặt.")
        return {}


def set_custom_name(w, name):
    """Lưu vào dữ liệu chung nếu có mạng (mọi người cùng thấy); không thì lưu trên máy."""
    wid = world_parts(w)[1].upper()
    if not cloud()["error"] and re.fullmatch(r"[0-9A-F]{32}", wid):
        me = my_steam_id()
        cloud_upsert("worlds", "world_id", [{"world_id": wid, "custom_name": name.strip()[:64] or None,
                                             **({"updated_by": me} if me else {})}])
        cloud(refresh=True)
        return
    print("(Không có mạng: tên chỉ lưu trên máy này)")
    names = load_names()
    key = "/".join(world_parts(w)).upper()
    name = name.strip()
    if name:
        names[key] = name
    else:
        names.pop(key, None)
    tmp = NAMES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(names, f, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, NAMES_FILE)


def custom_name(w):
    cw = cloud()["worlds"].get(world_parts(w)[1].upper()) or {}
    return cw.get("custom_name") or load_names().get("/".join(world_parts(w)).upper())


def world_label(w):
    info = world_info(w)
    alias = custom_name(w)
    steam, name = world_parts(w)
    folder = f"  [Steam {steam_label(steam)} / {name}]"
    cw = cloud()["worlds"].get(name.upper()) or {}
    if (not info or not info["name"]) and cw.get("world_name"):
        # Không có LevelMeta trên máy này, nhưng host đã đồng bộ tên thế giới lên dữ liệu chung.
        title = f"{cw['world_name']} (phòng của {cw['host_name']})" if cw.get("host_name") else cw["world_name"]
        return title + (f" - {alias}" if alias else "") + folder
    if (not info or not info["name"]) and not has_level(w):
        # Thư mục của người vào phòng mang cùng mã với world của host: mượn tên nếu máy này có world đó.
        for other in glob.glob(os.path.join(SAVE_ROOT, "*", glob.escape(name), "LevelMeta.sav")):
            oi = world_info(os.path.dirname(other))
            if oi and oi["name"]:
                title = f"{oi['name']} (phòng của {oi['host']})" if oi["host"] else oi["name"]
                return title + (f" - {alias}" if alias else "") + folder
    if not info or not info["name"]:
        if alias:
            return f"{alias} (tên tự đặt)" + ("" if has_level(w) else " - phòng của người khác") + folder
        return ("Phòng của người khác (không rõ tên)" if not has_level(w) else "(không đọc được tên)") + folder
    extra = [f"host {info['host']}" if info["host"] else None,
             f"cấp {info['level']}" if info["level"] else None,
             f"ngày {info['day']}" if info["day"] else None]
    extra = ", ".join(x for x in extra if x)
    title = info["name"] + (f" ({alias})" if alias else "")
    return title + (f" - {extra}" if extra else "") + folder


def world_mtime(w):
    return max(os.path.getmtime(os.path.join(w, f)) for f in ("Level.sav", "LocalData.sav")
               if os.path.isfile(os.path.join(w, f)))


def find_worlds():
    """Máy host có Level.sav; máy người chơi vào phòng người khác có thể chỉ có LocalData.sav."""
    dirs = {os.path.dirname(p) for f in ("Level.sav", "LocalData.sav")
            for p in glob.glob(os.path.join(SAVE_ROOT, "*", "*", f))}
    return sorted(dirs, key=world_mtime, reverse=True)


def pick_world(arg):
    if arg:
        return arg
    worlds = find_worlds()
    if not worlds:
        sys.exit(f"Không tìm thấy world nào trong {SAVE_ROOT}")
    if len(worlds) == 1:
        return worlds[0]
    print("Chọn world (mới chơi gần nhất ở trên):")
    for i, w in enumerate(worlds, 1):
        when = f"{datetime.datetime.fromtimestamp(world_mtime(w)):%d/%m/%Y %H:%M}"
        print(f"  {i:>2}. {when}  {world_label(w)}")
    k = None
    while k is None:
        k = choose(len(worlds), "Số: ")
    return worlds[k]


def require_level(world):
    if not has_level(world):
        raise ValueError("World này không có Level.sav (không phải máy host) - chỉ dùng được mục bản đồ.")


def menu(world, backup_dir):
    auto_sync()  # mỗi lần mở tool: gửi phần đã thay đổi kể từ lần trước (chơi thêm, world mới...)
    while True:
        print("\n========== PALWORLD SAVE TOOL ==========")
        print(f"World: {world_label(world)}")
        print(f"       {world}")
        if not has_level(world):
            print("(Máy này không phải host của world này: không dùng được mục 1, 2)")
        print("  1. Xem danh sách nhân vật")
        print("  2. Hoán đổi nhân vật giữa 2 người chơi")
        print("  3. Khôi phục bản sao lưu")
        print("  4. Xuất bản đồ ra Desktop (để gửi cho người khác)")
        print("  5. Nhập bản đồ từ file nhận được")
        print("  6. Chép bản đồ từ thế giới khác trên máy này sang thế giới này")
        print("  7. Đặt tên cho thế giới này (mọi người dùng tool cùng thấy)")
        print("  8. Đổi sang thế giới khác")
        print("  --- Dữ liệu chung ---")
        print("  9. Đồng bộ toàn bộ ngay (bình thường tool tự gửi phần thay đổi)")
        print(" 10. Xem tất cả SteamID và thế giới")
        print(" 11. Đặt biệt danh cho một SteamID")
        print(" 12. Guild (team) của thế giới này: xem và đặt tên")
        auto_on = load_settings().get("auto_sync")
        print(f" 13. Tự động đồng bộ: {'BẬT' if auto_on else 'TẮT'} (chọn để đổi)")
        print("  --- Mod ---")
        print(" 14. Mod đồng bộ điểm dịch chuyển cho cả đội: cài / gỡ / xem trạng thái")
        print("  0. Thoát")
        c = input("Chọn: ").strip()
        try:
            if c == "14":
                mod_menu()
                continue
            if c == "13":
                s = load_settings()
                s["auto_sync"] = not s.get("auto_sync")
                save_settings(s)
                print("Đã " + ("BẬT" if s["auto_sync"] else "TẮT") + " tự động đồng bộ.")
                if s["auto_sync"]:
                    auto_sync()
                continue
            if c in ("1", "2"):
                require_level(world)
            if c == "1":
                print_players(get_players(world))
            elif c == "4":
                export_map(world)
            elif c == "7":
                cur = custom_name(world)
                print(f"Tên tự đặt hiện tại: {cur}" if cur else "Chưa có tên tự đặt.")
                name = input("Nhập tên mới (Enter để giữ nguyên, '-' để xoá tên): ")
                if name.strip() == "-":
                    set_custom_name(world, "")
                    print("Đã xoá tên tự đặt.")
                elif name.strip():
                    set_custom_name(world, name)
                    print(f"Đã đặt tên: {world_label(world)}")
            elif c == "8":
                world = pick_world(None)
            elif c == "9":
                print("Gửi lại TOÀN BỘ lên dữ liệu chung: các SteamID trên máy này, mã/tên các thế giới, guild,")
                print("ai từng vào thế giới nào và tên nhân vật (từ save của host). Không gửi file save.")
                if input("Đồng bộ? (y/n): ").strip().lower() == "y":
                    cloud_sync()
            elif c == "10":
                print_cloud_overview()
            elif c == "11":
                set_steam_nickname()
            elif c == "12":
                guild_menu(world)
            elif c == "6":
                here = os.path.normcase(os.path.normpath(world))
                srcs = [w for w in find_worlds() if os.path.normcase(os.path.normpath(w)) != here
                        and os.path.isfile(os.path.join(w, "LocalData.sav"))]
                if not srcs:
                    print("Không có thế giới nào khác có bản đồ.")
                    continue
                print("Lấy bản đồ từ thế giới nào?")
                for i, w in enumerate(srcs, 1):
                    print(f"  {i:>2}. {datetime.datetime.fromtimestamp(world_mtime(w)):%d/%m/%Y %H:%M}  {world_label(w)}")
                k = choose(len(srcs))
                if k is None:
                    continue
                src_world = srcs[k]
                print(f"Bản đồ của [{world_label(src_world)}]\n  sẽ thay bản đồ của [{world_label(world)}]")
                if input("Xác nhận? (y/n): ").strip().lower() == "y":
                    import_map(world, os.path.join(src_world, "LocalData.sav"), backup_dir)
            elif c == "5":
                src = input("Kéo thả file bản đồ vào đây rồi Enter (hoặc dán đường dẫn): ")
                if src.strip() and input("Thay bản đồ của world này bằng file trên? (y/n): ").strip().lower() == "y":
                    import_map(world, src, backup_dir)
            elif c == "2":
                players = get_players(world)
                print_players(players)
                pairs = []
                while True:
                    a = input("Người chơi thứ nhất (số / ID / tên, Enter để xong): ").strip()
                    if not a:
                        break
                    b = input("Hoán đổi với (số / ID / tên): ").strip()
                    pa, pb = resolve(players, a), resolve(players, b)
                    if pa == pb:
                        print("Phải là 2 người khác nhau.")
                        continue
                    pairs.append((pa, pb))
                    name = {p["id"]: p["name"] for p in players}
                    print(f"  + {name[pa]} <-> {name[pb]}")
                if not pairs:
                    continue
                if input("Xác nhận hoán đổi? (y/n): ").strip().lower() == "y":
                    do_swap(world, pairs, backup_dir)
            elif c == "3":
                bks = list_backups(world, backup_dir)
                if not bks:
                    print("Chưa có bản sao lưu nào.")
                    continue
                for i, b in enumerate(bks, 1):
                    print(f"  {i}. {os.path.basename(b)}")
                k = choose(len(bks), "Chọn bản (Enter để huỷ): ")
                if k is not None and input(f"Khôi phục {os.path.basename(bks[k])}? (y/n): ").strip().lower() == "y":
                    do_restore(world, bks[k], backup_dir)
            elif c == "0":
                return
            if c in ("2", "3", "5", "6"):
                auto_sync()  # save vừa bị sửa (hoán đổi / khôi phục / bản đồ): gửi ngay phần thay đổi
        except Exception as e:  # giữ menu chạy, báo lỗi rõ ràng
            print(f"!! Lỗi: {e}")


_input = input


def input(prompt=""):  # noqa: A001 - bỏ BOM nếu dữ liệu được dán/đẩy vào
    return _input(prompt).lstrip("﻿")


def main():
    ap = argparse.ArgumentParser(description="Palworld save tool")
    ap.add_argument("cmd", nargs="?", choices=["list", "swap", "restore", "export-map", "import-map",
                                               "mod-install", "mod-uninstall", "mod-status"])
    ap.add_argument("players", nargs="*", help="swap: 2 người chơi; import-map: đường dẫn file bản đồ")
    ap.add_argument("--world")
    ap.add_argument("--backup-dir", default=DEFAULT_BACKUP_DIR)
    ap.add_argument("--out-dir", help="export-map: thư mục lưu file (mặc định Desktop)")
    ap.add_argument("--yes", action="store_true", help="không hỏi xác nhận")
    ap.add_argument("--game-dir", help="mod-*: thư mục cài Palworld / PalServer")
    ap.add_argument("--remove-ue4ss", action="store_true", help="mod-uninstall: gỡ luôn UE4SS do tool cài")
    a = ap.parse_args()
    if a.cmd and a.cmd.startswith("mod-"):
        if a.game_dir:
            win64 = win64_of(a.game_dir.strip('"'))
            if not win64:
                sys.exit(f"Không thấy Palworld / PalServer trong: {a.game_dir}")
        else:
            games = find_game_installs()
            if len(games) != 1:
                sys.exit("Không xác định được thư mục game, hãy thêm --game-dir \"<thư mục>\"")
            win64 = games[0]
        if a.cmd == "mod-status":
            print_mod_status(win64)
        elif a.cmd == "mod-install":
            sys.exit(0 if install_mod(win64) else 1)
        else:
            sys.exit(0 if uninstall_mod(win64, remove_ue4ss=a.remove_ue4ss) else 1)
        return
    world = pick_world(a.world)
    if not os.path.isdir(world):
        sys.exit(f"Không tìm thấy thư mục world: {world}")
    if a.cmd in ("list", "swap"):
        require_level(world)
    if a.cmd is None:
        menu(world, a.backup_dir)
    # Chép bản đồ giữa các thế giới trên cùng máy bằng dòng lệnh:
    #   pal_tool.py import-map "<thư mục world nguồn>\LocalData.sav" --world "<thư mục world đích>"
    elif a.cmd == "list":
        print_players(get_players(world))
    elif a.cmd == "export-map":
        sys.exit(0 if export_map(world, a.out_dir) else 1)
    elif a.cmd == "import-map":
        if len(a.players) != 1:
            sys.exit("Cần đúng 1 đường dẫn file bản đồ: import-map <file>")
        if a.yes or input("Thay bản đồ của world này? (y/n): ").strip().lower() == "y":
            ok = import_map(world, a.players[0], a.backup_dir)
            auto_sync(ask=False)
            sys.exit(0 if ok else 1)
    elif a.cmd == "swap":
        if len(a.players) != 2:
            sys.exit("Cần đúng 2 người chơi: swap <A> <B>")
        players = get_players(world)
        pair = (resolve(players, a.players[0]), resolve(players, a.players[1]))
        if a.yes or input(f"Hoán đổi {pair[0]} <-> {pair[1]}? (y/n): ").strip().lower() == "y":
            ok = do_swap(world, [pair], a.backup_dir)
            auto_sync(ask=False)
            sys.exit(0 if ok else 1)
    elif a.cmd == "restore":
        bks = list_backups(world, a.backup_dir)
        for i, b in enumerate(bks, 1):
            print(f"  {i}. {os.path.basename(b)}")
        k = choose(len(bks), "Chọn bản (Enter để huỷ): ") if bks else None
        if k is not None:
            do_restore(world, bks[k], a.backup_dir)
            auto_sync(ask=False)


def _setup_console():
    """Bản .exe không có PalTool.bat lo phần UTF-8: tự bật để in được tiếng Việt."""
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        except (OSError, AttributeError):
            pass
    for st in (sys.stdout, sys.stderr, sys.stdin):
        try:
            st.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass


def _pause_if_frozen():
    """Bản .exe mở bằng nháy đúp: giữ cửa sổ lại như lệnh pause trong PalTool.bat."""
    if getattr(sys, "frozen", False) and len(sys.argv) == 1:
        try:
            _input("Nhấn Enter để đóng...")
        except (EOFError, KeyboardInterrupt):
            pass


if __name__ == "__main__":
    _setup_console()
    code = 0
    try:
        main()
    except (EOFError, KeyboardInterrupt):
        print()
    except (ValueError, RuntimeError, OSError) as e:
        print(f"!! Lỗi: {e}", file=sys.stderr)
        code = 1
    except SystemExit as e:
        if isinstance(e.code, str):
            print(e.code, file=sys.stderr)
            code = 1
        else:
            code = e.code or 0
    _pause_if_frozen()
    sys.exit(code)
