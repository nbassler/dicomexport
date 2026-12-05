import functools
import sys
import logging
from dataclasses import dataclass, field as dc_field
from typing import List, Tuple, Optional
from io import StringIO
from pathlib import Path

from dicomexport.beam_model import BeamModel, get_fwhm
from dicomexport.config import DEFAULTS_DIR, RANGE_SHIFTERS

logger = logging.getLogger(__name__)


INDENT = "    "

#: RangeShifterID a plan uses to declare that no shifter is inserted. Deliberately NOT
#: a catalog entry: it is the absence of a device, so it resolves to no RangeShifter and
#: no exported geometry. Cataloguing it as a zero-thickness slab of material "None"
#: produced a degenerate TsBox in the TOPAS output.
NO_RANGE_SHIFTER_ID = "None"

#: The range shifter catalog shipped with dicomexport (issue #112). A DICOM plan names only
#: the RangeShifterID, so thickness, material and an optional stated density have to be
#: looked up. See defaults/README.md for the format and why "density" is usually absent.
DEFAULT_RANGE_SHIFTER_CATALOG = DEFAULTS_DIR / RANGE_SHIFTERS


class RangeShifterCatalog(dict):
    """``{id: {"thickness", "material"[, "density"]}}``, plus where it came from.

    ``source`` names the file in error messages, so an unknown ID points at the file to fix.
    It compares equal to a plain dict with the same entries.
    """

    def __init__(self, entries=(), source: str = ""):
        super().__init__(entries)
        self.source = source


@functools.cache
def default_range_shifter_catalog() -> RangeShifterCatalog:
    """The shipped catalog, read once. Callers must not modify it."""
    return load_range_shifter_catalog(DEFAULT_RANGE_SHIFTER_CATALOG)


def range_shifter_catalog_of(config_dir: Path) -> RangeShifterCatalog:
    """The catalog of a configuration directory. Empty, not an error, if it has none.

    A directory without range_shifters.csv can still export every plan that uses no range
    shifter. A plan that does use one stops with a message naming the missing file.
    """
    path = Path(config_dir) / RANGE_SHIFTERS
    if not path.is_file():
        return RangeShifterCatalog(source=f"{path} (which does not exist)")
    return load_range_shifter_catalog(path)


