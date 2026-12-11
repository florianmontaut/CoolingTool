"""Régime transitoire : capacités, pas d'Euler implicite, retour au régime permanent."""
import dataclasses
import math
import pathlib

import numpy as np
import pytest

from model import library
from model.heatsink import Heatsink
from model.simulation import (FORCED, NATURAL, Conditions, Source, Transient,
                              layer_capacity, make_grid, simulate)
from model.solver import Grid, Operator, solve
from reference_solver import solve as reference_solve

LIBRARY = pathlib.Path(__file__).resolve().parent.parent / "library"
W, L, T, K, H = 0.200, 0.300, 0.010, 200.0, 150.0
AMBIENT = 40.0


@pytest.fixture(scope="module")
def p300():
    return library.load_heatsink(LIBRARY / "dissipateurs" / "Meccal P300 83A.json")


def modules(power=300.0):
    """Deux modules 62 × 106 mm, l'un en amont de l'autre."""
    return [Source("amont", 0.10, 0.08, 0.062, 0.106, power, rth_jc=0.05, rth_cs=0.02),
            Source("aval", 0.20, 0.22, 0.062, 0.106, power)]


def run(transient, duration, dt, **changes):
    result = None
    for _ in range(round(duration / dt)):
        result = transient.advance(dt, **changes)
    return result


# ------------------------------------------------------------------ capacités
def test_capacite_de_la_semelle_et_des_ailettes(p300):
    grid = make_grid(p300, 0.3)
    capacity = layer_capacity(p300, grid)
    cells = grid.nx * grid.ny
    total = capacity.sum() * cells
    assert total == pytest.approx(p300.mass_per_m * 0.3 * p300.specific_heat)
    # les ailettes sont sur la couche côté ailettes, les autres couches ne portent que
    # leur tranche de semelle
    base = p300.base_mass_per_m * 0.3 * p300.specific_heat
    assert capacity[0] * cells == pytest.approx(base / grid.nz)
    assert capacity[-1] > capacity[0]


def test_fiche_sans_masse_lineique(p300):
    bare = dataclasses.replace(p300, mass_per_m=0.0)
    assert bare.fin_mass_per_m == 0.0
    grid = make_grid(bare, 0.3)
    assert layer_capacity(bare, grid).sum() * grid.nx * grid.ny == pytest.approx(
        bare.base_mass_per_m * 0.3 * bare.specific_heat)
    transient = Transient(bare, 0.3, modules(), Conditions(FORCED))
    assert any("masse linéique inconnue" in w for w in transient.advance(10).warnings)


def test_materiau_lu_dans_la_fiche(p300):
    data = {"format": "CoolingTool dissipateur v1", "name": "cuivre", "width_mm": 100,
            "height_mm": 50, "base_mm": 10, "conductivity_W_mK": 390,
            "density_kg_m3": 8900, "specific_heat_J_kgK": 385,
            "rth": {"length_mm": 100, "natural_K_W": 1.0, "forced_K_W": 0.2}}
    copper = Heatsink.from_dict(data, p300.curves)
    assert (copper.density, copper.specific_heat) == (8900, 385)
    data.pop("density_kg_m3"), data.pop("specific_heat_J_kgK")
    aluminium = Heatsink.from_dict(data, p300.curves)
    assert (aluminium.density, aluminium.specific_heat) == (2700, 900)


