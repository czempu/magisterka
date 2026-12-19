"""
Narzędzia do wieloplatformowego pomiaru zużycia pamięci procesów (w tym pamięci
natywnej C/C++ alokowanej przez silniki Google OR-Tools CP-SAT oraz SCIP).

W przeciwieństwie do `tracemalloc`, który śledzi wyłącznie stertę Pythona,
poniższe funkcje odczytują rzeczywiste zużycie fizycznej pamięci RAM procesu
(RSS / Working Set oraz Peak RSS / Peak Working Set) bezpośrednio z systemu
operacyjnego:
- Windows: Win32 API `psapi.GetProcessMemoryInfo` (`WorkingSetSize`, `PeakWorkingSetSize`)
- Linux: `/proc/self/status` (`VmRSS`, `VmHWM`) oraz `resource.getrusage` (`ru_maxrss`)
- macOS: `resource.getrusage` (`ru_maxrss`)

Aby uniknąć kontaminacji pomiarów między solverami oraz efektu monotonicznego
wzrostu szczytowego RSS w ramach jednego procesu, każdy pomiar wykonywany jest
w osobnym, izolowanym podprocesie roboczym.
"""

from __future__ import annotations

import argparse
import gc
import json
import os
import subprocess
import sys
import tracemalloc
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

from core.models import ScheduleRequest, ScheduleResponse

BYTES_PER_MB = 1024 * 1024
PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)


@dataclass
class SolverMemoryMetrics:
    """Metryki zużycia pamięci (OS RSS + opcjonalnie sterta Pythona)."""

    baseline_rss_mb: float
    peak_rss_mb: float
    peak_rss_delta_mb: float
    peak_python_heap_mb: Optional[float] = None