def load_range_shifter_catalog(path: Path) -> RangeShifterCatalog:
    """
    Read a range shifter catalog CSV into ``{id: {"thickness", "material"[, "density"]}}``.

    A catalog supplied with --range-shifter-catalog *replaces* the one in the configuration
    directory rather than extending it, so the file must list every shifter the plan uses.
    See defaults/README.md for why, and for the format:
    ``id,thickness_mm,material[,density_g_cm3]`` with ``#`` comments.

    The first three columns are required. The density column is optional and may be left
    empty, which means "the density the Monte Carlo code has tabulated for this material".
    Only a stated density belongs there; entries without one keep no "density" key at all,
    so an entry without a stated density never turns into an override.

    A file never needs to list the "no shifter" ID: that is the absence of a device and
    is handled without a catalog lookup.
    """
    catalog = RangeShifterCatalog(source=str(path))

    with open(path, newline="", encoding="utf-8") as f:
        for lineno, raw in enumerate(f, start=1):
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue

            parts = [c.strip() for c in line.split(",")]
            if len(parts) == 3:  # the density column is optional; older files omit it
                parts.append("")
            if len(parts) != 4:
                raise ValueError(
                    f"{path}:{lineno}: expected 3 or 4 comma-separated columns "
                    f"(id,thickness_mm,material[,density_g_cm3]), found {len(parts)}: {raw.strip()!r}"
                )

            rs_id, thickness, material, density = parts
            if not rs_id:
                raise ValueError(f"{path}:{lineno}: range shifter ID is empty")
            if rs_id == NO_RANGE_SHIFTER_ID:
                raise ValueError(
                    f"{path}:{lineno}: {NO_RANGE_SHIFTER_ID!r} means 'no range shifter' "
                    f"and must not be catalogued; remove the row."
                )
            if rs_id in catalog:
                raise ValueError(f"{path}:{lineno}: duplicate range shifter ID {rs_id!r}")

            try:
                thickness_mm = float(thickness)
            except ValueError:
                raise ValueError(f"{path}:{lineno}: thickness for {rs_id!r} is not a number: {thickness!r}") from None
            if not thickness_mm >= 0.0:
                raise ValueError(f"{path}:{lineno}: thickness for {rs_id!r} must be >= 0 mm, got {thickness_mm}")

            # A slab has to be made of something. An entry with no material cannot be
            # exported at all -- TOPAS would be handed Material = "None", which it cannot
            # resolve -- so refuse the file here rather than letting the run reach the
            # exporter and drop the shifter with a warning.
            if not material:
                raise ValueError(
                    f"{path}:{lineno}: material for {rs_id!r} is empty. A range shifter has to be "
                    f"made of something; name the material in column 3, e.g. 'Lexan'."
                )

            entry = {"thickness": thickness_mm, "material": material}

            if density:
                try:
                    density_g_cm3 = float(density)
                except ValueError:
                    raise ValueError(f"{path}:{lineno}: density for {rs_id!r} is not a number: {density!r}") from None
                if not density_g_cm3 > 0.0:
                    raise ValueError(f"{path}:{lineno}: density for {rs_id!r} must be > 0 g/cm3, got {density_g_cm3}")
                # Only a stated density is recorded. An entry that omits the column must
                # not gain a "density": None, or it would no longer compare equal to the
                # built-in catalog, and every exported shifter would carry an override.
                entry["density"] = density_g_cm3

            catalog[rs_id] = entry

    if not catalog:
        raise ValueError(f"{path}: no range shifters defined")

    logger.debug("Range shifter catalog %s: %s", path, ", ".join(catalog))
    return catalog


@dataclass
class RangeShifter:
    """Range shifter data."""

    id: str = ""
    number: int = 0
    type: str = ""
    thickness: float = 0.0  # in mm
    # distance from isocenter to downstream edge of range shifter is given in DICOM file [mm]
    isocenter_distance: float = 0.0
    material: Optional[str] = "Lexan"  # None when there is no shifter
    # Material density [g/cm3]. None means "whatever the Monte Carlo code has tabulated
    # for `material`", which is the normal case. It is set only where a centre states a
    # density of its own: WPE's RS51 and RS25 are Lexan cast at 1.19, not the 1.20 the
    # ICRU/NIST tabulation gives, and 1% of density is 1% of stopping power.
    density: Optional[float] = None
    is_inserted: bool = False  # True if range shifter is inserted

    # the following are for future compatibility, but at the moment not used
    water_equivalent_thickness: float = 0.0  # mm


@dataclass
class Spot:
    """Single scanned spot in a proton layer."""

    x: float
    y: float
    mu: float
    size_x: float = 0.0  # FWHM in X
    size_y: float = 0.0  # FWHM in Y

    def __repr__(self):
        return f"<Spot x={self.x:.2f} y={self.y:.2f} mu={self.mu:.4f}>"


