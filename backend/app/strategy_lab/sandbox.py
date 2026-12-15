"""AST-Guarded, Process-Isolated Python Strategy Sandbox & Validation Engine (Phase 0.7).

1. Parses user-pasted strategy code via Python AST before compilation/execution.
2. Blocks dangerous imports, dunders, file/OS I/O, eval/exec/query/ctypeslib/read_clipboard/fromregex,
   and .format()/f-string dunder attribute traversal.
3. Executes evaluate() in an isolated multiprocessing ('spawn') worker process with a memory limit
   and hard kill on timeout, returning ONLY the validated plain signal dict via a Pipe.
"""

import ast
import atexit
from collections import OrderedDict
import hashlib
import logging
import multiprocessing
import os
import re
import sys
import threading
import weakref
from typing import Any, Dict, Optional, Tuple
import numpy as np
import pandas as pd

# Prevent spawned OpenBLAS/NumPy sandbox workers from allocating large multi-thread memory arenas
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("NUMEXPR_NUM_THREADS", "1")

logger = logging.getLogger(__name__)

BLOCKED_CALLS = {
    "open",
    "exec",
    "eval",
    "compile",
    "__import__",
    "getattr",
    "setattr",
    "delattr",
    "globals",
    "locals",
    "vars",
    "breakpoint",
    "input",
    "exit",
    "quit",
    "help",
    "memoryview",
    "type",
    "object",
    "dir",
    "format",
}

SAFE_BUILTINS = {
    "abs": abs,
    "min": min,
    "max": max,
    "round": round,
    "len": len,
    "range": range,
    "enumerate": enumerate,
    "zip": zip,
    "int": int,
    "float": float,
    "str": str,
    "bool": bool,
    "dict": dict,
    "list": list,
    "tuple": tuple,
    "set": set,
    "sum": sum,
    "sorted": sorted,
    "any": any,
    "all": all,
    "isinstance": isinstance,
    "print": print,
    "Exception": Exception,
    "ValueError": ValueError,
    "TypeError": TypeError,
    "KeyError": KeyError,
    "True": True,
    "False": False,
    "None": None,
}

BLOCKED_IO_ATTRS = {
    "read_csv",
    "read_excel",
    "read_json",
    "read_parquet",
    "read_pickle",
    "read_sql",
    "read_table",
    "read_fwf",
    "read_hdf",
    "read_feather",
    "read_html",
    "read_clipboard",
    "read_xml",
    "read_stata",
    "read_sas",
    "read_spss",
    "read_orc",
    "to_csv",
    "to_excel",
    "to_json",
    "to_parquet",
    "to_pickle",
    "to_sql",
    "to_hdf",
    "to_feather",
    "to_html",
    "to_clipboard",
    "tofile",
    "fromfile",
    "fromregex",
    "load",
    "save",
    "savez",
    "savez_compressed",
    "savetxt",
    "loadtxt",
    "genfromtxt",
    "memmap",
    "system",
    "popen",
    # Code execution / dynamic attribute / ctypes / format escape vectors (Phase 0.7)
    "eval",
    "exec",
    "query",
    "compile",
    "ctypeslib",
    "ctypes",
    "format",
    "format_map",
    "__import__",
    "getattr",
    "setattr",
    "delattr",
    "globals",
    "locals",
    "vars",
    "builtins",
    "subclasses",
    "mro",
    "bases",
    "gi_frame",
    "cr_frame",
    "f_globals",
    "f_locals",
    "f_builtins",
    # Module-hopping (reach os/sys/subprocess through numpy/pandas internals) and extra file/plot writers (V3 review)
    "os",
    "sys",
    "subprocess",
    "shutil",
    "socket",
    "importlib",
    "compat",
    "core",
    "util",
    "api",
    "io",
    "lib",
    "testing",
    "f2py",
    "distutils",
    "HDFStore",
    "ExcelWriter",
    "ExcelFile",
    "to_xml",
    "to_latex",
    "to_markdown",
    "to_stata",
    "to_orc",
    "to_gbq",
    "read_gbq",
    "read_sql_query",
    "read_sql_table",
    "read_orc",
    "plot",
    "plotting",
    "style",
    "hist",
    "boxplot",
    "DataSource",
    "setflags",
}

_FORMAT_DUNDER_RE = re.compile(r"\{[^}]*(?:\.__|\[['\"]?__)[^}]*\}")


class SecurityViolationError(Exception):
    """Raised when pasted strategy code violates sandbox security constraints."""
    pass


