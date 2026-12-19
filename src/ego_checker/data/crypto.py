"""加密录制源：同伴文件注册、会话密钥解包、按需解密与读取路径解析。

口径（与 加密功能/rsa_decrypt.py 一致）：
  key.enc = "EGOKEY1\\0" + u32 封装长度 + RSA-OAEP(SHA-256) 密文；
  明文 40 字节 = AES-256 key[32] || ivPrefix[8]；
  文件为 AES-256-CTR，counter = ivPrefix[8] || (fileOffset//16)[8]（大端）。

解密入口分两种：加密 MCAP 由 ``open_source`` 边读边解密（AES-256-CTR 可随机访问），
不生成整文件副本；仍需实体文件路径的来源（mp4/wav/csv 等）按需解密到报告输出目录下的
``.ego_checker_decrypt_cache`` 子目录，并按预算淘汰。原始文件保持只读。
"""
from __future__ import annotations

import atexit
import codecs
import hashlib
import os
import shutil
import struct
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

KEY_FILE_NAME = "key.enc"
PRIVATE_KEY_NAME = "recording_rsa_private.pem"
KEY_MAGIC = b"EGOKEY1\0"
KEY_PLAIN_LEN = 40
BLOCK = 16
CHUNK = 1 << 20
MCAP_MAGIC = b"\x89MCAP0\r\n"
CONTAINER_SUFFIXES = (".mcap", ".mp4", ".wav", ".csv")
CACHE_DIR_NAME = ".ego_checker_decrypt_cache"
DEFAULT_CACHE_BUDGET = 8 << 30           # 8 GiB，可被配置或环境变量覆盖
SPACE_MARGIN_MIN = 64 << 20              # 空间预检至少预留 64 MiB
READ_BLOCK = 4 << 20                     # 流式解密单块大小
READ_PROGRESS_INTERVAL = 10.0            # 流式读取进度日志间隔（秒）
_MP4_BOX_TYPES = {b"ftyp", b"moov", b"moof", b"styp", b"free",
                  b"skip", b"wide", b"mdat", b"sidx", b"emsg", b"prft"}

_LOCK = threading.RLock()
_ENTRIES: Dict[str, "_Entry"] = {}
_SESSION_KEYS: Dict[Tuple[str, int, int, str, int, int], "SessionKey"] = {}
_CACHE_ROOT: Optional[Path] = None
_CACHE_BASE: Optional[Path] = None
_CACHE_BUDGET = DEFAULT_CACHE_BUDGET
_READ_PROGRESS: Optional[Callable[[str], None]] = None


class CryptoError(RuntimeError):
    """会话密钥/私钥/解密结果不满足契约。"""


@dataclass(frozen=True)
class SessionKey:
    key_file: Path
    key: bytes
    iv: bytes
    fingerprint: str


@dataclass
class _Entry:
    original: Path
    readable: Optional[Path] = None
    state: str = "plain"                 # plain | sibling | encrypted | missing
    reason: str = ""
    notice: str = ""                     # 分类/解密结论，供二次发现的新 part 重放
    key_file: Optional[Path] = None
    private_key: Optional[Path] = None
    size: int = 0
    decrypted: bool = False
    classified: bool = False
    last_used: float = 0.0
    parts: List[Dict] = field(default_factory=list)