def get_process_memory_bytes() -> Tuple[int, int]:
    """
    Zwraca krotkę `(current_rss_bytes, peak_rss_bytes)` dla bieżącego procesu,
    obejmującą zarówno stertę Pythona, jak i pamięć natywną C/C++.
    """
    if sys.platform == "win32":
        import ctypes
        import ctypes.wintypes as wt

        class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
            _fields_ = [
                ("cb", wt.DWORD),
                ("PageFaultCount", wt.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
                ("PrivateUsage", ctypes.c_size_t),
            ]

        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        psapi.GetProcessMemoryInfo.argtypes = [
            wt.HANDLE,
            ctypes.POINTER(PROCESS_MEMORY_COUNTERS_EX),
            wt.DWORD,
        ]
        psapi.GetProcessMemoryInfo.restype = wt.BOOL

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wt.HANDLE

        counters = PROCESS_MEMORY_COUNTERS_EX()
        counters.cb = ctypes.sizeof(counters)
        handle = kernel32.GetCurrentProcess()
        if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            raise ctypes.WinError(ctypes.get_last_error())
        return int(counters.WorkingSetSize), int(counters.PeakWorkingSetSize)

    import resource

    usage = resource.getrusage(resource.RUSAGE_SELF)
    if sys.platform == "darwin":
        # Na macOS ru_maxrss jest w bajtach
        peak_rss = int(usage.ru_maxrss)
        current_rss = peak_rss
    else:
        # Na Linux ru_maxrss jest w KiB
        peak_rss = int(usage.ru_maxrss) * 1024
        current_rss = peak_rss
        try:
            with open("/proc/self/status", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        current_rss = int(line.split()[1]) * 1024
                    elif line.startswith("VmHWM:"):
                        peak_rss = max(peak_rss, int(line.split()[1]) * 1024)
        except OSError:
            pass
    return current_rss, peak_rss


def _run_subprocess_worker(
    request: ScheduleRequest,
    solver_type: str,
    track_python_heap: bool = False,
) -> dict:
    """Uruchamia wyizolowany podproces dla pojedynczego uruchomienia solvera."""
    env = os.environ.copy()
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{PROJECT_ROOT}{os.pathsep}{existing_pythonpath}"
        if existing_pythonpath
        else PROJECT_ROOT
    )

    cmd = [sys.executable, "-m", "core.memory_utils", "--solver", solver_type]
    if track_python_heap:
        cmd.append("--tracemalloc")

    timeout = max(90.0, float(request.time_limit_seconds) * 2.0 + 60.0)
    proc = subprocess.run(
        cmd,
        input=request.model_dump_json(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        cwd=PROJECT_ROOT,
        timeout=timeout,
    )

    if proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout or f"Kod wyjścia: {proc.returncode}").strip()
        raise RuntimeError(f"Błąd procesu pomiarowego ({solver_type}): {err_msg}")

    # Ostatnia niepusta linia stdout zawiera JSON z wynikiem (na wypadek logów solvera)
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        raise RuntimeError(f"Brak wyniku z procesu pomiarowego ({solver_type}).")

    payload = json.loads(lines[-1])
    if "error" in payload:
        raise RuntimeError(payload["error"])
    return payload


def run_solver_isolated(
    request: ScheduleRequest,
    solver_type: str,
    measure_python_heap_separately: bool = False,
) -> Tuple[ScheduleResponse, SolverMemoryMetrics]:
    """
    Uruchamia wybrany solver (`'cp-sat'` lub `'scip'`) w izolowanym podprocesie,
    zwracając wynik harmonogramu oraz rzeczywiste metryki pamięci OS (obejmujące
    pamięć natywną C/C++ oraz stertę Pythona).

    Główny pomiar uruchamiany jest BEZ `tracemalloc`, aby uniknąć narzutu czasowego
    i pamięciowego narzędzia profilującego. Jeśli `measure_python_heap_separately=True`,
    wykonywany jest dodatkowy, osobny przebieg z `tracemalloc` wyłącznie w celu
    zestawienia sterty Pythona z pełnym zużyciem pamięci natywnej OS.
    """
    primary = _run_subprocess_worker(request, solver_type, track_python_heap=False)
    response = ScheduleResponse.model_validate(primary["response"])

    py_heap_mb: Optional[float] = None
    if measure_python_heap_separately:
        tm_run = _run_subprocess_worker(request, solver_type, track_python_heap=True)
        py_heap_mb = tm_run["memory"]["peak_python_heap_mb"]

    mem_data = primary["memory"]
    metrics = SolverMemoryMetrics(
        baseline_rss_mb=mem_data["baseline_rss_mb"],
        peak_rss_mb=mem_data["peak_rss_mb"],
        peak_rss_delta_mb=mem_data["peak_rss_delta_mb"],
        peak_python_heap_mb=py_heap_mb,
    )
    return response, metrics


def _worker_entrypoint() -> None:
    parser = argparse.ArgumentParser(description="Izolowany worker pomiaru pamięci solvera.")
    parser.add_argument("--solver", choices=["cp-sat", "scip"], required=True)
    parser.add_argument("--tracemalloc", action="store_true")
    args = parser.parse_args()

    try:
        raw_input = sys.stdin.read()
        request = ScheduleRequest.model_validate_json(raw_input)

        # Importujemy WYŁĄCZNIE mierzony solver, aby nie zanieczyszczać baseline RSS
        if args.solver == "cp-sat":
            from solvers.cp_solver import solve_with_cpsat as solve_fn
        else:
            from solvers.scip_solver import solve_with_scip as solve_fn

        gc.collect()
        baseline_rss_bytes, baseline_peak_bytes = get_process_memory_bytes()

        peak_python_heap_bytes: Optional[int] = None
        if args.tracemalloc:
            tracemalloc.start()

        try:
            response = solve_fn(request)
            if args.tracemalloc:
                _, peak_python_heap_bytes = tracemalloc.get_traced_memory()
        finally:
            if args.tracemalloc:
                tracemalloc.stop()

        _, peak_rss_bytes = get_process_memory_bytes()
        if peak_rss_bytes > baseline_peak_bytes:
            delta_rss_bytes = max(0, peak_rss_bytes - baseline_rss_bytes)
        else:
            delta_rss_bytes = 0

        output = {
            "response": response.model_dump(mode="json"),
            "memory": {
                "baseline_rss_mb": round(baseline_rss_bytes / BYTES_PER_MB, 2),
                "peak_rss_mb": round(peak_rss_bytes / BYTES_PER_MB, 2),
                "peak_rss_delta_mb": round(delta_rss_bytes / BYTES_PER_MB, 2),
                "peak_python_heap_mb": (
                    round(peak_python_heap_bytes / BYTES_PER_MB, 2)
                    if peak_python_heap_bytes is not None
                    else None
                ),
            },
        }
        print(json.dumps(output, ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))


if __name__ == "__main__":
    _worker_entrypoint()