# ------------------------------------------------------------------ solveur
def test_bloc_uniforme_exponentielle():
    """
    Flux uniforme sur toute la semelle, une couche : température uniforme, un seul RC.
    Le pas d'Euler implicite suit exactement sa récurrence, et tend vers l'exponentielle.
    """
    grid = Grid(W, L, T, 6, 9, 1)
    capacity = 50.0                                     # J/K par cellule
    power = np.full(grid.shape, 2.0)
    conductance = grid.cell_area / (grid.dz / (2 * K) + 1 / H)
    tau = capacity / conductance
    for dt, tolerance in [(tau / 2, None), (tau / 200, 0.005)]:
        op = Operator(grid, K, H, capacity=[capacity], dt=dt)
        temperature = np.full((1,) + grid.shape, AMBIENT)
        rise = 0.0
        for step in range(1, round(3 * tau / dt) + 1):
            temperature = op.solve(power, AMBIENT, temperature).temperature
            rise = (2.0 + capacity / dt * rise) / (capacity / dt + conductance)
            assert temperature - AMBIENT == pytest.approx(rise, rel=1e-10)
        if tolerance:
            exact = 2.0 / conductance * (1 - math.exp(-step * dt / tau))
            assert rise == pytest.approx(exact, rel=tolerance)


@pytest.mark.parametrize("rate", [None, 60.0])
@pytest.mark.parametrize("nz", [1, 3])
def test_pas_identique_au_solveur_de_reference(nz, rate):
    grid = Grid(W, L, T, 24, 36, nz)
    coverage = grid.coverage(0.031, 0.093, 0.050, 0.151)
    injected = 500.0 * coverage / coverage.sum()
    capacity = np.linspace(20.0, 60.0, nz)
    rng = np.random.default_rng(1)
    previous = AMBIENT + 30 * rng.random((nz,) + grid.shape)
    fast = Operator(grid, K, H, rate, 2.5, capacity, 7.0).solve(injected, AMBIENT, previous)
    reference = reference_solve(grid, K, injected, AMBIENT, H, rate, 2.5,
                                capacity, 7.0, previous)
    assert fast.temperature == pytest.approx(reference.temperature, abs=1e-8)
    assert fast.surface == pytest.approx(reference.surface, abs=1e-8)
    assert fast.air_out == pytest.approx(reference.air_out, abs=1e-8)


@pytest.mark.parametrize("rate", [None, 60.0])
def test_pas_infini_donne_le_regime_permanent(rate):
    grid = Grid(W, L, T, 20, 30, 3)
    coverage = grid.coverage(0.05, 0.11, 0.1, 0.2)
    injected = 400.0 * coverage / coverage.sum()
    steady = solve(grid, K, injected, AMBIENT, H, rate)
    op = Operator(grid, K, H, rate, capacity=[30.0, 30.0, 90.0], dt=1e12)
    step = op.solve(injected, AMBIENT, np.full((3,) + grid.shape, 20.0))
    assert step.temperature == pytest.approx(steady.temperature, abs=1e-6)


def test_bilan_d_un_pas(p300):
    grid = Grid(W, L, T, 20, 30, 3)
    coverage = grid.coverage(0.05, 0.11, 0.1, 0.2)
    injected = 400.0 * coverage / coverage.sum()
    op = Operator(grid, K, H, 60.0, capacity=[30.0, 30.0, 90.0], dt=5.0)
    previous = np.full((3,) + grid.shape, AMBIENT)
    solution = op.solve(injected, AMBIENT, previous)
    stored = op.stored_power(solution.temperature, previous)
    assert 0 < stored < 400.0
    assert solution.convected.sum() + stored == pytest.approx(400.0)


def test_regime_permanent_sans_capacite_refuse_un_pas_nul():
    with pytest.raises(ValueError):
        Operator(Grid(W, L, T, 4, 4, 1), K, H, capacity=[1.0], dt=0.0)


# ------------------------------------------------------------------ simulation
@pytest.mark.parametrize("mode", [FORCED, NATURAL])
def test_le_transitoire_tend_vers_le_regime_permanent(p300, mode):
    conditions = Conditions(mode, ambient=40.0, internal=60.0)
    steady = simulate(p300, 0.3, modules(), conditions)
    transient = Transient(p300, 0.3, modules(), conditions, grid=steady.grid)
    result = run(transient, 6 * 3600, 120.0)
    assert result.time == pytest.approx(6 * 3600)
    # opérateur gardé tant que h bouge de moins de 1e-4 : quelques millièmes de K
    assert result.surface == pytest.approx(steady.surface, abs=0.02)
    for got, expected in zip(result.sources, steady.sources):
        assert got.junction == pytest.approx(expected.junction, abs=0.02)
    assert result.internal_power == pytest.approx(steady.internal_power, abs=0.05)
    assert abs(result.stored) < 1e-3