@dataclass
class Layer:
    """
    A single energy layer in a proton field.

    Attributes:
        spots: List of Spot objects.
        energy_nominal: Nominal beam energy [MeV].
        energy_measured: Measured energy [MeV].
        espread: Energy spread [MeV].
        cum_mu: Cumulative MU.
        repaint: Number of repaintings.
        mu_to_part_coef: Conversion MU -> particles.
        is_empty: True if no MU.
        isocenter: (x, y, z) position [mm].
        gantry_angle: [deg]
        couch_angle: [deg]
        snout_position: [mm]
        table_position: (vert, long, lat) [mm].
        meterset_rate: MU/min (optional).
        number: Layer number (int).
        spot_size: FWHM [mm] (set after beam model application).
    """

    spots: List[Spot] = dc_field(default_factory=list)
    energy_nominal: float = 0.0  # [MeV]
    energy_measured: float = 0.0  # [MeV]
    espread: float = 0.0  # [MeV] 1 sigma
    cum_mu: float = 0.0  # cumulative MU
    cum_particles: float = 0.0
    repaint: int = 0
    mu_to_part_coef: float = 0.0
    is_empty: bool = True

    isocenter: Tuple[float, float, float] = (0.0, 0.0, 0.0)  # [mm]
    gantry_angle: float = 0.0  # [deg]
    couch_angle: float = 0.0  # [deg]
    snout_position: float = 0.0  # [mm]
    table_position: Tuple[float, float, float] = (0.0, 0.0, 0.0)  # [mm]
    meterset_rate: float = 0.0

    number: int = 0  # layer number, starting from 1, only including layers which contain data
    spot_size: Tuple[float, float] = (0.0, 0.0)  # FWHM in (x,y), set after beam model application [mm]

    @property
    def n_spots(self) -> int:
        return len(self.spots)

    @property
    def n_particles(self) -> float:
        """Number of particles in this layer.
        will only be meaningful after beam model application."""
        if self.mu_to_part_coef > 0.0:
            return self.cum_mu * self.mu_to_part_coef
        else:
            return 0.0

    @property
    def xmin(self) -> float:
        return min((spot.x for spot in self.spots), default=0.0)

    @property
    def xmax(self) -> float:
        return max((spot.x for spot in self.spots), default=0.0)

    @property
    def ymin(self) -> float:
        return min((spot.y for spot in self.spots), default=0.0)

    @property
    def ymax(self) -> float:
        return max((spot.y for spot in self.spots), default=0.0)

    def __repr__(self):
        lines = []
        lines.append("------------------------------------------------")
        lines.append(f"Energy nominal        : {self.energy_nominal:10.4f} MeV")
        lines.append(f"Energy measured       : {self.energy_measured:10.4f} MeV")
        lines.append(f"Energy spread         : {self.espread:10.4f} MeV")
        lines.append(f"Cumulative MU         : {self.cum_mu:10.4f}")
        lines.append(f"Cumulative particles  : {getattr(self, 'cum_particles', 0.0):10.4e} (estimated)")
        lines.append(f"Number of spots       : {self.n_spots:10d}")
        lines.append("------------------------------------------------")
        lines.append(f"Spot layer min/max X  : {self.xmin:+10.4f} {self.xmax:+10.4f} mm")
        lines.append(f"Spot layer min/max Y  : {self.ymin:+10.4f} {self.ymax:+10.4f} mm")
        lines.append("------------------------------------------------")
        return "\n".join(lines)


def field_label(beam_number: int) -> str:
    """Return the file label for a DICOM BeamNumber, such as 'field03'."""
    return f"field{beam_number:02d}"


