# model/scenario.py
"""
Scénarios en régime transitoire : une suite de phases (ambiante en palier ou en rampe,
équipement sous ou hors tension, mode de convection), parties d'un régime établi.

Préréglage : cycle d'essai B de l'EN 50155 (classe ST1, augmentation de la température
de fonctionnement à la mise sous tension). Après stabilisation sous tension à T_test,
l'ambiante monte de 15 °C à 1 K/min au plus, équipement hors tension, puis l'équipement
est remis sous tension au moins 10 min à T_test + 15 °C. Le maximum est atteint à la fin
de ce palier. L'option powered_ramp laisse l'équipement sous tension pendant la montée
(cas plus sévère que la norme : saut de température sur un équipement en marche).

Température intérieure du boîtier : si les conditions de base en donnent une, elle suit
l'ambiante avec le même écart (en attendant un modèle thermique du boîtier).

Critère : température maximale de la semelle (face de montage) comparée à une limite ;
jonctions comparées au Tj max des sources qui en ont un (Rth permanents : les constantes
de temps des modules sont très courtes devant ces durées).
"""
import dataclasses
import math
from dataclasses import dataclass, field

import numpy as np

from .heatsink import Heatsink
from .simulation import Conditions, Transient, make_grid, simulate

DEFAULT_STEP = 5.0                  # s
EN50155_RISE = 15.0                 # K, classes ST1 et ST2
EN50155_RAMP = 1.0 / 60.0           # K/s : 1 K/min au plus
EN50155_PLATEAU = 600.0             # s : 10 min au moins sous tension


@dataclass(frozen=True)
class Phase:
    name: str
    duration: float                 # s
    ambient_start: float            # °C
    ambient_end: float | None = None    # °C en fin de phase ; None : palier
    power: float = 1.0              # facteur sur la puissance de chaque source ; 0 : hors tension
    mode: str | None = None         # convection ; None : celle des conditions de base
    speed: float | None = None      # m/s, convection forcée ; None : celle de base

    def ambient(self, elapsed: float) -> float:
        """Ambiante à elapsed secondes du début de la phase (rampe linéaire)."""
        end = self.ambient_start if self.ambient_end is None else self.ambient_end
        if self.duration <= 0:
            return end
        ratio = min(max(elapsed / self.duration, 0.0), 1.0)
        return self.ambient_start + (end - self.ambient_start) * ratio


@dataclass(frozen=True)
class Scenario:
    name: str
    phases: tuple
    initial_power: float = 1.0      # régime établi de départ : facteur de puissance
    surface_limit: float | None = None  # °C, maximum admis sur la semelle
    notes: str = ""

    @property
    def initial_ambient(self) -> float:
        return self.phases[0].ambient_start

    @property
    def duration(self) -> float:
        return sum(p.duration for p in self.phases)


def en50155_cycle_b(t_test: float, surface_limit: float | None = None,
                    plateau: float = EN50155_PLATEAU, ramp_rate: float = EN50155_RAMP,
                    rise: float = EN50155_RISE, powered_ramp: bool = False,
                    descent: bool = True) -> Scenario:
    """
    Cycle d'essai B de l'EN 50155 à partir de T_test (température maximale de la classe
    OTx de l'équipement, choisie par l'utilisateur). La durée de la rampe découle de sa
    pente : 15 min à 1 K/min.
    """
    if ramp_rate <= 0 or plateau <= 0:
        raise ValueError("rampe et palier doivent être positifs")
    hot = t_test + rise
    ramp = rise / ramp_rate
    phases = [Phase("Montée" + (" sous tension" if powered_ramp else " hors tension"),
                    ramp, t_test, hot, power=1.0 if powered_ramp else 0.0),
              Phase("Palier sous tension", plateau, hot, power=1.0)]
    if descent:
        phases.append(Phase("Descente hors tension", ramp, hot, t_test, power=0.0))
    return Scenario(name="EN 50155 cycle B", phases=tuple(phases),
                    surface_limit=surface_limit,
                    notes=f"T_test = {t_test:g} °C, +{rise:g} K à {ramp_rate * 60:g} K/min, "
                          f"palier de {plateau / 60:g} min")


@dataclass
class SourceTrace:
    name: str
    junction: np.ndarray            # °C, en fonction du temps
    case: np.ndarray
    sink_max: np.ndarray
    tj_max: float | None = None

    @property
    def peak(self) -> float:
        return float(self.junction.max())

    @property
    def margin(self) -> float | None:
        return None if self.tj_max is None else self.tj_max - self.peak