@pytest.mark.parametrize("mode", [FORCED, NATURAL])
def test_parti_du_regime_permanent_il_y_reste(p300, mode):
    conditions = Conditions(mode, ambient=40.0)
    steady = simulate(p300, 0.3, modules(), conditions)
    transient = Transient(p300, 0.3, modules(), conditions, initial=steady)
    result = run(transient, 600, 30.0)
    assert result.surface == pytest.approx(steady.surface, abs=0.02)


@pytest.mark.parametrize("mode", [FORCED, NATURAL])
def test_bilan_d_energie(p300, mode):
    conditions = Conditions(mode, ambient=40.0, internal=50.0)
    transient = Transient(p300, 0.3, modules(), conditions)
    start = transient.stored_energy
    stored = 0.0
    for _ in range(30):
        result = transient.advance(20.0)
        assert result.convected + result.internal_power + result.stored == pytest.approx(
            result.power, rel=1e-9)
        stored += result.stored * 20.0
    assert transient.stored_energy - start == pytest.approx(stored, rel=1e-9)


def test_montee_plus_lente_avec_les_ailettes(p300):
    """La masse des ailettes ralentit la montée : constante de temps du profil entier."""
    conditions = Conditions(FORCED, ambient=40.0)
    bare = dataclasses.replace(p300, mass_per_m=0.0)
    heavy = run(Transient(p300, 0.3, modules(), conditions), 300, 10.0)
    light = run(Transient(bare, 0.3, modules(), conditions), 300, 10.0)
    assert heavy.hottest < light.hottest


def test_echelon_d_ambiante(p300):
    """Sans puissance, la semelle rejoint la nouvelle ambiante, sans la dépasser."""
    sources = modules(power=0.0)
    transient = Transient(p300, 0.3, sources, Conditions(NATURAL, ambient=40.0))
    hotter = Conditions(NATURAL, ambient=70.0)
    previous = 40.0
    for _ in range(120):                    # 4 h : constante de temps d'environ 40 min
        result = transient.advance(120.0, hotter)
        assert previous - 1e-9 <= result.surface.mean() <= 70.0 + 1e-9
        previous = result.surface.mean()
    assert result.surface == pytest.approx(70.0, abs=0.5)


def test_puissances_et_conditions_par_pas(p300):
    conditions = Conditions(FORCED, ambient=40.0)
    transient = Transient(p300, 0.3, modules(), conditions)
    transient.advance(10.0, powers=[600.0, 0.0])
    assert [s.power for s in transient.sources] == [600.0, 0.0]
    with pytest.raises(ValueError):
        transient.advance(10.0, powers=[1.0])
    # changement de mode en cours de route (arrêt de la ventilation)
    result = transient.advance(10.0, Conditions(NATURAL, ambient=40.0))
    assert result.air_rate is None or result.air_rate > 0
    assert transient.time == pytest.approx(20.0)    # le pas refusé ne compte pas


def test_sens_de_l_air_inverse_en_transitoire(p300):
    forward = Conditions(FORCED, ambient=40.0)
    backward = dataclasses.replace(forward, reversed_flow=True)
    a = run(Transient(p300, 0.3, modules(), forward), 300, 30.0)
    mirrored = [dataclasses.replace(s, y=0.3 - s.y) for s in modules()]
    b = run(Transient(p300, 0.3, mirrored, backward), 300, 30.0)
    assert b.surface == pytest.approx(a.surface[::-1], abs=1e-9)