@dataclass
class Field:
    """A field consisting of multiple energy layers."""

    modality: str = "RTPLAN"

    layers: List[Layer] = dc_field(default_factory=list)
    dose: float = 0.0
    cum_mu: float = 0.0
    cum_particles: float = 0.0
    pld_csetweight: float = 0.0
    scaling: float = 1.0
    name: str = ""

    meterset_weight_final: float = 0.0
    meterset_per_weight: float = 0.0

    #: (x, y) source-to-axis distance [mm]: the point the scanned ray pivots about,
    #: taken from the deflection magnets where the plan names them and otherwise from
    #: VirtualSourceAxisDistances. This is the ONLY home for the value -- it is a
    #: per-beam machine property and does not vary between layers.
    #:
    #: (0.0, 0.0) means unknown, as for PLD and RST plans, which carry no SAD. DICOM
    #: plans never leave it unset: the importer raises instead. Consumers must never
    #: divide by it unchecked, and they differ deliberately in what they do instead
    #: (issue #79): the MCPL and spotlist exporters fall back to a parallel beam and
    #: warn, since a phase space without divergence is still usable; the TOPAS
    #: exporter raises, because it must emit a per-spot angle and a silently
    #: zero-angle beam would be indistinguishable from a real one in the output.
    sad: Tuple[float, float] = (0.0, 0.0)
    sop_instance_uid: str = ""
    #: DICOM BeamNumber. Selects the field (-f) and names its output files (issue #96).
    number: int = 0

    @property
    def label(self) -> str:
        """'field03', as used in every output file name: the zero-padded BeamNumber."""
        return field_label(self.number)

    range_shifter: Optional[RangeShifter] = None  # optional range shifter data

    @property
    def n_layers(self) -> int:
        return len(self.layers)

    @property
    def n_particles(self) -> float:
        """Total number of particles in this field.
        Will only be meaningful after beam model application."""
        return sum(layer.n_particles for layer in self.layers)

    @property
    def n_spots(self) -> int:
        return sum(layer.n_spots for layer in self.layers)

    @property
    def xmin(self) -> float:
        return min((layer.xmin for layer in self.layers if layer.n_spots > 0), default=0.0)

    @property
    def xmax(self) -> float:
        return max((layer.xmax for layer in self.layers if layer.n_spots > 0), default=0.0)

    @property
    def ymin(self) -> float:
        return min((layer.ymin for layer in self.layers if layer.n_spots > 0), default=0.0)

    @property
    def ymax(self) -> float:
        return max((layer.ymax for layer in self.layers if layer.n_spots > 0), default=0.0)

    @property
    def emin(self) -> float:
        """Minimum energy of all layers in this field."""
        return min(layer.energy_nominal for layer in self.layers) if self.layers else 0.0

    @property
    def emax(self) -> float:
        """Maximum energy of all layers in this field."""
        return max(layer.energy_nominal for layer in self.layers) if self.layers else 0.0

    def diagnose(self):
        """Print overview of field to stdout."""
        print(self.__repr__())

    def __repr__(self):
        """Return overview of field as a string."""

        lines = []
        lines.append(INDENT + "------------------------------------------------")
        lines.append(INDENT + f"Energy layers          : {self.n_layers:10d}")
        lines.append(INDENT + f"Total MUs              : {self.cum_mu:10.4f}")
        lines.append(INDENT + "------------------------------------------------")
        for i, layer in enumerate(self.layers):
            lines.append(INDENT + f"   Layer {i + 1:3}: {layer.energy_nominal: 10.4f} MeV " + f"   {layer.n_spots:10d} spots")
        lines.append(INDENT + f"Lowest energy          : {self.emin:10.4f} MeV")
        lines.append(INDENT + f"Highest energy         : {self.emax:10.4f} MeV")
        lines.append(INDENT + "------------------------------------------------")
        lines.append(INDENT + f"Spot field min/max X   : {self.xmin:+10.4f} {self.xmax:+10.4f} mm")
        lines.append(INDENT + f"Spot field min/max Y   : {self.ymin:+10.4f} {self.ymax:+10.4f} mm")
        lines.append(INDENT + "------------------------------------------------")
        lines.append("")
        return "\n".join(lines)


