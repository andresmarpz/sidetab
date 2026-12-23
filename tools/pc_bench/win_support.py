"""Windows process, job object, GPU counter and cleanliness helpers for the PC benchmark."""
import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time

IS_WINDOWS = os.name == "nt"

if IS_WINDOWS:
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)

    class FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(PROCESS_MEMORY_COUNTERS),
        wintypes.DWORD,
    ]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    kernel32.SetThreadExecutionState.argtypes = [wintypes.DWORD]
    kernel32.SetThreadExecutionState.restype = wintypes.DWORD

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_void_p),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.GetCurrentProcessId.restype = wintypes.DWORD


def _filetime_seconds(ft):
    return ((ft.dwHighDateTime << 32) | ft.dwLowDateTime) / 1e7


def sample_process(proc):
    if not IS_WINDOWS:
        return None
    if proc is None or proc.poll() is not None:
        return None
    handle = wintypes.HANDLE(int(proc._handle))
    creation = FILETIME()
    exit_time = FILETIME()
    kernel = FILETIME()
    user = FILETIME()
    if not kernel32.GetProcessTimes(
        handle, ctypes.byref(creation), ctypes.byref(exit_time),
        ctypes.byref(kernel), ctypes.byref(user)
    ):
        return None
    counters = PROCESS_MEMORY_COUNTERS()
    counters.cb = ctypes.sizeof(counters)
    if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
        return None
    return {
        "cpu_s": _filetime_seconds(kernel) + _filetime_seconds(user),
        "rss_bytes": int(counters.WorkingSetSize),
        "peak_bytes": int(counters.PeakWorkingSetSize),
    }


class KeepAwake:
    ES_CONTINUOUS = 0x80000000
    ES_SYSTEM_REQUIRED = 0x00000001
    ES_DISPLAY_REQUIRED = 0x00000002

    def __enter__(self):
        if IS_WINDOWS:
            kernel32.SetThreadExecutionState(
                self.ES_CONTINUOUS | self.ES_SYSTEM_REQUIRED | self.ES_DISPLAY_REQUIRED)
        return self

    def __exit__(self, exc_type, exc, tb):
        if IS_WINDOWS:
            kernel32.SetThreadExecutionState(self.ES_CONTINUOUS)
        return False


class Job:
    """Kills every assigned child when its handle closes (runner exit, crash or console close)."""

    def __init__(self):
        self.handle = None
        if not IS_WINDOWS:
            return
        self.handle = kernel32.CreateJobObjectW(None, None)
        if not self.handle:
            return
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        kernel32.SetInformationJobObject(
            self.handle, 9, ctypes.byref(info), ctypes.sizeof(info))

    def assign(self, proc):
        if not IS_WINDOWS or not self.handle or proc is None:
            return True
        return bool(kernel32.AssignProcessToJobObject(
            self.handle, wintypes.HANDLE(int(proc._handle))))

    def close(self):
        if IS_WINDOWS and self.handle:
            kernel32.CloseHandle(self.handle)
            self.handle = None


if IS_WINDOWS:
    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]


def _process_image_path(pid):
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    buf = ctypes.create_unicode_buffer(2048)
    size = wintypes.DWORD(len(buf))
    ok = kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size))
    kernel32.CloseHandle(handle)
    return buf.value if ok else ""


def list_processes(with_path=False):
    if not IS_WINDOWS:
        return []
    snap = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    if not snap or snap == ctypes.c_void_p(-1).value:
        return []
    entries = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        if not kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            return []
        while True:
            record = {"pid": int(entry.th32ProcessID), "ppid": int(entry.th32ParentProcessID),
                      "name": entry.szExeFile}
            if with_path:
                record["path"] = _process_image_path(record["pid"])
            entries.append(record)
            if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                break
    finally:
        kernel32.CloseHandle(snap)
    return entries


def detect_sidetab():
    found = []
    for entry in list_processes(False):
        name = entry["name"].lower()
        if name in ("sidetab.exe", "sidetab-engine.exe"):
            found.append(entry)
    return found


