"""
Niezależne testy regresyjne i walidacyjne obu solverów (CP-SAT vs SCIP).

Sprawdzają:
1. Poprawność obsługi `num_shifts` i domyślnych definicji zmian w ScheduleRequest.
2. Działanie `fairness_balance_nights` (w tym wykluczanie pracowników z zakazem nocek).
3. Spełnienie wszystkich twardych reguł Kodeksu Pracy i kwalifikacji przez oba solvery.
4. Zgodność raportowanej funkcji celu z niezależnym ewaluatorem oraz równość
   optymalnych wartości funkcji celu między CP-SAT a SCIP.
"""

from datetime import date

from core.models import EmployeePreference, EmployeeProfile, ScheduleRequest
from core.shift_rules import get_twelve_hour_shift_system
from core.validator import compute_objective_value, validate_schedule
from experiments.generator import generate_benchmark_suite
from solvers.cp_solver import solve_with_cpsat
from solvers.scip_solver import solve_with_scip


def _assert_both_solvers_valid_and_equal(req: ScheduleRequest, label: str) -> None:
    cp_res = solve_with_cpsat(req)
    scip_res = solve_with_scip(req)

    assert cp_res.status in ("OPTIMAL", "FEASIBLE"), f"[{label}] CP-SAT status={cp_res.status}"
    assert scip_res.status in ("OPTIMAL", "FEASIBLE"), f"[{label}] SCIP status={scip_res.status}"

    cp_violations = validate_schedule(req, cp_res)
    scip_violations = validate_schedule(req, scip_res)
    assert not cp_violations, f"[{label}] Naruszenia CP-SAT:\n" + "\n".join(cp_violations)
    assert not scip_violations, f"[{label}] Naruszenia SCIP:\n" + "\n".join(scip_violations)

    cp_eval = compute_objective_value(req, cp_res)
    scip_eval = compute_objective_value(req, scip_res)

    assert cp_res.objective_value is not None and abs(cp_res.objective_value - cp_eval) < 1e-5, (
        f"[{label}] Rozbieżność obj CP-SAT: solver={cp_res.objective_value} vs eval={cp_eval}"
    )
    assert scip_res.objective_value is not None and abs(scip_res.objective_value - scip_eval) < 1e-5, (
        f"[{label}] Rozbieżność obj SCIP: solver={scip_res.objective_value} vs eval={scip_eval}"
    )

    if cp_res.status == "OPTIMAL" and scip_res.status == "OPTIMAL":
        assert abs(cp_res.objective_value - scip_res.objective_value) < 1e-5, (
            f"[{label}] Różne optima: CP-SAT={cp_res.objective_value} vs SCIP={scip_res.objective_value}"
        )

    print(
        f"[OK] {label}: CP-SAT=({cp_res.status}, obj={cp_res.objective_value}, {cp_res.solve_time_seconds:.4f}s) | "
        f"SCIP=({scip_res.status}, obj={scip_res.objective_value}, {scip_res.solve_time_seconds:.4f}s)"
    )


def test_num_shifts_handling() -> None:
    req_2x8 = ScheduleRequest(num_employees=5, num_days=7, num_shifts=2, shift_hours=8)
    assert req_2x8.num_shifts == 2 and len(req_2x8.shifts) == 2
    assert [s.duration_hours for s in req_2x8.shifts] == [8, 8]

    req_2x12 = ScheduleRequest(num_employees=5, num_days=7, num_shifts=2, shift_hours=12)
    assert req_2x12.num_shifts == 2 and len(req_2x12.shifts) == 2
    assert [s.duration_hours for s in req_2x12.shifts] == [12, 12]

    req_default = ScheduleRequest(num_employees=5, num_days=7)
    assert req_default.num_shifts == 3 and len(req_default.shifts) == 3

    req_explicit = ScheduleRequest(num_employees=6, num_days=7, shifts=get_twelve_hour_shift_system())
    assert req_explicit.num_shifts == 2 and len(req_explicit.shifts) == 2

    suite = generate_benchmark_suite()
    small1 = suite[0]["request"]
    assert small1.num_shifts == 2 and len(small1.shifts) == 2
    assert small1.num_employees * small1.num_days * small1.num_shifts == 70
    print("[OK] test_num_shifts_handling (Small-1 ma teraz 70 zmiennych: 5x7x2)")


