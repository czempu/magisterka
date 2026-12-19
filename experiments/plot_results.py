import os
import json
import matplotlib.pyplot as plt
import numpy as np


def generate_charts():
    json_path = "experiments/results/benchmark_results.json"
    if not os.path.exists(json_path):
        print(f"Brak pliku wyników {json_path}. Najpierw uruchom benchmark_runner.py")
        return

    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    os.makedirs("experiments/figures", exist_ok=True)

    # Grupowanie danych per instancja i solver
    instances = []
    seen = set()
    for row in data:
        if row["instance_id"] not in seen:
            instances.append(row["instance_id"])
            seen.add(row["instance_id"])

    cp_times = []
    scip_times = []
    cp_peak_rss = []
    scip_peak_rss = []
    cp_delta_rss = []
    scip_delta_rss = []
    cp_py_heap = []
    scip_py_heap = []
    cp_objs = []
    scip_objs = []

    for inst in instances:
        cp_row = next((r for r in data if r["instance_id"] == inst and r["solver"] == "CP-SAT"), None)
        scip_row = next((r for r in data if r["instance_id"] == inst and r["solver"] == "SCIP"), None)

        cp_times.append(cp_row["solve_time_seconds"] if cp_row else 0)
        scip_times.append(scip_row["solve_time_seconds"] if scip_row else 0)

        cp_peak_rss.append(cp_row["peak_memory_mb"] if cp_row else 0)
        scip_peak_rss.append(scip_row["peak_memory_mb"] if scip_row else 0)

        cp_delta_rss.append(cp_row.get("peak_rss_delta_mb", cp_row["peak_memory_mb"]) if cp_row else 0)
        scip_delta_rss.append(scip_row.get("peak_rss_delta_mb", scip_row["peak_memory_mb"]) if scip_row else 0)

        cp_py_heap.append(cp_row.get("peak_python_heap_mb") or 0 if cp_row else 0)
        scip_py_heap.append(scip_row.get("peak_python_heap_mb") or 0 if scip_row else 0)

        cp_objs.append(cp_row["objective_value"] if cp_row and cp_row["objective_value"] is not None else 0)
        scip_objs.append(scip_row["objective_value"] if scip_row and scip_row["objective_value"] is not None else 0)

    x = np.arange(len(instances))
    width = 0.35

    # 1. WYKRES: Czas obliczeń (Solve Time) - skala logarytmiczna
    plt.figure(figsize=(10, 6))
    plt.bar(x - width / 2, cp_times, width, label="CP-SAT (Google OR-Tools)", color="#1f77b4")
    plt.bar(x + width / 2, scip_times, width, label="SCIP (PySCIPOpt MILP)", color="#ff7f0e")
    plt.yscale("log")
    plt.ylabel("Czas rozwiązywania [s] (skala log)")
    plt.title("Porównanie czasu rozwiązywania problemu harmonogramowania (CP-SAT vs SCIP)")
    plt.xticks(x, instances, rotation=25, ha="right")
    plt.legend()
    plt.grid(True, which="both", ls="--", alpha=0.5)
    plt.tight_layout()
    plt.savefig("experiments/figures/solve_time_comparison.png", dpi=300)
    plt.close()

    # 2. WYKRES: Zużycie pamięci RAM (OS Peak RSS oraz Delta RSS: Python + pamięć natywna C++)
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(15, 6))

    ax1.bar(x - width / 2, cp_peak_rss, width, label="CP-SAT (OS Peak RSS)", color="#2ca02c")
    ax1.bar(x + width / 2, scip_peak_rss, width, label="SCIP (OS Peak RSS)", color="#d62728")
    ax1.set_ylabel("Całkowity szczytowy RAM procesu [MB]")
    ax1.set_title("Całkowite zużycie RAM (OS Peak RSS: Python + C++)")
    ax1.set_xticks(x)
    ax1.set_xticklabels(instances, rotation=25, ha="right")
    ax1.legend()
    ax1.grid(True, ls="--", alpha=0.5)

    ax2.bar(x - width / 2, cp_delta_rss, width, label="CP-SAT (Delta Peak RSS)", color="#1f77b4")
    ax2.bar(x + width / 2, scip_delta_rss, width, label="SCIP (Delta Peak RSS)", color="#ff7f0e")
    ax2.set_ylabel("Przyrost netto szczytowego RAM [MB]")
    ax2.set_title("Przyrost pamięci podczas optymalizacji (Delta RSS: Python + C++)")
    ax2.set_xticks(x)
    ax2.set_xticklabels(instances, rotation=25, ha="right")
    ax2.legend()
    ax2.grid(True, ls="--", alpha=0.5)

    fig.suptitle("Porównanie zapotrzebowania na pamięć RAM z uwzględnieniem pamięci natywnej C++ (CP-SAT vs SCIP)", fontsize=12)
    plt.tight_layout()
    plt.savefig("experiments/figures/memory_usage_comparison.png", dpi=300)
    plt.close()

    # 3. WYKRES: Pamięć natywna OS (Delta RSS) vs sterta Pythona (tracemalloc) - skala logarytmiczna
    if any(v > 0 for v in cp_py_heap + scip_py_heap):
        plt.figure(figsize=(11, 6))
        w4 = 0.2
        plt.bar(x - 1.5 * w4, cp_delta_rss, w4, label="CP-SAT: OS Delta RSS (Python + C++)", color="#1f77b4")
        plt.bar(x - 0.5 * w4, cp_py_heap, w4, label="CP-SAT: tracemalloc (tylko Python)", color="#aec7e8")
        plt.bar(x + 0.5 * w4, scip_delta_rss, w4, label="SCIP: OS Delta RSS (Python + C++)", color="#ff7f0e")
        plt.bar(x + 1.5 * w4, scip_py_heap, w4, label="SCIP: tracemalloc (tylko Python)", color="#ffbb78")
        plt.yscale("log")
        plt.ylabel("Szczytowe zużycie pamięci [MB] (skala log)")
        plt.title("Porównanie pomiaru pamięci: pamięć natywna C++ + Python (OS RSS) vs sterta Pythona (tracemalloc)")
        plt.xticks(x, instances, rotation=25, ha="right")
        plt.legend()
        plt.grid(True, which="both", ls="--", alpha=0.5)
        plt.tight_layout()
        plt.savefig("experiments/figures/memory_native_vs_python.png", dpi=300)
        plt.close()

    # 4. WYKRES: Wartość funkcji celu (Naruszenia preferencji)
    plt.figure(figsize=(10, 6))
    plt.plot(instances, cp_objs, marker="o", linewidth=2, label="CP-SAT (Obj Value)", color="#1f77b4")
    plt.plot(instances, scip_objs, marker="s", linewidth=2, linestyle="--", label="SCIP (Obj Value)", color="#ff7f0e")
    plt.ylabel("Wartość funkcji celu (Suma kar za preferencje)")
    plt.title("Jakość znalezionych rozwiązań w funkcji wielkości instancji")
    plt.xticks(rotation=25, ha="right")
    plt.legend()
    plt.grid(True, ls="--", alpha=0.5)
    plt.tight_layout()
    plt.savefig("experiments/figures/objective_value_comparison.png", dpi=300)
    plt.close()

    print("Wykresy zostały pomyślnie wygenerowane w 'experiments/figures/':")
    print(" - solve_time_comparison.png")
    print(" - memory_usage_comparison.png")
    if any(v > 0 for v in cp_py_heap + scip_py_heap):
        print(" - memory_native_vs_python.png")
    print(" - objective_value_comparison.png")


if __name__ == "__main__":
    generate_charts()