def processes_under(directory):
    prefix = os.path.normcase(os.path.abspath(directory))
    found = []
    for entry in list_processes(True):
        path = entry.get("path") or ""
        if not path:
            continue
        try:
            if os.path.commonpath([prefix, os.path.normcase(os.path.abspath(path))]) == prefix:
                found.append(entry)
        except ValueError:
            pass
    return found


def process_tree_pids(root_pid):
    """Returns root_pid plus all of its descendants from one process snapshot."""
    try:
        root = int(root_pid)
    except (TypeError, ValueError):
        return []
    if not IS_WINDOWS:
        return [root]
    children = {}
    for entry in list_processes(False):
        parent = entry.get("ppid")
        if parent is None:
            continue
        children.setdefault(int(parent), []).append(int(entry["pid"]))
    seen = {root}
    stack = [root]
    while stack:
        pid = stack.pop()
        for child in children.get(pid, ()):
            if child not in seen:
                seen.add(child)
                stack.append(child)
    return sorted(seen)


class GpuSampler:
    """Reads GPU Engine utilization from Windows performance counters; no admin rights needed."""

    def __init__(self):
        self.ok = False
        self.error = None
        self.query = None
        self.counter = None
        self.pdh = None
        self.source = "pdh"
        self._smi = None
        if not IS_WINDOWS:
            self.error = "not Windows"
            return
        try:
            pdh = ctypes.WinDLL("pdh.dll")
            self.pdh = pdh
            pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
            pdh.PdhOpenQueryW.restype = ctypes.c_ulong
            pdh.PdhAddEnglishCounterW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_void_p,
                                                  ctypes.POINTER(ctypes.c_void_p)]
            pdh.PdhAddEnglishCounterW.restype = ctypes.c_ulong
            pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
            pdh.PdhCollectQueryData.restype = ctypes.c_ulong
            pdh.PdhGetFormattedCounterArrayW.argtypes = [
                ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
            pdh.PdhGetFormattedCounterArrayW.restype = ctypes.c_ulong
            pdh.PdhCloseQuery.argtypes = [ctypes.c_void_p]
            pdh.PdhCloseQuery.restype = ctypes.c_ulong
            query = ctypes.c_void_p()
            status = pdh.PdhOpenQueryW(None, None, ctypes.byref(query))
            if status != 0:
                raise OSError("PdhOpenQuery failed 0x%08x" % status)
            counter = ctypes.c_void_p()
            status = pdh.PdhAddEnglishCounterW(
                query, r"\GPU Engine(*)\Utilization Percentage", None, ctypes.byref(counter))
            if status != 0:
                pdh.PdhCloseQuery(query)
                raise OSError("PdhAddEnglishCounter failed 0x%08x" % status)
            self.query = query
            self.counter = counter
            status = pdh.PdhCollectQueryData(self.query)
            if status != 0:
                pdh.PdhCloseQuery(self.query)
                raise OSError("PdhCollectQueryData failed 0x%08x" % status)
            self.ok = True
        except Exception as error:
            self.error = str(error)
            self.ok = False
        if not self.ok:
            smi = shutil.which("nvidia-smi.exe") or shutil.which("nvidia-smi")
            if not smi:
                for candidate in (
                    os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "nvidia-smi.exe"),
                    r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe",
                ):
                    if os.path.isfile(candidate):
                        smi = candidate
                        break
            if smi:
                self._smi = smi
                self.source = "nvidia-smi"
                self.ok = True

    def close(self):
        if IS_WINDOWS and self.pdh and self.query:
            try:
                self.pdh.PdhCloseQuery(self.query)
            except Exception:
                pass
        self.query = None

    def sample(self):
        if not IS_WINDOWS or not self.ok:
            return None
        if self.source == "nvidia-smi" and self._smi:
            try:
                r = subprocess.run(
                    [self._smi, "--query-gpu=utilization.gpu,memory.used,memory.total",
                     "--format=csv,noheader,nounits"],
                    capture_output=True, text=True, timeout=3,
                    creationflags=0x08000000 if IS_WINDOWS else 0,
                )
                if r.returncode != 0:
                    self.error = "nvidia-smi failed"
                    return None
                util = 0.0
                mem_used = 0.0
                mem_total = 0.0
                for line in r.stdout.splitlines():
                    parts = [p.strip() for p in line.split(",")]
                    if len(parts) >= 3:
                        util += float(parts[0])
                        mem_used += float(parts[1])
                        mem_total += float(parts[2])
                return {"total": util, "per_pid": {}, "memory_used_mb": mem_used,
                        "memory_total_mb": mem_total}
            except Exception as error:
                self.error = str(error)
                return None
        try:
            status = self.pdh.PdhCollectQueryData(self.query)
            if status != 0:
                self.error = "PdhCollectQueryData failed 0x%08x" % status
                return None
            size = wintypes.DWORD(0)
            count = wintypes.DWORD(0)
            status = self.pdh.PdhGetFormattedCounterArrayW(
                self.counter, 0x00000200, ctypes.byref(size), ctypes.byref(count), None)  # PDH_FMT_DOUBLE
            if status not in (0, 0x800007D2):
                self.error = "PdhGetFormattedCounterArray failed 0x%08x" % status
                return None
            if size.value == 0:
                return {"total": 0.0, "per_pid": {}}
            buf = ctypes.create_string_buffer(size.value)
            status = self.pdh.PdhGetFormattedCounterArrayW(
                self.counter, 0x00000200, ctypes.byref(size), ctypes.byref(count),
                ctypes.cast(buf, ctypes.c_void_p))
            if status not in (0, 0x800007D2):
                self.error = "PdhGetFormattedCounterArray failed 0x%08x" % status
                return None

            class FmtValue(ctypes.Structure):
                _fields_ = [("CStatus", ctypes.c_ulong), ("doubleValue", ctypes.c_double)]

            class Item(ctypes.Structure):
                _fields_ = [("szName", ctypes.c_wchar_p), ("FmtValue", FmtValue)]

            items = ctypes.cast(buf, ctypes.POINTER(Item))
            total = 0.0
            per_pid = {}
            for i in range(count.value):
                try:
                    item = items[i]
                    if item.FmtValue.CStatus != 0:
                        continue
                    value = float(item.FmtValue.doubleValue)
                    name = item.szName or ""
                    total += value
                    pid = None
                    if name.startswith("pid_"):
                        part = name[4:].split("_", 1)[0]
                        try:
                            pid = int(part)
                        except ValueError:
                            pid = None
                    if pid is not None:
                        per_pid[pid] = per_pid.get(pid, 0.0) + value
                except Exception:
                    continue
            return {"total": total, "per_pid": per_pid}
        except Exception as error:
            self.error = str(error)
            return None


