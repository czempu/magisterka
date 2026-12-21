"""
Niezależny walidator harmonogramów pracy i ewaluator funkcji celu.

Służy do niezależnej weryfikacji rozwiązań zwracanych przez oba solvery
(Google OR-Tools CP-SAT oraz PySCIPOpt / SCIP) pod kątem wszystkich twardych
ograniczeń Kodeksu Pracy, obsady, kwalifikacji oraz zgodności wartości funkcji celu.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from core.calendar_utils import CalendarContext
from core.models import ScheduleRequest, ScheduleResponse
from core.shift_rules import (
    BACKWARD_ROTATION_PENALTY_WEIGHT,
    FAIRNESS_NIGHT_BALANCE_WEIGHT,
    HOLIDAY_SUNDAY_PENALTY_WEIGHT,
    calculate_forbidden_transitions,
    get_night_shift_ids,
)


def _build_calendar_and_norm(
    request: ScheduleRequest,
) -> Tuple[Optional[CalendarContext], int]:
    shifts = request.shifts
    base_hours = shifts[0].duration_hours if shifts else 8
    cal_ctx = None
    base_norm_hours = request.max_work_hours

    if request.start_date and request.end_date:
        cal_ctx = CalendarContext(
            start_date=request.start_date,
            end_date=request.end_date,
            custom_holidays=request.custom_holidays,
            closed_days=request.closed_days,
            shift_hours=base_hours,
        )
        if request.auto_calculate_work_norm and base_norm_hours is None:
            base_norm_hours = cal_ctx.calculate_kp_work_norm_hours()

    if base_norm_hours is None:
        base_norm_hours = int((request.num_days / 7) * 40)

    return cal_ctx, base_norm_hours


def _parse_schedule_grid(
    request: ScheduleRequest,
    response: ScheduleResponse,
    violations: List[str],
) -> Dict[Tuple[int, int], int]:
    """Parsuje słownik `emp_{e}_day_{d} -> shift_id` i weryfikuje poprawność kluczy."""
    grid: Dict[Tuple[int, int], int] = {}
    valid_shift_ids = {s.id for s in request.shifts}

    for key, shift_id in response.schedule.items():
        parts = key.split("_")
        if len(parts) != 4 or parts[0] != "emp" or parts[2] != "day":
            violations.append(f"Niepoprawny format klucza harmonogramu: '{key}'")
            continue
        try:
            e = int(parts[1])
            d = int(parts[3])
        except ValueError:
            violations.append(f"Niepoprawne indeksy w kluczu harmonogramu: '{key}'")
            continue

        if not (0 <= e < request.num_employees):
            violations.append(f"Indeks pracownika poza zakresem w '{key}' (max {request.num_employees - 1})")
            continue
        if not (0 <= d < request.num_days):
            violations.append(f"Indeks dnia poza zakresem w '{key}' (max {request.num_days - 1})")
            continue
        if shift_id not in valid_shift_ids:
            violations.append(f"Nieznane ID zmiany {shift_id} dla '{key}'")
            continue

        grid[(e, d)] = shift_id

    return grid


def validate_schedule(request: ScheduleRequest, response: ScheduleResponse) -> List[str]:
    """
    Weryfikuje wszystkie twarde ograniczenia problemu dla zwróconego harmonogramu.
    Zwraca listę wykrytych naruszeń (pusta lista oznacza w pełni poprawne rozwiązanie).
    """
    violations: List[str] = []

    if response.status not in ("OPTIMAL", "FEASIBLE"):
        violations.append(f"Niepoprawny status rozwiązania do walidacji: {response.status}")
        return violations

    shifts = request.shifts
    num_shifts = len(shifts)
    shift_duration = {s.id: s.duration_hours for s in shifts}
    cal_ctx, base_norm_hours = _build_calendar_and_norm(request)
    grid = _parse_schedule_grid(request, response, violations)

    # 1. Zapotrzebowanie (Demand) oraz Dni Zamknięte
    for d in range(request.num_days):
        is_closed = cal_ctx.is_closed(d) if cal_ctx else False
        for s in range(num_shifts):
            assigned_count = sum(
                1 for e in range(request.num_employees) if grid.get((e, d)) == s
            )
            expected = 0 if is_closed else request.demand.get(f"d{d}_s{s}", 1)
            if assigned_count != expected:
                violations.append(
                    f"Niezgodna obsada (dzień {d}, zmiana {s}): przypisano {assigned_count}, wymagano {expected}"
                )

    # 2. Dynamiczny odpoczynek dobowy 11h (Art. 132 KP)
    forbidden = set(calculate_forbidden_transitions(shifts, min_rest_hours=11))
    for e in range(request.num_employees):
        for d in range(request.num_days - 1):
            s1 = grid.get((e, d))
            s2 = grid.get((e, d + 1))
            if s1 is not None and s2 is not None and (s1, s2) in forbidden:
                violations.append(
                    f"Naruszenie 11h odpoczynku (Art. 132 KP): pracownik {e}, dzień {d}->{d + 1}, przejście s{s1}->s{s2}"
                )

    # 3. Odpoczynek tygodniowy 35h (Art. 133 KP) - okno 7-dniowe
    if request.num_days >= 7:
        for e in range(request.num_employees):
            for start_d in range(request.num_days - 6):
                worked = sum(1 for k in range(7) if (e, start_d + k) in grid)
                if worked > request.max_consecutive_days:
                    violations.append(
                        f"Naruszenie odpoczynku tygodniowego (Art. 133 KP): pracownik {e}, okno d{start_d}-d{start_d + 6}, dni pracy={worked} > {request.max_consecutive_days}"
                    )

    # 4. Co 4. niedziela wolna (Art. 151.10 KP)
    if request.require_sunday_rest_every_4_weeks and cal_ctx:
        sunday_indices = [d for d in range(cal_ctx.num_days) if cal_ctx.is_sunday(d)]
        if len(sunday_indices) >= 4:
            for e in range(request.num_employees):
                for w in range(len(sunday_indices) - 3):
                    four_sundays = [sunday_indices[w + k] for k in range(4)]
                    worked_sundays = sum(1 for sun_d in four_sundays if (e, sun_d) in grid)
                    if worked_sundays > 3:
                        violations.append(
                            f"Naruszenie Art. 151.10 KP (co 4. niedziela wolna): pracownik {e}, niedziele {four_sundays}"
                        )

    # 5. Kwalifikacje / stanowiska (Multi-Skill Demand)
    if request.skill_demand:
        for d in range(request.num_days):
            is_closed = cal_ctx.is_closed(d) if cal_ctx else False
            if not is_closed:
                for s in range(num_shifts):
                    for key, min_count in request.skill_demand.items():
                        match = False
                        skill_name = None
                        prefix_d_s = f"d{d}_s{s}_k_"
                        prefix_s = f"s{s}_k_"

                        if key.startswith(prefix_d_s):
                            skill_name = key[len(prefix_d_s):]
                            match = True
                        elif key.startswith(prefix_s) and not any(
                            k.startswith(prefix_d_s) for k in request.skill_demand
                        ):
                            skill_name = key[len(prefix_s):]
                            match = True
                        elif key.startswith("k_") and not any(
                            k.startswith(prefix_s) or k.startswith(prefix_d_s)
                            for k in request.skill_demand
                        ):
                            skill_name = key[2:]
                            match = True

                        if match and skill_name:
                            skilled_assigned = sum(
                                1
                                for e_idx, emp in enumerate(request.employees)
                                if skill_name in emp.skills and grid.get((e_idx, d)) == s
                            )
                            if skilled_assigned < min_count:
                                violations.append(
                                    f"Brak kwalifikacji '{skill_name}' (dzień {d}, zmiana {s}): przypisano {skilled_assigned} < {min_count}"
                                )

    # 6. Profile pracowników: FTE, urlopy, zakazy zmian oraz spójność assigned_hours
    for e_idx, emp in enumerate(request.employees):
        emp_max_hours = int(base_norm_hours * emp.contract_fte)
        total_hours = sum(
            shift_duration[grid[(e_idx, d)]]
            for d in range(request.num_days)
            if (e_idx, d) in grid
        )
        if total_hours > emp_max_hours:
            violations.append(
                f"Przekroczenie normy godzin (FTE={emp.contract_fte}): pracownik {e_idx}, {total_hours}h > {emp_max_hours}h"
            )

        reported_hours = response.assigned_hours.get(f"emp_{e_idx}")
        if reported_hours != total_hours:
            violations.append(
                f"Niespójne assigned_hours dla emp_{e_idx}: raportowane {reported_hours}h != wyliczone {total_hours}h"
            )

        if cal_ctx and emp.vacation_days:
            for vac_date in emp.vacation_days:
                if vac_date in cal_ctx.dates:
                    d_idx = cal_ctx.dates.index(vac_date)
                    if (e_idx, d_idx) in grid:
                        violations.append(
                            f"Praca w dniu zatwierdzonego urlopu ({vac_date}): pracownik {e_idx}"
                        )

        for dis_s in emp.disallowed_shift_ids:
            for d in range(request.num_days):
                if grid.get((e_idx, d)) == dis_s:
                    violations.append(
                        f"Naruszenie zakazu zmiany s{dis_s} (Art. 178 KP): pracownik {e_idx}, dzień {d}"
                    )

    return violations


def compute_objective_value(request: ScheduleRequest, response: ScheduleResponse) -> float:
    """
    Niezależnie wylicza dokładną wartość funkcji celu dla wygenerowanego harmonogramu
    (zgodnie z modelem matematycznym obu solverów).
    """
    shifts = request.shifts
    num_shifts = len(shifts)
    cal_ctx, _ = _build_calendar_and_norm(request)
    dummy_violations: List[str] = []
    grid = _parse_schedule_grid(request, response, dummy_violations)

    total = 0.0

    # 1. Kary z traditional shift_penalties
    for key, penalty in request.shift_penalties.items():
        parts = key.split("_")
        if len(parts) == 3:
            e = int(parts[0][1:])
            d = int(parts[1][1:])
            s = int(parts[2][1:])
            if grid.get((e, d)) == s:
                total += penalty

    # 2. Preferencje z profili pracowników
    for e_idx, emp in enumerate(request.employees):
        for pref in emp.preferences:
            target_d = None
            if pref.day_index is not None and 0 <= pref.day_index < request.num_days:
                target_d = pref.day_index
            elif cal_ctx and pref.pref_date and pref.pref_date in cal_ctx.dates:
                target_d = cal_ctx.dates.index(pref.pref_date)

            if target_d is not None:
                assigned_s = grid.get((e_idx, target_d))
                if pref.want_free_day:
                    if assigned_s is not None:
                        total += pref.weight
                elif pref.preferred_shift_id is not None:
                    if assigned_s is not None and assigned_s != pref.preferred_shift_id:
                        total += pref.weight

    # 3. Sprawiedliwy podział nocek
    night_shift_ids = get_night_shift_ids(shifts)
    if request.fairness_balance_nights and night_shift_ids:
        eligible_night_emps = [
            e_idx
            for e_idx, emp in enumerate(request.employees)
            if any(ns not in emp.disallowed_shift_ids for ns in night_shift_ids)
        ]
        if len(eligible_night_emps) >= 2:
            night_counts = [
                sum(
                    1
                    for d in range(request.num_days)
                    if grid.get((e_idx, d)) in night_shift_ids
                )
                for e_idx in eligible_night_emps
            ]
            total += FAIRNESS_NIGHT_BALANCE_WEIGHT * (max(night_counts) - min(night_counts))

    # 4. Ergonomia rotacji zmian (kary za rotację wsteczną)
    if request.enforce_forward_rotation:
        for e in range(request.num_employees):
            for d in range(request.num_days - 1):
                s1 = grid.get((e, d))
                s2 = grid.get((e, d + 1))
                if s1 is not None and s2 is not None:
                    if shifts[s2].start_hour < shifts[s1].start_hour:
                        total += BACKWARD_ROTATION_PENALTY_WEIGHT

    # 5. Praca w święta i niedziele
    if cal_ctx:
        for e in range(request.num_employees):
            for d in range(request.num_days):
                if (e, d) in grid and (cal_ctx.is_holiday(d) or cal_ctx.is_sunday(d)):
                    total += HOLIDAY_SUNDAY_PENALTY_WEIGHT

    return float(total)
