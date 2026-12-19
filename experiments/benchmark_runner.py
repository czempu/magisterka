import os
import csv
import json
from typing import List, Dict
import logging

from core.memory_utils import run_solver_isolated, SolverMemoryMetrics
from experiments.generator import generate_benchmark_suite

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("benchmark")


def run_benchmarks(measure_python_heap: bool = True) -> List[Dict]:
    suite = generate_benchmark_suite()
    results = []

    os.makedirs("experiments/results", exist_ok=True)
    csv_path = "experiments/results/benchmark_results.csv"
    json_path = "experiments/results/benchmark_results.json"

    logger.info("=============================================================================================================")
    logger.info("   ROZPOCZĘCIE SERII POMIAROWEJ (CP-SAT vs SCIP MILP) — POMIAR PAMIĘCI NATYWNEJ OS (PEAK RSS) + PYTHON HEAP")
    logger.info("=============================================================================================================")
    logger.info(
        f"{'Instancja':<20} | {'Kat.':<6} | {'Zmienne':<7} | {'Solver':<7} | {'Status':<9} | "
        f"{'Czas [s]':<8} | {'Peak RSS [MB]':<13} | {'Delta RSS [MB]':<14} | {'Py Heap [MB]':<12} | {'Obj Value'}"
    )
    logger.info("-" * 126)

    for item in suite:
        name = item["id"]
        category = item["category"]
        req = item["request"]
        num_variables = req.num_employees * req.num_days * req.num_shifts

        for solver_type in ["cp-sat", "scip"]:
            try:
                sol_res, mem_metrics = run_solver_isolated(
                    req,
                    solver_type=solver_type,
                    measure_python_heap_separately=measure_python_heap,
                )
            except Exception as e:
                mem_metrics = SolverMemoryMetrics(
                    baseline_rss_mb=0.0,
                    peak_rss_mb=0.0,
                    peak_rss_delta_mb=0.0,
                    peak_python_heap_mb=0.0 if measure_python_heap else None,
                )
                sol_res = type(
                    "Obj",
                    (),
                    {
                        "solver_name": solver_type.upper(),
                        "status": f"ERROR: {str(e)[:15]}",
                        "solve_time_seconds": -1.0,
                        "objective_value": None,
                    },
                )

            record = {
                "instance_id": name,
                "category": category,
                "num_employees": req.num_employees,
                "num_days": req.num_days,
                "num_shifts": req.num_shifts,
                "num_variables": num_variables,
                "solver": sol_res.solver_name,
                "status": sol_res.status,
                "solve_time_seconds": round(sol_res.solve_time_seconds, 4),
                # Główna metryka pamięci: całkowity szczytowy RAM procesu (OS Peak RSS: Python + pamięć natywna C++)
                "peak_memory_mb": round(mem_metrics.peak_rss_mb, 2),
                "baseline_rss_mb": round(mem_metrics.baseline_rss_mb, 2),
                "peak_rss_delta_mb": round(mem_metrics.peak_rss_delta_mb, 2),
                "peak_python_heap_mb": (
                    round(mem_metrics.peak_python_heap_mb, 2)
                    if mem_metrics.peak_python_heap_mb is not None
                    else None
                ),
                "objective_value": sol_res.objective_value,
            }
            results.append(record)

            obj_str = f"{sol_res.objective_value:.1f}" if sol_res.objective_value is not None else "N/A"
            py_heap_str = (
                f"{mem_metrics.peak_python_heap_mb:<12.2f}"
                if mem_metrics.peak_python_heap_mb is not None
                else f"{'N/A':<12}"
            )
            logger.info(
                f"{name:<20} | {category:<6} | {num_variables:<7} | {sol_res.solver_name:<7} | "
                f"{sol_res.status:<9} | {sol_res.solve_time_seconds:<8.4f} | "
                f"{mem_metrics.peak_rss_mb:<13.2f} | {mem_metrics.peak_rss_delta_mb:<14.2f} | "
                f"{py_heap_str} | {obj_str}"
            )

    # Zapis do CSV
    keys = results[0].keys()
    with open(csv_path, mode="w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=keys)
        writer.writeheader()
        writer.writerows(results)

    # Zapis do JSON
    with open(json_path, mode="w", encoding="utf-8") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)

    logger.info("-" * 126)
    logger.info(f"Pomiary zapisane w:\n - {csv_path}\n - {json_path}")
    return results


if __name__ == "__main__":
    run_benchmarks()