class ASTSecurityVisitor(ast.NodeVisitor):
    """Inspects Python AST nodes to block dangerous execution and escape vectors."""

    def visit_Import(self, node: ast.Import):
        raise SecurityViolationError(
            f"Line {node.lineno}: 'import' statements are strictly forbidden. "
            f"Pre-vetted helpers (pd, np, atr, ema, rsi, etc.) are automatically injected."
        )

    def visit_ImportFrom(self, node: ast.ImportFrom):
        raise SecurityViolationError(
            f"Line {node.lineno}: 'from ... import ...' statements are strictly forbidden."
        )

    def visit_Attribute(self, node: ast.Attribute):
        if node.attr.startswith("__") or node.attr.endswith("__"):
            raise SecurityViolationError(
                f"Line {node.lineno}: Accessing dunder attributes ('{node.attr}') is strictly forbidden."
            )
        if node.attr in BLOCKED_IO_ATTRS:
            raise SecurityViolationError(
                f"Line {node.lineno}: Accessing blocked attribute '{node.attr}' is strictly forbidden."
            )
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call):
        if isinstance(node.func, ast.Name):
            if node.func.id in BLOCKED_CALLS:
                raise SecurityViolationError(
                    f"Line {node.lineno}: Calling blocked built-in function '{node.func.id}()' is strictly forbidden."
                )
        elif isinstance(node.func, ast.Attribute):
            if node.func.attr in BLOCKED_IO_ATTRS or node.func.attr in BLOCKED_CALLS:
                raise SecurityViolationError(
                    f"Line {node.lineno}: Calling blocked method '.{node.func.attr}()' is strictly forbidden."
                )
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant):
        if isinstance(node.value, str) and _FORMAT_DUNDER_RE.search(node.value):
            raise SecurityViolationError(
                f"Line {node.lineno}: Format string attribute traversal to dunder attributes is strictly forbidden."
            )
        self.generic_visit(node)

    def visit_JoinedStr(self, node: ast.JoinedStr):
        for val in node.values:
            if isinstance(val, ast.FormattedValue):
                self.visit(val.value)
                if val.format_spec is not None:
                    self.visit(val.format_spec)
            else:
                self.visit(val)


def validate_strategy_ast(code_str: str) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """
    Parse and validate user-pasted strategy code syntax and security rules.
    Returns: (is_valid, message, extracted_metadata)
    """
    if not code_str or not code_str.strip():
        return False, "Strategy code cannot be empty.", None

    try:
        tree = ast.parse(code_str, filename="<strategy_check>")
    except SyntaxError as e:
        return False, f"Syntax Error at line {e.lineno}: {e.msg}", None

    visitor = ASTSecurityVisitor()
    try:
        visitor.visit(tree)
    except SecurityViolationError as e:
        return False, str(e), None

    has_evaluate = False
    has_default_params = False
    default_params_literal: Dict[str, Any] = {}

    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "evaluate":
            arg_names = [a.arg for a in node.args.args]
            if len(arg_names) >= 2 and arg_names[0] == "df" and arg_names[1] == "params":
                has_evaluate = True
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "DEFAULT_PARAMS":
                    has_default_params = True
                    try:
                        lit = ast.literal_eval(node.value)
                        if isinstance(lit, dict):
                            default_params_literal = lit
                    except Exception:
                        pass

    if not has_evaluate:
        return (
            False,
            "Strategy contract violation: Must define 'def evaluate(df: pd.DataFrame, params: dict) -> dict | None:'",
            None,
        )

    return (
        True,
        "AST Security and Contract validation PASSED.",
        {
            "has_default_params": has_default_params,
            "default_params": default_params_literal,
        },
    )


