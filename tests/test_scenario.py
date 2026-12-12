"""Scénarios transitoires : phases, cycle B de l'EN 50155, critère sur la semelle."""
import dataclasses
import pathlib

import numpy as np
import pytest

from model import library
from model.scenario import Phase, Scenario, en50155_cycle_b, run_scenario
from model.simulation import FORCED, NATURAL, Conditions, Source, simulate

LIBRARY = pathlib.Path(__file__).resolve().parent.parent / "library"
LENGTH = 0.35


@pytest.fixture(scope="module")
def kl271():
    return library.load_heatsink(LIBRARY / "dissipateurs" / "Seifert KL-271x350.json")


def modules(heatsink, power=200.0, tj_max=None):
    x = heatsink.width / 2
    return [Source("m1", x, 0.12, 0.062, 0.106, power, rth_jc=0.1, rth_cs=0.03,
                   tj_max=tj_max),
            Source("m2", x, 0.26, 0.062, 0.106, power)]


# ------------------------------------------------------------------ définitions
def test_rampe_d_ambiante():
    phase = Phase("montée", 900.0, 70.0, 85.0)
    assert phase.ambient(0) == 70.0
    assert phase.ambient(450) == pytest.approx(77.5)
    assert phase.ambient(900) == phase.ambient(2000) == 85.0
    assert Phase("palier", 600.0, 85.0).ambient(300) == 85.0


def test_cycle_b_de_l_en50155():
    cycle = en50155_cycle_b(70.0, surface_limit=110.0)
    assert [p.duration for p in cycle.phases] == [900.0, 600.0, 900.0]
    assert [p.power for p in cycle.phases] == [0.0, 1.0, 0.0]
    assert [p.ambient_start for p in cycle.phases] == [70.0, 85.0, 85.0]
    assert cycle.initial_ambient == 70.0 and cycle.initial_power == 1.0
    assert cycle.surface_limit == 110.0
    hard = en50155_cycle_b(70.0, powered_ramp=True, descent=False, plateau=1200.0)
    assert [p.power for p in hard.phases] == [1.0, 1.0]
    assert hard.duration == 900.0 + 1200.0
    with pytest.raises(ValueError):
        en50155_cycle_b(70.0, ramp_rate=0.0)


# ------------------------------------------------------------------ déroulement
def test_echeancier_et_conditions(kl271):
    base = Conditions(NATURAL, ambient=20.0, internal=30.0)        # intérieur : +10 K
    cycle = en50155_cycle_b(70.0)
    result = run_scenario(kl271, LENGTH, modules(kl271), base, cycle, step=60.0)
    # les fins de phase tombent sur un pas
    ends = np.cumsum([p.duration for p in cycle.phases])
    for end in ends:
        assert np.isclose(result.time, end).any()
    assert result.time[-1] == pytest.approx(cycle.duration)
    assert result.ambient[0] == 70.0 and result.ambient.max() == pytest.approx(85.0)
    assert result.internal == pytest.approx(result.ambient + 10.0)
    # départ : régime établi sous tension à T_test
    steady = simulate(kl271, LENGTH, modules(kl271),
                      Conditions(NATURAL, ambient=70.0, internal=80.0))
    assert result.hottest[0] == pytest.approx(steady.hottest)
    assert result.power[0] == pytest.approx(400.0)
    assert set(result.power[result.phase == 0]) == {0.0}
    assert set(result.power[result.phase == 1]) == {400.0}


def test_scenario_constant_reste_au_regime_etabli(kl271):
    base = Conditions(NATURAL, ambient=50.0)
    flat = Scenario("constant", (Phase("palier", 1800.0, 50.0),))
    result = run_scenario(kl271, LENGTH, modules(kl271), base, flat, step=60.0)
    assert result.hottest == pytest.approx(result.hottest[0], abs=0.02)