def test_fairness_balance_nights() -> None:
    # 7 pracowników, 10 dni, 3 zmiany; pracownik 0 ma zakaz nocek -> 6 uprawnionych do 10 nocek (rozkład 2/1 -> różnica 1)
    employees = [
        EmployeeProfile(id=0, name="Bez Nocek", contract_fte=1.0, disallowed_shift_ids=[2]),
        *[EmployeeProfile(id=i, name=f"Prac_{i}", contract_fte=1.0) for i in range(1, 7)],
    ]
    demand = {f"d{d}_s{s}": 1 for d in range(10) for s in range(3)}
    req = ScheduleRequest(
        employees=employees,
        num_days=10,
        demand=demand,
        max_work_hours=64,
        max_consecutive_days=5,
        fairness_balance_nights=True,
        time_limit_seconds=15.0,
    )
    _assert_both_solvers_valid_and_equal(req, "fairness_balance_nights (10 nocek / 6 uprawnionych)")

    # Dodatkowa asercja rozstępu nocek dla obu solverów
    for solver_fn in (solve_with_cpsat, solve_with_scip):
        res = solver_fn(req)
        emp0_nights = sum(1 for d in range(10) if res.schedule.get(f"emp_0_day_{d}") == 2)
        assert emp0_nights == 0, f"{res.solver_name}: pracownik z zakazem dostał nocki!"
        eligible_counts = [
            sum(1 for d in range(10) if res.schedule.get(f"emp_{e}_day_{d}") == 2)
            for e in range(1, 7)
        ]
        assert max(eligible_counts) - min(eligible_counts) == 1, (
            f"{res.solver_name}: nierówny podział nocek {eligible_counts}"
        )


def test_full_labour_code_and_skills() -> None:
    # Listopad 2026: 1.11 zamknięte, 11.11 święto, 4 niedziele w 28 dniach (art. 151.10 KP)
    start_date = date(2026, 11, 1)
    end_date = date(2026, 11, 28)
    employees = [
        EmployeeProfile(id=0, name="Kierownik 1", contract_fte=1.0, skills=["kierownik", "pierwsza_pomoc"], disallowed_shift_ids=[2]),
        EmployeeProfile(id=1, name="Kierownik 2", contract_fte=1.0, skills=["kierownik"]),
        EmployeeProfile(id=2, name="Ratownik 1", contract_fte=1.0, skills=["pierwsza_pomoc"], vacation_days=[date(2026, 11, 5), date(2026, 11, 6)]),
        EmployeeProfile(id=3, name="Ratownik 2", contract_fte=0.75, skills=["pierwsza_pomoc", "kierownik"]),
        EmployeeProfile(id=4, name="Pół etatu", contract_fte=0.5, preferences=[EmployeePreference(pref_date=date(2026, 11, 13), want_free_day=True, weight=10)]),
        EmployeeProfile(id=5, name="Prac 5", contract_fte=1.0, skills=["pierwsza_pomoc"], preferences=[EmployeePreference(pref_date=date(2026, 11, 10), preferred_shift_id=0, weight=8)]),
        EmployeeProfile(id=6, name="Prac 6", contract_fte=1.0, skills=["kierownik"]),
        EmployeeProfile(id=7, name="Prac 7", contract_fte=1.0),
        EmployeeProfile(id=8, name="Prac 8", contract_fte=1.0, skills=["pierwsza_pomoc"]),
        EmployeeProfile(id=9, name="Prac 9", contract_fte=1.0),
    ]
    demand = {f"d{d}_s{s}": 1 for d in range(28) for s in range(3)}
    req = ScheduleRequest(
        employees=employees,
        start_date=start_date,
        end_date=end_date,
        closed_days=[date(2026, 11, 1)],
        auto_calculate_work_norm=True,
        demand=demand,
        skill_demand={"s0_k_kierownik": 1, "s2_k_pierwsza_pomoc": 1},
        max_consecutive_days=5,
        require_sunday_rest_every_4_weeks=True,
        enforce_forward_rotation=True,
        fairness_balance_nights=True,
        time_limit_seconds=30.0,
    )
    _assert_both_solvers_valid_and_equal(req, "full_labour_code_and_skills (28d, KP+skills+rotation+fairness)")


def test_12h_shift_system_validation() -> None:
    start_date = date(2026, 10, 1)
    end_date = date(2026, 10, 28)
    demand = {f"d{d}_s{s}": 1 for d in range(28) for s in range(2)}
    req = ScheduleRequest(
        num_employees=6,
        start_date=start_date,
        end_date=end_date,
        shifts=get_twelve_hour_shift_system(),
        max_work_hours=120,
        max_consecutive_days=3,
        require_sunday_rest_every_4_weeks=True,
        enforce_forward_rotation=True,
        fairness_balance_nights=True,
        demand=demand,
        time_limit_seconds=20.0,
    )
    _assert_both_solvers_valid_and_equal(req, "12h_shift_system (2x12h, 28d)")


def test_benchmark_suite_validation() -> None:
    suite = generate_benchmark_suite()
    for item in suite:
        _assert_both_solvers_valid_and_equal(item["request"], f"benchmark:{item['id']}")


def run_all() -> None:
    print("==================================================================")
    print("   NIEZALEŻNA WALIDACJA SOLVERÓW (CP-SAT vs SCIP)")
    print("==================================================================")
    test_num_shifts_handling()
    test_fairness_balance_nights()
    test_12h_shift_system_validation()
    test_full_labour_code_and_skills()
    test_benchmark_suite_validation()
    print("==================================================================")
    print("   [OK] WSZYSTKIE TESTY WALIDACYJNE I REGRESYJNE ZALICZONE!")
    print("==================================================================")


if __name__ == "__main__":
    run_all()