def _norm(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _head(path: Path, size: int = 16) -> bytes:
    try:
        with Path(path).open("rb") as stream:
            return stream.read(size)
    except OSError:
        return b""


def _fmt_bytes(value: int) -> str:
    if value >= 1 << 30:
        return f"{value / (1 << 30):.2f} GiB"
    if value >= 1 << 20:
        return f"{value / (1 << 20):.1f} MiB"
    return f"{value} B"


def container_magic_ok(path: Path, *, source_suffix: Optional[str] = None) -> bool:
    """按扩展名判断文件头是否像正常容器；未知类型不判为加密。"""
    path = Path(path)
    suffix = source_suffix or path.suffix.lower()
    head = _head(path, 4096 if suffix == ".csv" else 16)
    if suffix == ".mcap":
        return head[:8] == MCAP_MAGIC
    if suffix == ".mp4":
        if len(head) < 8:
            return False
        size, kind = struct.unpack(">I4s", head[:8])
        return kind in _MP4_BOX_TYPES and (size in (0, 1) or size >= 8)
    if suffix == ".wav":
        return head[:4] in (b"RIFF", b"RF64") and head[8:12] == b"WAVE"
    if suffix == ".csv":
        if not head:
            return True
        try:
            text = codecs.getincrementaldecoder("utf-8-sig")().decode(head, final=False)
        except UnicodeDecodeError:
            return False
        return any(sep in text for sep in ("\n", "\r", ",", ";", "\t")) and "\x00" not in text
    return True


def looks_encrypted(path: Path) -> bool:
    """仅支持的类型且容器头不合法时视为加密；空/不可读文件交给读取层报错。"""
    path = Path(path)
    if path.suffix.lower() not in CONTAINER_SUFFIXES:
        return False
    if not path.is_file():
        return False
    try:
        if path.stat().st_size == 0:
            return False
    except OSError:
        return False
    return not container_magic_ok(path)


def find_key_file(source: Path) -> Optional[Path]:
    """从文件所在目录向上查找最近的会话 key.enc。"""
    current = Path(source).absolute().parent
    while True:
        candidate = current / KEY_FILE_NAME
        if candidate.is_file():
            return candidate
        parent = current.parent
        if parent == current:
            return None
        current = parent


def find_private_key(root: Path, explicit: Optional[str] = None) -> Tuple[Optional[Path], str]:
    """返回 (私钥路径, 缺失原因)。显式路径优先；否则查录制根及 加密功能/ 目录。"""
    if explicit and str(explicit).strip():
        path = Path(str(explicit).strip()).expanduser()
        if path.is_file():
            return path, ""
        return None, f"指定的私钥文件不存在：{path}"
    root = Path(root).absolute()
    candidates = [
        root / PRIVATE_KEY_NAME,
        root / "加密功能" / PRIVATE_KEY_NAME,
        root.parent / "加密功能" / PRIVATE_KEY_NAME,
        root.parent / PRIVATE_KEY_NAME,
    ]
    for path in candidates:
        if path.is_file():
            return path, ""
    return None, "未找到 RSA 私钥（recording_rsa_private.pem）"


def load_session_key(key_file: Path, private_key: Path) -> SessionKey:
    """严格解析 key.enc 并用 RSA 私钥解包 40 字节 key/iv。"""
    key_file, private_key = Path(key_file), Path(private_key)
    try:
        stat = key_file.stat()
    except OSError as exc:
        raise CryptoError(f"无法读取 key.enc：{exc}") from exc
    cache_key = (_norm(key_file), stat.st_size, stat.st_mtime_ns,
                 _norm(private_key), private_key.stat().st_size if private_key.is_file() else 0,
                 private_key.stat().st_mtime_ns if private_key.is_file() else 0)
    with _LOCK:
        cached = _SESSION_KEYS.get(cache_key)
    if cached is not None:
        return cached
    try:
        blob = key_file.read_bytes()
    except OSError as exc:
        raise CryptoError(f"无法读取 key.enc：{exc}") from exc
    if len(blob) < 12:
        raise CryptoError(f"key.enc 太短（{len(blob)} 字节），不是 EGOKEY1 格式")
    if blob[:8] != KEY_MAGIC:
        raise CryptoError("key.enc 文件头不匹配（应为 EGOKEY1\\0）")
    declared = int.from_bytes(blob[8:12], "big")
    wrapped = blob[12:12 + declared]
    if declared <= 0 or len(wrapped) != declared:
        raise CryptoError(f"key.enc 封装长度非法：声明 {declared} 字节，实际 {len(wrapped)} 字节")
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
    except ImportError as exc:
        raise CryptoError("缺少 cryptography 库，无法解包会话密钥") from exc
    try:
        key_material = serialization.load_pem_private_key(
            private_key.read_bytes(), password=None)
    except Exception as exc:  # noqa: BLE001
        raise CryptoError(f"加载 RSA 私钥失败：{exc}") from exc
    try:
        plain = key_material.decrypt(wrapped, padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(), label=None))
    except Exception as exc:  # noqa: BLE001
        raise CryptoError(f"RSA 解密 key.enc 失败（私钥不匹配或文件损坏）：{exc}") from exc
    if len(plain) != KEY_PLAIN_LEN:
        raise CryptoError(f"key.enc 解密结果长度非法：{len(plain)}（应为 {KEY_PLAIN_LEN}）")
    session = SessionKey(key_file=key_file, key=plain[:32], iv=plain[32:40],
                         fingerprint=hashlib.sha256(blob).hexdigest())
    with _LOCK:
        _SESSION_KEYS[cache_key] = session
    return session