def validate_signal_geometry(signal: Optional[Dict[str, Any]]) -> Tuple[bool, str]:
    """
    Validate standard signal geometry:
    BUY:  sl < entry < tp1 <= tp2
    SELL: sl > entry > tp1 >= tp2
    """
    if signal is None:
        return True, "OK"

    if not isinstance(signal, dict):
        return False, "Signal must be a dictionary or None."

    required = ["signal", "mode", "entry", "sl", "tp1", "tp2"]
    for k in required:
        if k not in signal:
            return False, f"Signal missing required key: '{k}'"

    sig_type = str(signal["signal"]).upper()
    mode = str(signal["mode"]).upper()

    if sig_type not in ("BUY", "SELL"):
        return False, f"Invalid signal type '{sig_type}'. Must be 'BUY' or 'SELL'."

    if mode not in ("SCALP", "SWING"):
        return False, f"Invalid mode '{mode}'. Must be 'SCALP' or 'SWING'."

    try:
        entry = float(signal["entry"])
        sl = float(signal["sl"])
        tp1 = float(signal["tp1"])
        tp2 = float(signal["tp2"])
    except (ValueError, TypeError) as e:
        return False, f"Signal prices must be valid numeric values: {e}"

    if entry <= 0 or sl <= 0 or tp1 <= 0 or tp2 <= 0:
        return False, "Prices must be positive numbers strictly greater than 0."

    if sig_type == "BUY":
        if not (sl < entry < tp1 <= tp2):
            return False, f"Invalid BUY geometry: sl ({sl}) < entry ({entry}) < tp1 ({tp1}) <= tp2 ({tp2}) violated."
    elif sig_type == "SELL":
        if not (sl > entry > tp1 >= tp2):
            return False, f"Invalid SELL geometry: sl ({sl}) > entry ({entry}) > tp1 ({tp1}) >= tp2 ({tp2}) violated."

    return True, "OK"


def _apply_worker_memory_limit(memory_limit_mb: int) -> None:
    """Apply OS memory limit inside the isolated sandbox worker process."""
    limit_bytes = int(max(64, memory_limit_mb)) * 1024 * 1024
    if sys.platform != "win32":
        try:
            import resource
            resource.setrlimit(resource.RLIMIT_AS, (limit_bytes, limit_bytes))
        except Exception:
            pass
    else:
        try:
            import ctypes
            from ctypes import wintypes

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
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

            JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
            JobObjectExtendedLimitInformation = 9

            kernel32 = ctypes.windll.kernel32
            hjob = kernel32.CreateJobObjectW(None, None)
            if hjob:
                global _WIN_JOB_HANDLE
                _WIN_JOB_HANDLE = hjob
                info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
                info.BasicLimitInformation.LimitFlags = (
                    JOB_OBJECT_LIMIT_PROCESS_MEMORY | JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                )
                info.ProcessMemoryLimit = limit_bytes
                kernel32.SetInformationJobObject(
                    hjob,
                    JobObjectExtendedLimitInformation,
                    ctypes.byref(info),
                    ctypes.sizeof(info),
                )
                hproc = kernel32.GetCurrentProcess()
                kernel32.AssignProcessToJobObject(hjob, hproc)
        except Exception:
            pass


_WIN_JOB_HANDLE = None


def _get_windows_process_memory_bytes(pid: int) -> Optional[int]:
    """Read worker RSS/Commit memory in bytes on Windows using ctypes psapi.GetProcessMemoryInfo."""
    if sys.platform != "win32" or not pid:
        return None
    try:
        import ctypes
        from ctypes import wintypes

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

        PROCESS_QUERY_INFORMATION = 0x0400
        PROCESS_VM_READ = 0x0010
        kernel32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        hproc = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, int(pid))
        if not hproc:
            return None
        try:
            counters = PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(counters)
            if psapi.GetProcessMemoryInfo(hproc, ctypes.byref(counters), counters.cb):
                return int(max(counters.WorkingSetSize, counters.PagefileUsage))
        finally:
            kernel32.CloseHandle(hproc)
    except Exception:
        return None
    return None