class GpuSamplerThread:
    def __init__(self, pid=None, interval=0.2):
        self.pid = int(pid) if pid is not None else None
        self.interval = interval
        self.sampler = GpuSampler()
        self.samples = []
        self.stop_event = threading.Event()
        self.thread = None
        self.result = None

    def start(self):
        if not self.sampler.ok:
            return
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stop_event.is_set():
            sample = self.sampler.sample()
            if sample is not None:
                sample["time"] = time.perf_counter()
                if self.pid is not None:
                    sample["process_pids"] = process_tree_pids(self.pid)
                self.samples.append(sample)
            self.stop_event.wait(self.interval)

    def stop(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=2.0)
        if self.result is not None:
            return self.result
        self.sampler.close()
        if not self.samples:
            return None
        total_values = [float(s["total"]) for s in self.samples if "total" in s]
        result = {
            "source": self.sampler.source,
            "samples": len(self.samples),
            "total_samples": len(total_values),
            "total_util_avg_pct": (sum(total_values) / len(total_values)) if total_values else None,
            "total_util_max_pct": max(total_values) if total_values else None,
            "process_samples": 0,
            "process_visible": False,
            "process_util_avg_pct": None,
            "process_util_max_pct": None,
        }
        if self.pid is not None:
            process_values = []
            for sample in self.samples:
                per_pid = sample.get("per_pid") or {}
                pids = sample.get("process_pids") or [self.pid]
                values = [float(per_pid[int(pid)]) for pid in pids if int(pid) in per_pid]
                if values:
                    process_values.append(sum(values))
            if process_values:
                result["process_samples"] = len(process_values)
                result["process_visible"] = True
                result["process_util_avg_pct"] = sum(process_values) / len(process_values)
                result["process_util_max_pct"] = max(process_values)
            else:
                result["note"] = "process not visible to the counter"
        if self.sampler.error:
            result["note"] = ((result.get("note") + "; ") if result.get("note") else "") + self.sampler.error
        self.result = result
        return result

    def error(self):
        return self.sampler.error