def transform(in_path: Path, out_path: Path, session: SessionKey,
              chunk_size: int = CHUNK) -> int:
    """按文件绝对偏移做 AES-256-CTR（与设备端/rsa_decrypt.py 逐字节一致）。"""
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError as exc:
        raise CryptoError("缺少 cryptography 库，无法解密") from exc
    in_path, out_path = Path(in_path), Path(out_path)
    alg = algorithms.AES(session.key)
    offset = 0
    out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with in_path.open("rb") as fin, out_path.open("wb") as fout:
            while True:
                chunk = fin.read(chunk_size)
                if not chunk:
                    break
                counter = session.iv + (offset // BLOCK).to_bytes(8, "big")
                dec = Cipher(alg, modes.CTR(counter)).decryptor()
                skip = offset % BLOCK
                if skip:
                    dec.update(b"\x00" * skip)
                fout.write(dec.update(chunk))
                offset += len(chunk)
    except OSError as exc:
        raise CryptoError(f"解密读写失败：{exc}") from exc
    return offset


def configure_cache(output_dir, *, budget: Optional[int] = None) -> Path:
    """把本轮解密副本目录设置为报告输出目录下的独立子目录。

    只登记位置，首次需要解密时才创建实际目录；上一轮的副本和登记状态一并清理。
    """
    global _CACHE_BASE, _CACHE_ROOT, _CACHE_BUDGET
    with _LOCK:
        _cleanup_locked()
        base = Path(output_dir).absolute() / CACHE_DIR_NAME
        _CACHE_BASE = base
        _CACHE_BUDGET = _resolve_budget(budget)
    return base


def _resolve_budget(budget: Optional[int]) -> int:
    if budget is not None:
        return max(0, int(budget))
    raw = os.environ.get("EGO_CHECKER_DECRYPT_CACHE_BUDGET")
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    return DEFAULT_CACHE_BUDGET


def cache_settings() -> Tuple[Optional[Path], int]:
    with _LOCK:
        return _CACHE_BASE, _CACHE_BUDGET


def _cache_root() -> Path:
    """返回本轮实际的解密目录；未配置输出目录时退回系统临时目录。"""
    global _CACHE_ROOT
    with _LOCK:
        if _CACHE_ROOT is not None and _CACHE_ROOT.is_dir():
            return _CACHE_ROOT
        try:
            if _CACHE_BASE is not None:
                _CACHE_BASE.mkdir(parents=True, exist_ok=True)
                _CACHE_ROOT = Path(tempfile.mkdtemp(
                    prefix=f"run_{os.getpid()}_", dir=str(_CACHE_BASE)))
            else:
                _CACHE_ROOT = Path(tempfile.mkdtemp(prefix="ego_checker_decrypted_"))
        except OSError as exc:
            raise CryptoError(
                f"无法创建解密临时目录（{_CACHE_BASE or tempfile.gettempdir()}）：{exc}"
            ) from exc
        return _CACHE_ROOT


def _cache_path(source: Path, session: SessionKey) -> Path:
    stat = source.stat()
    tag = hashlib.sha256(
        f"{_norm(source)}|{stat.st_size}|{stat.st_mtime_ns}|{session.fingerprint}".encode()
    ).hexdigest()[:20]
    return _cache_root() / tag / Path(source).name


def _in_cache(path: Optional[Path]) -> bool:
    root = _CACHE_ROOT
    if path is None or root is None:
        return False
    try:
        return Path(path).resolve().is_relative_to(root.resolve())
    except OSError:
        return False


def _prune_dirs(directory: Path) -> None:
    """删除缓存目录内的空标签目录，不越过本轮缓存根。"""
    root = _CACHE_ROOT
    current = Path(directory)
    while root is not None:
        try:
            if current == root or root not in current.parents:
                return
            current.rmdir()
        except OSError:
            return
        current = current.parent


def _usage() -> int:
    total = 0
    for entry in _ENTRIES.values():
        if entry.decrypted and entry.readable is not None and entry.readable.is_file():
            total += entry.size
    return total


def _evict_to_fit(incoming: int) -> None:
    """按最近使用顺序删除缓存副本，使待解密文件放下；单个超大文件允许暂时超出预算。"""
    with _LOCK:
        usage = _usage()
        if usage + incoming <= _CACHE_BUDGET:
            return
        candidates = sorted(
            (entry for entry in _ENTRIES.values()
             if entry.decrypted and entry.readable is not None),
            key=lambda entry: entry.last_used)
        for entry in candidates:
            if usage + incoming <= _CACHE_BUDGET:
                break
            path = entry.readable
            if not _in_cache(path):
                continue
            try:
                path.unlink()
            except OSError:
                continue  # 读取方仍占用时保留，留待下轮淘汰。
            entry.readable = None
            entry.decrypted = False
            usage -= entry.size
            _prune_dirs(path.parent)


def _check_free_space(size: int) -> None:
    root = _cache_root()
    try:
        usage = shutil.disk_usage(root)
    except OSError:
        return
    required = size + max(SPACE_MARGIN_MIN, size // 100)
    if usage.free < required:
        raise CryptoError(
            f"解密临时目录空间不足：需要 {_fmt_bytes(required)}，"
            f"可用 {_fmt_bytes(usage.free)}（{root}）；源文件未改写")


def _unlink(path: Path) -> None:
    try:
        Path(path).unlink()
    except OSError:
        pass


def _notice(part: Dict, message: str) -> None:
    notices = part.setdefault("notices", [])
    if message not in notices:
        notices.append(message)


def _iter_sources(part: Dict) -> Iterable[Path]:
    seen = set()
    candidates: List[Path] = []
    if part.get("mcap"):
        candidates.append(Path(part["mcap"]))
    candidates.extend(Path(f) for f in (part.get("mcaps") or []))
    for files in (part.get("cameras") or {}).values():
        candidates.extend(Path(f) for f in files)
    for files in (part.get("extra") or {}).values():
        candidates.extend(Path(f) for f in files)
    candidates.extend(Path(f) for f in (part.get("imu") or []))
    candidates.extend(part.get("_paired_media", ()))
    for path in candidates:
        key = _norm(path)
        if key in seen:
            continue
        seen.add(key)
        yield path


def _attach_part(entry: _Entry, part: Dict) -> None:
    if all(existing is not part for existing in entry.parts):
        entry.parts.append(part)


def _classify(source: Path, part: Dict, private_path: Optional[Path],
              private_reason: str) -> None:
    key = _norm(source)
    with _LOCK:
        entry = _ENTRIES.get(key)
        if entry is None:
            entry = _Entry(original=source)
            _ENTRIES[key] = entry
        already = entry.classified
        _attach_part(entry, part)
        if already:
            if entry.notice:
                _notice(part, entry.notice)
            return
        entry.classified = True

    sibling = source.with_name(source.name + ".dec")
    if (sibling.is_file() and (not source.is_file() or not container_magic_ok(source))
            and container_magic_ok(sibling, source_suffix=source.suffix.lower())):
        entry.state = "sibling"
        entry.readable = sibling
        entry.notice = f"{source.name} 使用解密同伴文件 {sibling.name} 分析；源文件未改写"
        _notice(part, entry.notice)
        return
    if not looks_encrypted(source):
        entry.state = "plain"
        return
    key_file = find_key_file(source)
    if not key_file or not private_path:
        missing = ("会话密钥 key.enc" if not key_file
                   else private_reason or "RSA 私钥")
        entry.state = "missing"
        entry.reason = f"{source.name} 为加密文件且未找到{missing}，未解密；该来源将无法读取"
        entry.notice = entry.reason
        _notice(part, entry.notice)
        return
    entry.state = "encrypted"
    entry.key_file = key_file
    entry.private_key = private_path
    try:
        entry.size = source.stat().st_size
    except OSError:
        entry.size = 0


def prepare_part_sources(parts, root, private_key: Optional[str] = None) -> None:
    """发现阶段：登记每个来源的读取方式；加密源留到首次读取时再解密。"""
    if not parts:
        return
    from ego_checker.data.audio import wav_for_csv
    from ego_checker.media.video import resolve_camera_mp4s

    root = Path(root).absolute()
    private_path, private_reason = find_private_key(root, private_key)
    for part in parts:
        # CSV readers discover their paired media separately from the Part inventory.
        camera_entries = part.get("camera_entries") or (part.get("cameras") or {}).items()
        paired_media = []
        for role, files in camera_entries:
            if files:
                paired_media.extend(resolve_camera_mp4s(
                    {role: files[0]}, use_decrypted_sibling=False).get(role, ()))
        paired_media.extend(wav_for_csv(Path(path))
                            for path in (part.get("extra") or {}).get("audio", ()))
        part["_paired_media"] = [
            path for path in paired_media
            if path.with_name(path.name + ".dec").is_file()
            or (looks_encrypted(path) and find_key_file(path) is not None)
        ]
        for source in _iter_sources(part):
            _classify(source, part, private_path, private_reason)


def part_source_plan(part: Dict) -> Dict[str, _Entry]:
    """Carry classifications and key paths across spawn, with no cached plaintext."""
    plan = {}
    with _LOCK:
        for source in _iter_sources(part):
            key = _norm(source)
            entry = _ENTRIES.get(key)
            if entry is not None and entry.state != "plain":
                plan[key] = replace(
                    entry, parts=[], decrypted=False, last_used=0.0,
                    readable=entry.readable if entry.state == "sibling" else None)
    return plan


@contextmanager
def use_part_source_plan(part: Dict, plan: Dict[str, _Entry]):
    """Bind child-side decryption notices and copies to the active Part."""
    with _LOCK:
        _ENTRIES.update(plan)
        for entry in plan.values():
            _attach_part(entry, part)
    try:
        yield
    finally:
        cleanup_cache()


def _record_failure(entry: _Entry, exc: CryptoError) -> None:
    message = f"{entry.original.name} 解密失败：{exc}；源文件未改写"
    entry.notice = message
    for part in entry.parts:
        _notice(part, message)


def _decrypt(entry: _Entry) -> Path:
    with _LOCK:
        readable = entry.readable
        if readable is not None and readable.is_file():
            entry.last_used = time.monotonic()
            return readable
        try:
            size = entry.original.stat().st_size
        except OSError as exc:
            error = CryptoError(f"无法读取加密文件：{entry.original}：{exc}")
            _record_failure(entry, error)
            raise error from exc
        entry.size = size
        try:
            session = load_session_key(entry.key_file, entry.private_key)
            _evict_to_fit(size)
            _check_free_space(size)
            target = _cache_path(entry.original, session)
            # 临时文件名必须保留原扩展名，容器头校验按真实类型进行。
            temp = target.with_name(f"{target.stem}.tmp{target.suffix}")
            try:
                transform(entry.original, temp, session)
                if not container_magic_ok(temp):
                    raise CryptoError("解密结果不是有效容器，密钥或文件可能不匹配")
                os.replace(temp, target)
            except BaseException:
                _unlink(temp)
                raise
        except CryptoError as exc:
            _record_failure(entry, exc)
            raise
        entry.readable = target
        entry.decrypted = True
        entry.last_used = time.monotonic()
        message = (f"{entry.original.name} 为加密文件，使用临时解密副本分析"
                   f"（key.enc：{entry.key_file}，私钥：{entry.private_key.name}）；"
                   "源文件未改写")
        entry.notice = message
        for part in entry.parts:
            _notice(part, message)
        return target


def resolve_source(path) -> Path:
    """读取层入口：返回该源当前可读取的路径（解密副本/同伴文件）。

    加密源在首次读取时解密到输出目录缓存；密钥缺失或解密失败抛 CryptoError，
    避免后续读取层把密文误报成容器损坏。
    """
    source = Path(path)
    with _LOCK:
        entry = _ENTRIES.get(_norm(source))
    if entry is None:
        return source
    if entry.state == "plain":
        return source
    if entry.state == "sibling":
        readable = entry.readable
        return readable if readable is not None and readable.is_file() else source
    if entry.state == "missing":
        raise CryptoError(entry.reason or f"加密来源不可读：{source.name}")
    return _decrypt(entry)


def _stream_notice(entry: _Entry) -> None:
    message = (f"{entry.original.name} 为加密文件，使用流式解密读取"
               f"（key.enc：{entry.key_file}，私钥：{entry.private_key.name}；"
               "不生成整文件副本）；源文件未改写")
    entry.notice = message
    for part in entry.parts:
        _notice(part, message)


class _DecryptingReader:
    """只读、可 seek 的 AES-256-CTR 流式解密文件对象。

    内存占用固定为 READ_BLOCK；顺序读取时按块解密，seek 到新位置时重取所在块，
    因此分析加密 MCAP 不再需要先写一份等大的明文副本。
    """

    def __init__(self, path: Path, key_file: Path, private_key: Path,
                 *, progress: Optional[Callable[[str], None]] = None):
        self.name = str(path)
        self.mode = "rb"
        self._path = Path(path)
        self._session = load_session_key(key_file, private_key)
        self._file = self._path.open("rb")
        self._size = self._path.stat().st_size
        self._pos = 0
        self._buf_start = 0
        self._buf = b""
        self._progress = progress
        self._reported = 0
        self._last_report = 0.0

    def _decrypt_block(self, start: int) -> bytes:
        if start < 0 or start >= self._size:
            return b""
        self._file.seek(start)
        raw = self._file.read(min(READ_BLOCK, self._size - start))
        if not raw:
            return b""
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        counter = self._session.iv + (start // BLOCK).to_bytes(8, "big")
        dec = Cipher(algorithms.AES(self._session.key), modes.CTR(counter)).decryptor()
        return dec.update(raw)

    def _load(self, start: int) -> bool:
        start = (start // BLOCK) * BLOCK
        data = self._decrypt_block(start)
        self._buf_start = start
        self._buf = data
        return bool(data)

    def _prepare(self) -> bool:
        end = self._buf_start + len(self._buf)
        if self._buf_start <= self._pos < end:
            return True
        return self._load((self._pos // READ_BLOCK) * READ_BLOCK)

    def _report(self, count: int) -> None:
        self._reported += count
        callback = self._progress
        if callback is None or self._reported < READ_BLOCK or not self._size:
            return
        now = time.monotonic()
        if self._last_report and now - self._last_report < READ_PROGRESS_INTERVAL:
            return
        self._last_report = now
        percent = min(100, int(self._reported * 100 / self._size))
        try:
            callback(f"[读取进度] {self._path.name}: "
                     f"{_fmt_bytes(self._reported)}/{_fmt_bytes(self._size)} ({percent}%)")
        except Exception:  # noqa: BLE001 - 进度日志失败不影响读取
            pass

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = max(0, self._size - self._pos)
        if size == 0 or self._pos >= self._size:
            return b""
        end = min(self._pos + size, self._size)
        parts: List[bytes] = []
        while self._pos < end:
            if not self._prepare():
                break
            offset = self._pos - self._buf_start
            available = len(self._buf) - offset
            if available <= 0:
                if not self._load(self._buf_start + len(self._buf)):
                    break
                continue
            take = min(end - self._pos, available)
            parts.append(self._buf[offset:offset + take])
            self._pos += take
        data = b"".join(parts)
        self._report(len(data))
        return data

    def readinto(self, buffer) -> int:
        data = self.read(len(buffer))
        buffer[:len(data)] = data
        return len(data)

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            target = offset
        elif whence == 1:
            target = self._pos + offset
        elif whence == 2:
            target = self._size + offset
        else:
            raise ValueError(f"无效的 whence：{whence}")
        if target < 0:
            raise ValueError("seek 位置不能为负")
        self._pos = target
        return target

    def tell(self) -> int:
        return self._pos

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def writable(self) -> bool:
        return False

    def fileno(self) -> int:
        return self._file.fileno()

    @property
    def closed(self) -> bool:
        return self._file.closed

    def close(self) -> None:
        self._file.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False


def open_source(path, *, progress: Optional[Callable[[str], None]] = None):
    """打开源文件用于读取；加密源返回流式解密对象，不生成整文件副本。

    普通源与已存在的解密同伴/副本直接打开。读取进度回调缺省使用
    ``set_read_progress`` 设置的当前回调。
    """
    source = Path(path)
    with _LOCK:
        entry = _ENTRIES.get(_norm(source))
    if entry is None or entry.state == "plain":
        return source.open("rb")
    if entry.state == "sibling":
        target = entry.readable if entry.readable is not None and entry.readable.is_file() else source
        return Path(target).open("rb")
    if entry.state == "missing":
        raise CryptoError(entry.reason or f"加密来源不可读：{source.name}")
    with _LOCK:
        readable = entry.readable
        if readable is not None and readable.is_file():
            entry.last_used = time.monotonic()
            return Path(readable).open("rb")
        entry.last_used = time.monotonic()
        key_file, private_key = entry.key_file, entry.private_key
        callback = progress if progress is not None else _READ_PROGRESS
    try:
        reader = _DecryptingReader(source, key_file, private_key, progress=callback)
    except CryptoError as exc:
        _record_failure(entry, exc)
        raise
    except OSError as exc:
        error = CryptoError(f"无法打开加密文件：{source}：{exc}")
        _record_failure(entry, error)
        raise error from exc
    _stream_notice(entry)
    return reader


def set_read_progress(callback: Optional[Callable[[str], None]]) -> None:
    """设置流式解密读取的进度回调；传 None 关闭。"""
    global _READ_PROGRESS
    with _LOCK:
        _READ_PROGRESS = callback


def source_head(path, size: int = 16) -> bytes:
    """只读取源文件开头若干字节；加密源按 CTR 首块解密，不生成整文件副本。"""
    source = Path(path)
    with _LOCK:
        entry = _ENTRIES.get(_norm(source))
    if entry is None or entry.state == "plain":
        return _head(source, size)
    if entry.state == "sibling":
        readable = entry.readable
        return _head(readable if readable is not None and readable.is_file() else source, size)
    if entry.state == "missing":
        raise CryptoError(entry.reason or f"加密来源不可读：{source.name}")
    readable = entry.readable
    if readable is not None and readable.is_file():
        return _head(readable, size)
    session = load_session_key(entry.key_file, entry.private_key)
    try:
        with source.open("rb") as stream:
            raw = stream.read(max(size, BLOCK))
    except OSError as exc:
        raise CryptoError(f"无法读取加密文件：{source}：{exc}") from exc
    if not raw:
        return b""
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError as exc:
        raise CryptoError("缺少 cryptography 库，无法解密") from exc
    counter = session.iv + (0).to_bytes(8, "big")
    dec = Cipher(algorithms.AES(session.key), modes.CTR(counter)).decryptor()
    return dec.update(raw)[:size]


def release_sources(paths: Iterable) -> None:
    """释放这些来源的本轮解密副本；同伴文件和原始文件不会删除。"""
    for path in paths:
        source = Path(path)
        with _LOCK:
            entry = _ENTRIES.get(_norm(source))
            if entry is None or not entry.decrypted:
                continue
            readable = entry.readable
            if not _in_cache(readable):
                entry.readable = None
                entry.decrypted = False
                continue
            try:
                readable.unlink()
            except OSError:
                continue  # 仍被读取方占用，留给预算淘汰或最终清理。
            entry.readable = None
            entry.decrypted = False
        _prune_dirs(readable.parent)


def release_part_sources(part: Dict) -> None:
    """单段分析完成后释放该段的解密副本，峰值不随分段数增长。"""
    release_sources(_iter_sources(part))


def register_readable(original: Path, readable: Path) -> None:
    with _LOCK:
        entry = _ENTRIES.get(_norm(Path(original)))
        if entry is None:
            entry = _Entry(original=Path(original))
            _ENTRIES[_norm(Path(original))] = entry
        entry.readable = Path(readable)
        entry.state = "sibling"
        entry.classified = True


def registered_sources() -> Dict[str, str]:
    with _LOCK:
        return {key: str(entry.readable) for key, entry in _ENTRIES.items()
                if entry.readable is not None}


def reset_registry() -> None:
    with _LOCK:
        _ENTRIES.clear()
        _SESSION_KEYS.clear()


def _cleanup_locked() -> None:
    global _CACHE_ROOT, _CACHE_BASE, _READ_PROGRESS
    root, base = _CACHE_ROOT, _CACHE_BASE
    _CACHE_ROOT = None
    _CACHE_BASE = None
    _READ_PROGRESS = None
    _ENTRIES.clear()
    _SESSION_KEYS.clear()
    if root is not None:
        shutil.rmtree(root, ignore_errors=True)
    if base is not None:
        try:
            base.rmdir()  # 仅当本轮目录已空时删除，避免影响其它并发输出。
        except OSError:
            pass


def cache_root() -> Optional[Path]:
    with _LOCK:
        return _CACHE_ROOT


def cleanup_cache() -> None:
    """删除本轮输出目录下的解密副本；进程退出时自动执行，幂等。"""
    with _LOCK:
        _cleanup_locked()


atexit.register(cleanup_cache)