def _sanitize_signal_output(raw: Any) -> Optional[Dict[str, Any]]:
    """Convert raw strategy output into a plain, JSON-safe dictionary containing only primitive values."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("Strategy evaluate() must return a dict or None.")
    clean: Dict[str, Any] = {}
    for k, v in raw.items():
        ks = str(k)
        if v is None or isinstance(v, (bool, int, float, str)):
            clean[ks] = v
        elif isinstance(v, (np.floating, np.integer)):
            clean[ks] = v.item()
        else:
            clean[ks] = str(v)
    return clean


def _sandbox_worker_main(code_str: str, conn, memory_limit_mb: int) -> None:
    """Isolated multiprocessing ('spawn') worker loop evaluating a validated strategy script."""
    _apply_worker_memory_limit(memory_limit_mb)
    try:
        from backend.app.strategy_lab.indicators import (
            atr,
            ema,
            rsi,
            swing_highs,
            swing_lows,
            detect_fvg,
            detect_liquidity_sweep,
        )

        env: Dict[str, Any] = {
            "__builtins__": SAFE_BUILTINS.copy(),
            "pd": pd,
            "np": np,
            "atr": atr,
            "ema": ema,
            "rsi": rsi,
            "swing_highs": swing_highs,
            "swing_lows": swing_lows,
            "detect_fvg": detect_fvg,
            "detect_liquidity_sweep": detect_liquidity_sweep,
        }
        compiled = compile(code_str, filename="<strategy_sandbox>", mode="exec")
        exec(compiled, env)
        eval_fn = env.get("evaluate")
        if not callable(eval_fn):
            conn.send(("INIT_ERR", "Strategy does not define a callable 'evaluate' function."))
            return
        raw_defaults = env.get("DEFAULT_PARAMS", {})
        defaults = _sanitize_signal_output(raw_defaults) if isinstance(raw_defaults, dict) else {}
        conn.send(("READY", defaults or {}))
    except Exception as exc:
        try:
            conn.send(("INIT_ERR", f"{type(exc).__name__}: {exc}"))
        except Exception:
            pass
        return

    while True:
        try:
            msg = conn.recv()
        except (EOFError, OSError):
            break
        if msg is None:
            break
        try:
            df_in, params_in = msg
            res = eval_fn(df_in, params_in)
            clean_res = _sanitize_signal_output(res)
            conn.send(("OK", clean_res))
        except Exception as exc:
            try:
                conn.send(("ERR", f"{type(exc).__name__}: {exc}"))
            except Exception:
                break


_ACTIVE_SANDBOXES: "weakref.WeakSet[StrategySandbox]" = weakref.WeakSet()
_POOL_LOCK = threading.Lock()
_SANDBOX_POOL: "OrderedDict[str, Tuple[threading.Lock, StrategySandbox]]" = OrderedDict()
_SANDBOX_POOL_MAX = 6


def _cleanup_all_sandboxes() -> None:
    with _POOL_LOCK:
        for _, (_, sb) in list(_SANDBOX_POOL.items()):
            try:
                sb.close()
            except Exception:
                pass
        _SANDBOX_POOL.clear()
    for sb in list(_ACTIVE_SANDBOXES):
        try:
            sb.close()
        except Exception:
            pass


atexit.register(_cleanup_all_sandboxes)


def evaluate_strategy_cached(
    code_str: str,
    df: pd.DataFrame,
    params: Optional[Dict[str, Any]] = None,
    timeout_sec: float = 2.0,
) -> Optional[Dict[str, Any]]:
    """
    Evaluate a strategy using a bounded LRU pool (max 6) of isolated spawn worker processes.
    Prevents spawning dozens of short-lived OpenBLAS workers per minute during live multi-pair scans
    while keeping full process isolation, AST security, memory limits, and hard timeout kill.
    """
    key = hashlib.sha256(code_str.encode("utf-8")).hexdigest()
    evicted: Optional[StrategySandbox] = None
    with _POOL_LOCK:
        entry = _SANDBOX_POOL.get(key)
        if entry is not None:
            _SANDBOX_POOL.move_to_end(key)
            worker_lock, sb = entry
        else:
            sb = StrategySandbox(code_str)
            worker_lock = threading.Lock()
            _SANDBOX_POOL[key] = (worker_lock, sb)
            if len(_SANDBOX_POOL) > _SANDBOX_POOL_MAX:
                _, (_, evicted) = _SANDBOX_POOL.popitem(last=False)

    if evicted is not None:
        try:
            evicted.close()
        except Exception:
            pass

    with worker_lock:
        return sb.evaluate(df, params=params, timeout_sec=timeout_sec)


class StrategySandbox:
    """Executes validated strategy code in an isolated spawn worker process with hard timeout & memory cap."""

    def __init__(self, code_str: str, memory_limit_mb: int = 512):
        is_ok, msg, meta = validate_strategy_ast(code_str)
        if not is_ok:
            raise SecurityViolationError(msg)

        self.code_str = code_str
        self.memory_limit_mb = int(memory_limit_mb)
        self.default_params: Dict[str, Any] = dict((meta or {}).get("default_params") or {})
        self._proc: Optional[multiprocessing.Process] = None
        self._parent_conn = None
        self._ctx = multiprocessing.get_context("spawn")
        _ACTIVE_SANDBOXES.add(self)

    def _ensure_worker(self, startup_timeout: float = 10.0) -> None:
        if self._proc is not None and self._proc.is_alive() and self._parent_conn is not None:
            return
        self._kill_worker()
        parent_conn, child_conn = self._ctx.Pipe(duplex=True)
        proc = self._ctx.Process(
            target=_sandbox_worker_main,
            args=(self.code_str, child_conn, self.memory_limit_mb),
            daemon=True,
        )
        proc.start()
        child_conn.close()
        self._proc = proc
        self._parent_conn = parent_conn

        if not parent_conn.poll(startup_timeout):
            self._kill_worker()
            raise TimeoutError("Sandbox worker failed to initialize within timeout.")
        try:
            status_tag, payload = parent_conn.recv()
        except EOFError:
            self._kill_worker()
            raise RuntimeError("Sandbox worker terminated unexpectedly during initialization.")
        if status_tag == "INIT_ERR":
            self._kill_worker()
            raise ValueError(f"Strategy initialization error: {payload}")
        if status_tag == "READY" and isinstance(payload, dict):
            self.default_params = payload

    def _kill_worker(self) -> None:
        if self._parent_conn is not None:
            try:
                self._parent_conn.close()
            except Exception:
                pass
            self._parent_conn = None
        if self._proc is not None:
            try:
                if self._proc.is_alive():
                    self._proc.kill()
                    self._proc.join(timeout=2.0)
            except Exception:
                pass
            self._proc = None

    def close(self) -> None:
        """Gracefully shut down the isolated worker process."""
        if self._parent_conn is not None and self._proc is not None and self._proc.is_alive():
            try:
                self._parent_conn.send(None)
                self._proc.join(timeout=1.0)
            except Exception:
                pass
        self._kill_worker()
        try:
            _ACTIVE_SANDBOXES.discard(self)
        except Exception:
            pass

    def __enter__(self) -> "StrategySandbox":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def __del__(self):
        try:
            self._kill_worker()
        except Exception:
            pass

    def evaluate(
        self,
        df: pd.DataFrame,
        params: Optional[Dict[str, Any]] = None,
        timeout_sec: float = 2.0,
    ) -> Optional[Dict[str, Any]]:
        """
        Evaluate strategy in an isolated spawn worker process with hard kill on timeout
        and strict signal geometry validation.
        """
        self._ensure_worker()

        merged_params = dict(self.default_params)
        if params:
            merged_params.update(params)

        try:
            self._parent_conn.send((df, merged_params))
        except Exception:
            # Worker may have been closed; respawn once
            self._ensure_worker()
            self._parent_conn.send((df, merged_params))

        # Phase 4.3: Parent-side memory watchdog + hard timeout kill (ensures Windows memory bombs are killed reliably)
        import time as _time
        deadline = _time.monotonic() + float(timeout_sec)
        mem_limit_bytes = int(self.memory_limit_mb) * 1024 * 1024
        ready = False
        while _time.monotonic() < deadline:
            if self._parent_conn.poll(0.02):
                ready = True
                break
            if self._proc is not None and not self._proc.is_alive():
                self._kill_worker()
                raise MemoryError(
                    f"Strategy sandbox worker terminated unexpectedly (exceeded {self.memory_limit_mb}MB memory limit)."
                )
            if sys.platform == "win32" and self._proc is not None and self._proc.pid:
                rss_bytes = _get_windows_process_memory_bytes(self._proc.pid)
                if rss_bytes is not None and rss_bytes > mem_limit_bytes:
                    self._kill_worker()
                    raise MemoryError(
                        f"Strategy sandbox worker killed by Windows memory watchdog "
                        f"({rss_bytes // (1024 * 1024)}MB > {self.memory_limit_mb}MB limit)."
                    )

        if not ready:
            self._kill_worker()
            raise TimeoutError(
                f"Strategy evaluation exceeded execution limit of {timeout_sec}s (worker killed)."
            )

        try:
            status_tag, payload = self._parent_conn.recv()
        except EOFError:
            self._kill_worker()
            raise MemoryError("Strategy sandbox worker terminated unexpectedly (memory limit breach).")

        if status_tag == "ERR":
            logger.error(f"Error during strategy evaluate() call: {payload}")
            if "MemoryError" in str(payload):
                self._kill_worker()
                raise MemoryError(str(payload))
            raise RuntimeError(payload)

        signal = payload
        if signal is not None:
            is_valid, geom_msg = validate_signal_geometry(signal)
            if not is_valid:
                logger.warning(f"Strategy returned invalid signal geometry: {geom_msg}")
                return None

        return signal