def sha256_file(path, limit=None):
    h = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            total = 0
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
                total += len(chunk)
                if limit is not None and total >= limit:
                    break
    except OSError:
        return None
    return h.hexdigest()


def sanitize_text(text, replacements):
    out = str(text)
    for needle, label in replacements:
        if not needle:
            continue
        out = out.replace(needle, label)
        out = out.replace(needle.replace("\\", "/"), label)
    return out


def snapshot_registry_tree(root, subkey, limit_depth=3, match_terms=()):
    """Returns a hashable, path-free snapshot of a registry tree (read-only)."""
    try:
        import winreg
    except ImportError:
        return {"available": False, "error": "winreg missing"}
    items = []
    terms = [str(term).lower() for term in (match_terms or ()) if term]

    def walk(key_path, handle, depth):
        try:
            index = 0
            while True:
                try:
                    name, value, value_type = winreg.EnumValue(handle, index)
                except OSError:
                    break
                index += 1
                try:
                    raw = json.dumps([str(name), value_type, value], default=str,
                                     sort_keys=True).encode("utf-8")
                    digest = hashlib.sha256(raw).hexdigest()
                except Exception:
                    digest = "unhashable"
                text = (str(name) + " " + str(value)).lower()
                related = 1 if any(term in text for term in terms) else 0
                items.append((key_path, "value:" + str(name), digest, related))
            index = 0
            while depth < limit_depth:
                try:
                    child = winreg.EnumKey(handle, index)
                except OSError:
                    break
                index += 1
                child_path = key_path + "\\" + child if key_path else child
                try:
                    full_path = subkey + "\\" + child_path if child_path else subkey
                    child_handle = winreg.OpenKey(root, full_path, 0, winreg.KEY_READ)
                except OSError:
                    related = 1 if any(term in child_path.lower() for term in terms) else 0
                    items.append((child_path, "key", "denied", related))
                    continue
                try:
                    walk(child_path, child_handle, depth + 1)
                finally:
                    winreg.CloseKey(child_handle)
        finally:
            pass

    try:
        handle = winreg.OpenKey(root, subkey, 0, winreg.KEY_READ)
    except FileNotFoundError:
        return {"available": True, "exists": False, "items": []}
    except OSError as error:
        return {"available": True, "exists": None, "error": "open failed", "items": []}
    try:
        walk("", handle, 0)
    finally:
        winreg.CloseKey(handle)
    return {"available": True, "exists": True, "items": sorted(items)}


def registry_changes(before_tree, after_tree):
    """Split changed registry entries into Sidetab-related and unrelated labels (no values)."""
    before_tree = before_tree or {}
    after_tree = after_tree or {}

    def index(tree):
        out = {}
        for item in tree.get("items") or []:
            if not isinstance(item, (list, tuple)) or len(item) < 3:
                continue
            label = ((str(item[0]) + "\\") if item[0] else "") + str(item[1])
            out[label] = (str(item[2]), bool(item[3]) if len(item) > 3 else False)
        return out

    before = index(before_tree)
    after = index(after_tree)
    related = []
    unrelated = []
    if before_tree.get("exists") != after_tree.get("exists"):
        unrelated.append("(key presence changed)")
    for label in sorted(set(before) | set(after)):
        if before.get(label) == after.get(label):
            continue
        is_related = ("sidetab" in label.lower()
                      or (before.get(label) or (None, False))[1]
                      or (after.get(label) or (None, False))[1])
        (related if is_related else unrelated).append(label)
    return related, unrelated