@dataclass
class Plan:
    """A proton therapy plan consisting of multiple fields."""

    fields: List[Field] = dc_field(default_factory=list)
    patient_id: str = ""
    patient_name: str = ""
    patient_initials: str = ""
    patient_firstname: str = ""
    plan_label: str = ""
    plan_date: str = ""
    sop_instance_uid: str = ""
    beam_model: Optional[BeamModel] = None  # optional beam model class
    beam_name: str = ""
    scaling: float = 1.0
    # uid: str = ""

    @property
    def n_fields(self) -> int:
        return len(self.fields)

    def select_fields(self, beam_numbers: Optional[List[int]] = None) -> List["Field"]:
        """The fields with these DICOM BeamNumbers, in plan order; all fields for None.

        Fields are selected by BeamNumber, never by position: TPS numbering need not be
        1..N or follow the order of the plan, and the BeamNumber is what the TPS shows and
        what the exported file names carry (issue #96).
        """
        if beam_numbers is None:
            return list(self.fields)
        valid = [f.number for f in self.fields]
        missing = [n for n in beam_numbers if n not in valid]
        if missing:
            raise ValueError(
                f"No field with BeamNumber {', '.join(map(str, missing))} in this plan. "
                f"Valid BeamNumbers: {', '.join(map(str, valid))}.")
        return [f for f in self.fields if f.number in beam_numbers]

    @property
    def n_layers(self) -> int:
        return sum(field.n_layers for field in self.fields)

    @property
    def n_spots(self) -> int:
        return sum(field.n_spots for field in self.fields)

    def apply_beammodel(self):
        """Adjust plan to beam model."""
        if self.beam_model:
            for myfield in self.fields:
                for layer in myfield.layers:
                    # calculate number of particles
                    layer.mu_to_part_coef = self.beam_model.f_ppmu(layer.energy_nominal)
                    logger.debug(
                        f"Layer {layer.energy_nominal} MeV, MU to particles conversion factor = {layer.mu_to_part_coef:.2f}"
                    )
                    logger.debug(f"Layer {layer.energy_nominal} MeV, mu_to_part_coef = {layer.mu_to_part_coef:.2f}")
                    layer.energy_measured = self.beam_model.f_e(layer.energy_nominal)
                    layer.espread = self.beam_model.f_espread(layer.energy_nominal)
                    layer.spot_size = (
                        self.beam_model.f_sx(layer.energy_nominal) * get_fwhm(1.0),
                        self.beam_model.f_sy(layer.energy_nominal) * get_fwhm(1.0),
                    )
        else:
            logger.error("No beam model set, cannot apply beam model to plan.")
            raise ValueError("No beam model set for plan.")

        # set cumulative sums
        for myfield in self.fields:
            myfield.cum_particles = 0.0
            myfield.cum_mu = 0.0

            # set layer specific values
            for layer in myfield.layers:
                logger.debug("Processing layer with %d spots", layer.n_spots)
                if layer.n_spots > 0:
                    mu_list = [spot.mu for spot in layer.spots]
                    layer.cum_mu = sum(mu_list)
                    layer.is_empty = False

                    myfield.cum_particles += layer.cum_particles
                    myfield.cum_mu += layer.cum_mu

    def __repr__(self):
        """Return overview of plan as a string."""
        lines = []
        lines.append("Diagnostics:")
        lines.append("---------------------------------------------------")
        lines.append(f"Patient Name           : '{self.patient_name}'       [{self.patient_initials}]")
        lines.append(f"Patient ID             : {self.patient_id}")
        lines.append(f"Plan label             : {self.plan_label}")
        lines.append(f"Plan date              : {getattr(self, 'plan_date', '')}")
        lines.append(f"Number of Fields       : {self.n_fields:2d}")

        for i, myfield in enumerate(self.fields):
            lines.append("---------------------------------------------------")
            lines.append(f"   Field                  : {i + 1:02d}/{self.n_fields:02d}:")
            # Use the field's diagnose method if it returns a string, else str()
            diagnose_str = getattr(myfield, "__str__", None)
            if callable(diagnose_str):
                lines.append(str(myfield))
            else:
                # fallback to diagnose() if it prints
                buf = StringIO()
                sys_stdout = sys.stdout
                sys.stdout = buf
                myfield.diagnose()
                sys.stdout = sys_stdout
                lines.append(buf.getvalue().strip())
            lines.append("")
        return "\n".join(lines)
