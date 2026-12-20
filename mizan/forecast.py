"""Cashflow baselines, rolling backtests, and empirical scenario simulation."""
from __future__ import annotations

import math
import random
from datetime import date, timedelta
from statistics import mean, median

from .core import ValidationError


def seasonal_prediction(values: list[int]) -> int:
    if not values:
        return 0
    peers = values[-7::-7][:8]
    return round(median(peers)) if peers else round(mean(values[-7:]))


def moving_prediction(values: list[int]) -> int:
    return round(mean(values[-14:])) if values else 0


MODELS = {"weekly_median": seasonal_prediction, "moving_mean": moving_prediction}


def backtest(values: list[int], minimum: int = 28, max_points: int = 90) -> dict:
    start = max(minimum, len(values) - max_points)
    scores = {}
    for name, predictor in MODELS.items():
        errors = []
        actuals = []
        for index in range(start, len(values)):
            prediction = predictor(values[:index])
            actual = values[index]
            errors.append(actual - prediction)
            actuals.append(actual)
        if not errors:
            continue
        mae = mean(abs(error) for error in errors)
        total = sum(abs(value) for value in actuals)
        scores[name] = {
            "points": len(errors),
            "mae_minor": round(mae),
            "rmse_minor": round(math.sqrt(mean(error * error for error in errors))),
            "wape": sum(abs(error) for error in errors) / total if total else None,
            "bias_minor": round(mean(errors)),
        }
    return scores


def quantile(values: list[int], probability: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    index = (len(ordered) - 1) * probability
    lower = math.floor(index)
    upper = math.ceil(index)
    return round(ordered[lower] + (ordered[upper] - ordered[lower]) * (index - lower))


def forecast_cashflow(daily: list[dict], days: int = 30, opening_minor: int = 0, paths: int = 400, seed: int = 42, income_shock: float = 0, expense_shock: float = 0) -> dict:
    if not 1 <= days <= 90 or not 100 <= paths <= 2000:
        raise ValidationError("forecast horizon or simulation count outside supported range")
    if not -1 <= income_shock <= 2 or not -1 <= expense_shock <= 2:
        raise ValidationError("shocks must be between -100% and +200%")
    if len(daily) < 42:
        return {"available": False, "reason": "42 calendar days of history required"}
    incoming = [row["inflow_minor"] for row in daily]
    outgoing = [row["outflow_minor"] for row in daily]
    # Select models on earlier history; report untouched final-period error separately.
    split = len(daily) - max(14, len(daily) // 5)
    validation = {
        "inflow": backtest(incoming[:split]),
        "outflow": backtest(outgoing[:split]),
    }
    def best(scores: dict) -> str:
        return min(scores, key=lambda name: scores[name]["mae_minor"]) if scores else "weekly_median"
    in_name = best(validation["inflow"])
    out_name = best(validation["outflow"])
    in_model = MODELS[in_name]
    out_model = MODELS[out_name]
    residual_pairs = []
    for index in range(max(split, 28), len(daily)):
        residual_pairs.append((incoming[index] - in_model(incoming[:index]), outgoing[index] - out_model(outgoing[:index])))
    if not residual_pairs:
        return {"available": False, "reason": "insufficient backtest residuals"}
    # Forecast non-negative flows separately, then calculate cash balance.
    estimates = []
    previous_in = incoming.copy()
    previous_out = outgoing.copy()
    end = date.fromisoformat(daily[-1]["day"])
    balance = opening_minor + sum(incoming) - sum(outgoing)
    current = balance
    for offset in range(1, days + 1):
        a = max(0, in_model(previous_in))
        b = max(0, out_model(previous_out))
        previous_in.append(a)
        previous_out.append(b)
        shocked_in = round(a * (1 + income_shock))
        shocked_out = round(b * (1 + expense_shock))
        current += shocked_in - shocked_out
        estimates.append({
            "day": (end + timedelta(days=offset)).isoformat(),
            "inflow_minor": shocked_in,
            "outflow_minor": shocked_out,
            "balance_minor": current,
        })
    rng = random.Random(seed)
    balances = [[] for _ in estimates]
    breaches = 0
    ending = []
    for _ in range(paths):
        cash = balance
        breached = cash < 0
        for index, row in enumerate(estimates):
            error_in, error_out = rng.choice(residual_pairs)
            simulated_in = max(0, row["inflow_minor"] + round(error_in * (1 + income_shock)))
            simulated_out = max(0, row["outflow_minor"] + round(error_out * (1 + expense_shock)))
            cash += simulated_in - simulated_out
            balances[index].append(cash)
            breached = breached or cash < 0
        breaches += int(breached)
        ending.append(cash)
    for row, distribution in zip(estimates, balances):
        row["p10_minor"] = quantile(distribution, .1)
        row["p50_minor"] = quantile(distribution, .5)
        row["p90_minor"] = quantile(distribution, .9)
    return {
        "available": True,
        "horizon": days,
        "paths": paths,
        "opening_minor": opening_minor,
        "starting_balance_minor": balance,
        "selected_models": {"inflow": in_name, "outflow": out_name},
        "selection_validation": validation,
        "holdout": {
            "points": len(residual_pairs),
            "inflow_mae_minor": round(mean(abs(pair[0]) for pair in residual_pairs)),
            "outflow_mae_minor": round(mean(abs(pair[1]) for pair in residual_pairs)),
        },
        "income_shock": income_shock,
        "expense_shock": expense_shock,
        "negative_balance_path_share": breaches / paths,
        "ending_p10_minor": quantile(ending, .1),
        "ending_p50_minor": quantile(ending, .5),
        "ending_p90_minor": quantile(ending, .9),
        "forecast": estimates,
        "limitation": "Empirical residual bootstrap assumes historical patterns persist; intervals are uncalibrated, not guarantees. Balances assume supplied opening cash.",
    }