def test_maximum_du_cycle_b(kl271):
    base = Conditions(NATURAL, ambient=20.0)
    cycle = en50155_cycle_b(55.0)
    result = run_scenario(kl271, LENGTH, modules(kl271), base, cycle, step=10.0)
    # hors tension pendant la montée : la semelle se refroidit, et 10 min sous tension
    # ne suffisent pas à revenir au régime établi à T_test, qui reste le maximum
    plateau = result.hottest[result.phase == 1]
    assert plateau.argmax() == len(plateau) - 1
    assert result.peak == result.hottest[0]
    hot_steady = simulate(kl271, LENGTH, modules(kl271),
                          dataclasses.replace(base, ambient=70.0)).hottest
    assert result.peak < hot_steady
    # saut de température sur un équipement en marche : plus sévère que la norme
    hard = run_scenario(kl271, LENGTH, modules(kl271), base,
                        en50155_cycle_b(55.0, powered_ramp=True), step=10.0)
    assert hard.peak > result.peak
    assert hard.peak > hard.hottest[0]
    assert hard.peak < hot_steady


def test_critere_sur_la_semelle_et_les_jonctions(kl271):
    base = Conditions(NATURAL, ambient=20.0)
    sources = modules(kl271, tj_max=175.0)
    loose = run_scenario(kl271, LENGTH, sources, base,
                         en50155_cycle_b(55.0, surface_limit=200.0, powered_ramp=True),
                         step=30.0)
    assert loose.surface_margin == pytest.approx(200.0 - loose.peak)
    assert loose.sources[0].margin == pytest.approx(175.0 - loose.sources[0].peak)
    assert loose.sources[1].margin is None
    assert loose.passed is True
    assert loose.peak_time > 900.0
    tight = run_scenario(kl271, LENGTH, sources, base,
                         en50155_cycle_b(55.0, surface_limit=loose.peak - 1.0,
                                         powered_ramp=True), step=30.0)
    assert tight.passed is False
    neutral = run_scenario(kl271, LENGTH, modules(kl271), base, en50155_cycle_b(55.0),
                           step=60.0)
    assert neutral.passed is None


def test_jonction_suit_la_semelle(kl271):
    result = run_scenario(kl271, LENGTH, modules(kl271), Conditions(NATURAL, ambient=20.0),
                          en50155_cycle_b(55.0, powered_ramp=True), step=60.0)
    m1 = result.sources[0]
    on = result.power > 0
    assert m1.junction[on] - m1.case[on] == pytest.approx(200.0 * 0.1)
    assert np.all(m1.case[on] - m1.sink_max[on] < 200.0 * 0.03)     # moyenne <= max


def test_arret_de_la_ventilation(kl271):
    """Phase en convection naturelle après un régime établi en convection forcée."""
    base = Conditions(FORCED, ambient=40.0, speed=3.0)
    stop = Scenario("ventilation coupée", (Phase("arrêt", 1800.0, 40.0, mode=NATURAL),))
    result = run_scenario(kl271, LENGTH, modules(kl271), base, stop, step=30.0)
    assert result.hottest[-1] > result.hottest[0] + 5.0
    assert np.all(np.diff(result.hottest) > -1e-9)


def test_progression_et_interruption(kl271):
    base = Conditions(NATURAL, ambient=20.0)
    seen = []
    run_scenario(kl271, LENGTH, modules(kl271), base, en50155_cycle_b(55.0), step=120.0,
                 progress=seen.append)
    assert seen[-1] == pytest.approx(1.0) and seen == sorted(seen)
    calls = []

    def stop():
        calls.append(1)
        return len(calls) > 3

    result = run_scenario(kl271, LENGTH, modules(kl271), base, en50155_cycle_b(55.0),
                          step=120.0, stop=stop)
    assert result.cancelled and result.passed in (None, False)
    assert len(result.time) == 4                    # départ + 3 pas
    assert "interrompu" in result.warnings[-1]