def snapshot_file_tree(directory, max_files=2000, name_contains=None):
    if not directory or not os.path.isdir(directory):
        return {"available": True, "exists": False, "items": []}
    items = []
    count = 0
    for base, dirs, files in os.walk(directory):
        dirs.sort()
        files.sort()
        if name_contains is not None:
            dirs[:] = [d for d in dirs if name_contains.lower() in d.lower()]
            files = [f for f in files if name_contains.lower() in f.lower()]
            if base == directory and not dirs and not files:
                break
        rel_base = os.path.relpath(base, directory)
        for sub in dirs:
            rel = os.path.join(rel_base, sub) if rel_base != "." else sub
            items.append((hashlib.sha256(rel.replace("\\", "/").encode("utf-8")).hexdigest()[:16],
                          "dir", 0, 0))
            count += 1
            if count >= max_files:
                return {"available": True, "exists": True, "truncated": True, "items": sorted(items)}
        for name in files:
            rel = os.path.join(rel_base, name) if rel_base != "." else name
            full = os.path.join(base, name)
            try:
                st = os.stat(full)
                digest = sha256_file(full, limit=8 * 1024 * 1024) if st.st_size < 8 * 1024 * 1024 else None
                items.append((hashlib.sha256(rel.replace("\\", "/").encode("utf-8")).hexdigest()[:16],
                              "file", st.st_size, st.st_mtime_ns, digest))
            except OSError:
                items.append((hashlib.sha256(rel.replace("\\", "/").encode("utf-8")).hexdigest()[:16],
                              "unreadable", 0, 0))
            count += 1
            if count >= max_files:
                return {"available": True, "exists": True, "truncated": True, "items": sorted(items)}
    return {"available": True, "exists": True, "items": sorted(items)}


def snapshot_named_files(specs):
    """specs: list of (label, absolute_path). Returns label -> metadata or missing."""
    out = {}
    for label, path in specs:
        try:
            st = os.stat(path)
            out[label] = [st.st_size, st.st_mtime_ns, sha256_file(path, limit=64 * 1024 * 1024)]
        except OSError:
            out[label] = None
    return out


def snapshot_cleanliness(base_dir, labels):
    """Outside-folder evidence that the benchmark does not change the PC."""
    snapshot = {"registry": {}, "files": {}, "named": {}}
    if not IS_WINDOWS:
        return snapshot
    try:
        import winreg
        snapshot["registry"]["hkcu_run"] = snapshot_registry_tree(
            winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run",
            match_terms=(base_dir, "sidetab"))
        snapshot["registry"]["hkcu_sidetab"] = snapshot_registry_tree(
            winreg.HKEY_CURRENT_USER, r"Software\Sidetab")
        snapshot["registry"]["nvdrs"] = snapshot_registry_tree(
            winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\NVIDIA Corporation\Global\NvDRS")
    except Exception as error:
        snapshot["registry"]["error"] = str(error)
    for label, directory in labels.items():
        snapshot["files"][label] = snapshot_file_tree(directory)
    return snapshot


def diff_snapshots(before, after):
    diffs = []
    for section in ("registry", "files"):
        before_map = before.get(section, {})
        after_map = after.get(section, {})
        for key in sorted(set(before_map) | set(after_map)):
            b = before_map.get(key)
            a = after_map.get(key)
            if b != a:
                diffs.append("%s/%s" % (section, key))
    return diffs


def snapshot_metadata(snapshot):
    """Small summary for the result file; never contains raw registry values or paths."""
    out = {"registry_keys": sorted(snapshot.get("registry", {}).keys()),
           "file_areas": sorted(snapshot.get("files", {}).keys())}
    return out