@dataclass
class ScenarioResult:
    scenario: Scenario
    time: np.ndarray                # s, t = 0 : régime établi de départ
    ambient: np.ndarray             # °C
    internal: np.ndarray | None     # °C, intérieur du boîtier (None : sans échange)
    power: np.ndarray               # W injectés
    hottest: np.ndarray             # °C, maximum de la semelle
    internal_power: np.ndarray      # W cédés à l'intérieur
    phase: np.ndarray               # indice de la phase de chaque instant (-1 : départ)
    sources: list
    start: object                   # Result du régime établi de départ
    last: object                    # Result du dernier pas (cartes de température)
    warnings: list = field(default_factory=list)
    cancelled: bool = False

    @property
    def peak(self) -> float:
        """Maximum de la semelle sur tout le scénario (°C)."""
        return float(self.hottest.max())

    @property
    def peak_time(self) -> float:
        return float(self.time[int(self.hottest.argmax())])

    @property
    def surface_margin(self) -> float | None:
        limit = self.scenario.surface_limit
        return None if limit is None else limit - self.peak

    @property
    def passed(self) -> bool | None:
        """Toutes les marges positives ; None si rien à vérifier."""
        margins = [m for m in [self.surface_margin] + [s.margin for s in self.sources]
                   if m is not None]
        if not margins:
            return None
        return min(margins) >= 0 and not self.cancelled


def _conditions(base: Conditions, phase: Phase, ambient: float, offset: float | None,
                ) -> Conditions:
    changes = {"ambient": ambient}
    if offset is not None:
        changes["internal"] = ambient + offset
    if phase is not None and phase.mode is not None:
        changes["mode"] = phase.mode
    if phase is not None and phase.speed is not None:
        changes["speed"] = phase.speed
    return dataclasses.replace(base, **changes)


def run_scenario(heatsink: Heatsink, length: float, sources, base: Conditions,
                 scenario: Scenario, step: float = DEFAULT_STEP, grid=None,
                 progress=None, stop=None) -> ScenarioResult:
    """
    Déroule le scénario. base : conditions communes (mode, altitude, finition, intérieur...) ;
    son ambiante est remplacée par celle des phases, et l'intérieur suit avec le même écart.
    step : pas de temps maximal (s), ajusté pour tomber juste sur chaque fin de phase.
    progress(fraction) est appelé à chaque pas ; stop() vrai interrompt le calcul.
    """
    if not scenario.phases:
        raise ValueError("scénario sans phase")
    if step <= 0:
        raise ValueError("pas de temps nul ou négatif")
    sources = list(sources)
    nominal = [s.power for s in sources]
    offset = None if base.internal is None else base.internal - base.ambient
    grid = grid or make_grid(heatsink, length)

    start_conditions = _conditions(base, None, scenario.initial_ambient, offset)
    start_sources = [dataclasses.replace(s, power=p * scenario.initial_power)
                     for s, p in zip(sources, nominal)]
    start = simulate(heatsink, length, start_sources, start_conditions, grid=grid)
    transient = Transient(heatsink, length, start_sources, start_conditions, grid=grid,
                          initial=start)

    records = [(0.0, scenario.initial_ambient, start_conditions.internal, start.power,
                start.hottest, start.internal_power, -1, start.sources)]
    warnings = list(start.warnings)
    total = scenario.duration
    elapsed_total, cancelled = 0.0, False
    result = start
    for index, phase in enumerate(scenario.phases):
        count = max(1, math.ceil(phase.duration / step - 1e-9))
        dt = phase.duration / count
        powers = [p * phase.power for p in nominal]
        for i in range(1, count + 1):
            if stop is not None and stop():
                cancelled = True
                break
            ambient = phase.ambient(i * dt)
            conditions = _conditions(base, phase, ambient, offset)
            result = transient.advance(dt, conditions, powers)
            elapsed_total += dt
            records.append((transient.time, ambient, conditions.internal, result.power,
                            result.hottest, result.internal_power, index, result.sources))
            for w in result.warnings:
                if w not in warnings:
                    warnings.append(w)
            if progress is not None and total > 0:
                progress(elapsed_total / total)
        if cancelled:
            break

    columns = list(zip(*records))
    internal = None if offset is None else np.array(columns[2], dtype=float)
    traces = []
    for k, source in enumerate(sources):
        items = [row[k] for row in columns[7]]
        traces.append(SourceTrace(
            name=source.name,
            junction=np.array([it.junction for it in items]),
            case=np.array([it.case for it in items]),
            sink_max=np.array([it.sink_max for it in items]),
            tj_max=source.tj_max))
    if cancelled:
        warnings.append("calcul interrompu : scénario incomplet")
    return ScenarioResult(scenario=scenario, time=np.array(columns[0]),
                          ambient=np.array(columns[1]), internal=internal,
                          power=np.array(columns[3]), hottest=np.array(columns[4]),
                          internal_power=np.array(columns[5]),
                          phase=np.array(columns[6], dtype=int), sources=traces,
                          start=start, last=result, warnings=warnings,
                          cancelled=cancelled)
